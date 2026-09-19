#!/usr/bin/env python3
"""Install human diagnosis-only endpoint decisions without model calls."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import shutil
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMBINED = ROOT / "combined"
sys.path.insert(0, str(ROOT))

from scripts import human_endpoint_decisions as decisions
from scripts import subexposure_policy


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write(path, value):
    def clean(item):
        if isinstance(item, dict):
            return {key: clean(child) for key, child in item.items()}
        if isinstance(item, (list, tuple)):
            return [clean(child) for child in item]
        if hasattr(item, "item"):
            return clean(item.item())
        if isinstance(item, float) and not math.isfinite(item):
            return None
        return item
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(clean(value), ensure_ascii=False, indent=2,
                                    allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def backup(path, output):
    relative = Path(path).relative_to(ROOT)
    target = output / "before" / relative
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def active_caches():
    paths = set(COMBINED.glob("*/*_incidence_true_*.json"))
    paths.update((COMBINED / "subexposure_views").glob(
        "*/Cached_results/*/*_incidence_true_*.json"))
    provisional = COMBINED / "provisional_ui"
    paths.update(provisional.glob("*/*_incidence_true_*.json"))
    paths.update((provisional / "subexposure_views").glob(
        "*/Cached_results/*/*_incidence_true_*.json"))
    return sorted(paths)


def selected_for_pooling(row):
    return bool(
        (row.get("policy_poolable") is True or row.get("Primary Estimate") is True)
        and row.get("subexposure_pooling_selected") is not False
        and row.get("disease_hierarchy_pooling_selected") is not False
        and row.get("manual_poolable") is not False
    )


def recalculate(packet, rows):
    import pandas as pd
    import meta_analysis

    disease = packet.get("disease") or packet.get("cancer")
    exposure = packet.get("exposure")
    endpoint = packet.get("endpoint") or packet.get("outcome") or "Incidence"
    pool = subexposure_policy.pooling_rows(rows)
    frame = pd.DataFrame(pool)
    if not frame.empty and hasattr(meta_analysis, "filter_curated_meta_analysis_exclusions"):
        frame = meta_analysis.filter_curated_meta_analysis_exclusions(
            frame, disease, exposure, endpoint)
    if not frame.empty and hasattr(meta_analysis, "human_pooling_rows"):
        frame = meta_analysis.human_pooling_rows(frame)
    result = {}
    if not frame.empty:
        result = meta_analysis.perform_meta_analysis(
            frame, disease, exposure, outcome=endpoint, exclude_meta=True,
            df_all=pd.DataFrame(rows), generate_plots=False)
        if result.get("error") or result.get("success") is False:
            raise RuntimeError(f"Endpoint cache rebuild failed: {disease} / {exposure}: {result}")
    else:
        result = {
            "success": True,
            "headline": None,
            "screening_stats": None,
            "summary_html": ("<p>Eligible first-diagnosis articles are shown below; "
                             "no independent estimates meet the pooling criteria.</p>"),
        }
    result.update(plot_url=None, funnel_plot_url=None, baujat_plot_url=None)
    return result


def filter_cache(path, excluded):
    packet = read(path)
    before = packet.get("studies") or []
    after = [row for row in before if row.get("context_id") not in excluded]
    if len(after) == len(before):
        return None
    removed = [row for row in before if row.get("context_id") in excluded]
    result = copy.deepcopy(packet)
    if any(selected_for_pooling(row) for row in removed):
        result.update(recalculate(packet, after))
    result["studies"] = after
    result["human_endpoint_decision_version"] = decisions.VERSION
    result["endpoint_excluded_contexts"] = sorted(
        {row.get("context_id") for row in before if row.get("context_id") in excluded})
    if not after:
        result.update(headline=None, plot_url=None, funnel_plot_url=None,
                      baujat_plot_url=None, requires_key_review=False,
                      summary_html=("<p>No eligible first-diagnosis studies remain "
                                    "under the current endpoint policy.</p>"))
    return result


def staged_value(path, stage):
    staged = stage / path.relative_to(COMBINED)
    return read(staged if staged.exists() else path)


def refresh_mode_manifests(stage):
    reports = {}
    roots = [COMBINED / "subexposure_views",
             COMBINED / "provisional_ui/subexposure_views"]
    for view in roots:
        for mode in ("yes", "no"):
            cache_root = view / mode / "Cached_results"
            visible = pooling = contexts = 0
            for path in cache_root.glob("*/*_incidence_true_all.json"):
                packet = staged_value(path, stage)
                rows = packet.get("studies") or []
                contexts += 1
                visible += len(rows)
                pooling += len(subexposure_policy.pooling_rows(rows))
            manifest_path = view / mode / "manifest.json"
            manifest = copy.deepcopy(read(manifest_path))
            manifest["counts"] = {
                "contexts": contexts,
                "visible_rows": visible,
                "pooling_rows": pooling,
            }
            manifest["human_endpoint_decision_version"] = decisions.VERSION
            relative = manifest_path.relative_to(COMBINED)
            write(stage / relative, manifest)
            cache_manifest = cache_root / "_subexposure_manifest.json"
            if cache_manifest.exists():
                write(stage / cache_manifest.relative_to(COMBINED), manifest)
            reports[str(view.relative_to(COMBINED) / mode)] = manifest["counts"]
    return reports


def filtered_review_packet(path, excluded):
    packet = read(path)
    key = "rows" if "rows" in packet else None
    if key:
        packet[key] = [row for row in packet[key]
                       if (row.get("source_row") or {}).get("Context ID") not in excluded]
    elif isinstance(packet, list):
        packet = [row for row in packet if row.get("context_id") not in excluded]
    return packet


def install(output, apply=False):
    output = Path(output).resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("Use a new empty output directory")
    output.mkdir(parents=True, exist_ok=True)
    checkpoint_sources = decisions.source_digests(COMBINED)
    stage = output / "staged_combined"
    effective_path = COMBINED / "effective_results.json"
    packet = read(effective_path)
    mapped, audit = decisions.apply_records(
        {row["context_id"]: row for row in packet["results"]}, COMBINED)
    revised = {**packet, "results": list(mapped.values()),
               "human_endpoint_decision_version": decisions.VERSION,
               "human_endpoint_exclusion_count": len(audit)}
    write(stage / "effective_results.json", revised)
    excluded = {row["context_id"] for row in audit}
    changed_caches = []
    for path in active_caches():
        filtered = filter_cache(path, excluded)
        if filtered is None:
            continue
        target = stage / path.relative_to(COMBINED)
        write(target, filtered)
        changed_caches.append(str(path.relative_to(ROOT)))

    provisional_root = COMBINED / "provisional_ui"
    provisional_path = provisional_root / "effective_results.json"
    provisional = read(provisional_path)
    provisional_mapped, provisional_audit = decisions.apply_records(
        {row["context_id"]: row for row in provisional["results"]}, COMBINED)
    provisional_revised = {
        **provisional,
        "results": list(provisional_mapped.values()),
        "human_endpoint_decision_version": decisions.VERSION,
        "human_endpoint_exclusion_count": len(provisional_audit),
    }
    write(stage / provisional_path.relative_to(COMBINED), provisional_revised)

    pending_path = provisional_root / "pending_manifest.json"
    pending = filtered_review_packet(pending_path, excluded)
    write(stage / pending_path.relative_to(COMBINED), pending)
    review_path = provisional_root / "review_audit.json"
    review = filtered_review_packet(review_path, excluded)
    write(stage / review_path.relative_to(COMBINED), review)
    mode_reports = refresh_mode_manifests(stage)

    provisional_manifest_path = provisional_root / "manifest.json"
    manifest = copy.deepcopy(read(provisional_manifest_path))
    manifest.update(
        pending_rows=len(pending["rows"]),
        frozen_pending_rows=len(pending["rows"]),
        supplemental_pending_rows=0,
        pending_manifest_sha256=sha(stage / pending_path.relative_to(COMBINED)),
        human_endpoint_exclusions=len(provisional_audit),
        human_endpoint_decision_version=decisions.VERSION,
    )
    manifest["reason_counts"] = dict(Counter(row.get("reason") for row in review))
    manifest["subexposure_modes"] = {
        mode: mode_reports[f"provisional_ui/subexposure_views/{mode}"]
        for mode in ("yes", "no")
    }
    base_all = list(provisional_root.glob("*/*_incidence_true_all.json"))
    displayed = pooled = 0
    for path in base_all:
        value = staged_value(path, stage)
        rows = value.get("studies") or []
        displayed += len(rows)
        pooled += len(subexposure_policy.pooling_rows(rows))
    manifest["materialization"] = {
        **(manifest.get("materialization") or {}),
        "cache_files": len(base_all) * 2,
        "displayed_rows": displayed,
        "pooling_rows": pooled,
        "errors": [],
    }
    protected = manifest.setdefault("protected_source_hashes", {})
    protected["combined/effective_results.json"] = sha(stage / "effective_results.json")
    for source, digest_value in checkpoint_sources.items():
        protected[str(Path(source).relative_to(ROOT))] = digest_value
    write(stage / provisional_manifest_path.relative_to(COMBINED), manifest)

    write(stage / "human_endpoint_decisions_application.json", audit)
    write(stage / "provisional_ui/human_endpoint_decisions_application.json",
          provisional_audit)
    report = {
        "version": decisions.VERSION,
        "apply_requested": bool(apply),
        "excluded_contexts": sorted(excluded),
        "caches_changed": changed_caches,
        "subexposure_counts": mode_reports,
        "source_documents_verified": checkpoint_sources,
        "effective_before_sha256": sha(effective_path),
        "files_installed": [],
        "files_unchanged": [],
        "model_calls": 0,
    }
    if apply:
        for path in sorted(stage.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(stage)
            target = COMBINED / relative
            if target.exists() and target.read_bytes() == path.read_bytes():
                report["files_unchanged"].append(str(target.relative_to(ROOT)))
                continue
            if target.exists():
                backup(target, output)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            report["files_installed"].append(str(target.relative_to(ROOT)))
    report["effective_after_sha256"] = sha(effective_path) if apply else sha(stage / "effective_results.json")
    write(output / "application_report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(install(args.output, args.apply), indent=2))


if __name__ == "__main__":
    main()
