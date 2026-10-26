"""Replay receipt-bound R3 responses offline; never invokes a model client.

The caller configures the native campaign profile and serializes global writes.
Use ``replay_cached_responses(..., apply=False)`` to inspect a plan before apply.
"""
from __future__ import annotations

import copy
from datetime import datetime
from pathlib import Path


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _unsigned(packet):
    return {key: value for key, value in packet.items() if key != "receipt_digest"}


def _prompt(monthly, contexts, text):
    compact = [{
        "context_id": item["context_id"], "pmid": item["pmid"],
        "pmcid": item["pmcid"], "title": item["title"],
        "exposure": item["exposure"], "cancer": item["cancer"],
        "outcome": "Incidence", "abstract_screen_reason": item["reason"],
        "reclassification_roles": item.get("reclassification_roles") or [],
        "approved_target_for_sources": item.get("approved_target_for_sources") or [],
        "classification_instruction": item.get("classification_instruction") or "",
        "r2_estimate_identity_digest": monthly.estimate_identity_digest(item.get("extraction") or {}),
        "r2_extraction": item.get("extraction") or {},
    } for item in contexts]
    import json
    return (monthly.FULL_TEXT_INSTRUCTIONS + monthly.RECLASSIFICATION_ROLE_INSTRUCTIONS
            + "\n\nCONTEXTS:\n" + json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
            + "\n\nFULL ARTICLE TEXT:\n" + text[:180000])


def _normalize(monthly, raw, context, response_path, text, source):
    """Use the native estimate gates and retain the complete standalone bundle."""
    _require(raw.get("status") in {"INCLUDE_META", "ELIGIBLE_NOT_POOLABLE"},
             "Cached replay only repairs complete eligible R3 estimates")
    reason = monthly.one_line(raw.get("reason"))
    _require(bool(reason), "Cached R3 result lacks a reason")
    reaffirmed = monthly.strict_bool(raw.get("reaffirms_r2_estimate"), "reaffirms_r2_estimate")
    extraction, estimate_source, reaffirmed, metadata = monthly.merge_full_text_estimate(
        context.get("extraction") or {}, raw, reaffirmed=reaffirmed,
        response_audit=response_path,
    )
    _require(bool(metadata), "Cached replay did not require the scoped standalone repair")
    extraction = monthly.normalize_effective_extraction(extraction, raw)
    jbi = monthly.normalise_jbi(raw.get("jbi"))
    wald_item = {"extraction": extraction}
    monthly.add_wald_confidence_interval(wald_item)
    monthly.add_wald_p_value(wald_item)
    extraction["estimate_identity_digest"] = monthly.estimate_identity_digest(extraction)
    extraction["estimate_bundle_digest"] = monthly.estimate_bundle_digest(extraction)
    return {
        **context, "full_text_status": "INCLUDE_META" if monthly.is_poolable(extraction, jbi)
        else "ELIGIBLE_NOT_POOLABLE", "exclusion_code": None, "reason": reason,
        "extraction": extraction, "jbi": jbi, "reaffirms_r2_estimate": reaffirmed,
        "r2_estimate_identity_digest": monthly.estimate_identity_digest(context.get("extraction") or {}),
        "r3_estimate_source": estimate_source, "full_text_characters_reviewed": min(len(text), 180000),
        "pmc_source_status": "full_text", "pmc_source_receipt_sha256": source["receipt_sha256"],
        **metadata,
    }


