"""Create and seal December extension views from preserved published views."""
import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
NAME = "r3_2026-12-21"
POLICY = "full-text-unavailable-skip-2026-12-21-v2"
IBD = Path("combined/ibd_extension_2026-10-24/policy_views/source_skips_2026-10-25")
NM = Path("combined/nonmalignant_extension_2026-09-10/interim_views/summary_acccc7636e0cbc1d")


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def read(p):
    return json.loads(p.read_text())


def write(p, data):
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n")


def assets(path):
    return Path("static") / path.relative_to("combined")


def review(old, new, pairs, manifest):
    folder = Path("manualReview") / new / "review"
    folder.mkdir(parents=True)
    (new / "review").symlink_to(os.path.relpath(folder, new))
    remaining = sorted(set(manifest["excluded_pmids"]) - set(pairs))
    if remaining != ["37160856"]:
        raise ValueError(remaining)
    lifted = set(manifest["excluded_pmids"]) - set(remaining)
    manifest.update(excluded_pmids=remaining, policy_id=POLICY)
    receipt = dict(schema_version=1, authoring_engine="Python csv", files={}, tables={}, source_files={})
    summary = manifest["summary"]
    for f in ("skipped_articles.csv", "discrepancies.csv"):
        original = old / "review" / f
        receipt["source_files"][str(original)] = digest(original)
        with original.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if f == "skipped_articles.csv":
            ids = [key for row in rows if row["pmid"] in lifted for key in row["context_ids"].splitlines()]
            manifest["r3"]["restored_article_pmids"] = sorted(lifted)
            manifest["r3"]["restored_policy_contexts"] = len(ids)
            manifest["r3"]["restored_contexts_with_pair"] = sum(key in pairs[key.split("|")[0]] for key in ids)
            rows = [row for row in rows if row["pmid"] in remaining]
            summary.update(policy_skipped_articles=len(rows),
                           policy_skipped_contexts=sum(int(r["context_count"]) for r in rows))
        else:
            rows = [r for r in rows if r["pmid"] not in lifted and
                    r["context_id"] not in pairs.get(r["pmid"], {})]
            summary["detail_discrepancy_rows"] = len(rows)
        with (folder / f).open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), quoting=csv.QUOTE_ALL, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        receipt["tables"][f] = dict(rows=len(rows), columns=len(rows[0]),
                                    unique_pmids=len(set(r["pmid"] for r in rows)),
                                    review_statuses=Counter(r["review_status"] for r in rows))
        receipt["files"][f] = digest(folder / f)
    write(folder / "csv_authoring_receipt.json", receipt)
    write(new / "r3_policy_receipt.json", dict(policy_id=POLICY, excluded_pmids=remaining,
                                               review_receipt_sha256=digest(folder / "csv_authoring_receipt.json"),
                                               source=manifest["r3"]))
    manifest["generation_receipt"] = dict(path=str(new / "r3_policy_receipt.json"),
                                          sha256=digest(new / "r3_policy_receipt.json"))
    manifest["publication_totals"]["publication_metadata"].update(
        policy_id=POLICY, policy_receipt_sha256=manifest["generation_receipt"]["sha256"])


