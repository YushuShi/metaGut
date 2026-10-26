"""Offline, source-bound acceptance of an entire previously paid R3 response.

Original rejected model caches and financial receipts remain immutable. A
separate decision records deterministic acceptance and is checked on resume.
This module has no gateway or retrieval calls.
"""
from __future__ import annotations

import copy
import hashlib
from collections import Counter
from pathlib import Path


KIND = "gemini_r3_cached_whole_response_replay"
FIELD = "gemini_cached_response_replay"


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _unsigned(packet):
    return {key: value for key, value in packet.items() if key != "receipt_digest"}


def _enabled(review):
    parameters = review.screening_request_parameters("gemini_r3")
    _require(review._GEMINI_CACHE_REPLAY_ENABLED and parameters,
             "Gemini cached replay requires explicit campaign opt-in")
    return parameters


def _state(output, review):
    r2, routed = review._sealed_complete_r2_for_r3(output)
    progress = review._load_required_json_object(output / "gemini_r3_progress.json", "Gemini R3 progress")
    problems = review._load_required_json_object(output / "screening_problem_ledger.json", "Screening problem ledger")
    protected = {cid for item in problems.get("unresolved", []) for cid in item.get("context_ids", [])}
    gated, lineage, rows, _ = review.policy_r3_resume_view(r2, routed, progress, protected_context_ids=protected)
    manifest = review._load_required_json_object(output / "r3_source_manifest.json", "R3 source manifest")
    review._validate_r3_progress_lineage(rows.values(), gated)
    review._validate_r3_source_proofs(rows.values(), manifest, exact_coverage=False)
    return r2, progress, gated, lineage, rows, manifest


def _source(output, review, expected, manifest):
    pmcids = {row["pmcid"] for row in expected.values()}
    pmids = {row["pmid"] for row in expected.values()}
    _require(len(pmcids) == len(pmids) == 1, "Replay requires one exact PMID/PMCID work unit")
    pmcid, pmid = next(iter(pmcids)), next(iter(pmids))
    original_receipt = review._load_required_json_object(
        output / "verified_pmc_sources" / pmcid / "receipt.json", "Verified full-text source receipt")
    _require(bool(original_receipt.get("receipt_digest")), "Offline replay cannot upgrade an unsealed source receipt")
    loaded = review._load_cached_verified_source(output, pmcid, pmid)
    _require(loaded is not None, "Replay requires complete locally verified source artifacts")
    text, receipt = loaded
    source = review._canonical_source_manifest_entry(pmcid, pmid, text, receipt)
    _require(source.get("status") == "verified_full_text" and source == manifest.get(pmcid),
             "Replay full-text source proof changed")
    return text, source


