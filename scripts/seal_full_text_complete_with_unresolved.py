#!/usr/bin/env python3
"""Seal a fail-closed R3 packet after bounded Luna retries are exhausted.

This command performs no network or model calls.  It validates the canonical
R3 progress packet, preserves every contract-valid scientific result, and
records every remaining context as unresolved technical work.  Unresolved
contexts are never converted into exclusions or scientific decisions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import monthly_evidence_update as monthly  # noqa: E402


DEFAULT_OUTPUT_DIR = (
    REPO_ROOT
    / "data"
    / "monthly_updates"
    / "all_history_through_2026-08-29"
)
COMPLETION_NAME = "full_text_review_complete_with_unresolved.json"
UNRESOLVED_NAME = "full_text_unresolved_contexts.json"
RECOVERY_AUDIT_NAME = "full_text_no_call_recovery_audit.json"


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Required JSON is unavailable or malformed: {path}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"Required JSON must contain an object: {path}")
    return value


def save_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def canonical_digest(value: Any) -> str:
    payload = json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def packet_digest(packet: Mapping[str, Any]) -> str:
    return canonical_digest(
        {key: value for key, value in packet.items() if key != "packet_digest"}
    )


def seal_packet(packet: dict[str, Any]) -> dict[str, Any]:
    packet = dict(packet)
    packet["packet_digest"] = packet_digest(packet)
    return packet


def failure_group_key(failure: Mapping[str, Any]) -> tuple[str, str]:
    pmcids = failure.get("pmcids") or []
    pmcid = str(pmcids[0] if pmcids else "").upper()
    return pmcid, str(failure.get("exposure") or "")


def latest_failure_key(failure: Mapping[str, Any]) -> tuple[int, str, str]:
    return (
        int(failure.get("deferred_pass", -1)),
        str(failure.get("failed_at") or ""),
        str(failure.get("failure_id") or ""),
    )


def unresolved_metadata(source: Mapping[str, Any], receipt: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "context_id": str(source.get("context_id") or ""),
        "pmid": str(source.get("pmid") or ""),
        "pmcid": str(source.get("pmcid") or "").upper(),
        "title": str(source.get("title") or ""),
        "exposure": str(source.get("exposure") or ""),
        "cancer": str(source.get("cancer") or ""),
        "outcome": str(source.get("outcome") or ""),
        "pmc_source_status": str(receipt.get("status") or ""),
        "pmc_source_receipt_sha256": str(receipt.get("receipt_sha256") or ""),
    }


def build_packets(output_dir: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    second_path = output_dir / "second_screen.json"
    progress_path = output_dir / "full_text_review_progress.json"
    failure_path = output_dir / "full_text_review_errors.json"
    canonical_final_path = output_dir / "full_text_review.json"
    if canonical_final_path.exists():
        raise RuntimeError(
            "Canonical full_text_review.json already exists; a partial completion "
            "seal must not supersede it"
        )

    second = load_json(second_path)
    progress = load_json(progress_path)
    failures_packet = load_json(failure_path)
    validated_results = monthly.validate_full_text_screen_packet(
        second, progress, progress=True
    )

    all_expected = monthly.expected_full_text_contexts(second)
    source_deferrals = {
        str(item.get("context_id") or ""): item
        for item in progress.get("source_unavailable_deferrals") or []
        if isinstance(item, Mapping)
    }
    screenable = {
        context_id: item
        for context_id, item in all_expected.items()
        if context_id not in source_deferrals
    }
    result_ids = set(validated_results)
    unresolved_ids = set(screenable) - result_ids
    if result_ids - set(screenable):
        raise RuntimeError("R3 progress contains contexts outside the screenable set")
    if len(result_ids) + len(unresolved_ids) != len(screenable):
        raise RuntimeError("R3 screenable partition is not exact")

    unresolved_events = [
        item
        for item in failures_packet.get("failures") or []
        if isinstance(item, Mapping) and item.get("status") == "unresolved"
    ]
    event_contexts = {
        str(context_id)
        for item in unresolved_events
        for context_id in item.get("context_ids") or []
    }
    if event_contexts != unresolved_ids:
        missing = sorted(unresolved_ids - event_contexts)
        stale = sorted(event_contexts - unresolved_ids)
        raise RuntimeError(
            "Unresolved failure ledger does not exactly cover the remaining R3 "
            f"contexts; missing={missing}, stale={stale}"
        )

    events_by_group: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for item in unresolved_events:
        events_by_group[failure_group_key(item)].append(item)
    latest_by_group = {
        key: max(items, key=latest_failure_key)
        for key, items in events_by_group.items()
    }
    if any(int(item.get("deferred_pass", -1)) != 2 for item in latest_by_group.values()):
        raise RuntimeError("Not every unresolved R3 group exhausted deferred pass 2")

    source_manifest = progress.get("source_manifest")
    if not isinstance(source_manifest, Mapping):
        raise RuntimeError("R3 progress packet lacks its exact source manifest")

    unresolved_rows: list[dict[str, Any]] = []
    for context_id in sorted(unresolved_ids):
        source = screenable[context_id]
        pmcid = str(source.get("pmcid") or "").upper()
        exposure = str(source.get("exposure") or "")
        receipt = source_manifest.get(pmcid)
        if not isinstance(receipt, Mapping) or receipt.get("status") != "full_text":
            raise RuntimeError(f"Unresolved context lacks a verified source: {context_id}")
        group_events = events_by_group.get((pmcid, exposure), [])
        matching = [
            item for item in group_events if context_id in (item.get("context_ids") or [])
        ]
        if not matching:
            raise RuntimeError(f"Unresolved context lacks failure lineage: {context_id}")
        latest = max(matching, key=latest_failure_key)
        unresolved_rows.append(
            {
                **unresolved_metadata(source, receipt),
                "status": "UNRESOLVED_MODEL_RESPONSE",
                "reason_code": "CONTRACT_VALIDATION_EXHAUSTED",
                "technical_reason": str(latest.get("error") or ""),
                "technical_error_type": str(latest.get("error_type") or ""),
                "latest_failure_id": str(latest.get("failure_id") or ""),
                "latest_deferred_pass": int(latest.get("deferred_pass", -1)),
                "failure_lineage_ids": [
                    str(item.get("failure_id") or "")
                    for item in sorted(matching, key=latest_failure_key)
                ],
                "bounded_model_retries_exhausted": True,
                "resumable": True,
                "scientific_decision": None,
                "model_decision": None,
                "exclusion_code": None,
                "exclusion_reason": None,
                "included_in_scientific_results": False,
                "treated_as_excluded": False,
            }
        )

    unresolved_ledger = seal_packet(
        {
            "schema_version": 1,
            "status": "complete_with_unresolved",
            "created_at": datetime.now().astimezone().isoformat(),
            "model": progress.get("model"),
            "max_deferred_retry_passes": 2,
            "group_count": len(latest_by_group),
            "context_count": len(unresolved_rows),
            "unresolved_context_ids_digest": canonical_digest(sorted(unresolved_ids)),
            "reason_counts": dict(
                sorted(Counter(row["technical_error_type"] for row in unresolved_rows).items())
            ),
            "scientific_decisions_recorded": 0,
            "exclusions_recorded": 0,
            "contexts": unresolved_rows,
        }
    )

    # Invalid model payload bodies were not persisted by the canonical gateway.
    # Therefore no failed context can be reconstructed without synthesizing or
    # re-requesting scientific content.  Already valid results are preserved in
    # progress and are not counted as recovery work here.
    forbidden_payload_keys = {"raw_response", "response", "payload", "model_output"}
    persisted_failed_payloads = sum(
        any(key in item for key in forbidden_payload_keys) for item in unresolved_events
    )
    if persisted_failed_payloads:
        raise RuntimeError(
            "Unexpected persisted failed payloads require a separate explicit "
            "normalization audit"
        )
    recovery_audit = seal_packet(
        {
            "schema_version": 1,
            "status": "complete",
            "created_at": datetime.now().astimezone().isoformat(),
            "method": "audit_safe_no_call_existing_receipt_normalization",
            "network_calls": 0,
            "model_calls": 0,
            "candidate_unresolved_contexts": len(unresolved_rows),
            "persisted_contract_valid_failed_payloads": 0,
            "recovered_context_count": 0,
            "recovered_context_ids": [],
            "scientific_values_synthesized": False,
            "conclusion": (
                "No failed response body was durably persisted in a form that can "
                "be deterministically normalized under the existing R3 contract. "
                "All contract-valid returned results were already checkpointed; "
                "the remainder stays unresolved with zero scientific decision."
            ),
            "source_progress_packet": progress_path.name,
            "source_progress_sha256": file_sha256(progress_path),
            "source_progress_packet_digest": progress.get("packet_digest"),
            "source_failure_ledger": failure_path.name,
            "source_failure_ledger_sha256": file_sha256(failure_path),
        }
    )

    result_rows = sorted(validated_results.values(), key=lambda item: item["context_id"])
    status_counts = Counter(str(item.get("full_text_status") or "") for item in result_rows)
    partition_ids = result_ids | unresolved_ids | set(source_deferrals)
    if partition_ids != set(all_expected):
        raise RuntimeError("R3 completion packet does not cover the exact gated partition")

    completion = {
        "schema_version": 1,
        "protocol_version": progress.get("protocol_version"),
        "status": "complete_with_unresolved",
        "completion_status": "complete_with_unresolved",
        "created_at": datetime.now().astimezone().isoformat(),
        "model": progress.get("model"),
        "input_digest": progress.get("input_digest"),
        "source_second_screen_sha256": progress.get("source_second_screen_sha256"),
        "source_manifest": source_manifest,
        "source_progress_packet": progress_path.name,
        "source_progress_sha256": file_sha256(progress_path),
        "source_progress_packet_digest": progress.get("packet_digest"),
        "source_failure_ledger": failure_path.name,
        "source_failure_ledger_sha256": file_sha256(failure_path),
        "no_call_recovery_audit": RECOVERY_AUDIT_NAME,
        "unresolved_context_ledger": UNRESOLVED_NAME,
        "all_gated_contexts": len(all_expected),
        "screenable_contexts": len(screenable),
        "scientific_result_contexts": len(result_rows),
        "no_call_recovered_contexts": 0,
        "unresolved_model_contexts": len(unresolved_rows),
        "unresolved_model_groups": len(latest_by_group),
        "source_unavailable_contexts": len(source_deferrals),
        "partition_contexts": len(partition_ids),
        "status_counts": dict(sorted(status_counts.items())),
        "scientific_result_context_ids_digest": canonical_digest(sorted(result_ids)),
        "unresolved_context_ids_digest": canonical_digest(sorted(unresolved_ids)),
        "source_unavailable_context_ids_digest": canonical_digest(
            sorted(source_deferrals)
        ),
        "partition_context_ids_digest": canonical_digest(sorted(partition_ids)),
        "usage": progress.get("usage"),
        "results": result_rows,
        "source_unavailable_deferrals": sorted(
            source_deferrals.values(), key=lambda item: str(item.get("context_id") or "")
        ),
        "unresolved_contexts": unresolved_rows,
        "scientific_interpretation": (
            "Only entries in results have scientific decisions. Unresolved model "
            "and source contexts are neither inclusions nor exclusions and must not "
            "enter scientific or cost denominators as completed decisions."
        ),
    }
    return seal_packet(completion), unresolved_ledger, recovery_audit


def validate_sealed_files(output_dir: Path) -> dict[str, Any]:
    completion_path = output_dir / COMPLETION_NAME
    unresolved_path = output_dir / UNRESOLVED_NAME
    recovery_path = output_dir / RECOVERY_AUDIT_NAME
    completion = load_json(completion_path)
    unresolved = load_json(unresolved_path)
    recovery = load_json(recovery_path)
    for name, packet in (
        (COMPLETION_NAME, completion),
        (UNRESOLVED_NAME, unresolved),
        (RECOVERY_AUDIT_NAME, recovery),
    ):
        if packet.get("packet_digest") != packet_digest(packet):
            raise RuntimeError(f"{name} has an invalid packet digest")
    if completion.get("status") != "complete_with_unresolved":
        raise RuntimeError("R3 completion status is not complete_with_unresolved")
    if completion.get("unresolved_context_ledger") != UNRESOLVED_NAME:
        raise RuntimeError("R3 completion packet is not bound to the unresolved ledger")
    if completion.get("no_call_recovery_audit") != RECOVERY_AUDIT_NAME:
        raise RuntimeError("R3 completion packet is not bound to the recovery audit")
    if completion.get("unresolved_contexts") != unresolved.get("contexts"):
        raise RuntimeError("R3 completion/unresolved-ledger content differs")
    if recovery.get("model_calls") != 0 or recovery.get("recovered_context_count") != 0:
        raise RuntimeError("No-call recovery audit contains an unexpected call/recovery")
    result_ids = {str(item.get("context_id") or "") for item in completion["results"]}
    unresolved_ids = {
        str(item.get("context_id") or "") for item in completion["unresolved_contexts"]
    }
    source_ids = {
        str(item.get("context_id") or "")
        for item in completion["source_unavailable_deferrals"]
    }
    if result_ids & unresolved_ids or result_ids & source_ids or unresolved_ids & source_ids:
        raise RuntimeError("R3 completion partitions overlap")
    if len(result_ids | unresolved_ids | source_ids) != completion.get(
        "all_gated_contexts"
    ):
        raise RuntimeError("R3 completion partitions do not cover every gated context")
    if any(
        item.get("scientific_decision") is not None
        or item.get("model_decision") is not None
        or item.get("exclusion_code") is not None
        or item.get("treated_as_excluded") is not False
        for item in completion["unresolved_contexts"]
    ):
        raise RuntimeError("An unresolved context contains a scientific decision")
    return {
        "status": completion["status"],
        "scientific_results": len(result_ids),
        "unresolved_model_contexts": len(unresolved_ids),
        "unresolved_model_groups": unresolved["group_count"],
        "source_unavailable_contexts": len(source_ids),
        "all_gated_contexts": len(result_ids | unresolved_ids | source_ids),
        "model_calls": recovery["model_calls"],
        "packet_digest": completion["packet_digest"],
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--validate-only", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir = args.output_dir.resolve()
    if args.validate_only:
        print(json.dumps(validate_sealed_files(output_dir), indent=2))
        return 0
    completion, unresolved, recovery = build_packets(output_dir)
    save_json(output_dir / UNRESOLVED_NAME, unresolved)
    save_json(output_dir / RECOVERY_AUDIT_NAME, recovery)
    save_json(output_dir / COMPLETION_NAME, completion)
    print(json.dumps(validate_sealed_files(output_dir), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