def prepare(source):
    pairs = read(source)
    reviewed = {key for bucket in pairs.values() for key in bucket}
    if len(reviewed) != 2722:
        raise ValueError("Unexpected R3 pair inventory")
    for old, kind in [(IBD, "policy"), (NM, "interim")]:
        new = old.with_name(NAME)
        filename = kind + "_manifest.json"
        manifest = read(old / filename)
        shutil.copytree(old, new, ignore=shutil.ignore_patterns("review"), symlinks=True)
        shutil.copytree(assets(old), assets(new))
        manifest.update(view_path=str(new.relative_to(old.parent.parent)),
                        r3=dict(pairs_sha256=digest(source), source_view_path=manifest["view_path"],
                                source_manifest_sha256=digest(old / filename)))
        if old == IBD:
            review(old, new, pairs, manifest)
        else:
            deferred = set(manifest["deferred_context_ids"])
            manifest["r3"]["reviewed_deferred_context_ids"] = sorted(deferred & reviewed)
            manifest["deferred_context_ids"] = sorted(deferred - reviewed)
            n = len(deferred - reviewed)
            coverage = manifest["screening_coverage"]
            coverage.update(retained_contexts=coverage["original_contexts"]-n, deferred_contexts=n)
        for path in new.rglob("*.json"):
            if "Cached_results" not in path.parts:
                continue
            packet = json.loads(path.read_text().replace(old.name, NAME))
            if "studies" in packet:
                if old == NM:
                    packet["screening_coverage"] = coverage
                    stats = packet.get("screening_stats") or {}
                    stats.update(fully_reviewed_subset_contexts=coverage["retained_contexts"],
                                 operationally_deferred_contexts=n)
                    packet["screening_stats"] = stats
                else:
                    packet["publication_metadata"] = manifest["publication_totals"]["publication_metadata"]
            write(path, packet)
        write(new / filename, manifest)
        print(new, manifest["r3"], flush=True)


def fix_cache(base, mode):
    """Refresh derived results without rewriting study decisions or selections."""
    from scripts.install_multicancer_revision import calculate, write as write_cache
    from scripts.subexposure_policy import pooling_rows
    import pandas as pd
    import meta_analysis as engine

    ibd = base.parent == IBD.parent
    manifest = read(base / ("policy_manifest.json" if ibd else "interim_manifest.json"))
    cache = base / "subexposure_views" / mode / "Cached_results"
    if ibd:
        path = cache / "_subexposure_manifest.json"
        write(path, dict(read(path), policy_id=POLICY))
    output = assets(base) / mode
    urls = ("plot_url", "funnel_plot_url", "baujat_plot_url")
    inventory = set()
    # A reprojected ancestor can have a new projection hash even though the
    # original direct studies, contrasts and pooling flags are identical.
    def source_rows(rows):
        return [{k: v for k, v in row.items() if k != "subexposure_projection_id"} for row in rows]

    for path in sorted(cache.glob("*/*_incidence_true_all.json")):
        packet = read(path)
        rows = packet["studies"]
        # Cohort selection applies to older packets too. Compare against a
        # fresh calculation before deciding whether a figure can be reused.
        calculated = calculate(packet, rows)
        changed = calculated["headline"] != packet.get("headline")
        if calculated["headline"] and (changed or not packet.get("plot_url")):
            result = engine.perform_meta_analysis(
                pd.DataFrame(pooling_rows(rows)), packet["cancer"], packet["exposure"], outcome="Incidence",
                exclude_meta=True, df_all=pd.DataFrame(rows), generate_plots=True,
                plot_output_root=str(output), plot_url_prefix=str(output))
            if not result.get("plot_url") or result.get("headline") != calculated["headline"]:
                raise ValueError(f"Plot analysis does not match the recalculated headline for {path}")
            for field in urls:
                url = result.get(field)
                if url:
                    asset = Path(url.partition("?")[0])
                    packet[field] = f"{asset}?t={digest(asset)[:12]}"
                else:
                    packet[field] = None
        elif not calculated["headline"]:
            packet.update(dict.fromkeys(urls))
        for field in urls:
            if packet.get(field):
                asset = Path(packet[field].partition("?")[0])
                if not asset.is_relative_to(output) or not asset.is_file():
                    raise ValueError(asset)
                inventory.add(asset)
        for folder in ([cache, base / "Cached_results"] if mode == "no" else [cache]):
            stem = path.name.removesuffix("true_all.json")
            for p in (folder / path.parent.name).glob(stem + "*.json"):
                data = read(p)
                if data.get("headline") != packet.get("headline") or source_rows(data["studies"]) != source_rows(rows):
                    raise ValueError(f"Variant mismatch: {p}")
                if changed:
                    data.update(headline=calculated["headline"], summary_html=calculated["summary_html"])
                data.update({k: packet.get(k) for k in urls})
                if ibd:
                    data["publication_metadata"] = manifest["publication_totals"]["publication_metadata"]
                    if any(str(row.get("PMID")) in manifest["excluded_pmids"] for row in data["studies"]):
                        raise ValueError(f"Policy-excluded PMID in {p}")
                else:
                    coverage = manifest["screening_coverage"]
                    data["screening_coverage"] = coverage
                    stats = data.get("screening_stats") or {}
                    data["screening_stats"] = dict(
                        stats, coverage_status="incomplete_operational_deferrals",
                        count_unit="article-exposure-disease contexts",
                        original_candidate_contexts=coverage["original_contexts"],
                        fully_reviewed_subset_contexts=coverage["retained_contexts"],
                        operationally_deferred_contexts=coverage["deferred_contexts"],
                        displayed_results_scope="fully reviewed subset",
                        operational_deferrals_are_scientific_exclusions=False)
                if data != read(p):
                    write_cache(p, data)
    # Drop stale copies only within this new namespace when no longer cited.
    if base not in (NM.with_name(NAME), IBD.with_name(NAME)):
        raise ValueError(base)
    for asset in set(output.glob("*/*.png")) - inventory:
        asset.unlink()
    print(base, mode, len(inventory), "images verified", flush=True)


