"""Replay source-bound human exclusions for non-incidence endpoints.

Historical model packets remain immutable.  This overlay is applied after the
combined reconciliation and before any cache is materialized, so a provisional
numeric candidate cannot revive a mortality, morbidity, or recurrence result.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path


VERSION = "human-incidence-endpoint-decisions-2026-09-19-v1"
CHECKPOINT = "human_endpoint_decisions.json"
AUTHORITY = "human_directed_endpoint_exclusion"


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"),
                   ensure_ascii=False, allow_nan=False).encode()
    ).hexdigest()


def _load(combined_root):
    root = Path(combined_root)
    path = root / CHECKPOINT
    if not path.exists():
        return [], {}
    packet = json.loads(path.read_text(encoding="utf-8"))
    if packet.get("version") != VERSION or packet.get("repository") != root.parent.name:
        raise ValueError("Unsupported human endpoint decision checkpoint")
    decisions = packet.get("decisions")
    if not isinstance(decisions, list):
        raise ValueError("Human endpoint decisions require a decisions list")
    documents = packet.get("source_documents")
    if not isinstance(documents, list) or not {
        "user_instruction", "source_appraisal"
    } <= {item.get("role") for item in documents}:
        raise ValueError("Endpoint decisions require instruction and appraisal sources")
    sources = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()}
    for item in documents:
        relative = Path(item.get("path") or "")
        document = root.parent / relative
        if (relative.is_absolute() or ".." in relative.parts
                or not document.resolve().is_relative_to(root.parent.resolve())):
            raise ValueError("Unsafe endpoint-decision source path")
        if (not document.is_file()
                or hashlib.sha256(document.read_bytes()).hexdigest() != item.get("sha256")):
            raise ValueError("Endpoint-decision source document missing or changed")
        sources[str(document)] = item["sha256"]
    seen = set()
    for decision in decisions:
        context_id = decision.get("context_id")
        if not context_id or context_id in seen:
            raise ValueError("Missing or duplicate endpoint-decision context")
        seen.add(context_id)
        if decision.get("status") != "EXCLUDE" or decision.get("exclusion_code") != "S2-WRONG-OUTCOME":
            raise ValueError("Endpoint decisions must be S2-WRONG-OUTCOME exclusions")
        if not str(decision.get("reason") or "").strip():
            raise ValueError("Endpoint decisions require a reason")
        claimed = decision.get("decision_sha256")
        payload = {key: value for key, value in decision.items() if key != "decision_sha256"}
        if claimed != _digest(payload):
            raise ValueError("Endpoint-decision checksum mismatch")
    return decisions, sources


def source_digests(combined_root):
    return _load(combined_root)[1]


def excluded_contexts(combined_root):
    return {item["context_id"] for item in _load(combined_root)[0]}


def apply_records(records, combined_root):
    """Return records with the human endpoint exclusions applied."""
    decisions, _ = _load(combined_root)
    result = copy.deepcopy(records)
    audit = []
    for decision in decisions:
        context_id = decision["context_id"]
        if context_id not in result:
            raise ValueError("Endpoint-decision context is absent: " + context_id)
        row = copy.deepcopy(result[context_id])
        prior_digest = _digest(row)
        row.update(
            eligibility="EXCLUDE",
            final_status="EXCLUDE",
            full_text_status="EXCLUDE",
            exclusion_code="S2-WRONG-OUTCOME",
            reason=decision["reason"],
            decision_authority=AUTHORITY,
            combined_manual_authority=True,
            human_endpoint_decision_version=VERSION,
            manual_review_pending=False,
            requires_key_review=False,
            needs_full_text=False,
            full_text_eligible=False,
            scientific_pooling_eligible=False,
            policy_poolable=False,
            manual_poolable=False,
            included_in_parent_meta_analysis=False,
            poolable_after_policy=False,
            key_review_candidates=[],
            provisional_ui_candidates=[],
            provisional_ui_review_ids=[],
        )
        row["human_endpoint_decision"] = {
            "version": VERSION,
            "authority": AUTHORITY,
            "reported_endpoint": decision.get("reported_endpoint"),
            "required_endpoint": "time to first cancer diagnosis",
            "source_appraisal": decision.get("source_appraisal"),
            "decision_sha256": decision["decision_sha256"],
            "prior_record_sha256": prior_digest,
        }
        result[context_id] = row
        audit.append({
            "context_id": context_id,
            "applied": True,
            "status": "EXCLUDE",
            "exclusion_code": "S2-WRONG-OUTCOME",
            "decision_sha256": decision["decision_sha256"],
            "prior_record_sha256": prior_digest,
            "result_record_sha256": _digest(row),
        })
    return result, audit


def candidates_for_record(record, tracks):
    if record.get("decision_authority") == AUTHORITY:
        return []
    from scripts import astra_fulltext_overlay
    return astra_fulltext_overlay.candidates_for_record(record, tracks)
