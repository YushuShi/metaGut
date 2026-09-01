#!/usr/bin/env python3
"""Reconstruct the interrupted legacy MetaGut R2 request-attempt audit.

This script is offline and makes no API calls. It accepts only the sealed
candidates/R1 generation and the durable legacy R2 progress/error artifacts.
The four terminal-observed but uncommitted attempts are kept in a distinct
section and are emitted only if deterministic reconstruction matches every
retained observation (job, exposure, PMIDs, context count, prompt length, and
SHA-256 prefix/suffix).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import monthly_evidence_update as monthly


LEGACY_JBI_LINE_ADDED_AFTER_INTERRUPTION = (
    "Always return q1-q13; mark questions beyond the selected checklist NA.\n"
)
TERMINAL_OBSERVATIONS = (
    {
        "batch_number_this_run": 20,
        "exposure": "Vitamin B2",
        "context_count": 11,
        "prompt_characters": 26389,
        "prompt_sha256_prefix": "78f4bb48",
        "prompt_sha256_suffix": "b38b",
        "pmids": [
            "2147582",
            "21693628",
            "21966937",
            "22139959",
            "22287764",
            "22333176",
            "22471455",
            "22961839",
        ],
    },
    {
        "batch_number_this_run": 21,
        "exposure": "Vitamin B2",
        "context_count": 10,
        "prompt_characters": 24497,
        "prompt_sha256_prefix": "a9aa9129",
        "prompt_sha256_suffix": "309c",
        "pmids": [
            "2308869",
            "23255571",
            "2378079",
            "23805525",
            "24132576",
            "24789845",
            "24916333",
            "2525300",
        ],
    },
)


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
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


def legacy_second_screen_instructions() -> str:
    value = monthly.SECOND_SCREEN_INSTRUCTIONS
    if value.count(LEGACY_JBI_LINE_ADDED_AFTER_INTERRUPTION) != 1:
        raise RuntimeError(
            "Cannot reconstruct legacy R2 prompt: expected post-interruption "
            "JBI line is absent or duplicated"
        )
    return value.replace(LEGACY_JBI_LINE_ADDED_AFTER_INTERRUPTION, "")


def passing_batches(
    candidates: Mapping[str, Any],
    first_packet: Mapping[str, Any],
    *,
    batch_size: int,
) -> list[tuple[int, str, list[tuple[dict[str, Any], list[dict[str, Any]]]]]]:
    first = monthly.validate_first_screen_packet(
        candidates,
        first_packet,
        allow_legacy_active_r1=True,
    )
    passing = {
        cid: item for cid, item in first.items() if item.get("decision") == "PASS"
    }
    articles_by_pmid = {
        str(article.get("pmid")): article
        for article in candidates.get("articles", [])
    }
    contexts_by_pmid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in passing.values():
        pmid = item["context_id"].split("|", 1)[0]
        contexts_by_pmid[pmid].append(item)
    pending = [
        (articles_by_pmid[pmid], contexts)
        for pmid, contexts in contexts_by_pmid.items()
    ]
    return [
        (index, exposure, batch)
        for index, (exposure, batch) in enumerate(
            monthly.exposure_homogeneous_batches(pending, batch_size), start=1
        )
    ]


def legacy_request_contract(
    job: tuple[int, str, list[tuple[dict[str, Any], list[dict[str, Any]]]]]
) -> dict[str, Any]:
    batch_number, exposure, batch = job
    compact_articles = []
    context_ids: list[str] = []
    pmids: list[str] = []
    for article, contexts in batch:
        pmid = str(article.get("pmid") or "")
        pmids.append(pmid)
        compact_contexts = []
        for context in contexts:
            cid = str(context["context_id"])
            context_ids.append(cid)
            compact_contexts.append(
                {
                    "context_id": cid,
                    "exposure": context["exposure"],
                    "cancer": context["cancer"],
                    "outcome": "Incidence",
                    "reclassification_roles": context.get(
                        "reclassification_roles"
                    )
                    or [],
                    "approved_target_for_sources": context.get(
                        "approved_target_for_sources"
                    )
                    or [],
                    "classification_instruction": context.get(
                        "classification_instruction"
                    )
                    or "",
                }
            )
        compact_articles.append(
            {
                "pmid": article.get("pmid"),
                "pmcid": article.get("pmcid"),
                "published_date": article.get("published_date"),
                "title": article.get("title"),
                "abstract": str(article.get("abstract") or "")[:12000],
                "mesh": article.get("mesh", []),
                "contexts": compact_contexts,
            }
        )
    prompt = (
        legacy_second_screen_instructions()
        + monthly.RECLASSIFICATION_ROLE_INSTRUCTIONS
        + "\n\nARTICLES:\n"
        + json.dumps(compact_articles, ensure_ascii=False, separators=(",", ":"))
    )
    context_ids = sorted(context_ids)
    pmids = sorted(set(pmids))
    prompt_sha256 = sha256_bytes(prompt.encode("utf-8"))
    job_payload = {
        "batch_number_this_run": batch_number,
        "exposure": exposure,
        "pmids": pmids,
        "context_ids": context_ids,
    }
    return {
        **job_payload,
        "context_count": len(context_ids),
        "context_ids_digest": digest_json(context_ids),
        "job_digest": digest_json(job_payload),
        "prompt_characters": len(prompt),
        "prompt_sha256": prompt_sha256,
    }


def attempt_record(
    contract: Mapping[str, Any],
    *,
    request_attempt: int,
    provenance: str,
    failure_event: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    event = failure_event or {}
    return {
        **dict(contract),
        "request_attempt_within_call": request_attempt,
        "maximum_attempts": 2,
        "failed_at": None,
        "batch_failure_recorded_at": event.get("failed_at"),
        "error_type": event.get("error_type"),
        "error_message_redacted": event.get("error"),
        "scientific_response_received": False,
        "response_usage_available": False,
        "token_usage": None,
        "cost_usd": None,
        "cost_unknown_not_imputed": True,
        "scientific_rows_accepted": 0,
        "resolution": "unresolved_at_interruption",
        "provenance": provenance,
    }


def build_audit(output_dir: Path, *, batch_size: int = 8) -> dict[str, Any]:
    candidates_path = output_dir / "candidates.json"
    first_path = output_dir / "first_screen.json"
    progress_path = output_dir / "second_screen_progress.json"
    errors_path = output_dir / "second_screen_errors.json"
    candidates = monthly.load_json(candidates_path, {})
    first = monthly.load_json(first_path, {})
    progress = monthly.load_json(progress_path, {})
    errors = monthly.load_json(errors_path, {})
    if progress.get("api_style") or progress.get("stage_protocol_version"):
        raise RuntimeError("The source progress is not the legacy R2 generation")
    if int((progress.get("usage") or {}).get("calls") or 0) != 0:
        raise RuntimeError("Legacy R2 progress contains successful response usage")
    failures = errors.get("failures")
    if not isinstance(failures, list) or len(failures) != 19:
        raise RuntimeError("Expected exactly 19 durable legacy R2 failure events")

    contracts = {
        job[0]: legacy_request_contract(job)
        for job in passing_batches(candidates, first, batch_size=batch_size)
    }
    durable_attempts: list[dict[str, Any]] = []
    seen_batches: set[int] = set()
    for failure in failures:
        batch_number = int(failure.get("batch_number_this_run") or 0)
        if batch_number in seen_batches or batch_number not in contracts:
            raise RuntimeError("Legacy R2 errors contain duplicate/unknown batch")
        seen_batches.add(batch_number)
        contract = contracts[batch_number]
        if (
            failure.get("exposure") != contract["exposure"]
            or sorted(str(value) for value in failure.get("pmids") or [])
            != contract["pmids"]
            or sorted(str(value) for value in failure.get("context_ids") or [])
            != contract["context_ids"]
            or failure.get("error")
            != "Cornell second screening call failed after 2 attempts: Connection error."
        ):
            raise RuntimeError(
                f"Durable failure event does not match reconstructed batch {batch_number}"
            )
        for attempt in (1, 2):
            durable_attempts.append(
                attempt_record(
                    contract,
                    request_attempt=attempt,
                    provenance=(
                        "second_screen_errors.json_plus_deterministic_job_reconstruction"
                    ),
                    failure_event=failure,
                )
            )

    interrupted: list[dict[str, Any]] = []
    for observation in TERMINAL_OBSERVATIONS:
        batch_number = int(observation["batch_number_this_run"])
        contract = contracts.get(batch_number)
        matches = bool(
            contract
            and contract["exposure"] == observation["exposure"]
            and contract["context_count"] == observation["context_count"]
            and contract["prompt_characters"] == observation["prompt_characters"]
            and contract["pmids"] == sorted(observation["pmids"])
            and contract["prompt_sha256"].startswith(
                observation["prompt_sha256_prefix"]
            )
            and contract["prompt_sha256"].endswith(
                observation["prompt_sha256_suffix"]
            )
        )
        if not matches:
            raise RuntimeError(
                f"Terminal observation for batch {batch_number} did not match "
                "the deterministic reconstruction; no observation audit was written"
            )
        for attempt in (1, 2):
            interrupted.append(
                attempt_record(
                    contract,
                    request_attempt=attempt,
                    provenance=(
                        "terminal_observation_plus_deterministic_reconstruction"
                    ),
                )
            )

    for sequence, item in enumerate(durable_attempts, start=1):
        item["sequence"] = sequence
    for sequence, item in enumerate(interrupted, start=1):
        item["observation_sequence"] = sequence
    audit = {
        "schema_version": 1,
        "audit_type": "legacy_second_screen_pre_response_request_attempts",
        "created_at": datetime.now().astimezone().isoformat(),
        "stage": "second",
        "model": "gpt-5.6-sol",
        "lineage": {
            "protocol_version": progress.get("protocol_version"),
            "stage_protocol_version": 1,
            "api_style": "chat_completions",
            "structured_output": False,
            "candidates_sha256": sha256_file(candidates_path),
            "first_screen_sha256": sha256_file(first_path),
            "first_screen_input_digest": first.get("input_digest"),
            "first_screen_packet_digest": first.get("packet_digest"),
            "legacy_second_screen_input_digest": progress.get("input_digest"),
            "second_screen_progress_sha256": sha256_file(progress_path),
            "second_screen_errors_sha256": sha256_file(errors_path),
            "legacy_prompt_contract": (
                "SECOND_SCREEN_INSTRUCTIONS + RECLASSIFICATION_ROLE_INSTRUCTIONS "
                "+ compact ARTICLES JSON; no structured-output schema appended"
            ),
        },
        "successful_response_usage": progress.get("usage"),
        "attempt_accounting": {
            "successful_response_attempts": 0,
            "durably_evidenced_failed_pre_response_attempts": len(
                durable_attempts
            ),
            "terminal_observed_uncommitted_failed_pre_response_attempts": len(
                interrupted
            ),
            "observed_request_attempts_lower_bound": (
                len(durable_attempts) + len(interrupted)
            ),
            "request_attempt_count_exact": False,
            "durable_failure_count_independently_derivable_from_files": 38,
            "total_cost_status": "unknown_for_response_less_attempts",
            "failed_attempt_usage_available": False,
            "failed_attempt_cost_imputed": False,
        },
        "scientific_row_policy": (
            "No legacy R2 attempt returned a successful response or contributed "
            "a scientific row; R1 remains the only reusable screening state."
        ),
        "durably_evidenced_failed_pre_response_attempts": durable_attempts,
        "interrupted_uncommitted_observations": interrupted,
    }
    audit["audit_digest"] = digest_json(audit)
    return audit


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args()
    audit = build_audit(args.output_dir)
    if args.write:
        destination = args.destination or (
            args.output_dir
            / "second_screen_chat_completions_request_attempt_audit.json"
        )
        monthly.save_json(destination, audit)
        print(destination)
    else:
        print(json.dumps(audit, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