def inventory(folder, prefix=Path("."), skip=()):
    return {str(p.relative_to(prefix)): digest(p) for p in sorted(folder.rglob("*"))
            if p.is_file() and p.name not in skip and "cohort_latest" not in p.parts}


def provenance(manifest):
    recipe = [Path("meta_analysis.py"), Path("estimate_selection.py"), Path("analysis_settings_backend.py"),
              Path("scripts/wald_interval.py"), Path("scripts/chatgpt_review.py"),
              Path("scripts/astra_review_priority.py"),
              Path("combined/chatgpt_review_2026-12-28/choices.json"),
              Path("scripts/install_multicancer_revision.py"), Path("scripts/r3_rebuild_summaries.py"),
              Path("scripts/build_summary_plots.py"), Path("scripts/subexposure_policy.py"),
              Path("scripts/poolability_policy.py"), *sorted(Path("scripts/r3_december").glob("*.py"))]
    manifest.update(generated_at=datetime.now(timezone.utc).isoformat(),
                    producing_code={str(p): digest(p) for p in recipe})
    manifest["r3"]["record_sha256"] = digest(Path("combined") / NAME / "records.json.gz")


def policy_manifest():
    from scripts.subexposure_policy import pooling_rows

    base = IBD.with_name(NAME)
    path = base / "policy_manifest.json"
    manifest = read(path)
    provenance(manifest)
    totals = manifest["publication_totals"]
    scopes = []
    classes = Counter()
    distinct = set()
    for p in sorted((base / "subexposure_views/no/Cached_results").glob("*/*_true_all.json")):
        packet = read(p)
        rows = packet["studies"]
        pooling = pooling_rows(rows)
        for row in rows:
            if row["context_id"] in distinct or str(row["PMID"]) in manifest["excluded_pmids"]:
                raise ValueError(p)
            distinct.add(row["context_id"])
            classes[{"INCLUDE_META": "include", "ELIGIBLE_NOT_POOLABLE": "eligible but not poolable"}[
                row["final_status"]]] += 1
        scopes.append(dict(exposure=packet["exposure"], disease=packet["disease"],
                           displayed_rows=len(rows), pooling_rows=len(pooling),
                           displayed_pmids=len({r["PMID"] for r in rows}),
                           pooling_pmids=len({r["PMID"] for r in pooling})))
    totals.update(displayed_rows=len(distinct), pooling_rows=sum(s["pooling_rows"] for s in scopes),
                  scopes=scopes)
    summary = manifest["summary"]
    classes["exclude"] = summary["source_total_contexts"] - len(distinct)
    summary.update(displayed_contexts=len(distinct), final_classifications=classes,
                   poolable_contexts=totals["pooling_rows"])
    for key in ("suppressed_display_contexts", "suppressed_poolable_contexts"):
        summary.pop(key, None)
    manifest["count_units"].pop("projection_poolable_contexts", None)
    manifest["count_units"]["poolable_contexts"] = "effective pooled rows without inherited subexposures"
    write(base / "publication_report.json", totals)
    caches = [p for p in base.rglob("*.json") if "Cached_results" in p.parts and not p.name.startswith("_")]
    for p in caches:
        packet = read(p)
        if any(str(row["PMID"]) in manifest["excluded_pmids"] for row in packet["studies"]):
            raise ValueError(p)
    write(base / "publication_verification.json", dict(
        errors=[], excluded_hits=[], excluded_pmids=manifest["excluded_pmids"], valid=True,
        new_root=str(base), old_root=str(IBD), new_cache_files_scanned=len(caches),
        no_view_displayed_rows=totals["displayed_rows"], no_view_pooling_rows=totals["pooling_rows"],
        pooling_selection_method="scripts.subexposure_policy.pooling_rows"))
    files = inventory(base, base, ("policy_manifest.json",))
    files.update(inventory(base / "review", base))
    manifest.update(files=files, static_files=inventory(assets(base)))
    write(path, manifest)
    print("IBD", manifest["summary"], flush=True)


