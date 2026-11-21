#!/usr/bin/env python3
"""Read-only release validation of one exact MetaGut monthly run."""
from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from scripts import monthly_evidence_update as native
from automation import monthly_pipeline as pipeline
from automation import monthly_adjudication as review
from automation import monthly_profile, monthly_parallel


class ArtifactValidationError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise ArtifactValidationError(message)


def read(path):
    require(path.is_file() and not path.is_symlink(), f"Missing or symlinked artifact: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(value, dict), f"Expected JSON object: {path}")
    return value


def hash_bound(root, relative, checksum):
    path = pipeline.within_repo(root, relative)
    require(path.is_file() and not path.is_symlink() and pipeline.sha256(path) == checksum,
            f"Artifact hash mismatch: {relative}")
    return path


def validate_discovery(run, candidates, start, end):
    """Reconcile the native complete ESearch ledger against the current full scope."""
    catalog = native.exposure_catalog("combined")
    terms = native.exposure_terms_from_catalog(catalog)
    jobs = native.build_search_jobs(terms, native.CANCER_QUERIES,
                                   native.exposure_excluded_terms_from_catalog(catalog))
    sources = {name: str(catalog[name].get("catalog_source") or "current") for name in terms}
    periods = native.pubmed_search_period_manifest(native.fixed_pubmed_search_periods(date.fromisoformat(start), date.fromisoformat(end)))
    audit = read(run / "esearch_audit.json")
    shared = {"publication_date_start": start, "publication_date_end": end,
              "selected_exposures": list(terms), "catalog": "combined", "catalog_sources": sources,
              "revision_aware": False, "rollup_vitamin_k": False,
              "esearch_protocol_version": native.ESEARCH_PROTOCOL_VERSION,
              "fixed_search_periods": periods, "fixed_period_executions_expected": len(jobs)*len(periods)}
    for field, expected in shared.items():
        require(candidates.get(field) == expected and audit.get(field) == expected, f"Discovery scope mismatch: {field}")
    require(candidates.get("cancer_types") == list(native.CANCER_QUERIES), "Disease scope changed")
    require(candidates.get("exposures") == list(terms) and candidates.get("listed_exposures") == len(terms), "Exposure catalog is incomplete")
    disease = read(run / "disease_fetch_list.json")
    require(disease.get("scopes") == native.digestive_cancer_fetch_manifest() and disease.get("scope_count") == len(native.CANCER_QUERIES), "Disease query manifest changed")
    require((run / "screening_criteria.txt").read_bytes() == (REPO_ROOT / "SCREENING_PROTOCOL.md").read_bytes(), "Screening criteria changed")
    period_packet = read(run / "pubmed_search_periods.json")
    require(period_packet.get("requested_start_date") == start and period_packet.get("requested_end_date") == end
            and period_packet.get("periods") == periods and period_packet.get("period_count") == len(periods)
            and period_packet.get("esearch_protocol_version") == native.ESEARCH_PROTOCOL_VERSION, "Search period manifest changed")
    queries = audit.get("queries")
    expected = {native.discovery_job_key(exposure, cancer): (exposure, cancer) for exposure, cancer, _ in jobs}
    require(isinstance(queries, dict) and set(queries) == set(expected), "ESearch query inventory is incomplete")
    require(audit.get("logical_exposure_scope_queries") == len(expected), "ESearch query count changed")
    totals = {"total_period_reported_matches": 0, "total_period_retrieved_matches": 0, "sum_query_unique_pmids": 0}
    requests, duplicate_queries, duplicate_occurrences, duplicate_pmids = 0, 0, 0, set()
    for key, (exposure, cancer) in expected.items():
        row = queries[key]
        require(isinstance(row, dict) and row.get("exposure") == exposure and row.get("cancer") == cancer, "ESearch context changed")
        fields = ("reported_count", "retrieved_count", "unique_pmid_count", "cross_period_duplicate_occurrences", "esearch_requests")
        require(all(type(row.get(field)) is int and row[field] >= 0 for field in fields), "ESearch count is invalid")
        checked = native.validated_search_period_audit(row.get("search_periods"), periods)
        require(checked is not None and row["reported_count"] == row["retrieved_count"]
                and row["reported_count"] == sum(item["reported_count"] for item in checked)
                and row["retrieved_count"] == sum(item["retrieved_count"] for item in checked)
                and row["esearch_requests"] == sum(item["esearch_requests"] for item in checked), "ESearch period retrieval is incomplete")
        duplicates = native.validated_duplicate_summary(row["cross_period_duplicate_occurrences"], row.get("cross_period_duplicate_pmids"), row.get("cross_period_duplicate_counts"), max_occurrences_per_pmid=len(periods))
        require(duplicates is not None and row["unique_pmid_count"] == row["reported_count"] - row["cross_period_duplicate_occurrences"]
                and len(duplicates[1]) <= row["unique_pmid_count"], "ESearch duplicate accounting changed")
        require(bool(re.fullmatch(r"[a-f0-9]{64}", str(row.get("pmid_sha256") or ""))), "Missing PMID-set receipt")
        totals["total_period_reported_matches"] += row["reported_count"]
        totals["total_period_retrieved_matches"] += row["retrieved_count"]
        totals["sum_query_unique_pmids"] += row["unique_pmid_count"]
        requests += row["esearch_requests"]
        duplicate_queries += bool(row["cross_period_duplicate_occurrences"])
        duplicate_occurrences += row["cross_period_duplicate_occurrences"]
        duplicate_pmids.update(duplicates[1])
    duplicates = {"queries_with_duplicates": duplicate_queries, "duplicate_occurrences": duplicate_occurrences, "duplicate_pmids": sorted(duplicate_pmids, key=int)}
    require(audit.get("match_totals") == totals and candidates.get("esearch_match_totals") == totals, "ESearch totals mismatch")
    require(audit.get("cross_period_duplicates") == duplicates and candidates.get("cross_period_duplicates") == duplicates, "ESearch duplicate totals mismatch")
    calls = candidates.get("ncbi_requests", {})
    require(audit.get("actual_esearch_requests") == requests and calls.get("esearch") == requests
            and type(calls.get("efetch")) is int and calls["efetch"] >= 0 and calls.get("total") == requests + calls["efetch"], "NCBI request accounting mismatch")
    require(candidates.get("efetch_missing_pmids") == 0, "EFetch metadata is incomplete")
    articles = candidates.get("articles")
    require(isinstance(articles, list) and all(isinstance(row, dict) for row in articles), "Invalid candidates")
    pmids = [row.get("pmid") for row in articles]
    require(all(isinstance(pmid, str) and pmid.isdigit() for pmid in pmids) and len(set(pmids)) == len(pmids), "Duplicate or malformed candidate PMID")
    require(len(articles) <= totals["sum_query_unique_pmids"], "Candidate publications exceed retrieved evidence")
    contexts = native.candidate_context_map(candidates)
    count = sum(len(row.get("candidate_contexts", [])) for row in articles)
    require(candidates.get("candidate_pmids") == len(articles) and candidates.get("candidate_contexts") == count == len(contexts), "Candidate context accounting mismatch")
    require(all((row["exposure"], row["cancer"]) in set(expected.values()) for row in contexts.values()), "Candidate context is outside discovery scope")
    return len(queries)


def validate_application(root, run, final):
    manifest = read(run / pipeline.MANIFEST_FILENAME)
    require(manifest.get("repository") == "metaGut" and manifest.get("run_id") == run.name, "Monthly manifest scope mismatch")
    hashes = manifest.get("raw_packet_sha256")
    require(isinstance(hashes, dict) and {"candidates.json", "first_screen.json", "second_screen.json", "full_text_review.json", "final_screening.json"} <= set(hashes), "Missing native packet receipts")
    pipeline.verify_packets(run, hashes)
    independent = manifest.get("independent_review", {})
    require(independent.get("complete") is True and bool(independent.get("artifact_sha256")), "Independent review incomplete")
    if monthly_profile.enabled():
        require(independent.get("models") == monthly_parallel.reviewer_models() and all(
            independent.get(k) == v for k, v in monthly_parallel.reviewer_policy().items()
        ), "Independent review has a different screening profile")
    for relative, checksum in independent["artifact_sha256"].items():
        hash_bound(root, run / relative, checksum)
    gate = read(run / pipeline.GATE_FILENAME)
    require(gate.get("schema_version") == 1 and gate.get("policy") == "human_review_before_disputed_application"
            and gate.get("source_final_screening_sha256") == pipeline.sha256(run / "final_screening.json"), "Application gate is stale")
    hash_bound(root, gate.get("review_csv", ""), gate.get("review_csv_sha256"))
    adjudication_path = hash_bound(root, gate.get("adjudication_path", ""), gate.get("adjudication_sha256"))
    adjudication = read(adjudication_path)
    disputes, source_hashes = review.detect_discrepancies(run)
    held = sorted({row["context_id"] for row in disputes})
    require(adjudication.get("complete") is True and adjudication.get("human_approval_applied") is False
            and adjudication.get("source_sha256") == source_hashes
            and adjudication.get("blocked_context_ids") == held == gate.get("blocked_context_ids")
            and manifest.get("review") == adjudication, "Adjudication or hold list changed")
    records = adjudication.get("results")
    require(isinstance(records, list) and len(records) == len(disputes), "Adjudication receipt inventory changed")
    for record, dispute in zip(records, disputes):
        request = review.adjudication_request(dispute, with_effort=bool(manifest.get("screening_profile")))
        digest = review._digest(request)
        require(record.get("status") == "complete" and record.get("request") == request and record.get("request_digest") == digest, "Adjudication request changed")
        response_hash = record.get("response_digest")
        require(bool(re.fullmatch(r"[a-f0-9]{64}", str(response_hash or ""))), "Missing adjudication response digest")
        response = read(run / "monthly_adjudication/responses" / f"{digest}.{response_hash}.json")
        require(review._digest(response) == response_hash and review._validate_response(response, request)[0] == record.get("result"), "Adjudication response changed")
    poolable = [row for row in final["results"] if row.get("full_text_status") == "INCLUDE_META"]
    accepted = [row for row in poolable if pipeline.context_id(row) not in held]
    expected_filter = {"schema_version": 1, "source_final_screening_sha256": gate["source_final_screening_sha256"], "gate_sha256": pipeline.sha256(run / pipeline.GATE_FILENAME), "candidate_application_records": len(poolable), "accepted_application_records": len(accepted), "deferred_context_ids": sorted({pipeline.context_id(row) for row in poolable if pipeline.context_id(row) in held}), "held_context_ids": held, "raw_screening_packets_unchanged": True}
    require(read(run / "monthly_application_filter.json") == expected_filter, "Application filter does not enforce review holds")
    applied = read(run / "applied_changes.json")
    require(applied.get("schema_version") == 2 and applied.get("semantic_contract_version") == native.SEMANTIC_CONTRACT_VERSION
            and applied.get("source_final_screening_sha256") == gate["source_final_screening_sha256"]
            and applied.get("source_final_results_digest") == final["results_digest"], "Applied changes have stale scientific lineage")
    changes = applied.get("changes")
    require(isinstance(changes, list) and applied.get("changes_digest") == native.digest_json(changes)
            and applied.get("packet_digest") == native.digest_json({key:value for key,value in applied.items() if key != "packet_digest"}), "Applied changes seal is invalid")
    allowed = {}
    for row in accepted:
        for exposure in [row.get("direct_exposure") or row.get("exposure"), *(row.get("inherited_exposure_memberships") or [])]:
            allowed.setdefault((exposure, row.get("cancer")), set()).add(str(row.get("pmid")))
    for change in changes:
        key = (change.get("exposure"), change.get("cancer"))
        require(key in allowed and set(map(str, change.get("added_pmids", []) + change.get("refreshed_pmids", []))) <= allowed[key], "Applied changes contain a held or unauthorized context")
    return len(held)


def validate_run(updates_root, reports_root, start, end, *, root=REPO_ROOT):
    require(date.fromisoformat(start) <= date.fromisoformat(end), "Publication date window is reversed")
    name = f"{start}_{end}"
    run, reports = Path(updates_root) / name, Path(reports_root) / name
    candidates = read(run / "candidates.json")
    query_count = validate_discovery(run, candidates, start, end)
    # This reconstructs every final scientific decision, stage digest, source
    # receipt, quality grade, contrast/CI policy and derived exclusion ledger.
    final = native.validate_final_screening(run)
    require(final.get("publication_date_start") == start and final.get("publication_date_end") == end, "Final publication window changed")
    held = validate_application(Path(root).resolve(), run, final)
    for name in ("summary.txt", "newStudies.txt", "newStudyExclusions.txt", "cost.txt"):
        require((reports / name).is_file(), f"Missing final report: {name}")
    return {"valid": True, "run_id": run.name, "queries": query_count, "candidate_pmids": candidates["candidate_pmids"], "contexts": candidates["candidate_contexts"], "held_contexts": held}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", required=True)
    parser.add_argument("--end-date", required=True)
    parser.add_argument("--updates-root", type=Path, default=REPO_ROOT / "data/monthly_updates")
    parser.add_argument("--reports-root", type=Path, default=REPO_ROOT / "data/monthly_reports")
    args = parser.parse_args(argv)
    try:
        result = validate_run(args.updates_root, args.reports_root, args.start_date, args.end_date)
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
        print(f"Monthly artifacts invalid: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
