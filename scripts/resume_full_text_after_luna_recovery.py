#!/usr/bin/env python3
"""Wait for Cornell Luna recovery without consuming R3 scientific retries.

The monitor probes one real, still-pending ``(PMCID, exposure)`` R3 unit at a
sparse interval.  Probe failures are written only to the service-health ledger;
they never enter ``full_text_review_errors.json`` and therefore never consume a
scientific deferred pass.  A returned response is kept in an isolated receipt
directory with its own usage/cost ledger.  The main R3 stage is resumed only
after Luna returns parseable JSON covering the probe unit's exact context set.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import os
from collections import defaultdict
from datetime import datetime
from pathlib import Path
import sys
import time
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import monthly_evidence_update as pipeline  # noqa: E402


CHECKPOINT_FILENAME = "full_text_luna_service_wait.json"
RESPONSE_DIRNAME = "full_text_luna_service_health_responses"
OUTAGE_MARKERS = (
    "Request timed out",
    "Error code: 500",
    "Error code: 502",
    "Error code: 503",
    "Error code: 504",
    "Available Model Group Fallbacks=None",
)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def artifact_sha256(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def digest_json(value: Any) -> str:
    return sha256_bytes(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def context_group(item: dict[str, Any]) -> tuple[str, str]:
    return str(item.get("pmcid") or "").upper(), str(item.get("exposure") or "")


def failure_groups(errors: dict[str, Any]) -> set[tuple[str, str]]:
    groups: set[tuple[str, str]] = set()
    for failure in errors.get("failures", []):
        exposure = str(failure.get("exposure") or "")
        for pmcid in failure.get("pmcids") or []:
            groups.add((str(pmcid).upper(), exposure))
    return groups


def failure_context_ids(errors: dict[str, Any]) -> set[str]:
    context_ids: set[str] = set()
    for failure in errors.get("failures", []):
        context_ids.update(str(value) for value in failure.get("context_ids") or [])
        context_ids.update(
            str(value) for value in failure.get("failed_context_ids") or []
        )
    return context_ids


def full_text_contexts(second_packet: dict[str, Any], progress: dict[str, Any]) -> list[dict[str, Any]]:
    source_unavailable = {
        str(item.get("context_id") or "")
        for item in progress.get("source_unavailable_deferrals") or []
        if isinstance(item, dict)
    }
    return [
        item
        for item in second_packet.get("results", [])
        if item.get("eligibility") == "INCLUDE"
        and item.get("needs_full_text") is True
        and item.get("pmcid")
        and str(item.get("context_id") or "") not in source_unavailable
    ]


def load_and_validate(output_dir: Path) -> dict[str, Any]:
    progress_path = output_dir / "full_text_review_progress.json"
    errors_path = output_dir / "full_text_review_errors.json"
    second_path = output_dir / "second_screen.json"
    progress = json.loads(progress_path.read_text(encoding="utf-8"))
    errors = json.loads(errors_path.read_text(encoding="utf-8"))
    second_packet = json.loads(second_path.read_text(encoding="utf-8"))
    pipeline.validate_full_text_screen_packet(
        second_packet,
        progress,
        progress=True,
    )
    if (output_dir / "full_text_review.json").exists():
        raise RuntimeError("A final full-text packet already exists; refusing service wait")
    if any(
        int(failure.get("deferred_pass", -1)) != 0
        for failure in errors.get("failures", [])
    ):
        raise RuntimeError(
            "A bounded recovery pass was already consumed; refusing to misstate retry capacity"
        )
    return {
        "progress": progress,
        "errors": errors,
        "second_packet": second_packet,
        "progress_path": progress_path,
        "errors_path": errors_path,
        "second_path": second_path,
    }


def accounting_snapshot(output_dir: Path, loaded: dict[str, Any]) -> dict[str, Any]:
    progress = loaded["progress"]
    errors = loaded["errors"]
    second_packet = loaded["second_packet"]
    contexts = full_text_contexts(second_packet, progress)
    all_groups = {context_group(item) for item in contexts}
    accepted = set(progress.get("results_by_context") or {})
    successful_groups = {
        context_group(item)
        for item in (progress.get("results_by_context") or {}).values()
    }
    failed_groups = failure_groups(errors)
    failed_contexts = failure_context_ids(errors)
    attempted_contexts = accepted | failed_contexts
    main_cost_paths = [output_dir / "cost.txt", output_dir / "additionalExposureCost.txt"]
    return {
        "screenable_contexts": len(contexts),
        "accepted_contexts": len(accepted),
        "unresolved_contexts": len(failed_contexts),
        "attempted_contexts": len(attempted_contexts),
        "unattempted_contexts": len({str(item["context_id"]) for item in contexts} - attempted_contexts),
        "total_review_groups": len(all_groups),
        "successful_review_groups": len(successful_groups),
        "unresolved_pass_0_groups": len(failed_groups),
        "attempted_review_groups": len(successful_groups | failed_groups),
        "unattempted_review_groups": len(all_groups - successful_groups - failed_groups),
        "source_unavailable_contexts": len(
            progress.get("source_unavailable_deferrals") or []
        ),
        "scientific_usage": progress.get("usage"),
        "scientific_packet_digest": progress.get("packet_digest"),
        "scientific_progress_sha256": artifact_sha256(loaded["progress_path"]),
        "failure_ledger_sha256": artifact_sha256(loaded["errors_path"]),
        "main_cost_artifacts": {
            path.name: {
                "sha256": artifact_sha256(path),
                "bytes": path.stat().st_size,
            }
            for path in main_cost_paths
        },
    }


def select_probe_unit(output_dir: Path, loaded: dict[str, Any]) -> dict[str, Any]:
    progress = loaded["progress"]
    errors = loaded["errors"]
    second_packet = loaded["second_packet"]
    contexts = full_text_contexts(second_packet, progress)
    accepted = set(progress.get("results_by_context") or {})
    pending = [
        item for item in contexts if str(item.get("context_id") or "") not in accepted
    ]
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in pending:
        grouped[context_group(item)].append(item)
    if not grouped:
        raise RuntimeError("No pending R3 unit remains for a service probe")

    failed = failure_groups(errors)
    unattempted_groups = [key for key in grouped if key not in failed]
    candidate_keys = unattempted_groups or list(grouped)

    lineage = pipeline.validate_abstract_screen_lineage(output_dir)
    source_requirements = pipeline.full_text_source_requirements(contexts)
    source_identities = pipeline.full_text_source_identities(
        lineage["candidates_packet"], contexts
    )
    loaded_sources = pipeline.full_text_source_manifest(
        output_dir / "full_text",
        source_requirements,
        expected_identities=source_identities,
    )
    if loaded_sources is None:
        raise RuntimeError("Verified source manifest became incomplete")
    source_texts, source_manifest = loaded_sources

    # Prefer the shortest real full-text prompt to keep an operational health
    # proof cheap while remaining representative of the exact R3 transport.
    key = min(
        candidate_keys,
        key=lambda value: (
            len(source_texts[value[0]]),
            value[0],
            value[1],
        ),
    )
    pmcid, exposure = key
    article_contexts = sorted(grouped[key], key=lambda item: item["context_id"])
    compact_contexts = [
        {
            "context_id": item["context_id"],
            "pmid": item["pmid"],
            "pmcid": item["pmcid"],
            "title": item["title"],
            "exposure": item["exposure"],
            "cancer": item["cancer"],
            "outcome": "Incidence",
            "abstract_screen_reason": item["reason"],
            "reclassification_roles": item.get("reclassification_roles") or [],
            "approved_target_for_sources": item.get("approved_target_for_sources") or [],
            "classification_instruction": item.get("classification_instruction") or "",
            "r2_estimate_identity_digest": pipeline.estimate_identity_digest(
                item.get("extraction") or {}
            ),
            "r2_extraction": item.get("extraction") or {},
        }
        for item in article_contexts
    ]
    prompt = (
        pipeline.FULL_TEXT_INSTRUCTIONS
        + pipeline.RECLASSIFICATION_ROLE_INSTRUCTIONS
        + "\n\nCONTEXTS:\n"
        + json.dumps(compact_contexts, ensure_ascii=False, separators=(",", ":"))
        + "\n\nFULL ARTICLE TEXT:\n"
        + source_texts[pmcid][:180000]
    )
    return {
        "pmcid": pmcid,
        "exposure": exposure,
        "contexts": article_contexts,
        "expected": {str(item["context_id"]): item for item in article_contexts},
        "prompt": prompt,
        "prompt_sha256": sha256_bytes(prompt.encode("utf-8")),
        "prompt_characters": len(prompt),
        "source_characters": len(source_texts[pmcid]),
        "source_receipt_sha256": source_manifest[pmcid]["receipt_sha256"],
        "selection_class": (
            "unattempted_pass_0_unit" if key in unattempted_groups else "unresolved_pass_0_unit"
        ),
    }


def normalize_probe_results(
    payload: dict[str, Any],
    probe: dict[str, Any],
) -> list[dict[str, Any]]:
    """Apply the same fail-closed normalization used by the R3 stage."""
    expected = probe["expected"]
    raw_results = pipeline.exact_model_results(payload, expected)
    returned: dict[str, dict[str, Any]] = {}
    for item in raw_results:
        cid = str(item.get("context_id") or "")
        status = pipeline.re.sub(
            r"[^A-Z]+",
            "_",
            str(item.get("status") or "").strip().upper(),
        ).strip("_")
        if expected[cid].get("is_mendelian_randomization"):
            status = "EXCLUDE"
            item["exclusion_code"] = "S2-GENETIC-FOCUS"
        elif pipeline.GENETIC_FOCUS_TITLE_PATTERN.search(
            str(expected[cid].get("title") or "")
        ):
            status = "EXCLUDE"
            item["exclusion_code"] = "S2-GENETIC-FOCUS"
        if status not in {"INCLUDE_META", "ELIGIBLE_NOT_POOLABLE", "EXCLUDE"}:
            continue
        exclusion_code = (
            str(item.get("exclusion_code") or "").strip().upper() or None
        )
        if status == "EXCLUDE" and exclusion_code not in pipeline.EXCLUSION_CODES:
            continue
        reason = pipeline.one_line(item.get("reason"))
        if status == "EXCLUDE":
            try:
                reason = pipeline.context_specific_exclusion_reason(
                    reason,
                    expected[cid]["exposure"],
                    expected[cid]["cancer"],
                )
            except ValueError:
                continue
            extraction = None
            jbi = None
            reaffirmed = False
            estimate_source = None
        else:
            if not reason:
                continue
            try:
                reaffirmed = pipeline.strict_bool(
                    item.get("reaffirms_r2_estimate"),
                    "reaffirms_r2_estimate",
                )
                extraction, estimate_source = pipeline.merge_r3_estimate_bundle(
                    expected[cid].get("extraction") or {},
                    item.get("extraction"),
                    reaffirms_r2_estimate=reaffirmed,
                    claimed_r2_identity_digest=item.get(
                        "r2_estimate_identity_digest"
                    ),
                )
            except ValueError:
                continue
            jbi = pipeline.normalise_jbi(item.get("jbi"))
            wald_item = {"extraction": extraction}
            pipeline.add_wald_confidence_interval(wald_item)
            pipeline.add_wald_p_value(wald_item)
            extraction["estimate_identity_digest"] = pipeline.estimate_identity_digest(
                extraction
            )
            extraction["estimate_bundle_digest"] = pipeline.estimate_bundle_digest(
                extraction
            )
            status = (
                "INCLUDE_META"
                if pipeline.is_poolable(extraction, jbi)
                else "ELIGIBLE_NOT_POOLABLE"
            )
        returned[cid] = {
            **expected[cid],
            "full_text_status": status,
            "exclusion_code": exclusion_code if status == "EXCLUDE" else None,
            "reason": reason,
            "extraction": extraction,
            "jbi": jbi,
            "reaffirms_r2_estimate": reaffirmed,
            "r2_estimate_identity_digest": pipeline.estimate_identity_digest(
                expected[cid].get("extraction") or {}
            ),
            "r3_estimate_source": estimate_source,
            "full_text_characters_reviewed": min(
                int(probe["source_characters"]), 180000
            ),
            "pmc_source_status": "full_text",
            "pmc_source_receipt_sha256": probe["source_receipt_sha256"],
        }
    missing = set(expected) - set(returned)
    if missing:
        raise pipeline.ScreeningBatchError(
            "Service-health response failed exact R3 normalization: "
            f"omitted {sorted(missing)}",
            missing,
        )
    return [returned[cid] for cid in sorted(returned)]


def merge_one_probe_call(
    scientific_usage: dict[str, Any],
    probe_usage_entry: dict[str, Any],
) -> dict[str, Any]:
    merged = pipeline.snapshot_usage(scientific_usage)
    ledger = list(merged.get("call_ledger") or [])
    entry = copy.deepcopy(probe_usage_entry)
    entry["call"] = len(ledger) + 1
    ledger.append(entry)
    merged["call_ledger"] = ledger
    return pipeline.reconcile_usage_from_ledger(merged)


def adopt_probe_atomically(
    output_dir: Path,
    checkpoint: dict[str, Any],
    probe: dict[str, Any],
    normalized_results: list[dict[str, Any]],
    probe_usage_entry: dict[str, Any],
) -> dict[str, Any]:
    """Seal result(s) and their one paid call in the same progress packet."""
    assert_main_artifacts_unchanged(output_dir, checkpoint)
    loaded = load_and_validate(output_dir)
    progress = copy.deepcopy(loaded["progress"])
    result_map = dict(progress.get("results_by_context") or {})
    if any(item["context_id"] in result_map for item in normalized_results):
        raise RuntimeError("Recovery probe unit was already scientifically completed")
    for item in normalized_results:
        result_map[item["context_id"]] = item
    progress["results_by_context"] = result_map
    progress["usage"] = merge_one_probe_call(progress["usage"], probe_usage_entry)
    progress["updated_at"] = now_iso()
    progress["unresolved_failures"] = int(
        loaded["errors"].get("unresolved_count") or 0
    )
    expected_context_ids = {
        str(item["context_id"])
        for item in full_text_contexts(loaded["second_packet"], progress)
    }
    pipeline.seal_stage_packet(
        progress,
        stage="full_text",
        results=list(result_map.values()),
        expected_context_ids=expected_context_ids,
        progress=True,
    )
    atomic_json(loaded["progress_path"], progress)
    # Prove that the single-file transaction is a reusable scientific packet
    # before any automatic resume can make another paid call.
    persisted = json.loads(loaded["progress_path"].read_text(encoding="utf-8"))
    pipeline.validate_full_text_screen_packet(
        loaded["second_packet"], persisted, progress=True
    )
    cost_report_error = None
    try:
        pipeline.write_run_cost_report(output_dir)
    except Exception as exc:  # progress remains authoritative and resumable
        cost_report_error = f"{type(exc).__name__}: {pipeline.one_line(exc)}"
    return {
        "adopted_context_ids": sorted(item["context_id"] for item in normalized_results),
        "progress_sha256": artifact_sha256(loaded["progress_path"]),
        "packet_digest": persisted["packet_digest"],
        "scientific_usage_calls": persisted["usage"]["calls"],
        "scientific_effective_cost_usd": persisted["usage"]["effective_cost_usd"],
        "cost_report_error": cost_report_error,
    }


def queue_returned_invalid_probes(
    output_dir: Path,
    checkpoint_path: Path,
    checkpoint: dict[str, Any],
) -> dict[str, Any]:
    """Account returned correction calls and defer their exact unit once.

    This transition is used when Luna transport has recovered but the normal
    two-response correction contract still produced no canonical R3 result.
    Both returned responses become scientific usage; transport-only attempts
    remain outside usage and scientific retry accounting.
    """
    if checkpoint.get("status") != "WAITING_FOR_GPT_5_6_LUNA_SERVICE":
        raise RuntimeError("Service checkpoint is not waiting for Luna")
    assert_main_artifacts_unchanged(output_dir, checkpoint)
    loaded = load_and_validate(output_dir)
    probe = select_probe_unit(output_dir, loaded)
    returned_attempts = [
        attempt
        for attempt in checkpoint["health_probe"].get("attempts", [])
        if attempt.get("response_received") is True
        and attempt.get("outcome") == "INVALID_MODEL_RESPONSE"
        and attempt.get("response_receipt")
    ]
    if len(returned_attempts) != 2:
        raise RuntimeError(
            "Expected exactly two returned invalid responses for the bounded correction contract"
        )
    receipts = [
        json.loads(Path(attempt["response_receipt"]).read_text(encoding="utf-8"))
        for attempt in returned_attempts
    ]
    for receipt in receipts:
        if (
            receipt.get("pmcid") != probe["pmcid"]
            or receipt.get("exposure") != probe["exposure"]
            or receipt.get("prompt_sha256") != probe["prompt_sha256"]
            or sorted(receipt.get("context_ids") or []) != sorted(probe["expected"])
            or receipt.get("outcome") != "INVALID_MODEL_RESPONSE"
            or not isinstance(receipt.get("probe_usage_entry"), dict)
        ):
            raise RuntimeError("Returned correction receipt is not bound to the sealed unit")

    progress = copy.deepcopy(loaded["progress"])
    usage = progress["usage"]
    for receipt in receipts:
        usage = merge_one_probe_call(usage, receipt["probe_usage_entry"])
    progress["usage"] = usage

    job = (probe["pmcid"], probe["exposure"], probe["contexts"])
    correction_errors = "; ".join(
        str(attempt.get("error") or "invalid returned response")
        for attempt in returned_attempts
    )
    failure_error = pipeline.ScreeningBatchError(
        "Service-recovery bounded correction returned two non-canonical R3 "
        f"responses: {correction_errors}",
        probe["expected"],
    )
    failure_audit = pipeline.record_screening_failure(
        loaded["errors_path"],
        "full_text",
        job,
        failure_error,
        0,
    )
    progress["updated_at"] = now_iso()
    progress["unresolved_failures"] = int(failure_audit["unresolved_count"])
    expected_context_ids = {
        str(item["context_id"])
        for item in full_text_contexts(loaded["second_packet"], progress)
    }
    pipeline.seal_stage_packet(
        progress,
        stage="full_text",
        results=list((progress.get("results_by_context") or {}).values()),
        expected_context_ids=expected_context_ids,
        progress=True,
    )
    atomic_json(loaded["progress_path"], progress)
    persisted = json.loads(loaded["progress_path"].read_text(encoding="utf-8"))
    pipeline.validate_full_text_screen_packet(
        loaded["second_packet"], persisted, progress=True
    )
    cost_report_error = None
    try:
        pipeline.write_run_cost_report(output_dir)
    except Exception as exc:
        cost_report_error = f"{type(exc).__name__}: {pipeline.one_line(exc)}"

    transition = {
        "transitioned_at": now_iso(),
        "unit": {
            "pmcid": probe["pmcid"],
            "exposure": probe["exposure"],
            "context_ids": sorted(probe["expected"]),
            "prompt_sha256": probe["prompt_sha256"],
            "source_receipt_sha256": probe["source_receipt_sha256"],
        },
        "returned_response_attempts": [attempt["attempt"] for attempt in returned_attempts],
        "returned_response_receipts": [attempt["response_receipt"] for attempt in returned_attempts],
        "transport_only_attempts_excluded_from_scientific_usage": [
            attempt["attempt"]
            for attempt in checkpoint["health_probe"].get("attempts", [])
            if attempt.get("response_received") is False
        ],
        "queued_failure_id": failure_audit["failures"][-1]["failure_id"],
        "queued_deferred_pass": 0,
        "later_bounded_passes_preserved": [1, 2],
        "progress_sha256": artifact_sha256(loaded["progress_path"]),
        "failure_ledger_sha256": artifact_sha256(loaded["errors_path"]),
        "packet_digest": persisted["packet_digest"],
        "scientific_usage_calls": persisted["usage"]["calls"],
        "scientific_effective_cost_usd": persisted["usage"]["effective_cost_usd"],
        "unresolved_pass_0_groups": failure_audit["unresolved_count"],
        "cost_report_error": cost_report_error,
    }
    checkpoint["status"] = "LUNA_AVAILABLE_PASS_0_PEERS_RESUMING"
    checkpoint["returned_invalid_correction_transition"] = transition
    checkpoint["health_probe"]["adopted_operational_call_numbers"] = [
        receipt["probe_usage_entry"]["call"] for receipt in receipts
    ]
    checkpoint["health_probe"]["adopted_operational_calls_are_not_extra_cost"] = True
    save_checkpoint(checkpoint_path, checkpoint)
    return transition


def initial_checkpoint(output_dir: Path, interval_seconds: float) -> dict[str, Any]:
    loaded = load_and_validate(output_dir)
    accounting = accounting_snapshot(output_dir, loaded)
    errors = loaded["errors"]
    outage_failures = [
        item
        for item in errors.get("failures", [])
        if any(marker in str(item.get("error") or "") for marker in OUTAGE_MARKERS)
    ]
    probe = select_probe_unit(output_dir, loaded)
    checkpoint = {
        "schema_version": 1,
        "status": "WAITING_FOR_GPT_5_6_LUNA_SERVICE",
        "stage": "full_text",
        "model": "gpt-5.6-luna",
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "reason": (
            "Sustained Cornell/LiteLLM Azure 500 and timeout interval; main R3 "
            "stopped at a valid atomic pass-0 checkpoint before bounded passes 1/2."
        ),
        "outage": {
            "first_recorded_transport_failure_at": (
                outage_failures[0].get("failed_at") if outage_failures else None
            ),
            "recorded_transport_failure_groups": len(outage_failures),
            "markers": list(OUTAGE_MARKERS),
        },
        "retry_capacity": {
            "completed_passes": [0],
            "preserved_bounded_passes": [1, 2],
            "scientific_retry_consumed_by_health_probe": False,
        },
        "accounting_at_wait": accounting,
        "sealed_progress": {
            "path": str(loaded["progress_path"]),
            "sha256": accounting["scientific_progress_sha256"],
            "packet_digest": accounting["scientific_packet_digest"],
        },
        "sealed_failures": {
            "path": str(loaded["errors_path"]),
            "sha256": accounting["failure_ledger_sha256"],
            "unresolved_pass_0_groups": accounting["unresolved_pass_0_groups"],
        },
        "health_probe": {
            "interval_seconds": interval_seconds,
            "one_transport_attempt_per_interval": True,
            "validation_level": "parseable_json_with_exact_pending_context_set",
            "scientific_results_written": False,
            "scientific_failure_ledger_written": False,
            "main_cost_artifacts_written": False,
            "unit": {
                "selection_class": probe["selection_class"],
                "pmcid": probe["pmcid"],
                "exposure": probe["exposure"],
                "context_ids": sorted(probe["expected"]),
                "prompt_sha256": probe["prompt_sha256"],
                "prompt_characters": probe["prompt_characters"],
                "source_characters": probe["source_characters"],
                "source_receipt_sha256": probe["source_receipt_sha256"],
            },
            "attempts": [],
            "operational_usage": pipeline.empty_usage("gpt-5.6-luna"),
        },
    }
    unsigned = {key: value for key, value in checkpoint.items() if key != "checkpoint_digest"}
    checkpoint["checkpoint_digest"] = digest_json(unsigned)
    return checkpoint


def save_checkpoint(path: Path, checkpoint: dict[str, Any]) -> None:
    checkpoint["updated_at"] = now_iso()
    unsigned = {key: value for key, value in checkpoint.items() if key != "checkpoint_digest"}
    checkpoint["checkpoint_digest"] = digest_json(unsigned)
    atomic_json(path, checkpoint)


def load_or_create_checkpoint(
    output_dir: Path,
    checkpoint_path: Path,
    interval_seconds: float,
) -> dict[str, Any]:
    if checkpoint_path.exists():
        existing = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        unsigned = {
            key: value for key, value in existing.items() if key != "checkpoint_digest"
        }
        if existing.get("checkpoint_digest") != digest_json(unsigned):
            raise RuntimeError("Service-wait checkpoint digest is invalid")
        if existing.get("status") != "WAITING_FOR_GPT_5_6_LUNA_SERVICE":
            raise RuntimeError(
                f"Service-wait checkpoint has non-waiting status {existing.get('status')!r}"
            )
        if float(existing["health_probe"]["interval_seconds"]) != interval_seconds:
            raise RuntimeError("Requested probe interval differs from the sealed interval")
        assert_main_artifacts_unchanged(output_dir, existing)
        return existing
    checkpoint = initial_checkpoint(output_dir, interval_seconds)
    save_checkpoint(checkpoint_path, checkpoint)
    return checkpoint


def assert_main_artifacts_unchanged(output_dir: Path, checkpoint: dict[str, Any]) -> None:
    loaded = load_and_validate(output_dir)
    sealed = checkpoint["accounting_at_wait"]
    if artifact_sha256(loaded["progress_path"]) != sealed["scientific_progress_sha256"]:
        raise RuntimeError("R3 progress changed while the service monitor was waiting")
    if artifact_sha256(loaded["errors_path"]) != sealed["failure_ledger_sha256"]:
        raise RuntimeError("R3 failure ledger changed while the service monitor was waiting")
    for name, receipt in sealed["main_cost_artifacts"].items():
        if artifact_sha256(output_dir / name) != receipt["sha256"]:
            raise RuntimeError(f"Main cost artifact changed during service wait: {name}")


def probe_once(
    output_dir: Path,
    checkpoint_path: Path,
    checkpoint: dict[str, Any],
) -> bool:
    assert_main_artifacts_unchanged(output_dir, checkpoint)
    loaded = load_and_validate(output_dir)
    probe = select_probe_unit(output_dir, loaded)
    sealed_unit = checkpoint["health_probe"]["unit"]
    if (
        probe["prompt_sha256"] != sealed_unit["prompt_sha256"]
        or sorted(probe["expected"]) != sealed_unit["context_ids"]
    ):
        raise RuntimeError("Deterministic health-probe unit changed")

    client, model = pipeline.configure_cornell("full_text")
    profile = pipeline.screening_gateway_profile("full_text")
    started_at = now_iso()
    started = time.monotonic()
    usage = checkpoint["health_probe"]["operational_usage"]
    response_received = False
    response_text = ""
    response_id = None
    outcome = "TRANSPORT_FAILURE"
    error_type = None
    error = None
    receipt_path = None
    normalized_results: list[dict[str, Any]] = []
    adoption = None
    try:
        raw_response = client.chat.completions.with_raw_response.create(
            model=model,
            messages=[
                {"role": "system", "content": pipeline.FULL_TEXT_SYSTEM},
                {"role": "user", "content": probe["prompt"]},
            ],
            max_completion_tokens=int(profile["max_completion_tokens"]),
        )
        response = raw_response.parse()
        response_received = True
        response_id = getattr(response, "id", None)
        pipeline.add_usage(
            usage,
            response,
            raw_response.headers,
            exposure=probe["exposure"],
        )
        response_text = str(response.choices[0].message.content or "")
        try:
            payload = pipeline.json_from_model_text(response_text)
            normalized_results = normalize_probe_results(payload, probe)
            outcome = "VALID_LUNA_RESPONSE"
        except Exception as exc:
            outcome = "INVALID_MODEL_RESPONSE"
            error_type = type(exc).__name__
            error = pipeline.one_line(exc)

        response_dir = output_dir / RESPONSE_DIRNAME
        response_dir.mkdir(parents=True, exist_ok=True)
        receipt_name = (
            f"probe_{len(checkpoint['health_probe']['attempts']) + 1:04d}_"
            f"{probe['pmcid']}_{sha256_bytes(response_text.encode('utf-8'))[:12]}.json"
        )
        receipt = {
            "schema_version": 1,
            "recorded_at": now_iso(),
            "operational_probe_only": True,
            "scientific_result_written": False,
            "model": model,
            "response_id": response_id,
            "outcome": outcome,
            "pmcid": probe["pmcid"],
            "exposure": probe["exposure"],
            "context_ids": sorted(probe["expected"]),
            "prompt_sha256": probe["prompt_sha256"],
            "source_receipt_sha256": probe["source_receipt_sha256"],
            "response_text": response_text,
            "response_text_sha256": sha256_bytes(response_text.encode("utf-8")),
            "usage_after_response": pipeline.snapshot_usage(usage),
            "probe_usage_entry": copy.deepcopy(usage["call_ledger"][-1]),
            "normalized_scientific_results": normalized_results,
            "validation_error_type": error_type,
            "validation_error": error,
        }
        receipt["receipt_digest"] = digest_json(receipt)
        receipt_path = response_dir / receipt_name
        atomic_json(receipt_path, receipt)
        if outcome == "VALID_LUNA_RESPONSE":
            adoption = adopt_probe_atomically(
                output_dir,
                checkpoint,
                probe,
                normalized_results,
                usage["call_ledger"][-1],
            )
            receipt["adoption"] = adoption
            receipt["scientific_result_written"] = True
            receipt["receipt_digest"] = digest_json(
                {key: value for key, value in receipt.items() if key != "receipt_digest"}
            )
            atomic_json(receipt_path, receipt)
    except Exception as exc:
        if response_received and outcome == "VALID_LUNA_RESPONSE":
            outcome = "ADOPTION_FAILURE"
        error_type = type(exc).__name__
        error = pipeline.one_line(exc)

    attempt = {
        "attempt": len(checkpoint["health_probe"]["attempts"]) + 1,
        "started_at": started_at,
        "finished_at": now_iso(),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "outcome": outcome,
        "response_received": response_received,
        "scientific_retry_consumed": False,
        "scientific_result_written": False,
        "scientific_failure_written": False,
        "error_type": error_type,
        "error": error,
        "response_receipt": str(receipt_path) if receipt_path else None,
        "adopted_into_scientific_progress": adoption is not None,
        "adoption": adoption,
    }
    checkpoint["health_probe"]["attempts"].append(attempt)
    checkpoint["health_probe"]["operational_usage"] = pipeline.snapshot_usage(usage)
    if outcome == "VALID_LUNA_RESPONSE":
        if adoption is None:
            raise RuntimeError("Valid Luna response was not scientifically adopted")
        attempt["scientific_result_written"] = True
        checkpoint["status"] = "LUNA_RECOVERED_ADOPTED_RESUMING_R3"
        checkpoint["recovery_proof"] = attempt
    save_checkpoint(checkpoint_path, checkpoint)
    print(json.dumps(attempt, ensure_ascii=False), flush=True)
    return outcome == "VALID_LUNA_RESPONSE"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("data/monthly_updates/all_history_through_2026-08-29"),
    )
    parser.add_argument("--end-date", default="2026-08-29")
    parser.add_argument("--interval-seconds", type=float, default=600.0)
    parser.add_argument("--initial-delay-seconds", type=float, default=600.0)
    parser.add_argument("--seal-only", action="store_true")
    parser.add_argument("--queue-returned-invalids-and-exit", action="store_true")
    args = parser.parse_args()
    if args.interval_seconds < 60:
        raise SystemExit("Health checks must remain sparse (interval >= 60 seconds)")
    if args.initial_delay_seconds < 0:
        raise SystemExit("Initial delay cannot be negative")

    output_dir = args.output_dir.resolve()
    checkpoint_path = output_dir / CHECKPOINT_FILENAME
    lock_path = output_dir / (CHECKPOINT_FILENAME + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SystemExit("A Luna service-wait monitor already owns the lock") from exc

        checkpoint = load_or_create_checkpoint(
            output_dir,
            checkpoint_path,
            args.interval_seconds,
        )
        print(
            json.dumps(
                {
                    "status": checkpoint["status"],
                    "checkpoint": str(checkpoint_path),
                    "checkpoint_digest": checkpoint["checkpoint_digest"],
                    "accepted_contexts": checkpoint["accounting_at_wait"]["accepted_contexts"],
                    "unresolved_pass_0_groups": checkpoint["accounting_at_wait"]["unresolved_pass_0_groups"],
                    "preserved_bounded_passes": [1, 2],
                }
            ),
            flush=True,
        )
        if args.queue_returned_invalids_and_exit:
            transition = queue_returned_invalid_probes(
                output_dir,
                checkpoint_path,
                checkpoint,
            )
            print(json.dumps(transition, ensure_ascii=False), flush=True)
            return
        if args.seal_only:
            return

        if args.initial_delay_seconds:
            time.sleep(args.initial_delay_seconds)
        while True:
            if probe_once(output_dir, checkpoint_path, checkpoint):
                command = [
                    sys.executable,
                    str(REPO_ROOT / "scripts/monthly_evidence_update.py"),
                    "--all-history",
                    "--end-date",
                    args.end_date,
                    "--output-dir",
                    str(output_dir),
                    "--stage",
                    "full-text",
                ]
                print("Valid Luna response received; resuming R3.", flush=True)
                os.execv(sys.executable, command)
            time.sleep(args.interval_seconds)


if __name__ == "__main__":
    main()