def _artifacts(output, review, expected, text, source):
    """Validate every historical attempt, including its original repair prompt."""
    ids = sorted(expected)
    model = review.GEMINI_R3_MODEL
    parameters = _enabled(review)
    base = review._work_unit_key("gemini_r3", ids, source["sha256"])
    dispatch = review._work_unit_key("gemini_r3", ids)
    paths = sorted((output / "model_response_cache/gemini_r3").glob(base + "_*.json"))
    _require(paths, "No paid Gemini cache matches the exact source and context unit")
    ledger = review._load_required_json_object(output / "gateway_receipts.json", "Gateway receipt ledger")
    receipts = ledger.get("receipts")
    _require(isinstance(receipts, list), "Gateway receipt ledger lacks a receipts list")
    feedback = ""
    verified = []
    for ordinal, path in enumerate(paths, 1):
        record = review._load_required_json_object(path, "Model response cache")
        _, digest = review._gateway_prompt_contract(
            stage="gemini_r3", model=model, system=review.monthly_evidence_update.FULL_TEXT_SYSTEM,
            prompt=review._r3_prompt(expected, text), schema=review._response_schema("gemini_r3"),
            last_feedback=feedback)
        _require(record.get("attempt") == ordinal and review._cache_matches_current_request(
            path, record, stage="gemini_r3", model=model, base_unit_key=base,
            dispatch_work_unit_key=dispatch, context_ids=ids,
            exposure_weights=dict(Counter(row["exposure"] for row in expected.values())), input_digest=digest),
            "Cached Gemini attempt no longer matches its exact historical request")
        _require(record.get("validation_status") == "invalid"
                 and record.get("scientific_result_accepted") is False,
                 "Offline replay only accepts original rejected caches")
        _require(review.gateway_model_matches("gemini_r3", model, record.get("model_reported"))
                 and record.get("request_parameters") == parameters
                 and record.get("reasoning_effort_reported") in (None, parameters["reasoning_effort"]),
                 "Cached Gemini model or reasoning effort changed")
        _require(record.get("receipt_id") == review.stable_digest(
            {"unit": base, "attempt": ordinal, "input": digest}), "Cached Gemini receipt identity changed")
        matches = [r for r in receipts if isinstance(r, dict) and r.get("receipt_id") == record["receipt_id"]]
        _require(len(matches) == 1, "Cached Gemini response lacks one exact financial receipt")
        receipt = matches[0]
        fields = (*review.GATEWAY_RECEIPT_FIELDS, *review.CACHE_RECEIPT_IDENTITY_FIELDS)
        _require(all(field in record for field in review.GATEWAY_RECEIPT_FIELDS),
                 "Cached Gemini response lacks its original gateway provenance")
        _require(all(record.get(key) == receipt.get(key) for key in fields),
                 "Cached Gemini response and original financial receipt differ")
        raw = review._verify_cached_raw_output(record)
        verified.append((path, record, receipt, raw))
        feedback = str(record.get("validation_error") or "")
    return verified


def _normalize(review, raw, expected, text, source):
    rows = review._normalise_r3_payload(
        review.monthly_evidence_update.json_from_model_text(raw), expected,
        pmcid=source["pmcid"], source_sha256=source["sha256"], full_text_characters=len(text))
    for row in rows:
        row.update(review._r3_source_binding(source))
        row.update(third_round_status="COMPLETED", third_round_model=review.GEMINI_R3_MODEL,
                   source_claude_r2_context_digest=review.stable_digest(expected[row["context_id"]]))
    review._validate_r3_progress_lineage(rows, expected)
    review._validate_r3_source_proofs(rows, {source["pmcid"]: source}, exact_coverage=True)
    return rows


def _reproduce(output, review, decision, gated, manifest):
    _require(decision.get("receipt_digest") == review.stable_digest(_unsigned(decision))
             and decision.get("kind") == KIND, "Gemini replay decision digest changed")
    _require(decision.get("additional_gateway_calls") == 0 and decision.get("additional_cost_usd") == 0
             and decision.get("selection_rule") == "earliest_valid_chronological_whole_response_without_quality_selection",
             "Gemini replay decision has an invalid zero-call selection contract")
    _require(decision.get("implementation_sha256") == _sha(__file__)
             and decision.get("normalizer_sha256") == _sha(review.__file__)
             and decision.get("monthly_normalizer_sha256") == _sha(review.monthly_evidence_update.__file__),
             "Gemini replay normalizer or implementation changed")
    binding = decision.get("binding")
    _require(isinstance(binding, dict) and decision.get("decision_id") == review.stable_digest(binding),
             "Gemini replay decision identity changed")
    ids = decision.get("requested_context_ids")
    _require(isinstance(ids, list) and ids == sorted(set(ids)) and set(ids).issubset(gated),
             "Gemini replay contexts no longer belong to the sealed R2 gate")
    expected = {cid: gated[cid] for cid in ids}
    _require(binding.get("r2_contexts_digest") == review.stable_digest(expected), "Gemini replay R2 source changed")
    text, source = _source(output, review, expected, manifest)
    _require(binding.get("source") == source and binding.get("request_parameters") == _enabled(review),
             "Gemini replay source or effort changed")
    artifacts = _artifacts(output, review, expected, text, source)
    seals = [{"path": str(path.relative_to(output)), "sha256": _sha(path),
              "receipt_id": record["receipt_id"], "receipt_digest": review.stable_digest(receipt)}
             for path, record, receipt, raw in artifacts]
    _require(binding.get("artifacts") == seals, "Gemini replay original response or financial receipt changed")
    selected = None
    for path, record, receipt, raw in artifacts:
        try:
            rows = _normalize(review, raw, expected, text, source)
        except (ValueError, RuntimeError):
            continue
        selected = (path, record, rows)
        break
    _require(selected is not None, "No whole cached Gemini response passes deterministic strict validation")
    path, record, rows = selected
    _require(decision.get("selected_cache") == str(path.relative_to(output)),
             "Gemini replay did not select the earliest independently valid whole response")
    metadata = {"kind": KIND, "decision_id": decision["decision_id"],
                "selected_cache": str(path.relative_to(output)), "gateway_receipt_id": record["receipt_id"],
                "original_validation_status": "invalid", "additional_model_calls": 0}
    for row in rows:
        row[FIELD] = copy.deepcopy(metadata)
    _require(rows == decision.get("derived_results"), "Gemini replay derived scientific results changed")
    return rows


