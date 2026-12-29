#!/usr/bin/env python3
"""Offline effective ChatGPT/Claude-Gemini release with original receipts retained."""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import monthly_evidence_update as monthly
from scripts import poolability_policy as policy
from scripts import dietary_only_policy as dietary
import meta_analysis

PARALLEL = ROOT / "data/claude_gemini_screening/all_history_through_2026-08-29"
OUT = ROOT / "data/poolability_policy/2026-09-05"
RECOVERY = ROOT / "data/r3_recovery/2026-09-07"
SOURCES = {}


def read(path):
    path = Path(path)
    if not path.is_file():
        return {}
    SOURCES[str(path.relative_to(ROOT))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return json.loads(path.read_text())


def rows(packet):
    if isinstance(packet.get("results_by_context"), dict):
        return list(packet["results_by_context"].values())
    return packet.get("results", [])


def index(path):
    return {r["context_id"]: r for r in rows(read(path))}


def write(path, packet):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(monthly.json_compatible(packet), ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def effective(selected, r2, stage, source_path, unresolved=None):
    row = deepcopy(selected)
    old_status = row.get("full_text_status") or row.get("final_status") or ("EXCLUDE" if row.get("eligibility") == "EXCLUDE" else "UNRESOLVED_R3" if r2.get("needs_full_text") and stage == "R2" else "ELIGIBLE_NOT_POOLABLE")
    row["policy_source"] = {"path": str(source_path.relative_to(ROOT)), "source_sha256": SOURCES.get(str(source_path.relative_to(ROOT))), "selected_stage": stage, "original_status": old_status, "original_result_digest": monthly.digest_json(selected)}
    row["poolability_policy_version"] = policy.VERSION
    row["scientific_conflict_preserved"] = False
    issues = []
    if old_status in {"EXCLUDE", "MR_SEPARATE"} or row.get("eligibility") == "EXCLUDE":
        status = "EXCLUDE" if row.get("eligibility") == "EXCLUDE" else old_status
    elif row.get("is_mendelian_randomization"):
        status = "EXCLUDE"
        row["exclusion_code"] = "S2-GENETIC-FOCUS"
    else:
        try:
            ext = monthly.normalize_effective_extraction(row.get("extraction"), row)
            n = ext.get("total_n")
            risk = meta_analysis.baseline_risk_for_disease(row.get("cancer"))
            if ext.get("cases") is None and n and n > 0 and risk is not None:
                ext["estimated_cases"] = round(n * risk)
                metadata = meta_analysis.baseline_metadata(row.get("cancer"), risk)
                ext["estimated_cases_method"] = "Total N × reference risk (estimated cases)"
                ext.pop("estimated_cases_lifetime_risk", None)
                ext["estimated_cases_baseline"] = metadata
                ext["estimated_cases_risk_source"] = metadata["baseline_source"]
            row["extraction"] = ext
            issues = monthly.important_missing_fields(ext)
            status = "INCLUDE_META" if not issues and (row.get("jbi") or {}).get("grade") in {"Good", "Moderate"} else "ELIGIBLE_NOT_POOLABLE"
        except (ValueError, TypeError, OverflowError) as exc:
            issues = [str(exc)]
            status = "ELIGIBLE_NOT_POOLABLE"
        if (row.get("extraction") or {}).get("exposure_classification") == "MISMATCH":
            status = "ELIGIBLE_NOT_POOLABLE"
            issues.append("explicit_exposure_mismatch")
        if unresolved:
            row["historical_unresolved_review"] = deepcopy(unresolved)
            texts = " ".join(str(v.get("error") or v.get("technical_reason") or "") for v in unresolved)
            if re.search(r"changed|contradict|incoherent|different.*(?:estimate|identity)|identity.*changed|invalid exclusion", texts, re.I):
                row["scientific_conflict_preserved"] = True
                status = "UNRESOLVED_R3"
                issues.append("unresolved_scientific_conflict")
        if stage == "R2" and old_status == "UNRESOLVED_R3" and issues:
            status = "UNRESOLVED_R3" if row.get("pmcid") else "ELIGIBLE_NOT_POOLABLE"
            if not row.get("pmcid"):
                row["effective_source_deferral"] = "NO_PMCID_DATA_STILL_INSUFFICIENT"

        if row.get("manual_review_hold"):
            status = "ELIGIBLE_NOT_POOLABLE"
            issues.append("manual_review_hold")
    row.update(full_text_status=status, final_status=status, missing_quantitative_fields=issues)
    row["poolable_after_policy"] = status == "INCLUDE_META"
    row["r3_not_required_after_policy"] = bool(stage == "R2" and r2.get("needs_full_text") and not issues and status != "EXCLUDE")
    row["effective_r3_required"] = bool(issues and status not in {"EXCLUDE", "MR_SEPARATE", "INCLUDE_META"} and stage == "R2" and row.get("pmcid"))
    row = dietary.apply_record(row, row.get("exposure"), ROOT)
    row["policy_effective_result_digest"] = monthly.digest_json(row)
    return row


def make_packets():
    first = read(PARALLEL / "r1_pass_packet.json")["results"]
    selected_sources = {r["context_id"]: r["selected_source"] for r in first}
    chat = {}
    unresolved_chat = defaultdict(list)
    for source in sorted(set(selected_sources.values())):
        run = ROOT / "data/monthly_updates" / source
        second = index(run / "second_screen.json")
        full = {}
        full_paths = {}
        for filename in ("full_text_review_progress.json", "full_text_review_complete_with_unresolved.json", "full_text_review.json", "final_screening.json"):
            path = run / filename
            for cid, row in index(path).items():
                # A source-unavailable final row must never replace an accepted review.
                if row.get("third_round_status", "").startswith("UNRESOLVED") and cid in full:
                    continue
                full[cid], full_paths[cid] = row, path
        for item in read(run / "full_text_unresolved_contexts.json").get("contexts", []):
            unresolved_chat[item["context_id"]].append(item)
        for cid, r2 in second.items():
            if selected_sources.get(cid) != source:
                continue
            chosen = full.get(cid) or r2
            stage = "R3/final" if cid in full else "R2"
            chat[cid] = effective(chosen, r2, stage, full_paths.get(cid, run / "second_screen.json"), unresolved_chat.get(cid))
    missing = set(selected_sources) - set(chat)
    if missing:
        raise RuntimeError(f"Missing saved ChatGPT R2 contexts: {len(missing)}")
    claude = index(PARALLEL / "claude_r2_results.json")
    gemini_path = PARALLEL / "gemini_r3_progress.json"
    gemini = index(gemini_path)
    if (PARALLEL / "gemini_r3_results.json").is_file():
        gemini_path = PARALLEL / "gemini_r3_results.json"
        gemini.update(index(gemini_path))
    problems = defaultdict(list)
    for item in read(PARALLEL / "screening_problem_ledger.json").get("unresolved", []):
        for cid in item.get("context_ids", []):
            problems[cid].append(item)
    cg = {cid: effective(gemini.get(cid) or r2, r2, "R3" if cid in gemini else "R2", gemini_path if cid in gemini else PARALLEL / "claude_r2_results.json", problems.get(cid) if cid not in gemini else None) for cid, r2 in claude.items()}
    packets = {}
    for track, result_map in (("chatgpt", chat), ("claude_gemini", cg)):
        recovery_path = RECOVERY / track / "results.json"
        for recovered in rows(read(recovery_path)):
            cid = recovered["context_id"]
            prior = result_map.get(cid)
            if prior is None:
                raise RuntimeError(f"Recovery context is absent from {track}: {cid}")
            if prior.get("manual_review") or prior.get("manual_adjudication"):
                continue
            if recovered.get("recovery_source_result_digest") != prior["policy_source"]["original_result_digest"]:
                raise RuntimeError(f"Recovery source digest changed for {track}: {cid}")
            result_map[cid] = effective(recovered, prior, "R3/recovery", recovery_path)
        result_rows = [result_map[cid] for cid in sorted(result_map)]
        hierarchy = monthly.annotate_hierarchy_memberships(result_rows, OUT / track, write=False)
        packet = {"schema_version": 1, "policy_version": policy.VERSION, "track": track, "created_at": datetime.now().astimezone().isoformat(), "description": "Effective deterministic policy applied to selected R2 and accepted R3/final source rows. Original model/source/error ledgers are unchanged. No gateway calls.", "source_sha256": dict(SOURCES), "counts": dict(Counter(r["full_text_status"] for r in result_rows)), "r3_not_required_after_policy": sum(r["r3_not_required_after_policy"] for r in result_rows), "effective_r3_required": sum(r["effective_r3_required"] for r in result_rows), "results": result_rows}
        packet["results_digest"] = monthly.digest_json(result_rows)
        write(OUT / f"{track}_effective_results.json", packet)
        write(OUT / track / "hierarchy_memberships.json", hierarchy)
        write(OUT / f"{track}_remaining_r3_queue.json", {"policy_version": policy.VERSION, "source_effective_results_digest": packet["results_digest"], "contexts": [{"context_id": r["context_id"], "pmid": r["pmid"], "issues": r["missing_quantitative_fields"], "jbi_grade": (r.get("jbi") or {}).get("grade"), "scientific_conflict_preserved": r["scientific_conflict_preserved"]} for r in result_rows if r["effective_r3_required"]]})
        packets[track] = packet
    write(OUT / "application_summary.json", {track: {k: p[k] for k in ("counts", "r3_not_required_after_policy", "effective_r3_required", "results_digest")} for track, p in packets.items()})
    return packets


def build_caches(packet, track):
    import pandas as pd
    target = ROOT / ("Cached_results" if track == "chatgpt" else "claude_gemini/Cached_results")
    groups = defaultdict(list)
    for row in packet["results"]:
        if row["full_text_status"] != "INCLUDE_META":
            continue
        groups[(row["exposure"], row["cancer"])].append(row)
        for parent in row.get("inherited_exposure_memberships", []):
            groups[(parent, row["cancer"])].append({**row, "exposure": parent, "hierarchy_inherited": True})
    target.mkdir(parents=True, exist_ok=True)
    backup = OUT / f"{track}_prior_caches.tar.gz"
    if not backup.exists():
        with tarfile.open(backup, "w:gz") as archive:
            archive.add(target, arcname="Cached_results")
    outputs = []
    expected = set()
    for (exposure, cancer), items in sorted(groups.items()):
        studies = [meta_analysis.add_estimated_cases_to_row(monthly.study_row(row), cancer) for row in items]
        frame = pd.DataFrame(studies)
        clean = frame[[not bool(study.get("hierarchy_inherited")) for study in studies]]
        # Persist reported effects; analysis converts ratios only in its own frame.
        result = meta_analysis.perform_meta_analysis(clean.copy(), cancer, exposure, exclude_meta=True, df_all=frame.copy(), generate_plots=track == "chatgpt") if not clean.empty else {"success": True, "summary_html": "<p>No direct studies available; inherited studies are shown for context.</p>", "headline": None}
        if not result.get("success") and not clean.empty:
            result = {"success": False, "summary_html": f"<p>{result.get('error', 'Analysis unavailable')}</p>", "headline": None}
        cache = {**result, "studies": studies, "exposure": exposure, "cancer": cancer, "outcome": "Incidence", "canonical_track": track, "poolability_policy_version": policy.VERSION, "source_effective_results": str((OUT / f"{track}_effective_results.json").relative_to(ROOT)), "source_effective_results_digest": packet["results_digest"]}
        stem = re.sub(r"[^a-zA-Z0-9]+", "_", cancer.lower()).strip("_")
        exposure_dir = re.sub(r"[^a-zA-Z0-9]+", "_", exposure.lower()).strip("_")
        for suffix in ("core", "all"):
            path = target / exposure_dir / f"{stem}_incidence_true_{suffix}.json"
            write(path, cache)
            expected.add(path)
        outputs.append({"exposure": exposure, "cancer": cancer, "studies": len(studies), "pooled_direct_studies": len(clean)})
    # Clear formerly pooled canonical scopes that no longer have eligible data.
    for path in target.glob("*/*_incidence_true_*.json"):
        if path not in expected:
            old = json.loads(path.read_text())
            write(path, {"studies": [], "success": True, "headline": None, "summary_html": "<p>No poolable studies under the current screening policy.</p>", "exposure": old.get("exposure"), "cancer": old.get("cancer"), "outcome": "Incidence", "canonical_track": track, "poolability_policy_version": policy.VERSION, "source_effective_results_digest": packet["results_digest"]})
    write(OUT / f"{track}_cache_application.json", {"policy_version": policy.VERSION, "groups": outputs, "cache_files": len(expected)})
    from project_fair_ui import project_packet
    fair_report = project_packet(packet, target, authoritative=True,
                                 source_path=OUT / f"{track}_effective_results.json")
    write(OUT / f"{track}_fair_ui_projection.json", fair_report)
    if track == "chatgpt":
        from scripts.build_subexposure_outputs import refresh_saved_views
        refresh_saved_views()
    return len(expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply-caches", action="store_true")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    packets = make_packets()
    summary = {}
    for track, packet in packets.items():
        summary[track] = {"counts": packet["counts"], "r3_not_required_after_policy": packet["r3_not_required_after_policy"], "effective_r3_required": packet["effective_r3_required"]}
        if args.apply_caches:
            summary[track]["cache_files"] = build_caches(packet, track)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