def replay_cached_responses(run: Path, monthly, *, context_ids, apply: bool = False) -> dict:
    """Select earliest valid paid payloads, validate/seal, and optionally persist.

    Existing response/validation receipts and paid usage are never rewritten.
    An immutable decision includes the target checkpoint for crash recovery.
    """
    run = Path(run)
    requested = set(context_ids)
    _require(bool(requested), "A nonempty explicit replay context set is required")
    parameters = monthly.screening_request_parameters("full_text")
    _require(bool(parameters), "Cached replay requires an explicit screening profile")
    normalizer_sha = monthly.artifact_sha256(Path(monthly.__file__))
    replay_dir = run / "full_text_response_replay"
    progress_path = run / "full_text_review_progress.json"
    errors_path = run / "full_text_review_errors.json"
    progress = monthly.load_json(progress_path, {})
    _require(bool(progress), "A native R3 progress checkpoint is required")
    # Reuse or finish an immutable decision after an interrupted atomic write.
    for path in sorted(replay_dir.glob("*.json")):
        saved = monthly.load_json(path, {})
        if set(saved.get("requested_context_ids", [])) != requested:
            continue
        _require(saved.get("receipt_digest") == monthly.digest_json(_unsigned(saved)), "Replay decision digest changed")
        _require(saved.get("normalizer_sha256") == normalizer_sha, "Replay normalizer changed after decision")
        _require(saved.get("replay_source_sha256") == monthly.artifact_sha256(Path(__file__)), "Replay implementation changed after decision")
        _require(progress in (saved["progress_before"], saved["progress_after"]), "Checkpoint conflicts with replay decision")
        _require(monthly.load_json(errors_path, {}) in (saved["failure_audit_before"], saved["failure_audit_after"]), "Failure audit conflicts with replay decision")
        lineage = monthly.validate_abstract_screen_lineage(run)
        monthly.validate_full_text_screen_packet(lineage["second_packet"], saved["progress_after"], progress=True)
        for selected in saved["selected"]:
            response = run / "full_text_response_audit" / selected["response_audit"]
            _require(monthly.artifact_sha256(response) == selected["response_audit_sha256"], "Replayed raw payload changed")
            _require(monthly.artifact_sha256(response.with_name(response.name.replace(".response.json", ".validation.json")))
                     == selected["original_validation_sha256"], "Replayed original validation changed")
        loaded = monthly.full_text_source_manifest(
            run / "full_text", monthly.full_text_source_requirements(monthly.expected_full_text_contexts(lineage["second_packet"]).values()),
            expected_identities=monthly.full_text_source_identities(lineage["candidates_packet"], monthly.expected_full_text_contexts(lineage["second_packet"]).values()),
        )
        _require(loaded is not None and loaded[1] == progress["source_manifest"], "Replayed source manifest changed")
        if apply:
            monthly.save_json(errors_path, saved["failure_audit_after"])
            monthly.save_json(progress_path, saved["progress_after"])
        return saved

    lineage = monthly.validate_abstract_screen_lineage(run)
    second = lineage["second_packet"]
    monthly.validate_full_text_screen_packet(second, progress, progress=True)
    expected = monthly.expected_full_text_contexts(second)
    existing = progress["results_by_context"]
    _require(requested.issubset(set(expected) - set(existing)), "Replay cannot replace completed or unknown contexts")
    _require(progress["source_second_screen_sha256"] == lineage["second_screen_sha256"], "R3 Sol lineage changed")
    loaded = monthly.full_text_source_manifest(
        run / "full_text", monthly.full_text_source_requirements(expected.values()),
        expected_identities=monthly.full_text_source_identities(lineage["candidates_packet"], expected.values()),
    )
    _require(loaded is not None, "Complete receipt-bound sources are required")
    texts, sources = loaded
    _require(sources == progress["source_manifest"], "R3 source manifest changed")
    _require(not monthly.packet_source_deferrals(second, progress), "Replay does not support source deferrals")
    model = monthly.configured_screening_model("full_text")
    expected_input = monthly.stage_input_digest("full_text", model, monthly.full_text_input_material(
        lineage["second_screen_sha256"], sources, {}))
    _require(progress["input_digest"] == expected_input, "R3 input digest changed")
    usage = progress["usage"]
    monthly.validate_usage_semantics(usage, model)
    ledger = {entry["call"]: entry for entry in usage["call_ledger"]}
    candidates = []
    payload_by_call = {}
    for path in (run / "full_text_response_audit").glob("*.response.json"):
        receipt = monthly.load_json(path, {})
        payload = receipt.get("payload")
        payload_ids = {str(x.get("context_id") or "") for x in payload.get("results", [])} if isinstance(payload, dict) and isinstance(payload.get("results"), list) else set()
        if not payload_ids.intersection(requested):
            continue
        _require(receipt.get("receipt_digest") == monthly.digest_json(_unsigned(receipt)), "Raw response receipt digest changed")
        _require(receipt.get("payload_sha256") == monthly.digest_json(payload), "Raw response payload changed")
        binding = {key: receipt.get(key) for key in (
            "input_digest", "model", "exposure", "pmcid", "usage_call_ordinal", "payload_sha256")}
        _require(receipt.get("audit_id") == monthly.digest_json(binding)
                 and path.name == f"{receipt['audit_id']}.response.json", "Raw response identity changed")
        _require(payload_ids.issubset(requested), "Replay response includes nonrequested contexts")
        contexts = [expected[cid] for cid in sorted(payload_ids)]
        pmcid, exposure = receipt["pmcid"], receipt["exposure"]
        _require(all(item["pmcid"] == pmcid and item["exposure"] == exposure for item in contexts), "Raw response context metadata mismatch")
        _require(receipt["model"] == model and receipt["input_digest"] == expected_input
                 and receipt.get("request_parameters") == parameters, "Raw response model/input/effort mismatch")
        _require(receipt.get("prompt_contract_digest") == monthly.prompt_contract_digest("full_text")
                 and receipt.get("system_prompt_sha256") == monthly.digest_json(monthly.FULL_TEXT_SYSTEM)
                 and receipt.get("request_prompt_sha256") == monthly.digest_json(_prompt(monthly, contexts, texts[pmcid]))
                 and receipt.get("expected_context_ids_digest") == monthly.digest_strings(payload_ids), "Raw response prompt/context binding mismatch")
        _require(receipt.get("source_manifest_sha256") == monthly.digest_json(sources)
                 and receipt.get("pmc_source_receipt_sha256") == sources[pmcid]["receipt_sha256"], "Raw response source binding mismatch")
        call = ledger.get(receipt["usage_call_ordinal"])
        _require(call is not None and call["model"] == model and call.get("model_reported") == model
                 and call["exposure"] == exposure and call.get("request_parameters") == parameters
                 and call.get("reasoning_effort_reported") in (None, parameters["reasoning_effort"]), "Raw response has no exact paid model/effort ledger binding")
        ordinal = receipt["usage_call_ordinal"]
        _require(ordinal not in payload_by_call or payload_by_call[ordinal] == receipt["payload_sha256"],
                 "One paid call has conflicting parsed payload receipts")
        payload_by_call[ordinal] = receipt["payload_sha256"]
        validation_path = path.with_name(path.name.replace(".response.json", ".validation.json"))
        validation = monthly.load_json(validation_path, {})
        _require(validation.get("receipt_digest") == monthly.digest_json(_unsigned(validation))
                 and validation.get("response_audit_sha256") == monthly.artifact_sha256(path)
                 and validation.get("response_audit") == path.name, "Original failed validation receipt changed")
        _require(validation.get("group_accepted") is False, "Replay response was already accepted")
        candidates.append((receipt["usage_call_ordinal"], path, receipt, validation_path))

    results = copy.deepcopy(existing)
    selected = []
    rejected = []
    for ordinal, path, receipt, validation_path in sorted(candidates, key=lambda entry: (entry[0], entry[1].name)):
        ids = {item["context_id"] for item in receipt["payload"]["results"]}
        if ids.issubset(results):
            continue
        try:
            raw_rows = monthly.exact_model_results(copy.deepcopy(receipt["payload"]), ids)
            normalized = [_normalize(monthly, raw, expected[raw["context_id"]], path,
                                     texts[receipt["pmcid"]], sources[receipt["pmcid"]]) for raw in raw_rows]
        except (ValueError, RuntimeError) as exc:
            rejected.append({"response_audit": path.name, "call": ordinal, "error": str(exc)})
            continue
        for row in normalized:
            results[row["context_id"]] = row
        selected.append({"call": ordinal, "response_audit": path.name,
                         "response_audit_sha256": monthly.artifact_sha256(path),
                         "original_validation_sha256": monthly.artifact_sha256(validation_path),
                         "context_ids": sorted(ids)})
    _require(requested.issubset(results), "No independently valid cached response covers every requested context")
    _require(all(monthly.digest_json(results[cid]) == monthly.digest_json(row) for cid, row in existing.items()), "Replay changed an accepted R3 record")
    target = copy.deepcopy(progress)
    target["results_by_context"] = results
    target["updated_at"] = datetime.now().astimezone().isoformat()
    failures = monthly.load_json(errors_path, {})
    failures_after = copy.deepcopy(failures)
    for failure in failures_after.get("failures", []):
        ids = failure.get("failed_context_ids") or failure.get("context_ids") or []
        if failure.get("status") == "unresolved" and ids and all(cid in results for cid in ids):
            failure.update(status="resolved", resolved_at=target["updated_at"])
    failures_after["unresolved_count"] = sum(x.get("status") == "unresolved" for x in failures_after.get("failures", []))
    failures_after["updated_at"] = target["updated_at"]
    target["unresolved_failures"] = failures_after["unresolved_count"]
    monthly.seal_stage_packet(target, stage="full_text", results=list(results.values()),
                              expected_context_ids=expected, progress=True)
    monthly.validate_full_text_screen_packet(second, target, progress=True)
    _require(all(target["result_units"][cid] == progress["result_units"][cid] for cid in existing),
             "Replay changed a completed result seal")
    _require(target["usage"] == usage, "Replay changed paid usage")
    decision = {
        "schema_version": 1, "kind": "primary_r3_cached_standalone_replay",
        "requested_context_ids": sorted(requested), "normalizer_sha256": normalizer_sha,
        "replay_source_sha256": monthly.artifact_sha256(Path(__file__)),
        "selection_rule": "earliest_valid_paid_call_ordinal_without_quality_selection",
        "additional_gateway_calls": 0, "additional_cost_usd": 0,
        "input_digest": expected_input, "selected": selected, "rejected": rejected,
        "accepted_contexts_preserved": len(existing), "usage_digest_preserved": monthly.digest_json(usage),
        "failure_audit_before": failures, "failure_audit_after": failures_after,
        "progress_before": progress, "progress_after": target,
    }
    decision["receipt_digest"] = monthly.digest_json(decision)
    if apply:
        _require(monthly.load_json(progress_path, {}) == progress and monthly.load_json(errors_path, {}) == failures,
                 "R3 checkpoint changed during replay preparation")
        monthly._write_immutable_full_text_audit(replay_dir / f"{decision['receipt_digest']}.json", decision)
        monthly.save_json(errors_path, failures_after)
        monthly.save_json(progress_path, target)
    return decision