def revalidate_replay_proofs(output_dir, review, results, source_manifest):
    """Resume guard: reproduce source, original paid payload, and every derived row."""
    output = Path(output_dir)
    _enabled(review)
    _, _, gated, _, _, _ = _state(output, review)
    current = {row["context_id"]: row for row in results}
    covered = set()
    for path in sorted((output / "gemini_response_replay").glob("*.json")):
        decision = review._load_required_json_object(path, "Gemini replay decision")
        _require(path.name == decision.get("decision_id", "") + ".json", "Gemini replay decision path changed")
        rows = _reproduce(output, review, decision, gated, source_manifest)
        for row in rows:
            cid = row["context_id"]
            _require(cid not in covered and current.get(cid) == row,
                     "Gemini replay proof is unapplied, duplicated, or detached from progress")
            covered.add(cid)
        for cid, digest in decision.get("preserved_context_digests", {}).items():
            _require(cid in current and review.stable_digest(current[cid]) == digest,
                     "Gemini replay changed a previously accepted scientific result")
    _require(covered == {cid for cid, row in current.items() if FIELD in row},
             "Gemini replay result lacks its exact immutable decision")


def replay_cached_responses(output_dir, review, *, context_ids, apply=False):
    """Prepare an immutable replay plan; apply only under the campaign write lock."""
    output = Path(output_dir)
    _enabled(review)
    review._assert_no_live_gateway_writer(output)
    review.audit_model_cache_acceptance(output)
    requested = sorted(set(context_ids))
    _require(requested, "A nonempty explicit replay context set is required")
    r2, progress, gated, lineage, existing, manifest = _state(output, review)
    replay_dir = output / "gemini_response_replay"
    for path in sorted(replay_dir.glob("*.json")):
        saved = review._load_required_json_object(path, "Gemini replay decision")
        if saved.get("requested_context_ids") != requested:
            continue
        _require(path.name == saved.get("decision_id", "") + ".json", "Gemini replay decision path changed")
        derived = _reproduce(output, review, saved, gated, manifest)
        applied = all(existing.get(row["context_id"]) == row for row in derived) and all(
            cid in existing and review.stable_digest(existing[cid]) == digest
            for cid, digest in saved.get("preserved_context_digests", {}).items())
        _require(progress == saved["progress_before"] or applied,
                 "Gemini replay checkpoint conflicts with interrupted decision")
        if apply:
            if not applied:
                review.save_json(output / "gemini_r3_progress.json", saved["progress_after"])
            review._resolve_problems_by_completed_contexts(output, stage="gemini_r3",
                                                          completed_context_ids=[*existing, *requested])
        return saved
    _require(set(requested).issubset(set(gated) - set(existing)),
             "Gemini replay cannot replace completed or unknown contexts")
    expected = {cid: gated[cid] for cid in requested}
    text, source = _source(output, review, expected, manifest)
    artifacts = _artifacts(output, review, expected, text, source)
    selected = None
    rejected = []
    for path, record, receipt, raw in artifacts:
        try:
            rows = _normalize(review, raw, expected, text, source)
        except (ValueError, RuntimeError) as exc:
            rejected.append({"cache": str(path.relative_to(output)), "error": str(exc)})
            continue
        selected = (path, record, rows)
        break
    _require(selected is not None, "No independently valid whole cached Gemini response covers every context")
    path, record, rows = selected
    binding = {"r2_contexts_digest": review.stable_digest(expected), "source": source,
               "request_parameters": _enabled(review), "artifacts": [
                   {"path": str(p.relative_to(output)), "sha256": _sha(p),
                    "receipt_id": item["receipt_id"], "receipt_digest": review.stable_digest(receipt)}
                   for p, item, receipt, raw in artifacts]}
    decision_id = review.stable_digest(binding)
    metadata = {"kind": KIND, "decision_id": decision_id, "selected_cache": str(path.relative_to(output)),
                "gateway_receipt_id": record["receipt_id"], "original_validation_status": "invalid",
                "additional_model_calls": 0}
    for row in rows:
        row[FIELD] = copy.deepcopy(metadata)
    all_rows = {**existing, **{row["context_id"]: row for row in rows}}
    target = copy.deepcopy(progress)
    complete = set(all_rows) == set(gated)
    target.update(lineage)
    target.update(updated_at=review.now(), results=sorted(all_rows.values(), key=lambda row: row["context_id"]),
                  completed_contexts=len(all_rows), known_gated_contexts=len(gated),
                  status="complete" if complete else "partial", stopped_reason="offline_cached_response_replay",
                  source_manifest_digest=review.stable_digest(manifest))
    review._validate_r3_progress_lineage(target["results"], gated)
    review._validate_r3_source_proofs(target["results"], manifest, exact_coverage=complete)
    decision = {"schema_version": 1, "kind": KIND, "decision_id": decision_id,
                "created_at": review.now(), "requested_context_ids": requested, "binding": binding,
                "implementation_sha256": _sha(__file__), "normalizer_sha256": _sha(review.__file__),
                "monthly_normalizer_sha256": _sha(review.monthly_evidence_update.__file__),
                "selection_rule": "earliest_valid_chronological_whole_response_without_quality_selection",
                "selected_cache": str(path.relative_to(output)), "rejected_earlier_attempts": rejected,
                "additional_gateway_calls": 0, "additional_cost_usd": 0, "derived_results": rows,
                "preserved_context_digests": {cid: review.stable_digest(row) for cid, row in existing.items()},
                "gateway_ledger_sha256_before": _sha(output / "gateway_receipts.json"),
                "progress_before": progress, "progress_after": target}
    decision["receipt_digest"] = review.stable_digest(decision)
    _reproduce(output, review, decision, gated, manifest)
    if apply:
        _require(review.load_json(output / "gemini_r3_progress.json", {}) == progress
                 and _sha(output / "gateway_receipts.json") == decision["gateway_ledger_sha256_before"],
                 "Gemini replay checkpoint or paid ledger changed during preparation")
        replay_dir.mkdir(parents=True, exist_ok=True)
        decision_path = replay_dir / (decision_id + ".json")
        _require(not decision_path.exists(), "Gemini replay decision already exists")
        review.save_json(decision_path, decision)
        review.save_json(output / "gemini_r3_progress.json", target)
        review._resolve_problems_by_completed_contexts(output, stage="gemini_r3", completed_context_ids=all_rows)
    return decision