def interim_manifest():
    base = NM.with_name(NAME)
    path = base / "interim_manifest.json"
    manifest = read(path)
    provenance(manifest)
    manifest.update(asset_sha256={**inventory(base, skip=("interim_manifest.json",)), **inventory(assets(base))},
                    summary_build=dict(source_manifest_sha256=manifest["r3"]["source_manifest_sha256"],
                                       source_view_path=manifest["r3"]["source_view_path"],
                                       recipe_sha256=manifest["producing_code"]))
    manifest["forest_presentation"].pop("numerical_results_changed", None)
    for mode in ("yes", "no"):
        built = read(base / "subexposure_views" / mode / "Plot" / "summary_manifest.json")
        scopes = built["scopes"]
        manifest["summary"][mode] = dict(
            languages=built["languages"], scopes=len(scopes),
            available_plots=sum(bool(p["available"]) for s in scopes.values() for p in s["plots"].values()),
            workbooks=sum(len(s["workbooks"]) for s in scopes.values()))
    write(path, manifest)
    print("NM", manifest["screening_coverage"], flush=True)


def activate():
    from ibd_cohort_summary import verify_latest_summary_asset

    base = IBD.with_name(NAME)
    view = dict(root=str(base.resolve()), kind="policy", manifest=read(base / "policy_manifest.json"))
    for mode in ("yes", "no"):
        latest = base / "subexposure_views" / mode / "Plot/cohort_latest"
        verify_latest_summary_asset(view, mode, ROOT, (latest / "summary_manifest.json").resolve())
    for old, kind in ((IBD, "policy"), (NM, "interim")):
        path = old.with_name(NAME) / (kind + "_manifest.json")
        manifest = read(path)
        pointer = {k:manifest[k] for k in ("schema_version", "campaign", "view_path", "screening_coverage")
                   if k in manifest}
        pointer["manifest_sha256"] = digest(path)
        dest = old.parent.parent / ("active_" + kind + "_view.json")
        stage = dest.with_suffix(".pending")
        write(stage, pointer)
        stage.replace(dest)


def build(old, mode, latest):
    base = old.with_name(NAME)
    if not latest:
        fix_cache(base, mode)
    subprocess.run([sys.executable, "-B", "scripts/r3_rebuild_summaries.py", "--base", str(base),
                    "--mode", mode, "--latest", "yes" if latest else "no"], check=True)


def seal():
    from concurrent.futures import ProcessPoolExecutor

    with ProcessPoolExecutor(max_workers=4) as pool:
        tasks = [pool.submit(build, old, mode, False) for old in (IBD, NM) for mode in ("yes", "no")]
        for task in tasks:
            task.result()
        policy_manifest()
        interim_manifest()
        tasks = [pool.submit(build, old, mode, True) for old in (IBD, NM) for mode in ("yes", "no")]
        for task in tasks:
            task.result()
    activate()


if __name__ == "__main__":
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--prepare", action="store_true")
    action.add_argument("--seal", action="store_true")
    parser.add_argument("--pairs", type=Path, default=Path("outputs") / NAME / "pairs.json")
    args = parser.parse_args()
    if args.prepare:
        prepare(args.pairs)
    else:
        seal()
