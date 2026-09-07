"""Project clinically eligible JBI Fair records into study tables, never pooling inputs.

Saved screening decisions and pooled statistics/plots are left intact. Missing numeric
values stay null. The projection can be repeated after any offline cache publication.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
VERSION = "eligible-fair-ui-2026-09-05-v1"
DISPLAY_STATUSES = {"INCLUDE_META", "ELIGIBLE_NOT_POOLABLE", "UNRESOLVED_R3"}
POOL_FIELDS = ("headline", "plot_url", "funnel_plot_url", "baujat_plot_url", "plot_urls", "availability")


def slug(value):
    return re.sub(r"[^a-zA-Z0-9]+", "_", str(value).lower()).strip("_")


def eligible_fair(item):
    status = item.get("full_text_status") or item.get("final_status") or item.get("status")
    return (item.get("eligibility") == "INCLUDE"
            and str((item.get("jbi") or {}).get("grade") or "").lower() == "fair"
            and status in DISPLAY_STATUSES
            and item.get("is_mendelian_randomization") is not True)


def display_row(item, row_builder):
    row = row_builder(item)
    status = item.get("full_text_status") or item.get("final_status") or item.get("status")
    row.update({"context_id": item.get("context_id"), "ui_display_only": True,
                "ui_projection_version": VERSION, "screening_status": status,
                "ui_display_reason": "Eligible; JBI Fair — shown for review, not pooled"
                    + ("; R3 review remains unresolved" if status == "UNRESOLVED_R3" else ""),
                "included_in_meta_analysis": False,
                "Pool in Parent Meta-Analysis": False,
                "pool_in_parent_meta_analysis": False})
    return row


def write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".fair-ui.tmp")
    temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    temp.replace(path)


def project_packet(packet, cache_root, *, subcategory_root=None, row_builder=None,
                   authoritative=False, source_path=None):
    if row_builder is None:
        import monthly_evidence_update as monthly
        import meta_analysis
        row_builder = lambda item: meta_analysis.add_estimated_cases_to_row(
            monthly.study_row(item), item["cancer"])
    cache_root = Path(cache_root)
    subcategory_root = Path(subcategory_root) if subcategory_root else None
    groups = defaultdict(list)
    context_ids = {str(x.get("context_id")) for x in packet["results"]}
    selected = [x for x in packet["results"] if eligible_fair(x)]
    for item in selected:
        row = display_row(item, row_builder)
        exposure, cancer = item["exposure"], item["cancer"]
        if item.get("scope_type") == "subcategory":
            if subcategory_root is None:
                continue
            path = subcategory_root / item["major_site_id"] / item["subcategory_slug"] / (slug(exposure) + ".json")
            groups[path].append((row, item))
        else:
            for suffix in ("all", "core"):
                path = cache_root / slug(exposure) / f"{slug(cancer)}_incidence_true_{suffix}.json"
                groups[path].append((row, item))
    # Remove stale projections when a subsequent screen changes eligibility.
    candidates = set(groups) | set(cache_root.glob("*/*.json"))
    if subcategory_root:
        candidates |= set(subcategory_root.glob("*/*/*.json"))
    changed, new_files, projected = [], [], 0
    protected = []
    for path in sorted(candidates):
        existed = path.exists()
        old = json.loads(path.read_text()) if existed else {}
        old_studies = old.get("studies") or []
        retained = [r for r in old_studies if not (
            r.get("ui_projection_version") == VERSION
            and (authoritative or str(r.get("context_id")) in context_ids))]
        additions = groups.get(path, [])
        if not additions and retained == old_studies:
            continue
        cache = dict(old)
        if not existed:
            item = additions[0][1]
            cache.update({"success": True, "exposure": item["exposure"], "cancer": item["cancer"],
                          "outcome": "Incidence", "headline": None, "plot_url": None,
                          "funnel_plot_url": None, "baujat_plot_url": None,
                          "summary_html": "<p>Eligible studies are shown below; none meets the pooling criteria.</p>"})
            if item.get("scope_type") == "subcategory":
                cache.update({"schema_version": "1.0", "direct_ncbi_subcategory_search": True,
                              "derived_from_saved_studies": False,
                              "scope": {key: item.get(key) for key in ("major_site_id", "subcategory_id", "subcategory_slug", "subcategory_label")},
                              "availability": {"eligible_study_count": 0, **{key: {"available": False, "reason": "no_poolable_studies"} for key in ("forest", "funnel", "baujat", "formal_egger")}}})
            new_files.append(str(path))
        cache["studies"] = retained + [r for r, _ in additions]
        cache["pooled_study_count"] = sum(
            r.get("ui_display_only") is not True
            and str(r.get("Quality Score") or "").lower() != "fair"
            and r.get("hierarchy_inherited") is not True
            and r.get("Hierarchy Inherited") is not True
            and r.get("pool_in_parent_meta_analysis") is not False
            and r.get("Pool in Parent Meta-Analysis") is not False
            for r in retained)
        cache["fair_ui_projection"] = {"version": VERSION, "display_only_count": sum(r.get("ui_display_only") is True for r in cache["studies"]),
                                       "source_results_digest": packet.get("results_digest"), "source_path": str(source_path) if source_path else None}
        projected += len(additions)
        if existed:
            assert all(cache.get(k) == old.get(k) for k in POOL_FIELDS), path
            protected.append(str(path))
        if cache != old:
            write(path, cache)
            changed.append(str(path))
    return {"version": VERSION, "source_fair_contexts": len(selected),
            "source_fair_articles": len({str(r.get("pmid")) for r in selected}),
            "display_rows_across_cache_variants": projected, "changed_cache_files": len(changed),
            "new_cache_files": len(new_files), "existing_pooling_payloads_unchanged": len(protected),
            "source_path": str(source_path) if source_path else None,
            "source_sha256": hashlib.sha256(Path(source_path).read_bytes()).hexdigest() if source_path else None,
            "new_files": new_files}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("cache_root", type=Path)
    parser.add_argument("--subcategory-root", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    report = project_packet(json.loads(args.source.read_text()), args.cache_root,
                            subcategory_root=args.subcategory_root, authoritative=True, source_path=args.source)
    if args.report:
        write(args.report, report)
    print(json.dumps({k: v for k, v in report.items() if k != "new_files"}, indent=2))


if __name__ == "__main__":
    main()
