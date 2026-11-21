#!/usr/bin/env python3
"""Run the isolated Claude-R2 / Gemini-R3 validation track for MetaGut.

This driver deliberately does not mutate any ChatGPT, DeepSeek, cache, or UI
artifact.  It reconstructs one deterministic R1 lineage from the immutable
screening generations through 2026-08-29, sends only R1-pass contexts to Claude
Opus 5, applies the existing deterministic Wald completion, and sends only the
explicit post-Wald gate to Gemini 3.7 Flash with verified PMC full text.

The command is safe to interrupt.  Model responses, gateway receipts, results,
and operational problems are atomically checkpointed under OUTPUT_DIR.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable

import httpx
from dotenv import dotenv_values
from openai import OpenAI


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import monthly_evidence_update  # noqa: E402
from scripts import screening_contract  # noqa: E402
from scripts import pdf_only_r3_policy as pdf_only_policy  # noqa: E402
from scripts.pmc_pdf_contract import (  # noqa: E402
    POW_COOKIE_NAME,
    PmcPdfContractError,
    pow_cookie_value,
    solve_pow_challenge,
    validate_and_extract_pmc_pdf,
    validate_pmc_pdf_link_html,
    validate_pmc_pdf_receipt,
    validate_pow_challenge,
)


DATA_DIR = REPO_ROOT / "data"
OUTPUT_DIR = DATA_DIR / "claude_gemini_screening" / "all_history_through_2026-08-29"
COST_PATH = REPO_ROOT / "ClaudeGeminiCost.txt"
AUTHORIZED_CREDENTIAL_FILE = REPO_ROOT / "mykey.env"

from automation import monthly_profile

CLAUDE_R2_MODEL = "claude-opus-5"
GEMINI_R3_MODEL = "gemini-3.7-flash"
_DEFAULT_REVIEW_MODELS = {"claude_r2": CLAUDE_R2_MODEL, "gemini_r3": GEMINI_R3_MODEL}
_SCREENING_PROFILE: dict[str, dict[str, str]] = {}
_PDF_ONLY_R3_POLICY_ENABLED = False
_GEMINI_CACHE_REPLAY_ENABLED = False


def enable_gemini_cache_replay() -> None:
    """Enable receipt-bound offline R3 replay for an isolated campaign."""
    global _GEMINI_CACHE_REPLAY_ENABLED
    if not _SCREENING_PROFILE:
        raise RuntimeError("Gemini cache replay requires an explicit screening profile")
    _GEMINI_CACHE_REPLAY_ENABLED = True


def enable_pdf_only_r3_policy() -> None:
    """Opt an isolated campaign into the existing user source-format policy."""
    global _PDF_ONLY_R3_POLICY_ENABLED
    if not _SCREENING_PROFILE:
        raise RuntimeError("PDF-only comparison policy requires an explicit screening profile")
    _PDF_ONLY_R3_POLICY_ENABLED = True


def configure_screening_profile(*, models, efforts) -> None:
    """Opt one isolated campaign into explicit provider and reasoning choices."""
    global CLAUDE_R2_MODEL, GEMINI_R3_MODEL, _PDF_ONLY_R3_POLICY_ENABLED, _GEMINI_CACHE_REPLAY_ENABLED
    if set(models) != set(_DEFAULT_REVIEW_MODELS) or set(efforts) != set(models):
        raise ValueError("A comparison profile must specify both stage models and efforts")
    supported = {
        "claude_r2": {"claude-opus-5", "claude-opus-5-5"},
        "gemini_r3": {"gemini-3.7-flash", "gemini-3.8-flash", "claude-haiku-5-5"},
    }
    if monthly_profile.enabled():
        supported["gemini_r3"].add(monthly_profile.MODELS["gemini"])
    profile = {}
    for stage in supported:
        model, effort = str(models[stage]), str(efforts[stage])
        levels = ({"low", "medium", "high"} if model.startswith("gemini-")
                  else {"low", "medium", "high", "xhigh", "max"})
        if model not in supported[stage] or effort not in levels:
            raise ValueError(f"Unsupported comparison profile for {stage}: {model}/{effort}")
        profile[stage] = {"model": model, "reasoning_effort": effort}
    _SCREENING_PROFILE.clear()
    _SCREENING_PROFILE.update(profile)
    _PDF_ONLY_R3_POLICY_ENABLED = False
    _GEMINI_CACHE_REPLAY_ENABLED = False
    CLAUDE_R2_MODEL = models["claude_r2"]
    GEMINI_R3_MODEL = models["gemini_r3"]


def clear_screening_profile() -> None:
    global CLAUDE_R2_MODEL, GEMINI_R3_MODEL, _PDF_ONLY_R3_POLICY_ENABLED, _GEMINI_CACHE_REPLAY_ENABLED
    _SCREENING_PROFILE.clear()
    _PDF_ONLY_R3_POLICY_ENABLED = False
    _GEMINI_CACHE_REPLAY_ENABLED = False
    CLAUDE_R2_MODEL = _DEFAULT_REVIEW_MODELS["claude_r2"]
    GEMINI_R3_MODEL = _DEFAULT_REVIEW_MODELS["gemini_r3"]


def screening_request_parameters(stage: str) -> dict[str, Any]:
    if stage not in _DEFAULT_REVIEW_MODELS:
        raise ValueError(f"Unknown comparison stage: {stage}")
    configured = _SCREENING_PROFILE.get(stage)
    # LiteLLM maps reasoning_effort to Gemini 3+ thinking_level and Claude
    # adaptive thinking/output_config.effort. Never permit parameter dropping.
    # https://docs.litellm.ai/docs/providers/gemini
    # https://docs.litellm.ai/docs/providers/anthropic
    # https://docs.litellm.ai/docs/completion/drop_params
    return ({"reasoning_effort": configured["reasoning_effort"], "drop_params": False}
            if configured else {})


def gateway_model_matches(stage: str, requested: str, reported: str) -> bool:
    """Accept only an exact model or the documented, profile-bound Gemini alias."""
    if requested == reported:
        return True
    # Google documents that 3.7 Flash now automatically serves 3.8 Flash.
    # Historical campaigns retain their original exact-model requirement.
    # https://ai.google.dev/gemini-api/docs/deprecations
    return bool(stage in _SCREENING_PROFILE and requested == "gemini-3.7-flash"
                and reported == "gemini-3.8-flash")


if monthly_profile.enabled():
    configure_screening_profile(
        models={"claude_r2": monthly_profile.MODELS["opus"], "gemini_r3": monthly_profile.MODELS["gemini"]},
        efforts={"claude_r2": monthly_profile.EFFORT["opus"], "gemini_r3": monthly_profile.EFFORT["gemini"]},
    )


PROTOCOL_VERSION = "metagut-claude-gemini-parallel-v1"
R3_CONTRACT_VERSION = "metagut-gemini-r3-sealed-lineage-v2"
PUBLICATION_DATE_END = "2026-08-29"
R2_MAX_CONTEXTS_PER_UNIT = 12
R3_MAX_CONTEXTS_PER_UNIT = 8
R3_EXPOSURE_MISMATCH_CODE_ALIASES = {
    "EXCLUDE_WRONG_EXPOSURE": "S2-EXPOSURE-MISMATCH",
}
GATEWAY_RECEIPT_FIELDS = (
    "schema_version",
    "receipt_id",
    "requested_at",
    "received_at",
    "stage",
    "api_style",
    "schema_transport",
    "response_format_omitted",
    "model_requested",
    "model_reported",
    "work_unit_key",
    "dispatch_work_unit_key",
    "attempt",
    "context_ids",
    "exposure_weights",
    "input_digest",
    "request_id",
    "usage",
    "token_provenance",
    "response_cost_usd",
    "cost_header_status",
    "cost_provenance",
    "validation_status",
    "scientific_result_accepted",
    "validation_error",
    "safe_gateway_headers",
    "output_sha256",
)
CACHE_RECEIPT_IDENTITY_FIELDS = (
    "request_parameters",
    "reasoning_effort_reported",
    "receipt_id",
    "stage",
    "model_requested",
    "model_reported",
    "work_unit_key",
    "dispatch_work_unit_key",
    "attempt",
    "context_ids",
    "exposure_weights",
    "input_digest",
    "usage",
    "token_provenance",
    "response_cost_usd",
    "cost_header_status",
    "cost_provenance",
    "output_sha256",
)
CORNELL_GATEWAY_HOST = "api.ai.it.cornell.edu"
CORNELL_GATEWAY_BASE_PATHS = frozenset({"", "/", "/v1", "/v1/"})
GATEWAY_KEY_NAMES = ("CORNELL_API_KEY", "Cornell_API_Key")
GATEWAY_BASE_URL_NAMES = (
    "CORNELL_API_BASE_URL",
    "Cornell_API_Base_URL",
    "API_Base_URI",
    "API_BASE_URI",
)
NCBI_EMAIL_NAMES = ("NCBI_EMAIL", "PUBMED_EMAIL")
NCBI_KEY_NAMES = ("NCBI_API_KEY", "PUBMED_API_KEY")
ALLOWED_CREDENTIAL_NAMES = frozenset(
    GATEWAY_KEY_NAMES + GATEWAY_BASE_URL_NAMES + NCBI_EMAIL_NAMES + NCBI_KEY_NAMES
)

R3_SOURCE_BINDING_FIELDS = {
    "full_text_characters_reviewed": "characters",
    "pmc_source_format": "source_format",
    "pmc_source_sha256": "sha256",
    "pmc_source_receipt_digest": "receipt_digest",
    "pmc_source_raw_sha256": "raw_sha256",
}

CATALOG_PATHS = (
    DATA_DIR / "synonyms_cache.json",
    DATA_DIR / "additionalExposure.json",
    DATA_DIR / "additionalExposureV2.json",
)

# The order is part of the scientific lineage contract.  All-history packets
# replace older contexts for searched exposures; the bacterial-alias delta
# overlays exact context IDs only.
R1_SOURCES = (
    {
        "name": "1900-01-01_2026-08-16_all-exposures_v4",
        "coverage": "baseline",
    },
    {
        "name": "all_history_through_2026-08-29",
        "coverage": "all_history_exposure_replacement",
    },
    {
        "name": "bacterial_alias_delta_through_2026-08-29",
        "coverage": "context_overlay",
    },
    {
        "name": "vitamin_b6_plp_diet_v2_all_history_through_2026-08-29",
        "coverage": "all_history_exposure_replacement",
    },
)

_WRITE_LOCK = threading.RLock()
_SOURCE_LOCK_GUARD = threading.Lock()
_SOURCE_LOCKS: dict[str, threading.Lock] = {}
_REDACTION_MARKER = "[REDACTED]"
_SENSITIVE_LABEL = (
    r"(?:token|x-api-key|[A-Za-z0-9_.-]+cookie|"
    r"[A-Za-z0-9_.-]*(?:api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|id[_-]?token|auth[_-]?token|session[_-]?token|"
    r"client[_-]?secret|secret|password|passwd|passphrase)"
    r"[A-Za-z0-9_.-]*)"
)
_QUOTED_SECRET = re.compile(
    rf"(?i)(?<![A-Za-z0-9_.-])([\"']?{_SENSITIVE_LABEL}[\"']?\s*[:=]\s*)"
    r"([\"'])([^\"'\r\n]*)([\"'])"
)
_UNQUOTED_SECRET = re.compile(
    rf"(?i)(?<![A-Za-z0-9_.-])([\"']?{_SENSITIVE_LABEL}[\"']?\s*[:=]\s*)"
    r"(?![\"'])(\[REDACTED\]|[^\s,;}}\]\)&]+)"
)
_AUTHORIZATION_VALUE = re.compile(
    r"(?i)(?<![A-Za-z0-9_.-])"
    r"([\"']?(?:authorization|proxy[-_ ]authorization)[\"']?\s*[:=]\s*)"
    r"(?:\[REDACTED\]|\"[^\"\r\n]*\"|'[^'\r\n]*'|"
    r"(?:bearer|basic)\s+[^\s,;}}\]]+|[^\s,;}}\]]+)"
)
_BEARER_CREDENTIAL = re.compile(
    r"(?i)(\b(?:bearer|basic)\s+)([A-Za-z0-9._~+/=-]+)"
)
_KNOWN_TOKEN = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|github_pat_[A-Za-z0-9_]{10,}|"
    r"gh[pousr]_[A-Za-z0-9]{10,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{30,})\b"
)
_MASKED_SK_TOKEN = re.compile(r"\bsk-\.\.\.[A-Za-z0-9_-]+\b")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?"
    r"(?:-----END [^-\r\n]*PRIVATE KEY-----|$)",
    re.DOTALL,
)
_COOKIE_CREDENTIAL = re.compile(
    r"(?im)([\"']?(?:set[-_ ]?cookie|cookie)[\"']?\s*[:=]\s*)"
    r"(?:\[REDACTED\]|[^\r\n]*)"
)
_SAFE_HEADER_NAMES = {
    "x-request-id",
    "request-id",
    "x-litellm-call-id",
    "x-litellm-response-cost",
    "x-litellm-model-id",
    "x-litellm-version",
    "llm-provider",
    "x-ratelimit-limit-requests",
    "x-ratelimit-remaining-requests",
    "x-ratelimit-reset-requests",
}


class OperationalProblem(RuntimeError):
    """A retryable source or local operational problem, never an exclusion."""


class InfrastructureBudgetExhausted(OperationalProblem):
    """The gateway rejected a request before model execution at its hard budget cap."""


class SourceVerificationProblem(OperationalProblem):
    """Verified full text could not be obtained or bound to the requested article."""


def now() -> str:
    return datetime.now().astimezone().isoformat()


def load_json(path: Path, default: Any) -> Any:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def _durable_atomic_write(
    path: Path,
    writer: Callable[[Any], None],
    *,
    binary: bool,
) -> None:
    """Publish one complete file without following a predictable temp symlink."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    descriptor_open = True
    try:
        os.fchmod(descriptor, 0o644)
        handle = (
            os.fdopen(descriptor, "wb")
            if binary
            else os.fdopen(descriptor, "w", encoding="utf-8")
        )
        descriptor_open = False
        with handle:
            writer(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        try:
            directory_descriptor = os.open(path.parent, os.O_RDONLY)
        except OSError:
            directory_descriptor = None
        if directory_descriptor is not None:
            try:
                os.fsync(directory_descriptor)
            except OSError:
                pass
            finally:
                os.close(directory_descriptor)
    finally:
        if descriptor_open:
            try:
                os.close(descriptor)
            except OSError:
                pass
        temporary.unlink(missing_ok=True)


def _durable_atomic_write_bytes(path: Path, payload: bytes) -> None:
    _durable_atomic_write(path, lambda handle: handle.write(payload), binary=True)


def _durable_atomic_write_text(path: Path, payload: str) -> None:
    _durable_atomic_write(path, lambda handle: handle.write(payload), binary=False)


def save_json(path: Path, payload: Any) -> None:
    def write(handle: Any) -> None:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    _durable_atomic_write(path, write, binary=False)


def stable_digest(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def safe_error(error: BaseException | str) -> str:
    """Return one persistable error string with common credentials removed."""
    value = str(error)
    value = _PRIVATE_KEY.sub(_REDACTION_MARKER, value)
    value = _COOKIE_CREDENTIAL.sub(rf"\1{_REDACTION_MARKER}", value)
    value = _AUTHORIZATION_VALUE.sub(rf"\1{_REDACTION_MARKER}", value)
    value = _BEARER_CREDENTIAL.sub(rf"\1{_REDACTION_MARKER}", value)
    value = _QUOTED_SECRET.sub(
        lambda match: (
            f"{match.group(1)}{match.group(2)}"
            f"{_REDACTION_MARKER}{match.group(4)}"
        ),
        value,
    )
    value = _UNQUOTED_SECRET.sub(rf"\1{_REDACTION_MARKER}", value)
    value = _KNOWN_TOKEN.sub(_REDACTION_MARKER, value)
    # Cornell's budget error masks most of a key but can retain a short suffix.
    # Even that suffix is unnecessary in durable logs.
    value = _MASKED_SK_TOKEN.sub(_REDACTION_MARKER, value)
    return re.sub(r"\s+", " ", value).strip()[:1000]


def _is_gateway_budget_exhausted(error: BaseException | str) -> bool:
    """Recognize only an explicit hard-budget rejection, never a generic 429."""
    value = safe_error(error).casefold()
    return bool(
        "budget has been exceeded" in value
        and "budget_exceeded" in value
        and "max budget" in value
        and ("error code: 429" in value or "'code': '429'" in value)
    )


def catalog_exposures() -> list[str]:
    exposures: list[str] = []
    ownership: dict[str, str] = {}
    for path in CATALOG_PATHS:
        packet = load_json(path, None)
        if not isinstance(packet, dict):
            raise RuntimeError(f"Exposure catalog is not a JSON object: {path}")
        for raw_name in packet:
            name = str(raw_name).strip()
            if not name:
                raise RuntimeError(f"Blank exposure name in {path}")
            if name in ownership:
                raise RuntimeError(
                    f"Exposure {name!r} appears in both {ownership[name]} and {path.name}"
                )
            ownership[name] = path.name
            exposures.append(name)
    exposures = sorted(exposures, key=lambda value: (value.casefold(), value))
    forbidden = {
        name for name in exposures if name.casefold() in {"diet pill", "diet pills"}
    }
    if forbidden:
        raise RuntimeError(
            f"Removed Diet pills exposure leaked into current catalogs: {sorted(forbidden)}"
        )
    if len(exposures) != 447:
        raise RuntimeError(
            f"The current three-catalog union must contain exactly 447 exposures, got {len(exposures)}"
        )
    return exposures


def _candidate_contexts(article: dict[str, Any]) -> list[dict[str, str]]:
    contexts = article.get("candidate_contexts") or []
    return [item for item in contexts if isinstance(item, dict)]


def _source_scope(candidates: dict[str, Any], results: list[dict[str, Any]]) -> list[str]:
    scope = (
        candidates.get("searched_exposures")
        or candidates.get("selected_exposures")
        or candidates.get("exposures")
    )
    if isinstance(scope, list):
        return sorted({str(value) for value in scope if str(value).strip()}, key=str.casefold)
    return sorted(
        {str(item.get("exposure")) for item in results if str(item.get("exposure") or "")},
        key=str.casefold,
    )


def _validated_r1_rows(
    candidates: dict[str, Any], first_packet: dict[str, Any]
) -> list[dict[str, Any]]:
    """Semantically validate current and sealed legacy MetaGut R1 packets."""
    expected = monthly_evidence_update.candidate_context_map(candidates)
    raw_results = first_packet.get("results")
    if not isinstance(raw_results, list):
        raise RuntimeError("R1 packet lacks a results array")
    returned: dict[str, dict[str, Any]] = {}
    for raw in raw_results:
        if not isinstance(raw, dict):
            raise RuntimeError("R1 result must be an object")
        context_id = str(raw.get("context_id") or "")
        if context_id not in expected or context_id in returned:
            raise RuntimeError(f"R1 packet has duplicate/unknown context {context_id!r}")
        # The 2026-08-16 legacy packet predates explicit catalog/reclassification
        # metadata in each result. Bind missing fields from its immutable
        # candidate packet, but let any supplied conflicting value fail closed.
        row = {**expected[context_id], **raw}
        monthly_evidence_update._validate_first_result(row, expected[context_id])
        returned[context_id] = row
    if set(returned) != set(expected):
        raise RuntimeError(
            "R1 packet does not cover its exact candidate contexts: "
            f"missing={len(set(expected) - set(returned))}, "
            f"unexpected={len(set(returned) - set(expected))}"
        )
    return [returned[context_id] for context_id in sorted(returned)]


def prepare_r1_lineage(output_dir: Path = OUTPUT_DIR) -> dict[str, Any]:
    """Create the deterministic R1-pass packet without making network calls."""
    exposures = catalog_exposures()
    allowed = set(exposures)
    current_core = set(load_json(CATALOG_PATHS[0], {}))
    selected: dict[str, dict[str, Any]] = {}
    selected_articles: dict[str, dict[str, Any]] = {}
    lineage: dict[str, list[dict[str, Any]]] = defaultdict(list)
    source_manifests: list[dict[str, Any]] = []

    for precedence, spec in enumerate(R1_SOURCES):
        source_dir = DATA_DIR / "monthly_updates" / spec["name"]
        candidate_path = source_dir / "candidates.json"
        # ``first_screen.json`` is the canonical packet; the parallel track
        # never reads or rewrites a model-specific progress packet.
        first_path = source_dir / "first_screen.json"
        candidates = load_json(candidate_path, None)
        first_packet = load_json(first_path, None)
        if not isinstance(candidates, dict) or not isinstance(first_packet, dict):
            raise RuntimeError(f"Incomplete immutable R1 source: {source_dir}")
        raw_results = _validated_r1_rows(candidates, first_packet)
        results = [
            item
            for item in raw_results
            if isinstance(item, dict) and str(item.get("exposure") or "") in allowed
        ]
        scope = [name for name in _source_scope(candidates, results) if name in allowed]
        scope_provenance = "explicit_searched_or_selected_exposures"
        if spec["name"] == "1900-01-01_2026-08-16_all-exposures_v4":
            # The legacy packet predates three current core names and still
            # searched retired Diet pills. Later all-history runs replace every
            # revised exposure; the current core is the conservative envelope.
            scope = sorted(current_core, key=str.casefold)
            scope_provenance = (
                "current_core_catalog_audit_envelope_for_legacy_229_exposure_packet; "
                "later_all_history_scope_replaces_revised_exposures"
            )
        article_by_pmid = {
            str(article.get("pmid") or ""): article
            for article in candidates.get("articles", [])
            if isinstance(article, dict) and str(article.get("pmid") or "")
        }
        if spec["coverage"] == "all_history_exposure_replacement":
            replacement = set(scope)
            for context_id in [
                context_id
                for context_id, record in selected.items()
                if str(record["result"].get("exposure") or "") in replacement
            ]:
                selected.pop(context_id, None)

        for item in results:
            context_id = str(item.get("context_id") or "")
            pmid = str(item.get("pmid") or context_id.split("|", 1)[0])
            if not context_id or pmid not in article_by_pmid:
                raise RuntimeError(
                    f"R1 result lacks matching article metadata in {spec['name']}: {context_id}"
                )
            decision = str(item.get("decision") or "").upper()
            if decision not in {"PASS", "FAIL"}:
                raise RuntimeError(f"Invalid R1 decision for {context_id}: {decision!r}")
            entry = {
                "source": spec["name"],
                "source_precedence": precedence,
                "coverage": spec["coverage"],
                "decision": decision,
                "reason": str(item.get("reason") or ""),
            }
            lineage[context_id].append(entry)
            selected[context_id] = {
                "result": dict(item),
                "source": spec["name"],
                "precedence": precedence,
            }
            selected_articles[context_id] = article_by_pmid[pmid]

        source_manifests.append(
            {
                "source": spec["name"],
                "precedence": precedence,
                "coverage": spec["coverage"],
                "scope_exposures": scope,
                "scope_exposure_count": len(scope),
                "scope_provenance": scope_provenance,
                "current_catalog_results": len(results),
                "candidate_sha256": file_digest(candidate_path),
                "first_screen_sha256": file_digest(first_path),
                "created_at": candidates.get("created_at"),
                "publication_date_start": candidates.get("publication_date_start"),
                "publication_date_end": candidates.get("publication_date_end"),
            }
        )

    conflicts: list[dict[str, Any]] = []
    for context_id, records in sorted(lineage.items()):
        decisions = sorted({record["decision"] for record in records})
        if len(decisions) < 2:
            continue
        winner = selected.get(context_id)
        conflicts.append(
            {
                "context_id": context_id,
                "source_decisions": records,
                "resolution_rule": (
                    "Use the highest-precedence applicable immutable generation; "
                    "all-history generations replace older searched exposure scope, "
                    "while the bacterial-alias delta overlays exact context IDs."
                ),
                "selected_source": winner["source"] if winner else None,
                "selected_decision": winner["result"].get("decision") if winner else None,
                "selected_reason": winner["result"].get("reason") if winner else None,
            }
        )
    covered_exposures = {
        exposure
        for source in source_manifests
        for exposure in source["scope_exposures"]
    }
    if covered_exposures != allowed:
        missing = sorted(allowed - covered_exposures, key=str.casefold)
        unexpected = sorted(covered_exposures - allowed, key=str.casefold)
        raise RuntimeError(
            "R1 source-scope union does not equal the current three-catalog union; "
            f"missing={missing}, unexpected={unexpected}"
        )

    pass_records = {
        context_id: record
        for context_id, record in selected.items()
        if record["result"].get("decision") == "PASS"
    }
    grouped_contexts: dict[str, list[dict[str, str]]] = defaultdict(list)
    article_versions: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for context_id, record in pass_records.items():
        result = record["result"]
        pmid = str(result.get("pmid") or context_id.split("|", 1)[0])
        grouped_contexts[pmid].append(
            {
                "exposure": str(result["exposure"]),
                "cancer": str(result.get("cancer") or "Digestive system cancer"),
                "outcome": str(result.get("outcome") or "Incidence"),
                "catalog_source": str(result.get("catalog_source") or "current"),
                "direct_search_context": bool(
                    result.get("direct_search_context", True)
                ),
                "reclassification_roles": result.get("reclassification_roles") or [],
                "approved_target_for_sources": result.get("approved_target_for_sources") or [],
                "classification_instruction": str(
                    result.get("classification_instruction") or ""
                ),
                "first_screen_reason": str(result.get("reason") or ""),
            }
        )
        article_versions[pmid].append((record["precedence"], selected_articles[context_id]))

    articles: list[dict[str, Any]] = []
    article_metadata_conflicts: list[dict[str, Any]] = []
    for pmid in sorted(grouped_contexts, key=lambda value: (int(value) if value.isdigit() else 10**20, value)):
        versions = sorted(article_versions[pmid], key=lambda pair: pair[0])
        article = dict(versions[-1][1])
        comparable = {
            stable_digest(
                {
                    "title": value.get("title") or "",
                    "abstract": value.get("abstract") or "",
                    "mesh": value.get("mesh") or [],
                }
            )
            for _, value in versions
        }
        if len(comparable) > 1:
            article_metadata_conflicts.append(
                {
                    "pmid": pmid,
                    "versions": len(versions),
                    "resolution": "highest-precedence source metadata",
                }
            )
        article["candidate_contexts"] = sorted(
            {stable_digest(item): item for item in grouped_contexts[pmid]}.values(),
            key=lambda item: (item["exposure"].casefold(), item["cancer"].casefold()),
        )
        articles.append(article)

    deterministic_created_at = max(
        str(item.get("created_at") or "") for item in source_manifests
    )
    candidate_packet = {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "generation": PROTOCOL_VERSION,
        "publication_date_start": None,
        "publication_date_end": PUBLICATION_DATE_END,
        "catalog_exposures": exposures,
        "catalog_exposure_count": len(exposures),
        "candidate_contexts": len(pass_records),
        "candidate_pmids": len(articles),
        "articles": articles,
    }
    pass_results: list[dict[str, Any]] = []
    selected_decisions: list[dict[str, Any]] = []
    for context_id, record in sorted(selected.items()):
        result = dict(record["result"])
        result["selected_source"] = record["source"]
        result["source_decision_lineage"] = lineage[context_id]
        selected_decisions.append(result)
        if result.get("decision") == "PASS":
            pass_results.append(result)
    selected_source_counts: dict[str, Counter[str]] = defaultdict(Counter)
    for item in selected_decisions:
        selected_source_counts[str(item["selected_source"])][
            str(item["decision"])
        ] += 1
    for source in source_manifests:
        counts = selected_source_counts[source["source"]]
        source["selected_contexts_after_precedence"] = int(
            counts["PASS"] + counts["FAIL"]
        )
        source["selected_pass_after_precedence"] = int(counts["PASS"])
        source["selected_fail_after_precedence"] = int(counts["FAIL"])
    disposition_counts: dict[str, dict[str, Any]] = {}
    selected_by_exposure: dict[str, Counter[str]] = defaultdict(Counter)
    for item in selected_decisions:
        selected_by_exposure[str(item["exposure"])][str(item["decision"])] += 1
    for exposure in exposures:
        counter = selected_by_exposure[exposure]
        passes = int(counter["PASS"])
        failures = int(counter["FAIL"])
        disposition_counts[exposure] = {
            "exposure": exposure,
            "selected_pass": passes,
            "selected_fail": failures,
            "selected_total": passes + failures,
            "disposition": (
                "no_candidate"
                if passes + failures == 0
                else "pass_and_fail"
                if passes and failures
                else "pass_only"
                if passes
                else "fail_only"
            ),
        }
    first_packet = {
        "schema_version": 2,
        "created_at": deterministic_created_at,
        "track": "chatgpt_r1_source_lineage",
        "model": "existing_chatgpt_r1_artifacts",
        "protocol_version": PROTOCOL_VERSION,
        "input_digest": stable_digest(
            {
                "sources": source_manifests,
                "selected": selected_decisions,
                "candidate_digest": stable_digest(candidate_packet),
            }
        ),
        "pass": len(pass_results),
        "fail": sum(item.get("decision") == "FAIL" for item in selected_decisions),
        "results": pass_results,
    }
    precedence_manifest = {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "protocol_version": PROTOCOL_VERSION,
        "catalog_files": [
            {"path": str(path.relative_to(REPO_ROOT)), "sha256": file_digest(path)}
            for path in CATALOG_PATHS
        ],
        "catalog_exposure_count": len(exposures),
        "sources": source_manifests,
        "selected_contexts": len(selected_decisions),
        "selected_pass": len(pass_results),
        "selected_fail": len(selected_decisions) - len(pass_results),
        "decision_conflict_count": len(conflicts),
        "decision_conflicts": conflicts,
        "article_metadata_conflicts": article_metadata_conflicts,
        "prepared_r1_queue": {
            "candidate_contexts": len(pass_records),
            "candidate_pmids": len(articles),
            "r1_pass_candidates_payload_sha256": stable_digest(candidate_packet),
            "r1_pass_packet_payload_sha256": stable_digest(first_packet),
            "reconstruction": (
                "The tracked pass candidates and pass packet are the complete Claude "
                "queue. The ignored full selected-decision overlay is reproducible from "
                "the ordered source hashes and precedence policy and is not required to "
                f"run or verify the {len(pass_records):,} PASS contexts."
            ),
        },
        "parallel_reviewer_transport": {
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "response_format_omitted": True,
            "reason": (
                "Cornell Bedrock Claude Opus 5 rejects Responses text.format; "
                "Chat Completions preserves provider compatibility."
            ),
        },
        "source_scope_union_exposures": len(covered_exposures),
        "source_scope_union_matches_current_catalogs": True,
        "exposure_disposition_summary": dict(
            Counter(item["disposition"] for item in disposition_counts.values())
        ),
        "exposure_dispositions": list(disposition_counts.values()),
        "lineage_policy": (
            "All-history packets replace prior contexts for searched exposure scope; "
            "the bacterial-alias delta overlays exact context IDs. Highest precedence "
            "wins any decision conflict."
        ),
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    save_json(output_dir / "r1_precedence_manifest.json", precedence_manifest)
    save_json(output_dir / "r1_selected_decisions.json", {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "results": selected_decisions,
    })
    save_json(output_dir / "r1_pass_candidates.json", candidate_packet)
    save_json(output_dir / "r1_pass_packet.json", first_packet)
    save_json(output_dir / "exposure_coverage.json", {
        "schema_version": 1,
        "created_at": deterministic_created_at,
        "catalog_exposures": len(exposures),
        "source_scope_union_matches_current_catalogs": True,
        "disposition_summary": precedence_manifest["exposure_disposition_summary"],
        "exposures": list(disposition_counts.values()),
    })
    # Never erase a surviving nonempty dispatch journal during a prepare/status
    # pass; the matching stage must first migrate it to unknown-billing records.
    if not (output_dir / "active_dispatch.json").exists():
        _write_active_dispatch(
            output_dir,
            stage="not_started",
            model="",
            units=[],
        )
    _write_cost_files(output_dir)
    write_outputs_and_state(output_dir, stopped_reason="prepared")
    return precedence_manifest


def _expected_contexts(candidates: dict[str, Any]) -> dict[str, dict[str, Any]]:
    expected: dict[str, dict[str, Any]] = {}
    for article in candidates.get("articles") or []:
        if not isinstance(article, dict):
            continue
        pmid = str(article.get("pmid") or "")
        for context in article.get("candidate_contexts") or []:
            if not isinstance(context, dict):
                continue
            exposure = str(context.get("exposure") or "")
            cancer = str(context.get("cancer") or "")
            context_id = f"{pmid}|{exposure}|{cancer}"
            if not pmid or not exposure or not cancer or context_id in expected:
                raise RuntimeError(f"Invalid prepared MetaGut context: {context_id!r}")
            expected[context_id] = {
                "context_id": context_id,
                "pmid": pmid,
                "pmcid": str(article.get("pmcid") or ""),
                "published_date": article.get("published_date") or "Unknown",
                "title": article.get("title") or "",
                "authors": article.get("authors") or [],
                "journal": article.get("journal") or "",
                "pubmed_url": article.get("pubmed_url") or "",
                "exposure": exposure,
                "cancer": cancer,
                "outcome": "Incidence",
                "catalog_source": context.get("catalog_source") or "current",
                "direct_search_context": bool(
                    context.get("direct_search_context", True)
                ),
                "reclassification_roles": context.get("reclassification_roles") or [],
                "approved_target_for_sources": context.get("approved_target_for_sources") or [],
                "classification_instruction": context.get("classification_instruction") or "",
                "first_screen_reason": context.get("first_screen_reason") or "",
            }
    return expected


def _validate_prepared_r1_queue(
    output_dir: Path,
    candidates: dict[str, Any],
    first_packet: dict[str, Any],
    expected: dict[str, dict[str, Any]],
) -> None:
    """Bind the runnable PASS queue to its compact tracked audit manifest."""
    manifest = load_json(output_dir / "r1_precedence_manifest.json", None)
    if not isinstance(manifest, dict):
        # Small synthetic unit-test packets may omit the production manifest.
        if output_dir.resolve() == OUTPUT_DIR.resolve():
            raise RuntimeError("Prepared MetaGut R1 precedence manifest is missing")
        return
    queue = manifest.get("prepared_r1_queue")
    if not isinstance(queue, dict):
        raise RuntimeError("Prepared MetaGut R1 queue binding is missing")
    if queue.get("r1_pass_candidates_payload_sha256") != stable_digest(candidates):
        raise RuntimeError("Prepared MetaGut R1 candidate queue digest mismatch")
    if queue.get("r1_pass_packet_payload_sha256") != stable_digest(first_packet):
        raise RuntimeError("Prepared MetaGut R1 PASS packet digest mismatch")
    result_ids = [
        str(item.get("context_id") or "")
        for item in first_packet.get("results", [])
        if isinstance(item, dict)
    ]
    if (
        len(result_ids) != len(set(result_ids))
        or set(result_ids) != set(expected)
        or int(first_packet.get("pass") or -1) != len(expected)
        or int(queue.get("candidate_contexts") or -1) != len(expected)
        or int(queue.get("candidate_pmids") or -1)
        != len(candidates.get("articles") or [])
    ):
        raise RuntimeError(
            "Prepared MetaGut R1 PASS packet and candidate contexts are not an exact set"
        )


def _r2_prompt(
    article_batch: list[dict[str, Any]],
    expected: dict[str, dict[str, Any]],
) -> str:
    """Return an R2 prompt whose article evidence is title/abstract/MeSH only."""
    compact: list[dict[str, Any]] = []
    for article in article_batch:
        pmid = str(article.get("pmid") or "")
        contexts = [
            {
                "context_id": context_id,
                "exposure": value["exposure"],
                "cancer": value["cancer"],
                "outcome": "Incidence",
                "reclassification_roles": value.get("reclassification_roles") or [],
                "approved_target_for_sources": value.get("approved_target_for_sources") or [],
                "classification_instruction": value.get("classification_instruction") or "",
            }
            for context_id, value in expected.items()
            if value["pmid"] == pmid
        ]
        if contexts:
            compact.append(
                {
                    "pmid": pmid,
                    "title": article.get("title") or "",
                    "abstract": str(article.get("abstract") or ""),
                    "mesh": article.get("mesh") or [],
                    "contexts": contexts,
                }
            )
    instructions = (
        monthly_evidence_update.SECOND_SCREEN_INSTRUCTIONS
        + monthly_evidence_update.RECLASSIFICATION_ROLE_INSTRUCTIONS
        + "\n\nPARALLEL R3 GATE OVERRIDE:\n"
        "After deterministic two-sided Wald completion, code routes to R3 only "
        "for Fair JBI or required quantitative evidence that remains missing or "
        "invalid. Exposure-classification ambiguity alone is not an R3 reason."
    )
    return instructions + "\n\nARTICLES:\n" + json.dumps(
        compact, ensure_ascii=False, separators=(",", ":")
    )


def _normalise_r2_payload(
    payload: dict[str, Any], expected: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    rows = screening_contract.exact_model_results(payload, expected)
    results: list[dict[str, Any]] = []
    for raw in rows:
        context_id = str(raw.get("context_id") or "")
        base = expected[context_id]
        title = str(base.get("title") or "")
        eligibility = str(raw.get("eligibility") or "").strip().upper()
        code = str(raw.get("exclusion_code") or "").strip().upper() or None
        model_mr = screening_contract.strict_bool(
            raw.get("is_mendelian_randomization"),
            "is_mendelian_randomization",
        )
        is_mr = bool(
            monthly_evidence_update.MENDELIAN_RANDOMIZATION_PATTERN.search(title)
        ) or model_mr
        genetic_focus = bool(
            monthly_evidence_update.GENETIC_FOCUS_TITLE_PATTERN.search(title)
        )
        benign_only = monthly_evidence_update.is_benign_digestive_adenoma_title(
            title
        )
        if is_mr or genetic_focus:
            eligibility = "EXCLUDE"
            code = "S2-GENETIC-FOCUS"
        elif benign_only:
            eligibility = "EXCLUDE"
            code = "S2-BENIGN-ONLY"
        if eligibility not in {"INCLUDE", "EXCLUDE"}:
            raise ValueError(f"Invalid eligibility for {context_id}: {eligibility!r}")
        if eligibility == "EXCLUDE" and code not in monthly_evidence_update.EXCLUSION_CODES:
            raise ValueError(f"Invalid exclusion code for {context_id}: {code!r}")

        reason = re.sub(r"\s+", " ", str(raw.get("reason") or "")).strip()
        if is_mr:
            reason = "Mendelian-randomization or other genetic-proxy evidence is excluded from nutritional-exposure screening."
        elif genetic_focus:
            reason = "The title identifies a genotype, gene-exposure, family-history, or hereditary-focus analysis."
        elif benign_only:
            reason = "The title identifies a nonmalignant digestive adenoma or adenomatous-polyp outcome without cancer or carcinoma."

        extraction: dict[str, Any] | None = None
        jbi: dict[str, Any] | None = None
        abstract_sufficient = False
        classification_ambiguous = False
        discarded = False
        discard_error = ""
        if eligibility == "EXCLUDE":
            reason = monthly_evidence_update.context_specific_exclusion_reason(
                reason, base["exposure"], base["cancer"]
            )
            if not reason:
                raise ValueError(f"Excluded context {context_id} lacks a reason")
        else:
            if not reason:
                raise ValueError(f"Included context {context_id} lacks a reason")
            abstract_sufficient = screening_contract.strict_bool(
                raw.get("abstract_sufficient_for_meta"),
                "abstract_sufficient_for_meta",
            )
            classification_ambiguous = screening_contract.strict_bool(
                raw.get("exposure_classification_ambiguous"),
                "exposure_classification_ambiguous",
            )
            try:
                extraction = monthly_evidence_update.normalize_effective_extraction(
                    raw.get("extraction") or {}
                )
            except ValueError as exc:
                discarded = True
                discard_error = safe_error(exc)
                extraction = monthly_evidence_update.discard_unsafe_quantitative_bundle(
                    raw.get("extraction")
                )
                abstract_sufficient = False
            jbi = monthly_evidence_update.normalise_jbi(raw.get("jbi"))

        wald_ci_added = False
        wald_p_added = False
        if eligibility == "INCLUDE" and isinstance(extraction, dict):
            holder = {"extraction": extraction}
            wald_ci_added = monthly_evidence_update.add_wald_confidence_interval(holder)
            wald_p_added = monthly_evidence_update.add_wald_p_value(holder)
            extraction["estimate_identity_digest"] = (
                screening_contract.estimate_identity_digest(extraction)
            )
            extraction["estimate_bundle_digest"] = (
                screening_contract.estimate_bundle_digest(extraction)
            )
        issues = (
            monthly_evidence_update.important_missing_fields(extraction)
            if eligibility == "INCLUDE"
            else []
        )
        result = {
            **base,
            "eligibility": eligibility,
            "exclusion_code": code if eligibility == "EXCLUDE" else None,
            "reason": reason,
            "is_mendelian_randomization": is_mr,
            "abstract_sufficient_for_meta": bool(
                abstract_sufficient or (wald_ci_added and not issues)
            ),
            "abstract_sufficient_before_wald": abstract_sufficient,
            "exposure_classification_ambiguous": classification_ambiguous,
            "wald_confidence_interval_added_after_second_screen": wald_ci_added,
            "wald_p_value_added_after_second_screen": wald_p_added,
            "missing_quantitative_fields": issues,
            "needs_full_text": False,
            "full_text_eligible": False,
            "extraction": extraction,
            "jbi": jbi,
        }
        if discarded:
            result["quantitative_bundle_discarded_after_validation"] = True
            result["quantitative_bundle_validation_error"] = discard_error
        results.append(apply_parallel_r3_gate(result))
    return sorted(results, key=lambda item: item["context_id"])


def r3_gate_reasons(item: dict[str, Any], *, historical: bool = False) -> list[str]:
    """Apply the requested post-Wald gate; ambiguity alone is not a reason."""
    if item.get("eligibility") != "INCLUDE":
        return []
    reasons: list[str] = []
    if (item.get("jbi") or {}).get("grade") == "Fair":
        reasons.append("JBI remains Fair after Claude R2")
    if historical:
        from scripts import monthly_evidence_update_pre_policy_20260905 as legacy
        issues = legacy.important_missing_fields(item.get("extraction"))
    else:
        issues = monthly_evidence_update.important_missing_fields(item.get("extraction"))
    if issues:
        reasons.append(
            "important quantitative evidence remains missing or invalid: "
            + ", ".join(issues)
        )
    return reasons


def apply_parallel_r3_gate(item: dict[str, Any]) -> dict[str, Any]:
    result = dict(item)
    original = bool(result.get("needs_full_text"))
    reasons = r3_gate_reasons(result)
    result["metagut_gate_before_parallel_policy"] = original
    result["parallel_r3_gate_reasons"] = reasons
    result["needs_full_text"] = bool(reasons)
    result["full_text_eligible"] = bool(reasons and result.get("pmcid"))
    result["wald_completed_before_parallel_r3_gate"] = True
    return result


def _canonical_parallel_r3_routes(
    rows: Iterable[dict[str, Any]], *, historical: bool = False,
) -> list[dict[str, Any]]:
    """Recompute the post-Wald science gate and fail closed on PMC identity."""
    routed: list[dict[str, Any]] = []
    for item in rows:
        result = dict(item)
        reasons = r3_gate_reasons(result, historical=historical)
        result["parallel_r3_gate_reasons"] = reasons
        result["needs_full_text"] = bool(reasons)
        result["full_text_eligible"] = False
        result.pop("r3_source_deferral_code", None)
        result.pop("r3_source_deferral_detail", None)
        if reasons:
            raw_pmcid = re.sub(r"\s+", "", str(result.get("pmcid") or ""))
            if not raw_pmcid:
                result["pmcid"] = ""
                result["r3_source_deferral_code"] = "MISSING_PMCID"
                result["r3_source_deferral_detail"] = (
                    "No PMCID was supplied for verified PMC full-text retrieval."
                )
            else:
                try:
                    result["pmcid"] = _normalise_pmcid(raw_pmcid)
                except ValueError:
                    result["pmcid_input"] = raw_pmcid
                    result["pmcid"] = ""
                    result["r3_source_deferral_code"] = "INVALID_PMCID"
                    result["r3_source_deferral_detail"] = (
                        "The supplied PMCID is malformed, so no verified PMC "
                        "full-text decision can be made."
                    )
                else:
                    result["full_text_eligible"] = True
        result["wald_completed_before_parallel_r3_gate"] = True
        routed.append(result)
    return sorted(routed, key=lambda row: str(row.get("context_id") or ""))


def _sealed_complete_r2_for_r3(
    output_dir: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Load one complete Claude packet and independently reproduce its R3 gate."""
    r1 = _load_required_json_object(
        output_dir / "r1_pass_packet.json", "R1 PASS packet"
    )
    r2 = _load_required_json_object(
        output_dir / "claude_r2_results.json", "Claude R2 final packet"
    )
    rows = [item for item in r2.get("results", []) if isinstance(item, dict)]
    context_ids = [str(item.get("context_id") or "") for item in rows]
    expected = int(r1.get("pass") or 0)
    if (
        r2.get("status") != "complete"
        or not expected
        or r2.get("source_first_input_digest") != r1.get("input_digest")
        or int(r2.get("expected_contexts") or 0) != expected
        or int(r2.get("completed_contexts") or 0) != expected
        or len(rows) != expected
        or any(not value for value in context_ids)
        or len(context_ids) != len(set(context_ids))
    ):
        raise RuntimeError(
            "Gemini R3 requires one sealed, complete, lineage-matched Claude R2 packet"
        )
    historical = not any((row.get("extraction") or {}).get("poolability_policy_version") for row in rows)
    routed = _canonical_parallel_r3_routes(rows, historical=historical)
    for source, canonical in zip(
        sorted(rows, key=lambda row: str(row.get("context_id") or "")), routed
    ):
        if source.get("wald_completed_before_parallel_r3_gate") is not True:
            raise RuntimeError(
                f"Claude R2 context lacks the post-Wald gate seal: {source.get('context_id')}"
            )
        if source.get("needs_full_text") is not canonical.get("needs_full_text"):
            raise RuntimeError(
                f"Claude R2 post-Wald gate is stale: {source.get('context_id')}"
            )
        if (source.get("parallel_r3_gate_reasons") or []) != canonical.get(
            "parallel_r3_gate_reasons"
        ):
            raise RuntimeError(
                f"Claude R2 post-Wald gate reasons are stale: {source.get('context_id')}"
            )
        # A malformed nonempty PMCID was truthy under the earlier route. Correct
        # that metadata defect into a decision-free deferral; never call Gemini.
        if not canonical.get("r3_source_deferral_code") and source.get(
            "full_text_eligible"
        ) is not canonical.get("full_text_eligible"):
            raise RuntimeError(
                f"Claude R2 PMC eligibility is stale: {source.get('context_id')}"
            )
    return r2, routed


def _r3_lineage(
    r2: dict[str, Any], routed: Iterable[dict[str, Any]]
) -> dict[str, Any]:
    gated_ids = sorted(
        str(item.get("context_id") or "")
        for item in routed
        if item.get("full_text_eligible")
    )
    lineage = {
        "r3_contract_version": R3_CONTRACT_VERSION,
        "source_claude_r2_results_digest": stable_digest(r2),
        "gated_context_ids": gated_ids,
        "gated_context_ids_digest": stable_digest(gated_ids),
    }
    if _SCREENING_PROFILE:
        lineage["screening_profile"] = _SCREENING_PROFILE.copy()
    return lineage


def _chunks(values: list[Any], size: int) -> Iterable[list[Any]]:
    if size < 1:
        raise ValueError("batch size must be positive")
    for offset in range(0, len(values), size):
        yield values[offset : offset + size]


def _work_unit_key(stage: str, context_ids: Iterable[str], source_sha256: str = "") -> str:
    contract = {
            "protocol": PROTOCOL_VERSION,
            "stage": stage,
            "context_ids": sorted(context_ids),
            "source_sha256": source_sha256,
        }
    if stage in _SCREENING_PROFILE:
        contract["screening_profile"] = _SCREENING_PROFILE[stage].copy()
    return stable_digest(contract)


def _authorized_credentials_file() -> Path:
    """Return the one local credential file authorized for this runner."""
    candidate = AUTHORIZED_CREDENTIAL_FILE
    try:
        metadata = candidate.lstat()
    except OSError as exc:
        raise RuntimeError("Authorized MetaGut credential file is not readable") from exc
    if stat.S_ISLNK(metadata.st_mode):
        raise RuntimeError("Authorized MetaGut credential file must not be a symlink")
    if not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError("Authorized MetaGut credential path is not a regular file")
    return candidate.absolute()


def _allowed_credential_values(
    credentials_file: Path | None = None,
    *,
    names: Iterable[str] = ALLOWED_CREDENTIAL_NAMES,
) -> dict[str, str]:
    """Read allowlisted local dotenv values without exporting them."""
    requested_names = frozenset(names)
    if not requested_names <= ALLOWED_CREDENTIAL_NAMES:
        raise RuntimeError("Credential loader requested a non-allowlisted name")
    # Monthly Actions explicitly supplies repository/environment credentials;
    # there is no local secret file on a fresh runner. Keep the standalone
    # historical review's file-only contract outside this authorized mode.
    if os.getenv("MONTHLY_AUTOMATION_REQUIRE_GATE", "").strip().lower() == "true":
        return {name: str(os.environ[name]).strip() for name in requested_names
                if str(os.environ.get(name) or "").strip()}
    credential_path = credentials_file or _authorized_credentials_file()
    open_flags = os.O_RDONLY
    if hasattr(os, "O_CLOEXEC"):
        open_flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(credential_path, open_flags)
    except OSError as exc:
        raise RuntimeError("Authorized credential file could not be opened safely") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise RuntimeError(
                "Authorized MetaGut credential path is not a regular file"
            )
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            descriptor = -1
            parsed = dotenv_values(stream=handle, interpolate=False)
        values = {
            name: str(parsed[name]).strip()
            for name in requested_names
            if parsed.get(name) is not None and str(parsed[name]).strip()
        }
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if "parsed" in locals():
            parsed.clear()
    return values


def _first_credential_value(
    values: dict[str, str], names: Iterable[str]
) -> str:
    for name in names:
        value = str(values.get(name) or "").strip()
        if value:
            return value
    return ""


def _validated_cornell_base_url(raw_value: str) -> str:
    value = str(raw_value or "").strip()
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError("Cornell gateway base URL is invalid") from exc
    if (
        parsed.scheme.casefold() != "https"
        or str(parsed.hostname or "").casefold() != CORNELL_GATEWAY_HOST
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or "?" in value
        or "#" in value
        or parsed.path not in CORNELL_GATEWAY_BASE_PATHS
    ):
        raise RuntimeError(
            "Cornell gateway base URL must use the approved HTTPS host and base path"
        )
    normalized_path = "/v1" if parsed.path.rstrip("/") == "/v1" else ""
    return f"https://{CORNELL_GATEWAY_HOST}{normalized_path}"


@contextlib.contextmanager
def _configured_local_entrez() -> Iterable[None]:
    """Scope PubMed/PMC credentials without copying dotenv values to os.environ."""
    values = _allowed_credential_values(names=NCBI_EMAIL_NAMES + NCBI_KEY_NAMES)
    email = _first_credential_value(values, NCBI_EMAIL_NAMES)
    requested_key = _first_credential_value(values, NCBI_KEY_NAMES)
    if not email:
        values.clear()
        raise RuntimeError("NCBI email is not configured in MetaGut/mykey.env")
    entrez = monthly_evidence_update.Entrez
    with monthly_evidence_update._ENTREZ_CONFIGURATION_LOCK:
        previous = (
            getattr(entrez, "email", None),
            getattr(entrez, "api_key", None),
            getattr(entrez, "tool", None),
            getattr(entrez, "max_tries", None),
        )
        rejected_digest = monthly_evidence_update._ENTREZ_REJECTED_KEY_DIGEST
        if (
            requested_key
            and rejected_digest
            and hashlib.sha256(requested_key.encode("utf-8")).hexdigest()
            == rejected_digest
        ):
            requested_key = ""
        if monthly_evidence_update.ncbi_resilience.is_throttled(requested_key):
            requested_key = ""
        entrez.email = email
        monthly_evidence_update.ncbi_resilience.configure_key(entrez, requested_key)
        entrez.tool = "MetaGut-Claude-Gemini-PMC"
        entrez.max_tries = 1
        monthly_evidence_update.NCBI_RATE_LIMITER.configure(
            keyed=bool(requested_key)
        )
        try:
            yield
        finally:
            entrez.email, previous_key, entrez.tool, entrez.max_tries = previous
            monthly_evidence_update.ncbi_resilience.configure_key(entrez, previous_key)
            monthly_evidence_update.NCBI_RATE_LIMITER.configure(
                keyed=bool(entrez.api_key)
            )
            values.clear()


def _configure_client() -> OpenAI:
    values = _allowed_credential_values(
        names=GATEWAY_KEY_NAMES + GATEWAY_BASE_URL_NAMES,
    )
    key = _first_credential_value(values, GATEWAY_KEY_NAMES)
    base_url = _first_credential_value(values, GATEWAY_BASE_URL_NAMES)
    if not key or not base_url:
        values.clear()
        raise RuntimeError(
            "Cornell gateway key/base URL are not configured in MetaGut/mykey.env"
        )
    try:
        return OpenAI(
            api_key=key,
            base_url=_validated_cornell_base_url(base_url),
            timeout=600,
        )
    finally:
        values.clear()


def _usage_dict(response: Any) -> dict[str, int]:
    usage = getattr(response, "usage", None)

    def value(name: str, default: Any = 0) -> Any:
        if isinstance(usage, dict):
            return usage.get(name, default)
        return getattr(usage, name, default)

    input_tokens = int(value("input_tokens", value("prompt_tokens", 0)) or 0)
    output_tokens = int(value("output_tokens", value("completion_tokens", 0)) or 0)
    input_details = value("input_tokens_details", value("prompt_tokens_details", {})) or {}
    output_details = value("output_tokens_details", value("completion_tokens_details", {})) or {}
    detail = lambda obj, name: obj.get(name, 0) if isinstance(obj, dict) else getattr(obj, name, 0)
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": int(detail(input_details, "cached_tokens") or 0),
        "output_tokens": output_tokens,
        "reasoning_tokens": int(detail(output_details, "reasoning_tokens") or 0),
    }


def _safe_headers(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    try:
        items = headers.items()
    except AttributeError:
        return {}
    return {
        str(key).casefold(): str(value)[:500]
        for key, value in items
        if str(key).casefold() in _SAFE_HEADER_NAMES
    }


def _validated_gateway_cost(headers: dict[str, str]) -> tuple[str | None, str]:
    raw = headers.get("x-litellm-response-cost")
    if raw in (None, ""):
        return None, "unavailable_header_absent"
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None, "unavailable_header_invalid"
    if not value.is_finite() or value < 0:
        return None, "unavailable_header_nonfinite_or_negative"
    return format(value, "f"), "validated_finite_nonnegative_gateway_header"


def _chat_completion_text(response: Any) -> str:
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""
    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", "") if message is not None else ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(item.get("text") or "")
            if isinstance(item, dict)
            else str(getattr(item, "text", "") or "")
            for item in content
        )
    return str(content or "")


def _r3_response_schema() -> dict[str, Any]:
    item_properties = {
        "context_id": {"type": "string"},
        "status": {
            "type": "string",
            "enum": ["INCLUDE_META", "ELIGIBLE_NOT_POOLABLE", "EXCLUDE"],
        },
        "exclusion_code": {
            "type": ["string", "null"],
            "enum": [None, *sorted(monthly_evidence_update.EXCLUSION_CODES)],
        },
        "reason": {"type": "string"},
        "reaffirms_r2_estimate": {"type": "boolean"},
        "r2_estimate_identity_digest": {"type": ["string", "null"]},
        "extraction": monthly_evidence_update._second_screen_extraction_schema(),
        "jbi": monthly_evidence_update._second_screen_jbi_schema(),
    }
    schema = {
        "type": "object",
        "properties": {
            "results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": item_properties,
                    "required": list(item_properties),
                    "additionalProperties": False,
                },
            }
        },
        "required": ["results"],
        "additionalProperties": False,
    }
    return {
        "type": "json_schema",
        "name": "metagut_claude_gemini_full_text",
        "strict": True,
        "schema": schema,
    }


def _response_schema(stage: str) -> dict[str, Any]:
    if stage == "claude_r2":
        return monthly_evidence_update.second_screen_response_schema()
    if stage == "gemini_r3":
        return _r3_response_schema()
    raise ValueError(f"Unknown parallel-review stage: {stage}")


def _load_required_json_object(path: Path, label: str) -> dict[str, Any]:
    if path.is_symlink():
        raise RuntimeError(f"{label} must not be a symlink: {path}")
    try:
        with path.open(encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{label} is unreadable: {path}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"{label} is not a JSON object: {path}")
    return value


def _verify_cached_raw_output(record: dict[str, Any]) -> str:
    output_text = record.get("output_text")
    if not isinstance(output_text, str) or not output_text:
        raise RuntimeError("Cached model response has no raw output text")
    expected_sha256 = str(record.get("output_sha256") or "")
    actual_sha256 = hashlib.sha256(output_text.encode("utf-8")).hexdigest()
    if expected_sha256 != actual_sha256:
        raise RuntimeError(
            "Cached raw output SHA-256 does not match its immutable receipt"
        )
    return output_text


def _gateway_receipt_from_cache(record: dict[str, Any]) -> dict[str, Any]:
    missing = [field for field in GATEWAY_RECEIPT_FIELDS if field not in record]
    if missing:
        raise RuntimeError(
            "Model response cache cannot reconstruct its gateway receipt; missing "
            + ",".join(missing)
        )
    receipt = {field: record[field] for field in GATEWAY_RECEIPT_FIELDS}
    if "request_parameters" in record:
        receipt["request_parameters"] = record["request_parameters"]
        receipt["reasoning_effort_reported"] = record.get("reasoning_effort_reported")
    return receipt


def _assert_no_live_gateway_writer(output_dir: Path) -> None:
    """Refuse cache/receipt migration while a dispatched call is still live.

    A gateway response is deliberately sealed cache-first and receipt-second.
    Observing those two atomic publications between writes is expected, but a
    second process must not interpret that transient state as crash recovery or
    rewrite the shared receipt ledger.  A dead/stale dispatch is intentionally
    allowed so the existing recovery path can reconcile its durable artifacts.
    """
    path = output_dir / "active_dispatch.json"
    if not path.exists():
        return
    state = _load_required_json_object(path, "Active dispatch journal")
    active = state.get("active_units", [])
    if not isinstance(active, list):
        raise RuntimeError("Active dispatch journal lacks an active_units list")
    active_count = state.get("active_count", len(active))
    if (
        isinstance(active_count, bool)
        or not isinstance(active_count, int)
        or active_count != len(active)
    ):
        raise RuntimeError(
            "Active dispatch journal active_count does not match active_units"
        )
    if active and _process_is_alive(state.get("process_id")):
        raise OperationalProblem(
            "A live parallel-review writer has active gateway dispatches; wait for "
            "that process to drain before cache/receipt reconciliation"
        )


def _reconcile_gateway_cache_receipt(
    output_dir: Path,
    cache_path: Path,
    record: dict[str, Any],
    *,
    allow_current_dispatch: bool = False,
) -> None:
    """Repair only provable cache-first crash boundaries.

    The raw response cache is durably published before its receipt.  Therefore an
    orphan cache can reconstruct the exact receipt, and a final cache status may
    safely advance a still-``received`` receipt.  Any other disagreement remains
    fail-closed.
    """
    if allow_current_dispatch:
        state = _load_required_json_object(
            output_dir / "active_dispatch.json", "Active dispatch journal"
        )
        exact_owned_units = [
            unit
            for unit in state.get("active_units", [])
            if (
                isinstance(unit, dict)
                and unit.get("work_unit_key")
                == record.get("dispatch_work_unit_key")
                and sorted(str(value) for value in unit.get("context_ids", []))
                == sorted(str(value) for value in record.get("context_ids", []))
            )
        ]
        current_process_owns_exact_dispatch = bool(
            state.get("process_id") == os.getpid()
            and state.get("stage") == record.get("stage")
            and state.get("model") == record.get("model_requested")
            and len(exact_owned_units) == 1
        )
        if not current_process_owns_exact_dispatch:
            _assert_no_live_gateway_writer(output_dir)
    else:
        _assert_no_live_gateway_writer(output_dir)
    _verify_cached_raw_output(record)
    cache_status = str(record.get("validation_status") or "")
    cache_accepted = record.get("scientific_result_accepted")
    if cache_status not in {"received", "valid", "invalid"}:
        raise RuntimeError(f"Model cache has unsupported status {cache_status!r}")
    if type(cache_accepted) is not bool:
        raise RuntimeError("Model cache acceptance is not boolean")
    if (cache_status == "valid") != cache_accepted:
        raise RuntimeError("Model cache status and acceptance disagree")
    reconstructed = _gateway_receipt_from_cache(record)
    receipts_path = output_dir / "gateway_receipts.json"
    with _WRITE_LOCK:
        packet = (
            _load_required_json_object(receipts_path, "Gateway receipt ledger")
            if receipts_path.exists()
            else {"schema_version": 1, "receipts": []}
        )
        matches = [
            item
            for item in packet.get("receipts", [])
            if isinstance(item, dict)
            and item.get("receipt_id") == record.get("receipt_id")
        ]
        if len(matches) > 1:
            raise RuntimeError(
                f"Model cache has duplicate gateway receipts: {cache_path}"
            )
        if not matches:
            _append_gateway_receipt(output_dir, reconstructed)
            _write_cost_files(output_dir)
            return
        receipt = matches[0]
        differing = [
            field
            for field in CACHE_RECEIPT_IDENTITY_FIELDS
            if record.get(field) != receipt.get(field)
        ]
        if differing:
            raise RuntimeError(
                f"Model cache/gateway receipt identity differs at {cache_path}: "
                + ",".join(differing)
            )
        receipt_status = str(receipt.get("validation_status") or "")
        receipt_accepted = receipt.get("scientific_result_accepted")
        if receipt_status == cache_status and receipt_accepted == cache_accepted:
            return
        if (
            receipt_status == "received"
            and receipt_accepted is False
            and cache_status in {"valid", "invalid"}
        ):
            _update_gateway_receipt_validation(
                output_dir,
                str(record["receipt_id"]),
                validation_status=cache_status,
                scientific_result_accepted=bool(cache_accepted),
                validation_error=str(record.get("validation_error") or ""),
            )
            _write_cost_files(output_dir)
            return
        raise RuntimeError(
            f"Model cache/gateway receipt status differs at {cache_path}"
        )


def _reconcile_all_gateway_cache_receipts(output_dir: Path) -> int:
    _assert_no_live_gateway_writer(output_dir)
    cache_root = output_dir / "model_response_cache"
    paths = sorted(cache_root.glob("*/*.json")) if cache_root.exists() else []
    receipts_path = output_dir / "gateway_receipts.json"
    packet = (
        _load_required_json_object(receipts_path, "Gateway receipt ledger")
        if receipts_path.exists()
        else {"schema_version": 1, "receipts": []}
    )
    raw_receipts = packet.get("receipts", [])
    if not isinstance(raw_receipts, list):
        raise RuntimeError("Gateway receipt ledger lacks a receipts list")
    receipts: dict[str, dict[str, Any]] = {}
    for item in raw_receipts:
        if not isinstance(item, dict):
            raise RuntimeError("Gateway receipt ledger contains a non-object row")
        receipt_id = str(item.get("receipt_id") or "")
        if not receipt_id or receipt_id in receipts:
            raise RuntimeError("Gateway receipt ledger has a missing or duplicate receipt_id")
        receipts[receipt_id] = item
    changed = False
    for path in paths:
        record = _load_required_json_object(path, "Model response cache")
        _verify_cached_raw_output(record)
        cache_status = str(record.get("validation_status") or "")
        cache_accepted = record.get("scientific_result_accepted")
        if (
            cache_status not in {"received", "valid", "invalid"}
            or type(cache_accepted) is not bool
            or (cache_status == "valid") != cache_accepted
        ):
            raise RuntimeError(f"Model cache status is invalid at {path}")
        reconstructed = _gateway_receipt_from_cache(record)
        receipt_id = str(record.get("receipt_id") or "")
        receipt = receipts.get(receipt_id)
        if receipt is None:
            receipts[receipt_id] = reconstructed
            changed = True
            continue
        differing = [
            field
            for field in CACHE_RECEIPT_IDENTITY_FIELDS
            if record.get(field) != receipt.get(field)
        ]
        if differing:
            raise RuntimeError(
                f"Model cache/gateway receipt identity differs at {path}: "
                + ",".join(differing)
            )
        receipt_status = str(receipt.get("validation_status") or "")
        receipt_accepted = receipt.get("scientific_result_accepted")
        if receipt_status == cache_status and receipt_accepted == cache_accepted:
            continue
        if (
            receipt_status == "received"
            and receipt_accepted is False
            and cache_status in {"valid", "invalid"}
        ):
            receipt["validation_status"] = cache_status
            receipt["scientific_result_accepted"] = bool(cache_accepted)
            receipt["validation_error"] = safe_error(
                str(record.get("validation_error") or "")
            )
            changed = True
            continue
        raise RuntimeError(f"Model cache/gateway receipt status differs at {path}")
    if changed:
        # Re-check immediately before the one shared-ledger mutation.  This
        # protects startup even if an older runner became active while caches
        # were being inspected; the strict audit remains unchanged.
        _assert_no_live_gateway_writer(output_dir)
        save_json(
            receipts_path,
            {
                "schema_version": 1,
                "updated_at": now(),
                "receipt_count": len(receipts),
                "receipts": sorted(
                    receipts.values(),
                    key=lambda item: (
                        str(item.get("received_at") or ""),
                        str(item.get("receipt_id") or ""),
                    ),
                ),
            },
        )
        _write_cost_files(output_dir)
    return len(paths)


def _gateway_prompt_contract(
    *,
    stage: str,
    model: str,
    system: str,
    prompt: str,
    schema: dict[str, Any],
    last_feedback: str,
) -> tuple[str, str]:
    correction = ""
    if last_feedback:
        correction = (
            "\n\nVALIDATION FEEDBACK FROM THE PREVIOUS RESPONSE:\n"
            + last_feedback
            + "\nCorrect every violation and return the complete result set."
        )
    contracted_prompt = (
        prompt
        + correction
        + "\n\nOUTPUT CONTRACT:\nReturn exactly one JSON object matching this JSON Schema. "
        "Include every required property, use null for unavailable values, and do not add prose.\n"
        + json.dumps(schema["schema"], ensure_ascii=False, separators=(",", ":"))
    )
    contract = {
            "stage": stage,
            "model": model,
            "api_style": "chat_completions",
            "system": system,
            "input": contracted_prompt,
            "schema": schema,
        }
    if screening_request_parameters(stage):
        contract["request_parameters"] = screening_request_parameters(stage)
    input_digest = stable_digest(contract)
    return contracted_prompt, input_digest


def _cache_matches_current_request(
    cache_path: Path,
    record: dict[str, Any],
    *,
    stage: str,
    model: str,
    base_unit_key: str,
    dispatch_work_unit_key: str,
    context_ids: list[str],
    exposure_weights: dict[str, int],
    input_digest: str,
) -> bool:
    attempt = record.get("attempt")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        return False
    expected_name = f"{base_unit_key}_{attempt:04d}.json"
    expected = {
        "stage": stage,
        "model_requested": model,
        "work_unit_key": base_unit_key,
        "dispatch_work_unit_key": dispatch_work_unit_key,
        "context_ids": sorted(context_ids),
        "exposure_weights": dict(
            sorted(exposure_weights.items(), key=lambda item: item[0].casefold())
        ),
        "input_digest": input_digest,
    }
    if screening_request_parameters(stage):
        expected["request_parameters"] = screening_request_parameters(stage)
    return cache_path.name == expected_name and all(
        record.get(field) == value for field, value in expected.items()
    )


def _accepted_cached_results(
    output_dir: Path,
    cache_path: Path,
    record: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return a valid cache only when its exact gateway receipt agrees."""
    if record.get("validation_status") != "valid":
        raise RuntimeError("Accepted-cache guard requires validation_status=valid")
    if record.get("scientific_result_accepted") is not True:
        raise RuntimeError(
            f"Valid model cache is not explicitly accepted: {cache_path}"
        )
    output_text = _verify_cached_raw_output(record)
    results = record.get("validated_results")
    if not isinstance(results, list):
        raise RuntimeError(f"Valid model cache lacks validated results: {cache_path}")
    expected_context_ids = sorted(
        str(value) for value in (record.get("context_ids") or [])
    )
    result_context_ids = sorted(
        str(item.get("context_id") or "")
        for item in results
        if isinstance(item, dict)
    )
    if (
        len(result_context_ids) != len(results)
        or not expected_context_ids
        or result_context_ids != expected_context_ids
    ):
        raise RuntimeError(
            f"Valid model cache has inconsistent context coverage: {cache_path}"
        )

    receipt_id = str(record.get("receipt_id") or "")
    if not receipt_id:
        raise RuntimeError(f"Valid model cache lacks receipt_id: {cache_path}")
    receipts_path = output_dir / "gateway_receipts.json"
    packet = _load_required_json_object(
        receipts_path, "Gateway receipt ledger"
    )
    matches = [
        item
        for item in packet.get("receipts", [])
        if isinstance(item, dict) and str(item.get("receipt_id") or "") == receipt_id
    ]
    if len(matches) != 1:
        raise RuntimeError(
            f"Valid model cache does not have one exact gateway receipt: {cache_path}"
        )
    receipt = matches[0]
    differing = [
        field
        for field in CACHE_RECEIPT_IDENTITY_FIELDS
        if record.get(field) != receipt.get(field)
    ]
    if differing:
        raise RuntimeError(
            "Valid model cache/gateway receipt identity differs for "
            + ",".join(differing)
        )
    if (
        receipt.get("validation_status") != "valid"
        or receipt.get("scientific_result_accepted") is not True
    ):
        raise RuntimeError(
            f"Valid model cache/gateway receipt acceptance differs: {cache_path}"
        )
    if str(receipt.get("output_sha256") or "") != hashlib.sha256(
        output_text.encode("utf-8")
    ).hexdigest():
        raise RuntimeError(
            f"Valid model cache/gateway receipt raw-output digest differs: {cache_path}"
        )
    return results


def audit_model_cache_acceptance(output_dir: Path) -> dict[str, Any]:
    """Fail closed unless every model cache and billed receipt agree exactly."""
    cache_root = output_dir / "model_response_cache"
    cache_paths = sorted(cache_root.glob("*/*.json")) if cache_root.exists() else []
    receipts_path = output_dir / "gateway_receipts.json"
    if not cache_paths and not receipts_path.exists():
        return {
            "cache_files": 0,
            "gateway_receipts": 0,
            "valid_accepted": 0,
            "invalid_or_received_unaccepted": 0,
            "consistent": True,
        }
    packet = _load_required_json_object(
        receipts_path, "Gateway receipt ledger"
    )
    raw_receipts = packet.get("receipts")
    if not isinstance(raw_receipts, list):
        raise RuntimeError("Gateway receipt ledger lacks a receipts list")
    receipts: dict[str, dict[str, Any]] = {}
    for item in raw_receipts:
        if not isinstance(item, dict):
            raise RuntimeError("Gateway receipt ledger contains a non-object row")
        receipt_id = str(item.get("receipt_id") or "")
        if not receipt_id or receipt_id in receipts:
            raise RuntimeError(
                "Gateway receipt ledger has a missing or duplicate receipt_id"
            )
        receipts[receipt_id] = item
    if packet.get("receipt_count", len(receipts)) != len(receipts):
        raise RuntimeError("Gateway receipt_count does not match its receipt list")

    seen: set[str] = set()
    valid_accepted = 0
    unaccepted = 0
    for path in cache_paths:
        record = _load_required_json_object(path, "Model response cache")
        receipt_id = str(record.get("receipt_id") or "")
        receipt = receipts.get(receipt_id)
        if receipt is None or receipt_id in seen:
            raise RuntimeError(
                f"Model cache has no unique matching gateway receipt: {path}"
            )
        seen.add(receipt_id)
        differing = [
            field
            for field in CACHE_RECEIPT_IDENTITY_FIELDS
            if record.get(field) != receipt.get(field)
        ]
        if differing:
            raise RuntimeError(
                f"Model cache/gateway receipt identity differs at {path}: "
                + ",".join(differing)
            )
        status = str(record.get("validation_status") or "")
        accepted = record.get("scientific_result_accepted")
        if type(accepted) is not bool or type(
            receipt.get("scientific_result_accepted")
        ) is not bool:
            raise RuntimeError(
                f"Model cache/gateway acceptance is not boolean: {path}"
            )
        if (
            receipt.get("validation_status") != status
            or receipt.get("scientific_result_accepted") != accepted
        ):
            raise RuntimeError(
                f"Model cache/gateway receipt acceptance differs: {path}"
            )
        _verify_cached_raw_output(record)
        if status == "valid":
            if accepted is not True:
                raise RuntimeError(f"Valid model cache is not accepted: {path}")
            expected_model = (
                CLAUDE_R2_MODEL
                if record.get("stage") == "claude_r2"
                else GEMINI_R3_MODEL
                if record.get("stage") == "gemini_r3"
                else None
            )
            if (
                expected_model is None
                or record.get("model_requested") != expected_model
                or not gateway_model_matches(str(record.get("stage")), expected_model, record.get("model_reported"))
            ):
                raise RuntimeError(
                    f"Valid model cache lacks the exact approved provider model: {path}"
                )
            results = record.get("validated_results")
            if not isinstance(results, list):
                raise RuntimeError(f"Valid model cache lacks results: {path}")
            result_context_ids = sorted(
                str(item.get("context_id") or "")
                for item in results
                if isinstance(item, dict)
            )
            if (
                len(result_context_ids) != len(results)
                or result_context_ids
                != sorted(str(value) for value in record.get("context_ids") or [])
            ):
                raise RuntimeError(
                    f"Valid model cache has inconsistent context coverage: {path}"
                )
            valid_accepted += 1
        elif status in {"received", "invalid"}:
            if accepted is not False:
                raise RuntimeError(
                    f"Unaccepted model cache lacks an exact false flag: {path}"
                )
            unaccepted += 1
        else:
            raise RuntimeError(f"Model cache has unsupported status {status!r}: {path}")
    unmatched = sorted(set(receipts) - seen)
    if unmatched:
        raise RuntimeError(
            "Gateway receipt ledger has receipt(s) without model cache: "
            + ", ".join(unmatched[:10])
        )
    return {
        "cache_files": len(cache_paths),
        "gateway_receipts": len(receipts),
        "valid_accepted": valid_accepted,
        "invalid_or_received_unaccepted": unaccepted,
        "consistent": True,
    }


def _record_unknown_gateway_attempt(
    output_dir: Path,
    *,
    stage: str,
    model: str,
    work_unit_key: str,
    dispatch_work_unit_key: str,
    attempt: int,
    requested_at: str,
    context_ids: list[str],
    exposure_weights: dict[str, int],
    input_digest: str,
    error: BaseException,
) -> None:
    """Retain an attempted call whose provider response/billing is unknowable."""
    receipt = {
        "schema_version": 1,
        "receipt_id": stable_digest(
            {
                "kind": "gateway_call_failed_unknown_billing",
                "work_unit_key": work_unit_key,
                "attempt": attempt,
                "requested_at": requested_at,
                "input_digest": input_digest,
            }
        ),
        "recorded_at": now(),
        "stage": stage,
        "model_requested": model,
        "work_unit_key": work_unit_key,
        "dispatch_work_unit_key": dispatch_work_unit_key,
        "attempt": attempt,
        "context_ids": sorted(context_ids),
        "exposure_weights": dict(
            sorted(exposure_weights.items(), key=lambda item: item[0].casefold())
        ),
        "input_digest": input_digest,
        "usage": {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
        },
        "token_provenance": "unknown_after_gateway_exception",
        "response_cost_usd": None,
        "cost_header_status": "unknown_after_gateway_exception",
        "cost_provenance": "unknown_no_local_estimate",
        "billing_status": "unknown_after_gateway_exception",
        "scientific_disposition_created": False,
        "error": safe_error(error),
    }
    if screening_request_parameters(stage):
        receipt["request_parameters"] = screening_request_parameters(stage)
    with _WRITE_LOCK:
        _append_unknown_billing_receipt(output_dir, receipt)
        _write_cost_files(output_dir)


def _call_gateway_json(
    client: OpenAI,
    *,
    output_dir: Path,
    stage: str,
    model: str,
    system: str,
    prompt: str,
    context_ids: list[str],
    exposure_weights: dict[str, int],
    validator: Callable[[dict[str, Any]], list[dict[str, Any]]],
    source_sha256: str = "",
) -> list[dict[str, Any]]:
    """Call Cornell Chat Completions with local strict JSON validation.

    Claude Opus 5 on Cornell Bedrock rejects the Responses ``text.format``
    field.  Both reviewer models therefore receive the schema in the prompt;
    ``response_format`` is intentionally omitted and the existing strict local
    validators remain authoritative.
    """
    parameters = screening_request_parameters(stage)
    if parameters and model != _SCREENING_PROFILE[stage]["model"]:
        raise RuntimeError("Comparison request model differs from the campaign profile")
    request_options = (
        {"reasoning_effort": parameters["reasoning_effort"],
         "extra_body": {"drop_params": False}}
        if parameters else {}
    )
    schema = _response_schema(stage)
    base_unit_key = _work_unit_key(stage, context_ids, source_sha256)
    dispatch_work_unit_key = _work_unit_key(stage, context_ids)
    response_dir = output_dir / "model_response_cache" / stage
    response_dir.mkdir(parents=True, exist_ok=True)
    existing_paths = sorted(response_dir.glob(f"{base_unit_key}_*.json"))
    last_feedback = ""
    for path in existing_paths:
        cached = _load_required_json_object(path, "Model response cache")
        # The rolling queue journals this exact unit before entering the
        # worker. Permit only that same process/unit to inspect its own durable
        # cache. All external/live-writer reconciliation remains fail-closed.
        _reconcile_gateway_cache_receipt(
            output_dir,
            path,
            cached,
            allow_current_dispatch=True,
        )
        _contracted_prompt, expected_input_digest = _gateway_prompt_contract(
            stage=stage,
            model=model,
            system=system,
            prompt=prompt,
            schema=schema,
            last_feedback=last_feedback,
        )
        if not _cache_matches_current_request(
            path,
            cached,
            stage=stage,
            model=model,
            base_unit_key=base_unit_key,
            dispatch_work_unit_key=dispatch_work_unit_key,
            context_ids=context_ids,
            exposure_weights=exposure_weights,
            input_digest=expected_input_digest,
        ):
            continue
        if cached.get("validation_status") == "valid":
            if not gateway_model_matches(stage, model, cached.get("model_reported")):
                raise RuntimeError(
                    f"Accepted cache reported the wrong provider model: {path}"
                )
            accepted = _accepted_cached_results(output_dir, path, cached)
            try:
                payload = monthly_evidence_update.json_from_model_text(
                    _verify_cached_raw_output(cached)
                )
                reproduced = validator(payload)
                if stable_digest(reproduced) != stable_digest(accepted):
                    raise ValueError(
                        "validated results differ from the current deterministic validator"
                    )
            except Exception as exc:
                cached["validation_status"] = "invalid"
                cached["validation_error"] = safe_error(exc)
                cached["scientific_result_accepted"] = False
                with _WRITE_LOCK:
                    save_json(path, cached)
                    _update_gateway_receipt_validation(
                        output_dir,
                        str(cached["receipt_id"]),
                        validation_status="invalid",
                        scientific_result_accepted=False,
                        validation_error=safe_error(exc),
                    )
                    _write_cost_files(output_dir)
                last_feedback = safe_error(exc)
                continue
            return reproduced
        if cached.get("validation_status") == "received":
            try:
                if not gateway_model_matches(stage, model, cached.get("model_reported")):
                    raise ValueError(
                        f"gateway reported {cached.get('model_reported')!r}; expected {model!r}"
                    )
                payload = monthly_evidence_update.json_from_model_text(
                    _verify_cached_raw_output(cached)
                )
                results = validator(payload)
            except Exception as exc:
                cached["validation_status"] = "invalid"
                cached["validation_error"] = safe_error(exc)
                cached["scientific_result_accepted"] = False
                with _WRITE_LOCK:
                    save_json(path, cached)
                    if cached.get("receipt_id"):
                        _update_gateway_receipt_validation(
                            output_dir,
                            str(cached["receipt_id"]),
                            validation_status="invalid",
                            scientific_result_accepted=False,
                            validation_error=safe_error(exc),
                        )
                        _write_cost_files(output_dir)
                last_feedback = safe_error(exc)
            else:
                cached["validation_status"] = "valid"
                cached["validation_error"] = ""
                cached["scientific_result_accepted"] = True
                cached["validated_results"] = results
                with _WRITE_LOCK:
                    save_json(path, cached)
                    if cached.get("receipt_id"):
                        _update_gateway_receipt_validation(
                            output_dir,
                            str(cached["receipt_id"]),
                            validation_status="valid",
                            scientific_result_accepted=True,
                        )
                        _write_cost_files(output_dir)
                return results
        elif cached.get("validation_status") == "invalid":
            last_feedback = str(cached.get("validation_error") or "")

    for _repair in range(2):
        attempt = len(list(response_dir.glob(f"{base_unit_key}_*.json"))) + 1
        contracted_prompt, input_digest = _gateway_prompt_contract(
            stage=stage,
            model=model,
            system=system,
            prompt=prompt,
            schema=schema,
            last_feedback=last_feedback,
        )
        requested_at = now()
        headers: dict[str, str] = {}
        try:
            completions = client.chat.completions
            raw_api = getattr(completions, "with_raw_response", None)
            if raw_api is not None:
                raw_response = raw_api.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": contracted_prompt},
                    ],
                    max_tokens=32768 if stage == "claude_r2" else 65536,
                    **request_options,
                )
                headers = _safe_headers(getattr(raw_response, "headers", None))
                response = raw_response.parse()
            else:  # pragma: no cover - compatibility with older OpenAI clients
                response = completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": contracted_prompt},
                    ],
                    max_tokens=32768 if stage == "claude_r2" else 65536,
                    **request_options,
                )
        except Exception as exc:
            if _is_gateway_budget_exhausted(exc):
                # The Cornell gateway explicitly rejected this request at its
                # hard key budget before returning any model response.  It has
                # no response cache or ordinary/unknown-billing receipt and is
                # a restartable infrastructure deferral, not a model failure.
                raise InfrastructureBudgetExhausted(
                    f"{stage} gateway budget exhausted before model execution: "
                    f"{safe_error(exc)}"
                ) from exc
            _record_unknown_gateway_attempt(
                output_dir,
                stage=stage,
                model=model,
                work_unit_key=base_unit_key,
                dispatch_work_unit_key=dispatch_work_unit_key,
                attempt=attempt,
                requested_at=requested_at,
                context_ids=context_ids,
                exposure_weights=exposure_weights,
                input_digest=input_digest,
                error=exc,
            )
            raise OperationalProblem(f"{stage} gateway call failed: {safe_error(exc)}") from exc

        try:
            output_text = _chat_completion_text(response)
            usage = _usage_dict(response)
            cost_value, cost_header_status = _validated_gateway_cost(headers)
        except Exception as exc:
            _record_unknown_gateway_attempt(
                output_dir,
                stage=stage,
                model=model,
                work_unit_key=base_unit_key,
                dispatch_work_unit_key=dispatch_work_unit_key,
                attempt=attempt,
                requested_at=requested_at,
                context_ids=context_ids,
                exposure_weights=exposure_weights,
                input_digest=input_digest,
                error=exc,
            )
            raise OperationalProblem(
                f"{stage} response could not be durably interpreted: {safe_error(exc)}"
            ) from exc
        receipt = {
            "schema_version": 1,
            "receipt_id": stable_digest(
                {"unit": base_unit_key, "attempt": attempt, "input": input_digest}
            ),
            "requested_at": requested_at,
            "received_at": now(),
            "stage": stage,
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "response_format_omitted": True,
            "model_requested": model,
            "model_reported": str(getattr(response, "model", "") or ""),
            "work_unit_key": base_unit_key,
            "dispatch_work_unit_key": dispatch_work_unit_key,
            "attempt": attempt,
            "context_ids": sorted(context_ids),
            "exposure_weights": dict(sorted(exposure_weights.items(), key=lambda item: item[0].casefold())),
            "input_digest": input_digest,
            "request_id": str(getattr(response, "_request_id", "") or headers.get("x-request-id") or ""),
            "usage": usage,
            "token_provenance": (
                "provider_reported_via_cornell_gateway_response_usage"
                if sum(usage.values())
                else "unavailable"
            ),
            "response_cost_usd": str(cost_value) if cost_value not in (None, "") else None,
            "cost_header_status": cost_header_status,
            "cost_provenance": (
                "cornell_gateway_x-litellm-response-cost"
                if cost_value not in (None, "")
                else "unavailable_no_local_estimate"
            ),
            "validation_status": "received",
            "scientific_result_accepted": False,
            "validation_error": "",
            "safe_gateway_headers": headers,
            "output_sha256": hashlib.sha256(output_text.encode("utf-8")).hexdigest(),
        }
        if parameters:
            receipt["request_parameters"] = parameters
            receipt["reasoning_effort_reported"] = getattr(response, "reasoning_effort", None)
        cache_path = response_dir / f"{base_unit_key}_{attempt:04d}.json"
        record = {
            **receipt,
            "validation_status": "received",
            "validation_error": "",
            "output_text": output_text,
        }
        try:
            with _WRITE_LOCK:
                save_json(cache_path, record)
                _append_gateway_receipt(output_dir, receipt)
                _write_cost_files(output_dir)
        except Exception as exc:
            if not cache_path.exists():
                _record_unknown_gateway_attempt(
                    output_dir,
                    stage=stage,
                    model=model,
                    work_unit_key=base_unit_key,
                    dispatch_work_unit_key=dispatch_work_unit_key,
                    attempt=attempt,
                    requested_at=requested_at,
                    context_ids=context_ids,
                    exposure_weights=exposure_weights,
                    input_digest=input_digest,
                    error=exc,
                )
            raise OperationalProblem(
                f"{stage} response receipt could not be sealed: {safe_error(exc)}"
            ) from exc
        try:
            if not gateway_model_matches(stage, model, receipt["model_reported"]):
                raise ValueError(
                    f"gateway reported {receipt['model_reported']!r}; expected {model!r}"
                )
            if (parameters and receipt.get("reasoning_effort_reported") is not None
                    and receipt["reasoning_effort_reported"] != parameters["reasoning_effort"]):
                raise ValueError("Gateway reported reasoning effort differs from the campaign profile")
            payload = monthly_evidence_update.json_from_model_text(output_text)
            results = validator(payload)
        except Exception as exc:
            record["validation_status"] = "invalid"
            record["validation_error"] = safe_error(exc)
            record["scientific_result_accepted"] = False
            with _WRITE_LOCK:
                save_json(cache_path, record)
                _update_gateway_receipt_validation(
                    output_dir,
                    str(receipt["receipt_id"]),
                    validation_status="invalid",
                    scientific_result_accepted=False,
                    validation_error=safe_error(exc),
                )
                _write_cost_files(output_dir)
            last_feedback = safe_error(exc)
            continue
        record["validation_status"] = "valid"
        record["validation_error"] = ""
        record["scientific_result_accepted"] = True
        record["validated_results"] = results
        with _WRITE_LOCK:
            save_json(cache_path, record)
            _update_gateway_receipt_validation(
                output_dir,
                str(receipt["receipt_id"]),
                validation_status="valid",
                scientific_result_accepted=True,
            )
            _write_cost_files(output_dir)
        return results
    raise OperationalProblem(
        f"{stage} response failed strict validation twice: {last_feedback}"
    )


def _append_gateway_receipt(output_dir: Path, receipt: dict[str, Any]) -> None:
    path = output_dir / "gateway_receipts.json"
    packet = (
        _load_required_json_object(path, "Gateway receipt ledger")
        if path.exists()
        else {}
    )
    receipts = {
        str(item.get("receipt_id")): item
        for item in packet.get("receipts", [])
        if isinstance(item, dict) and item.get("receipt_id")
    }
    receipts[str(receipt["receipt_id"])] = receipt
    save_json(
        path,
        {
            "schema_version": 1,
            "updated_at": now(),
            "receipt_count": len(receipts),
            "receipts": sorted(receipts.values(), key=lambda item: (item["received_at"], item["receipt_id"])),
        },
    )


def _update_gateway_receipt_validation(
    output_dir: Path,
    receipt_id: str,
    *,
    validation_status: str,
    scientific_result_accepted: bool,
    validation_error: str = "",
) -> None:
    """Annotate one billed attempt without ever dropping its cost receipt."""
    path = output_dir / "gateway_receipts.json"
    packet = _load_required_json_object(path, "Gateway receipt ledger")
    changed = False
    for receipt in packet.get("receipts", []):
        if not isinstance(receipt, dict) or receipt.get("receipt_id") != receipt_id:
            continue
        receipt["validation_status"] = validation_status
        receipt["scientific_result_accepted"] = scientific_result_accepted
        receipt["validation_error"] = (
            safe_error(validation_error) if validation_error else ""
        )
        changed = True
        break
    if not changed:
        raise RuntimeError(f"Gateway receipt disappeared before validation: {receipt_id}")
    packet["updated_at"] = now()
    save_json(path, packet)


def _record_problem(
    output_dir: Path,
    *,
    stage: str,
    model: str,
    work_unit_key: str,
    context_ids: list[str],
    error: BaseException | str,
    failure_type: str = "model_or_validation_failure",
    billing_status: str = "known_from_completed_or_failed_local_call",
    disposition: str = "unresolved_operational_problem_not_exclusion",
) -> None:
    with _WRITE_LOCK:
        path = output_dir / "screening_problem_ledger.json"
        packet = load_json(path, {})
        unresolved = {
            str(item.get("work_unit_key")): item
            for item in packet.get("unresolved", [])
            if isinstance(item, dict) and item.get("work_unit_key")
        }
        previous = unresolved.get(work_unit_key) or {}
        record = {
            "work_unit_key": work_unit_key,
            "stage": stage,
            "model": model,
            "context_ids": sorted(context_ids),
            "pmids": sorted({value.split("|", 1)[0] for value in context_ids}),
            "exposures": sorted({value.split("|", 2)[1] for value in context_ids}, key=str.casefold),
            "attempts": int(previous.get("attempts") or 0) + 1,
            "first_recorded_at": previous.get("first_recorded_at") or now(),
            "last_recorded_at": now(),
            "error": safe_error(error),
            "failure_type": failure_type,
            "billing_status": billing_status,
            "disposition": disposition,
        }
        unresolved[work_unit_key] = record
        events = [item for item in packet.get("events", []) if isinstance(item, dict)]
        events.append({"event": "unresolved", "at": now(), **record})
        updated_packet = dict(packet)
        updated_packet.update(
            {
                "schema_version": max(int(packet.get("schema_version") or 1), 1),
                "updated_at": now(),
                "unresolved_count": len(unresolved),
                "unresolved": sorted(
                    unresolved.values(), key=lambda item: item["work_unit_key"]
                ),
                "events": events,
            }
        )
        save_json(
            path,
            updated_packet,
        )


def _problem_billing_status(output_dir: Path, work_unit_key: str) -> str:
    def matches(path: Path) -> list[dict[str, Any]]:
        return [
            item
            for item in load_json(path, {}).get("receipts", [])
            if isinstance(item, dict)
            and work_unit_key
            in {
                str(item.get("work_unit_key") or ""),
                str(item.get("dispatch_work_unit_key") or ""),
            }
        ]

    unknown = matches(output_dir / "unknown_billing_receipts.json")
    if unknown:
        statuses = sorted(
            {str(item.get("billing_status") or "unknown") for item in unknown}
        )
        return ",".join(statuses)
    if matches(output_dir / "gateway_receipts.json"):
        return "known_from_durable_gateway_receipt"
    return "no_gateway_receipt_source_or_predispatch_failure"


def _problem_classification(
    output_dir: Path,
    work_unit_key: str,
    error: BaseException | str,
) -> dict[str, str]:
    """Classify infrastructure rejections separately from model validation."""
    if isinstance(error, InfrastructureBudgetExhausted) or _is_gateway_budget_exhausted(
        error
    ):
        durable_status = _problem_billing_status(output_dir, work_unit_key)
        if durable_status == "no_gateway_receipt_source_or_predispatch_failure":
            billing_status = (
                "not_billed_rejected_pre_response_budget_exhausted_no_gateway_receipt"
            )
        else:
            # This branch is deliberately conservative if a future transport
            # supplies a durable receipt despite returning the budget error.
            billing_status = durable_status
        return {
            "failure_type": "infrastructure_budget_exhausted",
            "billing_status": billing_status,
            "disposition": (
                "restartable_infrastructure_deferral_not_scientific_exclusion"
            ),
        }
    if isinstance(error, SourceVerificationProblem):
        return {
            "failure_type": "source_verification_failure",
            "billing_status": _problem_billing_status(output_dir, work_unit_key),
            "disposition": "decision_free_source_deferral_not_exclusion",
        }
    return {
        "failure_type": "model_or_validation_failure",
        "billing_status": _problem_billing_status(output_dir, work_unit_key),
        "disposition": "unresolved_operational_problem_not_exclusion",
    }


def migrate_source_verification_failures(
    output_dir: Path = OUTPUT_DIR,
) -> dict[str, int]:
    """Correct legacy generic labels for unmistakable pre-model PMC failures."""
    _assert_no_live_gateway_writer(output_dir)
    path = output_dir / "screening_problem_ledger.json"
    packet = _load_required_json_object(path, "Screening problem ledger")
    prefixes = (
        "No verified official full text for ",
        "Completed R3 source artifacts are missing for ",
        "Completed R3 source proof no longer matches raw artifacts for ",
    )
    migrated_unresolved = 0
    migrated_events = 0

    def migrate(item: dict[str, Any], *, unresolved: bool) -> None:
        nonlocal migrated_unresolved, migrated_events
        if item.get("stage") != "gemini_r3" or not str(
            item.get("error") or ""
        ).startswith(prefixes):
            return
        item["failure_type"] = "source_verification_failure"
        # The source loader runs before gateway dispatch. Preserve a prior
        # receipt-free classification even if a later retry for the same
        # deterministic key eventually creates a normal model receipt.
        if item.get("billing_status") in (None, "", "no_gateway_receipt_source_or_predispatch_failure"):
            item["billing_status"] = "no_gateway_receipt_source_or_predispatch_failure"
        item["disposition"] = "decision_free_source_deferral_not_exclusion"
        if unresolved:
            migrated_unresolved += 1
        else:
            migrated_events += 1

    unresolved_rows = [
        item for item in packet.get("unresolved", []) if isinstance(item, dict)
    ]
    event_rows = [item for item in packet.get("events", []) if isinstance(item, dict)]
    for item in unresolved_rows:
        migrate(item, unresolved=True)
    for item in event_rows:
        migrate(item, unresolved=False)
    packet["updated_at"] = now()
    packet["unresolved"] = unresolved_rows
    packet["events"] = event_rows
    packet["source_failure_classification_migration"] = {
        "migrated_at": now(),
        "migrated_unresolved_units": migrated_unresolved,
        "migrated_historical_events": migrated_events,
    }
    save_json(path, packet)
    return {
        "migrated_unresolved_units": migrated_unresolved,
        "migrated_historical_events": migrated_events,
    }


def _initialize_first_r3_problem_ledger(output_dir: Path, r2: dict[str, Any]) -> None:
    """Initialize a clean first R3; never erase evidence of a lost ledger."""
    path = output_dir / "screening_problem_ledger.json"
    if path.exists():
        packet = _load_required_json_object(path, "Screening problem ledger")
        if (not isinstance(packet.get("unresolved"), list)
                or not isinstance(packet.get("events"), list)
                or any(not isinstance(row, dict) for row in [*packet["unresolved"], *packet["events"]])
                or ("unresolved_count" in packet and
                    (type(packet["unresolved_count"]) is not int
                     or packet["unresolved_count"] != len(packet["unresolved"])))):
            raise RuntimeError("Existing screening problem ledger is malformed; refusing initialization")
        return
    evidence = []
    for name in ("gemini_r3_progress.json", "gemini_r3_results.json", "r3_source_manifest.json",
                 "r3_poolability_route_migration.json", "screening_problem_ledger.json.tmp",
                 "r2_restart_checkpoint.json"):
        if (output_dir / name).exists():
            evidence.append(name)
    if (output_dir / "model_response_cache/gemini_r3").exists():
        evidence.append("model_response_cache/gemini_r3")
    for name in ("gateway_receipts.json", "unknown_billing_receipts.json"):
        if not (output_dir / name).exists():
            continue
        packet = _load_required_json_object(output_dir / name, "Gateway billing history")
        receipts = packet.get("receipts")
        if not isinstance(receipts, list) or any(not isinstance(row, dict) for row in receipts):
            raise RuntimeError("Billing history is malformed; cannot establish a clean first R3")
        if any(row.get("stage") == "gemini_r3" for row in receipts) or (
                name == "unknown_billing_receipts.json" and receipts):
            evidence.append(name)
    for name in ("claude_r2_errors.json", "gemini_r3_errors.json"):
        if not (output_dir / name).exists():
            continue
        packet = _load_required_json_object(output_dir / name, "Screening error history")
        if (not isinstance(packet.get("unresolved", []), list)
                or type(packet.get("unresolved_count", 0)) is not int):
            raise RuntimeError("Error history is malformed; cannot establish a clean first R3")
        if packet.get("unresolved") or packet.get("unresolved_count") or packet.get("events"):
            evidence.append(name)
    for name in ("active_dispatch.json", "run_state.json", "gemini_r3_exclusions.json"):
        if not (output_dir / name).exists():
            continue
        packet = _load_required_json_object(output_dir / name, "Parallel-review history")
        if (packet.get("stage") == "gemini_r3" or packet.get("recovery_history")
                or packet.get("gemini_r3_completed_contexts") or packet.get("gemini_r3_exclusions")
                or packet.get("unresolved_operational_problems")
                or (name == "gemini_r3_exclusions.json" and packet.get("exclusions"))):
            evidence.append(name)
    if evidence:
        raise RuntimeError("Screening problem ledger is missing despite prior R3/problem evidence; "
                           "restore its history before resuming: " + ", ".join(evidence))
    _assert_no_live_gateway_writer(output_dir)
    save_json(path, {"schema_version": 1, "updated_at": now(), "unresolved_count": 0,
                     "unresolved": [], "events": [],
                     "first_r3_initialization": {
                         "source_claude_r2_results_digest": stable_digest(r2),
                         "rule": "sealed_complete_r2_without_prior_r3_or_problem_evidence"}})


def migrate_budget_exhaustion_deferrals(output_dir: Path = OUTPUT_DIR) -> dict[str, Any]:
    """Reclassify only exact, receipt-free Cornell hard-budget failures.

    Historical event text is retained after credential redaction.  Generic 429
    errors, timeouts, and model/schema failures are intentionally untouched.
    """
    _assert_no_live_gateway_writer(output_dir)
    path = output_dir / "screening_problem_ledger.json"
    packet = _load_required_json_object(path, "Screening problem ledger")
    receipt_keys = {
        str(key)
        for filename in ("gateway_receipts.json", "unknown_billing_receipts.json")
        for item in load_json(output_dir / filename, {}).get("receipts", [])
        if isinstance(item, dict)
        for key in (item.get("work_unit_key"), item.get("dispatch_work_unit_key"))
        if key
    }
    cache_keys: set[str] = set()
    cache_root = output_dir / "model_response_cache"
    for cache_path in sorted(cache_root.glob("*/*.json")) if cache_root.exists() else []:
        cache = _load_required_json_object(cache_path, "Model response cache")
        for key in (cache.get("work_unit_key"), cache.get("dispatch_work_unit_key")):
            if key:
                cache_keys.add(str(key))

    migrated_unresolved = 0
    migrated_events = 0
    migrated_context_ids: set[str] = set()

    def migrate(item: dict[str, Any], *, unresolved: bool) -> None:
        nonlocal migrated_unresolved, migrated_events
        if not _is_gateway_budget_exhausted(item.get("error") or ""):
            return
        key = str(item.get("work_unit_key") or "")
        if not key:
            raise RuntimeError("Budget failure record lacks a work_unit_key")
        # This migration is intentionally repeatable.  Once an exact hard-budget
        # rejection was proved receipt-free and durably classified, a later
        # successful retry for the same deterministic work-unit key must not
        # retroactively make the earlier rejected attempt look billed.  Still
        # fail closed when an *unclassified* historical failure already has a
        # durable artifact, because its attempt-level billing is then ambiguous.
        already_migrated_receipt_free = bool(
            item.get("failure_type") == "infrastructure_budget_exhausted"
            and item.get("billing_status")
            == "not_billed_rejected_pre_response_budget_exhausted_no_gateway_receipt"
            and item.get("disposition")
            == "restartable_infrastructure_deferral_not_scientific_exclusion"
        )
        if (
            not already_migrated_receipt_free
            and (key in receipt_keys or key in cache_keys)
        ):
            raise RuntimeError(
                "Budget-failure migration found a durable gateway artifact; "
                f"billing cannot be classified as pre-response for {key}"
            )
        item["error"] = safe_error(item.get("error") or "")
        item["failure_type"] = "infrastructure_budget_exhausted"
        item["billing_status"] = (
            "not_billed_rejected_pre_response_budget_exhausted_no_gateway_receipt"
        )
        item["disposition"] = (
            "restartable_infrastructure_deferral_not_scientific_exclusion"
        )
        migrated_context_ids.update(
            str(value) for value in item.get("context_ids", []) if str(value)
        )
        if unresolved:
            migrated_unresolved += 1
        else:
            migrated_events += 1

    unresolved_rows = [
        item for item in packet.get("unresolved", []) if isinstance(item, dict)
    ]
    event_rows = [item for item in packet.get("events", []) if isinstance(item, dict)]
    for item in unresolved_rows:
        migrate(item, unresolved=True)
    for item in event_rows:
        migrate(item, unresolved=False)
    packet["schema_version"] = max(int(packet.get("schema_version") or 1), 2)
    packet["updated_at"] = now()
    packet["unresolved_count"] = len(unresolved_rows)
    packet["unresolved"] = sorted(
        unresolved_rows, key=lambda item: str(item.get("work_unit_key") or "")
    )
    packet["events"] = event_rows
    packet["budget_exhaustion_migration"] = {
        "migrated_at": now(),
        "exact_match_required": True,
        "generic_429_reclassified": False,
        "migrated_unresolved_units": migrated_unresolved,
        "migrated_historical_events": migrated_events,
        "migrated_contexts": len(migrated_context_ids),
        "migrated_context_ids_digest": stable_digest(sorted(migrated_context_ids)),
    }
    save_json(path, packet)
    return dict(packet["budget_exhaustion_migration"])


def _resolve_problem(output_dir: Path, work_unit_key: str) -> None:
    with _WRITE_LOCK:
        path = output_dir / "screening_problem_ledger.json"
        packet = load_json(path, {})
        unresolved = {
            str(item.get("work_unit_key")): item
            for item in packet.get("unresolved", [])
            if isinstance(item, dict) and item.get("work_unit_key")
        }
        record = unresolved.pop(work_unit_key, None)
        if record is None:
            return
        events = [item for item in packet.get("events", []) if isinstance(item, dict)]
        events.append({"event": "resolved", "at": now(), **record})
        updated_packet = dict(packet)
        updated_packet.update(
            {
                "schema_version": max(int(packet.get("schema_version") or 1), 1),
                "updated_at": now(),
                "unresolved_count": len(unresolved),
                "unresolved": sorted(
                    unresolved.values(), key=lambda item: item["work_unit_key"]
                ),
                "events": events,
            }
        )
        save_json(
            path,
            updated_packet,
        )


def _resolve_problems_by_completed_contexts(
    output_dir: Path,
    *,
    stage: str,
    completed_context_ids: Iterable[str],
) -> None:
    """Resolve old failures even when a resumed run changes batch boundaries."""
    completed = {str(value) for value in completed_context_ids}
    with _WRITE_LOCK:
        path = output_dir / "screening_problem_ledger.json"
        packet = load_json(path, {})
        unresolved = {
            str(item.get("work_unit_key")): item
            for item in packet.get("unresolved", [])
            if isinstance(item, dict) and item.get("work_unit_key")
        }
        resolved: list[dict[str, Any]] = []
        for key, record in list(unresolved.items()):
            context_ids = {str(value) for value in record.get("context_ids", [])}
            if (
                record.get("stage") == stage
                and context_ids
                and context_ids.issubset(completed)
            ):
                resolved.append(unresolved.pop(key))
        if not resolved:
            return
        events = [item for item in packet.get("events", []) if isinstance(item, dict)]
        events.extend({"event": "resolved", "at": now(), **record} for record in resolved)
        updated_packet = dict(packet)
        updated_packet.update(
            {
                "schema_version": max(int(packet.get("schema_version") or 1), 1),
                "updated_at": now(),
                "unresolved_count": len(unresolved),
                "unresolved": sorted(
                    unresolved.values(), key=lambda item: item["work_unit_key"]
                ),
                "events": events,
            }
        )
        save_json(
            path,
            updated_packet,
        )


def _run_units(
    units: list[Any],
    process: Callable[[Any], tuple[str, list[dict[str, Any]]]],
    on_success: Callable[[str, list[dict[str, Any]]], None],
    on_error: Callable[[Any, Exception], None],
    workers: int,
    on_active: Callable[[list[Any]], None] | None = None,
) -> bool:
    """Run a bounded rolling queue and stop on an exact hard-budget rejection.

    The rejected unit is persisted by ``on_error``. Already-active siblings
    are drained, but no replacement unit is submitted after the budget signal.
    Return true only when that exact infrastructure stop was observed.
    """
    budget_exhausted = False
    if workers <= 1:
        normal_completion = False
        try:
            for unit in units:
                if on_active is not None:
                    on_active([unit])
                try:
                    key, results = process(unit)
                except Exception as exc:  # KeyboardInterrupt/SystemExit stop promptly.
                    on_error(unit, exc)
                    if _is_gateway_budget_exhausted(exc):
                        budget_exhausted = True
                        break
                else:
                    on_success(key, results)
            normal_completion = True
        finally:
            # Preserve the last active snapshot on BaseException. A later
            # process records unknown response/billing before retrying it.
            if normal_completion and on_active is not None:
                on_active([])
        return budget_exhausted
    iterator = iter(enumerate(units))
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    futures: dict[concurrent.futures.Future[Any], tuple[int, Any]] = {}
    active: dict[int, Any] = {}
    normal_completion = False

    def active_in_source_order() -> list[Any]:
        return [active[index] for index in sorted(active)]

    def dispatch_next() -> bool:
        try:
            index, unit = next(iterator)
        except StopIteration:
            return False
        active[index] = unit
        if on_active is not None:
            on_active(active_in_source_order())
        # The durable journal is written before executor submission. If submit
        # itself is interrupted, the callable may already have started.
        future = executor.submit(process, unit)
        futures[future] = (index, unit)
        return True

    try:
        for _ in range(min(workers, len(units))):
            dispatch_next()
        while futures:
            done, _pending = concurrent.futures.wait(
                futures,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            outcomes: list[
                tuple[
                    concurrent.futures.Future[Any],
                    int,
                    Any,
                    str | None,
                    list[dict[str, Any]] | None,
                    Exception | None,
                ]
            ] = []
            for future in sorted(done, key=lambda value: futures[value][0]):
                index, unit = futures[future]
                try:
                    key, results = future.result()
                except Exception as exc:
                    outcomes.append((future, index, unit, None, None, exc))
                else:
                    outcomes.append((future, index, unit, key, results, None))
            stop_after_this_batch = budget_exhausted or any(
                outcome[5] is not None
                and _is_gateway_budget_exhausted(outcome[5])
                for outcome in outcomes
            )
            for future, index, unit, key, results, exc in outcomes:
                if exc is not None:
                    on_error(unit, exc)
                    budget_exhausted = (
                        budget_exhausted or _is_gateway_budget_exhausted(exc)
                    )
                else:
                    if key is None or results is None:  # pragma: no cover
                        raise AssertionError("Successful unit lacks its result")
                    on_success(key, results)
                futures.pop(future)
                active.pop(index, None)
                if on_active is not None:
                    on_active(active_in_source_order())
                if not stop_after_this_batch:
                    dispatch_next()
        normal_completion = True
    finally:
        # At most ``workers`` paid calls can be active here.  A stop waits for
        # only those calls; no unbounded future queue was submitted.
        executor.shutdown(wait=True, cancel_futures=True)
        if normal_completion and on_active is not None:
            on_active([])
    return budget_exhausted


def _write_active_dispatch(
    output_dir: Path,
    *,
    stage: str,
    model: str,
    units: list[dict[str, Any]],
) -> None:
    """Persist only sanitized identifiers for the bounded active call window."""
    with _WRITE_LOCK:
        path = output_dir / "active_dispatch.json"
        previous = load_json(path, {})
        history = [
            item
            for item in previous.get("recovery_history", [])
            if isinstance(item, dict)
        ]
        written_at = now()
        save_json(
            path,
            {
                "schema_version": 2,
                "updated_at": written_at,
                "stage": stage,
                "model": model,
                "api_style": "chat_completions" if units else None,
                "process_id": os.getpid() if units else None,
                "dispatched_at": written_at if units else None,
                "active_count": len(units),
                "active_units": units,
                "recovery_history": history,
                "stop_behavior": (
                    "A stop submits no new work and waits for at most this bounded active set; "
                    "durable raw responses are reused on resume. Any stale active unit is "
                    "migrated to decision-free unknown-response/unknown-billing history."
                ),
            },
        )


def _append_unknown_billing_receipt(
    output_dir: Path, receipt: dict[str, Any]
) -> None:
    path = output_dir / "unknown_billing_receipts.json"
    packet = load_json(path, {})
    receipts = {
        str(item.get("receipt_id")): item
        for item in packet.get("receipts", [])
        if isinstance(item, dict) and item.get("receipt_id")
    }
    receipts[str(receipt["receipt_id"])] = receipt
    save_json(
        path,
        {
            "schema_version": 1,
            "updated_at": now(),
            "receipt_count": len(receipts),
            "receipts": sorted(
                receipts.values(), key=lambda item: item["receipt_id"]
            ),
            "note": (
                "These calls were active at an unclean process stop. Response, token "
                "usage, and billing are unknown; no scientific disposition is inferred."
            ),
        },
    )


def _process_is_alive(process_id: Any) -> bool:
    if isinstance(process_id, bool) or not isinstance(process_id, int) or process_id <= 0:
        return False
    if process_id == os.getpid():
        return True
    try:
        os.kill(process_id, 0)
    except (OSError, ValueError):
        return False
    return True


def recover_interrupted_active_dispatch(
    output_dir: Path,
    *,
    stage: str,
    model: str,
    expected: dict[str, dict[str, Any]],
    completed_context_ids: Iterable[str],
) -> int:
    """Seal a stale active journal with decision-free unknown billing.

    The journal's own stage/model is authoritative. A live sibling process is
    never migrated, and a later invocation for the other stage cannot erase a
    stale call before recording it.
    """
    state = load_json(output_dir / "active_dispatch.json", {})
    active = [
        item for item in state.get("active_units", []) if isinstance(item, dict)
    ]
    if not active:
        return 0
    if _process_is_alive(state.get("process_id")):
        return 0
    journal_stage = str(state.get("stage") or "")
    journal_model = str(state.get("model") or "") or model
    if journal_stage not in {"claude_r2", "gemini_r3"}:
        raise RuntimeError(
            f"Nonempty active dispatch has an invalid stage: {journal_stage!r}"
        )
    if journal_stage == stage:
        completed = {str(value) for value in completed_context_ids}
    else:
        filenames = (
            ("claude_r2_results.json", "claude_r2_progress.json")
            if journal_stage == "claude_r2"
            else ("gemini_r3_results.json", "gemini_r3_progress.json")
        )
        completed = {
            str(item.get("context_id"))
            for filename in filenames
            for item in load_json(output_dir / filename, {}).get("results", [])
            if isinstance(item, dict) and str(item.get("context_id") or "")
        }
    known_work_units = {
        str(key)
        for item in load_json(output_dir / "gateway_receipts.json", {}).get(
            "receipts", []
        )
        if isinstance(item, dict)
        for key in (
            item.get("work_unit_key"),
            item.get("dispatch_work_unit_key"),
        )
        if key
    }
    cache_root = output_dir / "model_response_cache"
    for cache_path in sorted(cache_root.glob("*/*.json")) if cache_root.exists() else []:
        cache = _load_required_json_object(cache_path, "Model response cache")
        _verify_cached_raw_output(cache)
        for key in (
            cache.get("work_unit_key"),
            cache.get("dispatch_work_unit_key"),
        ):
            if key:
                known_work_units.add(str(key))
    existing_problems = {
        str(item.get("work_unit_key") or ""): item
        for item in load_json(
            output_dir / "screening_problem_ledger.json", {}
        ).get("unresolved", [])
        if isinstance(item, dict) and item.get("work_unit_key")
    }
    recovered = 0
    dispatch_id = stable_digest(
        {
            "stage": journal_stage,
            "process_id": state.get("process_id"),
            "dispatched_at": state.get("dispatched_at") or state.get("updated_at"),
            "work_unit_keys": sorted(
                str(item.get("work_unit_key") or "") for item in active
            ),
        }
    )
    recovery_units: list[dict[str, Any]] = []
    for unit in active:
        context_ids = sorted(
            {
                str(value)
                for value in unit.get("context_ids", [])
                if str(value)
            }
        )
        if not context_ids:
            raise RuntimeError("Nonempty active dispatch unit lacks context IDs")
        if set(context_ids).issubset(completed):
            recovery_units.append(
                {
                    "work_unit_key": str(unit.get("work_unit_key") or ""),
                    "context_ids": context_ids,
                    "status": "already_durably_completed",
                }
            )
            continue
        work_unit_key = str(unit.get("work_unit_key") or "") or _work_unit_key(
            journal_stage, context_ids
        )
        existing_problem = existing_problems.get(work_unit_key) or {}
        if existing_problem.get("failure_type") == "infrastructure_budget_exhausted":
            # The worker durably recorded the explicit pre-response rejection
            # before the coordinator was interrupted.  Preserve that stronger
            # evidence rather than replacing it with unknown billing.
            recovery_units.append(
                {
                    "work_unit_key": work_unit_key,
                    "context_ids": context_ids,
                    "status": "existing_infrastructure_budget_deferral",
                }
            )
            continue
        if work_unit_key in known_work_units:
            # A completed gateway response/receipt is already durable. Its model
            # cache will be validated and reused instead of creating uncertainty.
            recovery_units.append(
                {
                    "work_unit_key": work_unit_key,
                    "context_ids": context_ids,
                    "status": "durable_gateway_receipt_exists",
                }
            )
            continue
        exposures: list[str] = []
        for context_id in context_ids:
            exposure = str((expected.get(context_id) or {}).get("exposure") or "")
            if not exposure:
                parts = context_id.split("|", 2)
                exposure = parts[1] if len(parts) == 3 else ""
            if not exposure:
                raise RuntimeError(
                    f"Cannot attribute interrupted billing for {context_id!r}"
                )
            exposures.append(exposure)
        exposure_weights = dict(Counter(exposures))
        receipt = {
            "schema_version": 1,
            "receipt_id": stable_digest(
                {
                    "kind": "interrupted_active_unknown_billing",
                    "dispatch_id": dispatch_id,
                    "work_unit_key": work_unit_key,
                }
            ),
            "recorded_at": now(),
            "stage": journal_stage,
            "model_requested": journal_model,
            "work_unit_key": work_unit_key,
            "context_ids": context_ids,
            "exposure_weights": exposure_weights,
            "usage": {
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
            },
            "token_provenance": "unknown_after_process_interruption",
            "response_cost_usd": None,
            "cost_header_status": "unknown_after_process_interruption",
            "cost_provenance": "unknown_no_local_estimate",
            "billing_status": "unknown_after_process_interruption",
            "scientific_disposition_created": False,
        }
        _append_unknown_billing_receipt(output_dir, receipt)
        _record_problem(
            output_dir,
            stage=journal_stage,
            model=journal_model,
            work_unit_key=work_unit_key,
            context_ids=context_ids,
            error=(
                "Process stopped while this work unit was active; response and "
                "billing status are unknown."
            ),
            failure_type="process_interrupted_unknown_billing",
            billing_status="unknown_after_process_interruption",
        )
        recovered += 1
        recovery_units.append(
            {
                "work_unit_key": work_unit_key,
                "context_ids": context_ids,
                "status": "unknown_after_process_interruption",
                "receipt_id": receipt["receipt_id"],
            }
        )
    history = [
        item for item in state.get("recovery_history", []) if isinstance(item, dict)
    ]
    history.append(
        {
            "recovered_at": now(),
            "stage": journal_stage,
            "process_id": state.get("process_id"),
            "recovered_problem_units": recovered,
            "units": recovery_units,
        }
    )
    save_json(
        output_dir / "active_dispatch.json",
        {
            "schema_version": 2,
            "updated_at": now(),
            "stage": "not_started",
            "model": "",
            "api_style": None,
            "process_id": None,
            "dispatched_at": None,
            "active_count": 0,
            "active_units": [],
            "recovery_history": history,
            "stop_behavior": (
                "Stale active calls are preserved as decision-free operational "
                "problems; unknown response, token, and billing data are never "
                "inferred as zero."
            ),
        },
    )
    _write_cost_files(output_dir)
    return recovered


def _make_r2_units(
    expected: dict[str, dict[str, Any]],
    article_by_pmid: dict[str, dict[str, Any]],
    completed_context_ids: set[str],
    *,
    batch_size: int,
    max_contexts_per_unit: int = R2_MAX_CONTEXTS_PER_UNIT,
) -> list[dict[str, Any]]:
    """Pack R2 by article while enforcing an exact context ceiling."""
    if batch_size < 1:
        raise ValueError("batch size must be positive")
    if max_contexts_per_unit < 1:
        raise ValueError("max_contexts_per_unit must be positive")
    by_pmid: dict[str, list[str]] = defaultdict(list)
    for context_id, row in expected.items():
        if context_id not in completed_context_ids:
            by_pmid[str(row["pmid"])].append(context_id)
    ordered_pmids = sorted(
        by_pmid,
        key=lambda value: (int(value) if value.isdigit() else 10**20, value),
    )
    if set(ordered_pmids) - set(article_by_pmid):
        raise RuntimeError("R2 context metadata lacks its source article")

    units: list[dict[str, Any]] = []

    def append_unit(context_ids: list[str]) -> None:
        exact = sorted(context_ids)
        pmids: list[str] = []
        for context_id in exact:
            pmid = str(expected[context_id]["pmid"])
            if pmid not in pmids:
                pmids.append(pmid)
        units.append({"pmids": pmids, "context_ids": exact})

    for article_offset in range(0, len(ordered_pmids), batch_size):
        article_group = ordered_pmids[article_offset : article_offset + batch_size]
        current: list[str] = []
        for pmid in article_group:
            pending = sorted(by_pmid[pmid])
            while pending:
                capacity = max_contexts_per_unit - len(current)
                current.extend(pending[:capacity])
                del pending[:capacity]
                if len(current) == max_contexts_per_unit:
                    append_unit(current)
                    current = []
        if current:
            append_unit(current)
    flattened = [context_id for unit in units for context_id in unit["context_ids"]]
    expected_pending = sorted(set(expected) - completed_context_ids)
    if sorted(flattened) != expected_pending or len(flattened) != len(set(flattened)):
        raise RuntimeError("Bounded R2 units do not exactly partition pending contexts")
    return units


def _r2_candidates_with_official_metadata(
    output_dir: Path,
    candidates: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Repair blank R2 titles from exact official PubMed records.

    R1 remains immutable. The separate R2 input and repair receipt are sealed
    even when no repair is needed, so a resume cannot silently change metadata.
    """
    source_digest = stable_digest(candidates)
    target_pmids = sorted(
        {
            str(article.get("pmid") or "")
            for article in candidates.get("articles", [])
            if isinstance(article, dict)
            and not str(article.get("title") or "").strip()
        },
        key=lambda value: (int(value) if value.isdigit() else 10**20, value),
    )
    if any(not re.fullmatch(r"\d+", pmid) for pmid in target_pmids):
        raise RuntimeError("Blank-title R2 metadata contains an invalid PMID")
    repair_path = output_dir / "r2_official_metadata_repair.json"
    input_path = output_dir / "r2_input_candidates.json"
    existing_repair = load_json(repair_path, {})
    existing_input = load_json(input_path, {})
    if (
        existing_repair.get("source_r1_candidates_digest") == source_digest
        and existing_repair.get("target_pmids") == target_pmids
        and existing_repair.get("status") == "complete"
        and isinstance(existing_input, dict)
        and existing_repair.get("r2_input_candidates_digest")
        == stable_digest(existing_input)
    ):
        repaired = {
            str(article.get("pmid") or ""): article
            for article in existing_input.get("articles", [])
            if isinstance(article, dict)
        }
        if any(
            pmid not in repaired
            or not str(repaired[pmid].get("title") or "").strip()
            for pmid in target_pmids
        ):
            raise RuntimeError("Cached official PubMed title repair is incomplete")
        return existing_input, existing_repair

    updated = json.loads(json.dumps(candidates, ensure_ascii=False))
    repairs: list[dict[str, Any]] = []
    request_count = 0
    records: dict[str, dict[str, Any]] = {}
    if target_pmids:
        with _configured_local_entrez():
            records, request_count = monthly_evidence_update.entrez_fetch(
                target_pmids
            )
        missing_records = sorted(set(target_pmids) - set(records))
        if missing_records:
            raise RuntimeError(
                f"Official PubMed metadata repair returned no record for {missing_records}"
            )
    article_index = {
        str(article.get("pmid") or ""): article
        for article in updated.get("articles", [])
        if isinstance(article, dict)
    }
    for pmid in target_pmids:
        article = article_index[pmid]
        official = records[pmid]
        title = str(official.get("title") or "").strip()
        if not title:
            raise RuntimeError(f"Official PubMed record still has no title for PMID {pmid}")
        before = {
            "title": article.get("title") or "",
            "abstract": article.get("abstract") or "",
            "mesh": article.get("mesh") or [],
        }
        official_fields = {
            "title": title,
            "abstract": str(official.get("abstract") or ""),
            "mesh": list(official.get("mesh") or []),
        }
        article["title"] = title
        article["abstract"] = (
            before["abstract"]
            if str(before["abstract"]).strip()
            else official_fields["abstract"]
        )
        article["mesh"] = before["mesh"] or official_fields["mesh"]
        for field in (
            "pmcid",
            "doi",
            "published_date",
            "authors",
            "journal",
            "pubmed_url",
        ):
            if official.get(field) not in (None, "", []):
                article[field] = official[field]
        after = {
            "title": article["title"],
            "abstract": article["abstract"],
            "mesh": article["mesh"],
        }
        repairs.append(
            {
                "pmid": pmid,
                "source": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                "before_digest": stable_digest(before),
                "official_metadata_digest": stable_digest(official_fields),
                "final_metadata_digest": stable_digest(after),
                "field_provenance": {
                    "title": "official_pubmed_replaced_blank",
                    "abstract": (
                        "preserved_existing_nonblank"
                        if str(before["abstract"]).strip()
                        else "official_pubmed_filled_missing"
                        if official_fields["abstract"]
                        else "official_pubmed_genuinely_absent"
                    ),
                    "mesh": (
                        "preserved_existing_nonblank"
                        if before["mesh"]
                        else "official_pubmed_filled_missing"
                        if official_fields["mesh"]
                        else "official_pubmed_genuinely_absent"
                    ),
                },
                "field_digests": {
                    field: {
                        "before": stable_digest(before[field]),
                        "official": stable_digest(official_fields[field]),
                        "final": stable_digest(after[field]),
                    }
                    for field in ("title", "abstract", "mesh")
                },
                "title_characters": len(article["title"]),
                "abstract_characters": len(article["abstract"]),
                "mesh_heading_count": len(article["mesh"]),
                "officially_absent_optional_fields": [
                    field
                    for field, value in (
                        ("abstract", official_fields["abstract"]),
                        ("mesh", official_fields["mesh"]),
                    )
                    if not value
                ],
            }
        )
    updated["r2_metadata_source"] = "official_pubmed_efetch_for_blank_titles"
    updated["r2_metadata_repaired_pmids"] = target_pmids
    updated["source_r1_candidates_digest"] = source_digest
    save_json(input_path, updated)
    repair = {
        "schema_version": 1,
        "created_at": now(),
        "status": "complete",
        "source": "NCBI PubMed EFetch XML",
        "source_r1_candidates_digest": source_digest,
        "target_pmids": target_pmids,
        "target_count": len(target_pmids),
        "request_count": request_count,
        "optional_abstract_or_mesh_absence_is_not_failure": True,
        "repairs": repairs,
        "r2_input_candidates_digest": stable_digest(updated),
    }
    save_json(repair_path, repair)
    return updated, repair


def run_r2(
    output_dir: Path = OUTPUT_DIR,
    *,
    batch_size: int = 8,
    workers: int = 1,
    max_units: int = 0,
    client: OpenAI | None = None,
) -> dict[str, Any]:
    _assert_no_live_gateway_writer(output_dir)
    candidates = load_json(output_dir / "r1_pass_candidates.json", None)
    first_packet = load_json(output_dir / "r1_pass_packet.json", None)
    if not isinstance(candidates, dict) or not isinstance(first_packet, dict):
        prepare_r1_lineage(output_dir)
        candidates = load_json(output_dir / "r1_pass_candidates.json", {})
        first_packet = load_json(output_dir / "r1_pass_packet.json", {})
    prepared_expected = _expected_contexts(candidates)
    _validate_prepared_r1_queue(
        output_dir,
        candidates,
        first_packet,
        prepared_expected,
    )
    candidates, metadata_repair = _r2_candidates_with_official_metadata(
        output_dir, candidates
    )
    r2_input_contract = {
            "source_first_input_digest": first_packet.get("input_digest"),
            "r2_input_candidates_digest": metadata_repair.get(
                "r2_input_candidates_digest"
            ),
        }
    if _SCREENING_PROFILE:
        r2_input_contract["screening_profile"] = _SCREENING_PROFILE.copy()
    r2_source_input_digest = stable_digest(r2_input_contract)
    expected = _expected_contexts(candidates)
    # The R2 copy may contain only sealed official metadata repairs; its exact
    # scientific context set must still equal the immutable R1 PASS packet.
    if set(expected) != set(prepared_expected):
        raise RuntimeError("Sealed MetaGut R2 metadata input changed the R1 context set")
    progress_path = output_dir / "claude_r2_progress.json"
    progress_packet = load_json(progress_path, {})
    progress = {
        str(item.get("context_id")): item
        for item in progress_packet.get("results", [])
        if isinstance(item, dict) and item.get("context_id") in expected
    }
    if progress_packet.get("source_r2_input_digest") != r2_source_input_digest:
        progress = {}
        (output_dir / "claude_r2_results.json").unlink(missing_ok=True)
    _assert_no_live_gateway_writer(output_dir)
    _reconcile_all_gateway_cache_receipts(output_dir)
    audit_model_cache_acceptance(output_dir)
    recover_interrupted_active_dispatch(
        output_dir,
        stage="claude_r2",
        model=CLAUDE_R2_MODEL,
        expected=expected,
        completed_context_ids=progress,
    )
    article_by_pmid = {
        str(article.get("pmid") or ""): article
        for article in candidates.get("articles", [])
        if isinstance(article, dict)
    }
    units = _make_r2_units(
        expected,
        article_by_pmid,
        set(progress),
        batch_size=batch_size,
    )
    total_pending_units = len(units)
    if max_units > 0:
        units = units[:max_units]
    gateway = client or (_configure_client() if units else None)

    def ids_for(unit: dict[str, Any]) -> list[str]:
        return [cid for cid in unit["context_ids"] if cid not in progress]

    def process(unit: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        if gateway is None:  # pragma: no cover - guarded by non-empty units
            raise AssertionError("Claude gateway was not configured")
        context_ids = ids_for(unit)
        unit_expected = {cid: expected[cid] for cid in context_ids}
        articles = [article_by_pmid[pmid] for pmid in unit["pmids"]]
        key = _work_unit_key("claude_r2", context_ids)
        results = _call_gateway_json(
            gateway,
            output_dir=output_dir,
            stage="claude_r2",
            model=CLAUDE_R2_MODEL,
            system=monthly_evidence_update.SECOND_SCREEN_SYSTEM,
            prompt=_r2_prompt(articles, unit_expected),
            context_ids=context_ids,
            exposure_weights=dict(Counter(value["exposure"] for value in unit_expected.values())),
            validator=lambda payload: _normalise_r2_payload(payload, unit_expected),
        )
        return key, results

    def persist(stopped_reason: str) -> None:
        packet = {
            "schema_version": 2,
            "updated_at": now(),
            "track": "claude",
            "model": CLAUDE_R2_MODEL,
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "protocol_version": PROTOCOL_VERSION,
            "source_first_input_digest": first_packet.get("input_digest"),
            "source_r2_input_digest": r2_source_input_digest,
            "r2_official_metadata_repair_digest": stable_digest(metadata_repair),
            "max_contexts_per_work_unit": R2_MAX_CONTEXTS_PER_UNIT,
            "pending_work_units_at_invocation": total_pending_units,
            "expected_contexts": len(expected),
            "completed_contexts": len(progress),
            "status": "complete" if len(progress) == len(expected) else "partial",
            "stopped_reason": stopped_reason,
            "results": sorted(progress.values(), key=lambda item: item["context_id"]),
        }
        save_json(progress_path, packet)
        if len(progress) == len(expected):
            final = dict(packet)
            final["created_at"] = now()
            final["include"] = sum(item.get("eligibility") == "INCLUDE" for item in progress.values())
            final["exclude"] = sum(item.get("eligibility") == "EXCLUDE" for item in progress.values())
            final["gemini_r3_eligible"] = sum(bool(item.get("full_text_eligible")) for item in progress.values())
            save_json(output_dir / "claude_r2_results.json", final)
        write_outputs_and_state(output_dir, stopped_reason=stopped_reason)

    def success(key: str, results: list[dict[str, Any]]) -> None:
        with _WRITE_LOCK:
            progress.update({item["context_id"]: item for item in results})
            _resolve_problems_by_completed_contexts(
                output_dir,
                stage="claude_r2",
                completed_context_ids=progress,
            )
            persist("r2_running")

    def error(unit: dict[str, Any], exc: BaseException) -> None:
        context_ids = ids_for(unit)
        key = _work_unit_key("claude_r2", context_ids)
        classification = _problem_classification(output_dir, key, exc)
        _record_problem(
            output_dir,
            stage="claude_r2",
            model=CLAUDE_R2_MODEL,
            work_unit_key=key,
            context_ids=context_ids,
            error=exc,
            **classification,
        )
        with _WRITE_LOCK:
            persist("r2_unresolved_operational_problems")

    def active(active_units: list[dict[str, Any]]) -> None:
        _write_active_dispatch(
            output_dir,
            stage="claude_r2",
            model=CLAUDE_R2_MODEL,
            units=[
                {
                    "pmids": sorted(unit["pmids"]),
                    "context_ids": ids_for(unit),
                    "work_unit_key": _work_unit_key("claude_r2", ids_for(unit)),
                }
                for unit in active_units
            ],
        )

    budget_exhausted = _run_units(
        units, process, success, error, workers, on_active=active
    )
    stopped = (
        "r2_complete"
        if len(progress) == len(expected)
        else "r2_gateway_budget_exceeded" if budget_exhausted
        else "r2_bounded_max_units" if max_units > 0 and total_pending_units > len(units)
        else "r2_unresolved_operational_problems"
    )
    with _WRITE_LOCK:
        persist(stopped)
    return load_json(progress_path, {})


def _normalise_pmcid(pmcid: Any) -> str:
    value = re.sub(r"\s+", "", str(pmcid or "")).upper()
    match = re.fullmatch(r"(?:PMC)?([0-9]+)", value)
    if not match:
        raise ValueError(f"Invalid PMCID: {pmcid!r}")
    return "PMC" + match.group(1)


def _normalise_pmid(pmid: Any) -> str:
    value = re.sub(r"\s+", "", str(pmid or ""))
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError(f"Invalid PMID: {pmid!r}")
    return value


def _xml_local_name(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1].casefold()


def _article_identifiers(article: ET.Element) -> tuple[set[str], set[str]]:
    """Read IDs only from this article's own front/article-meta subtree."""
    pmcids: set[str] = set()
    pmids: set[str] = set()
    fronts = [child for child in list(article) if _xml_local_name(child.tag) == "front"]
    for front in fronts:
        for element in front.iter():
            if _xml_local_name(element.tag) != "article-id":
                continue
            id_type = str(element.attrib.get("pub-id-type") or "").casefold()
            value = "".join(element.itertext()).strip()
            try:
                if id_type in {"pmc", "pmcid"}:
                    pmcids.add(_normalise_pmcid(value))
                elif id_type == "pmid":
                    pmids.add(_normalise_pmid(value))
            except ValueError:
                continue
    return pmcids, pmids


def _validate_pmc_jats(
    raw: bytes,
    *,
    expected_pmcid: str,
    expected_pmid: str,
) -> tuple[str, dict[str, Any]]:
    """Verify exact PMCID+PMID identity and extract the direct JATS body only."""
    expected_pmcid = _normalise_pmcid(expected_pmcid)
    expected_pmid = _normalise_pmid(expected_pmid)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise OperationalProblem(f"PMC source is not valid JATS XML: {safe_error(exc)}") from exc

    articles = (
        [root]
        if _xml_local_name(root.tag) == "article"
        else [element for element in root if _xml_local_name(element.tag) == "article"]
    )
    matches: list[tuple[ET.Element, set[str], set[str]]] = []
    observed: list[dict[str, list[str]]] = []
    for article in articles:
        pmcids, pmids = _article_identifiers(article)
        observed.append({"pmcids": sorted(pmcids), "pmids": sorted(pmids)})
        if expected_pmcid in pmcids and expected_pmid in pmids:
            matches.append((article, pmcids, pmids))
    if len(matches) != 1:
        raise OperationalProblem(
            "PMC JATS identity mismatch: expected exactly one top-level article for "
            f"{expected_pmcid}/{expected_pmid}, found {len(matches)}; observed={observed}"
        )

    article = matches[0][0]
    bodies = [child for child in list(article) if _xml_local_name(child.tag) == "body"]
    if len(bodies) != 1:
        raise OperationalProblem(
            f"PMC JATS must contain exactly one direct article body for {expected_pmcid}/{expected_pmid}"
        )
    body_text = " ".join(" ".join(bodies[0].itertext()).split()).strip()
    word_count = len(body_text.split())
    if len(body_text) < 500 or word_count < 75:
        raise OperationalProblem(
            f"PMC JATS direct body is not substantive for {expected_pmcid}/{expected_pmid}: "
            f"characters={len(body_text)}, words={word_count}"
        )
    text = body_text + "\n"
    validation = {
        "expected_pmcid": expected_pmcid,
        "expected_pmid": expected_pmid,
        "top_level_article_count": len(articles),
        "matching_article_count": 1,
        "identity_verified": True,
        "direct_article_body_verified": True,
        "direct_body_characters": len(body_text),
        "direct_body_words": word_count,
    }
    return text, validation


def _save_bytes(path: Path, value: bytes) -> None:
    _durable_atomic_write_bytes(path, value)


def _legacy_jats_only_verified_pmc_text(
    output_dir: Path,
    pmcid: str,
    expected_pmid: str,
) -> tuple[str, dict[str, Any]]:
    """Return only an exact-identity, direct-body-verified PMC source."""
    pmcid = _normalise_pmcid(pmcid)
    expected_pmid = _normalise_pmid(expected_pmid)
    source_dir = output_dir / "verified_pmc_sources" / pmcid
    xml_path = source_dir / "article.xml"
    text_path = source_dir / "body.txt"
    receipt_path = source_dir / "receipt.json"

    if xml_path.exists():
        raw = xml_path.read_bytes()
        text, validation = _validate_pmc_jats(
            raw,
            expected_pmcid=pmcid,
            expected_pmid=expected_pmid,
        )
        receipt = load_json(receipt_path, {})
        raw_sha256 = hashlib.sha256(raw).hexdigest()
        text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if receipt:
            if not (
                receipt.get("status") == "verified_full_text"
                and receipt.get("pmcid") == pmcid
                and receipt.get("pmid") == expected_pmid
                and receipt.get("raw_sha256") == raw_sha256
                and receipt.get("text_sha256") == text_sha256
                and receipt.get("identity_verified") is True
                and receipt.get("direct_article_body_verified") is True
            ):
                raise OperationalProblem(
                    f"Cached PMC receipt/digest mismatch for {pmcid}/{expected_pmid}"
                )
        else:
            receipt = {
                "schema_version": 1,
                "retrieved_at": None,
                "verified_at": now(),
                "pmcid": pmcid,
                "pmid": expected_pmid,
                "status": "verified_full_text",
                "source": "NCBI PMC EFetch JATS XML",
                "source_route": "cached_jats_revalidation",
                "source_format": "jats_xml",
                "identity_verified": True,
                "direct_article_body_verified": True,
                "strict_jats_validation": validation,
                "characters": len(text),
                "raw_sha256": raw_sha256,
                "text_sha256": text_sha256,
            }
            save_json(receipt_path, receipt)
        if text_path.exists() and text_path.read_text(encoding="utf-8") != text:
            raise OperationalProblem(f"Cached PMC body digest mismatch for {pmcid}/{expected_pmid}")
        if not text_path.exists():
            _save_bytes(text_path, text.encode("utf-8"))
        return text, receipt

    try:
        with _configured_local_entrez():
            fetched = monthly_evidence_update.fetch_pmc_full_text(pmcid)
        raw = fetched[0] if isinstance(fetched, tuple) else fetched
        if not isinstance(raw, bytes):
            raise OperationalProblem(
                f"PMC EFetch returned an invalid payload for {pmcid}/{expected_pmid}"
            )
        text, validation = _validate_pmc_jats(
            raw,
            expected_pmcid=pmcid,
            expected_pmid=expected_pmid,
        )
        raw_sha256 = hashlib.sha256(raw).hexdigest()
        text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        _save_bytes(xml_path, raw)
        _save_bytes(text_path, text.encode("utf-8"))
        receipt = {
            "schema_version": 1,
            "retrieved_at": now(),
            "verified_at": now(),
            "pmcid": pmcid,
            "pmid": expected_pmid,
            "status": "verified_full_text",
            "source": "NCBI PMC EFetch JATS XML",
            "source_route": "efetch",
            "source_format": "jats_xml",
            "identity_verified": True,
            "direct_article_body_verified": True,
            "strict_jats_validation": validation,
            "characters": len(text),
            "raw_sha256": raw_sha256,
            "text_sha256": text_sha256,
        }
        save_json(receipt_path, receipt)
        return text, receipt
    except OperationalProblem:
        raise
    except Exception as exc:
        raise OperationalProblem(
            f"PMC full-text retrieval failed for {pmcid}/{expected_pmid}: {safe_error(exc)}"
        ) from exc


def _source_lock(pmcid: str) -> threading.Lock:
    with _SOURCE_LOCK_GUARD:
        return _SOURCE_LOCKS.setdefault(pmcid, threading.Lock())


def _finalize_source_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    finalized = dict(receipt)
    finalized.pop("receipt_digest", None)
    finalized["receipt_digest"] = stable_digest(finalized)
    return finalized


def _source_identity(output_dir: Path, expected_pmid: str) -> dict[str, str]:
    packet = load_json(output_dir / "r2_input_candidates.json", {})
    if not packet:
        packet = load_json(output_dir / "r1_pass_candidates.json", {})
    matches = [
        article
        for article in packet.get("articles", [])
        if isinstance(article, dict)
        and str(article.get("pmid") or "") == expected_pmid
    ]
    if len(matches) != 1:
        raise OperationalProblem(
            f"Cannot resolve one sealed article identity for PMID {expected_pmid}"
        )
    return {
        "title": re.sub(r"\s+", " ", str(matches[0].get("title") or "")).strip(),
        "doi": re.sub(r"\s+", " ", str(matches[0].get("doi") or "")).strip(),
    }


def _unified_source_receipt(
    *,
    pmcid: str,
    pmid: str,
    source_format: str,
    source_route: str,
    text: str,
    raw_bytes: bytes,
    embedded_receipt: dict[str, Any],
    retrieval_requests: int,
) -> dict[str, Any]:
    normalized = text.rstrip() + "\n"
    return _finalize_source_receipt(
        {
            "schema_version": 2,
            "status": "verified_full_text",
            "pmcid": pmcid,
            "pmid": pmid,
            "source_format": source_format,
            "source_route": source_route,
            "identity_verified": True,
            "direct_article_body_verified": True,
            "minimum_characters_required": monthly_evidence_update.PMC_MINIMUM_TEXT_CHARACTERS,
            "characters": len(normalized),
            "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "text_sha256": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
            "embedded_source_receipt": embedded_receipt,
            "embedded_source_receipt_digest": stable_digest(embedded_receipt),
            "retrieval_requests": int(retrieval_requests),
        }
    )


def _canonical_source_manifest_entry(
    pmcid: str,
    expected_pmid: str,
    text: str,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    if receipt.get("status") == pdf_only_policy.STATUS:
        if text:
            raise OperationalProblem("A PDF-only policy source cannot supply reviewed article text")
        return _policy_source_manifest_entry(pmcid, expected_pmid, receipt)
    canonical_pmcid = _normalise_pmcid(pmcid)
    canonical_pmid = _normalise_pmid(expected_pmid)
    normalized = text.rstrip() + "\n"
    text_sha256 = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    source_format = str(receipt.get("source_format") or "")
    if (
        canonical_pmcid != str(receipt.get("pmcid") or "")
        or canonical_pmid != str(receipt.get("pmid") or "")
        or receipt.get("status") != "verified_full_text"
        or receipt.get("identity_verified") is not True
        or receipt.get("direct_article_body_verified") is not True
        or source_format not in {"jats_xml", "pmc_html", "pmc_pdf"}
        or int(receipt.get("characters") or 0) != len(normalized)
        or len(normalized) < monthly_evidence_update.PMC_MINIMUM_TEXT_CHARACTERS
        or str(receipt.get("text_sha256") or "") != text_sha256
        or not re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("raw_sha256") or ""))
        or receipt.get("receipt_digest")
        != stable_digest({key: value for key, value in receipt.items() if key != "receipt_digest"})
    ):
        raise OperationalProblem(
            f"Verified full-text proof is incomplete or stale for {canonical_pmcid}/{canonical_pmid}"
        )
    return {
        "status": "verified_full_text",
        "pmcid": canonical_pmcid,
        "pmid": canonical_pmid,
        "source_format": source_format,
        "source_route": str(receipt.get("source_route") or ""),
        "characters": len(normalized),
        "sha256": text_sha256,
        "receipt_digest": str(receipt["receipt_digest"]),
        "raw_sha256": str(receipt["raw_sha256"]),
        "receipt": receipt,
    }


def _policy_source_manifest_entry(pmcid, expected_pmid, receipt):
    """A source-format exclusion is neither verified full text nor a review."""
    if not _PDF_ONLY_R3_POLICY_ENABLED:
        raise OperationalProblem("PDF-only comparison source policy is not enabled")
    pmcid, pmid = _normalise_pmcid(pmcid), _normalise_pmid(expected_pmid)
    context = {"pmcid": pmcid, "pmid": pmid}
    pdf_only_policy.validate_exclusion_result(
        pdf_only_policy.exclusion_result(context, receipt), context, receipt)
    if (receipt.get("source_format") not in {"pmc_pdf_only_xml_stub", "pmc_pdf_only_html_stub"}
            or not re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("source_sha256") or ""))):
        raise OperationalProblem("PDF-only comparison source receipt is invalid")
    return {"status": pdf_only_policy.STATUS, "pmcid": pmcid, "pmid": pmid,
            "source_format": receipt["source_format"],
            "source_route": "user_pdf_only_source_format_policy", "characters": 0,
            "sha256": None, "raw_sha256": receipt["source_sha256"],
            "receipt_digest": receipt["receipt_sha256"], "receipt": receipt}


def _policy_r3_result(context, source):
    result = pdf_only_policy.exclusion_result(context, source["receipt"])
    result.update(_r3_source_binding(source), final_status="EXCLUDE",
                  source_identifier=source["pmcid"], third_round_status="SOURCE_POLICY_EXCLUDED",
                  third_round_model=None, source_model=None, model_calls=0, model_cost_usd=0,
                  source_claude_r2_context_digest=stable_digest(context))
    return result


def _validate_policy_r3_result(result, source):
    if not _PDF_ONLY_R3_POLICY_ENABLED:
        raise RuntimeError("PDF-only comparison policy result is not enabled")
    pdf_only_policy.validate_exclusion_result(result, result, source["receipt"])
    expected = {"final_status": "EXCLUDE", "third_round_status": "SOURCE_POLICY_EXCLUDED",
                "third_round_model": None, "source_model": None,
                "full_text_characters_reviewed": 0, "source_identifier": source["pmcid"]}
    if any(result.get(key) != value for key, value in expected.items()):
        raise RuntimeError("PDF-only source policy cannot claim a Gemini review")


def _register_r3_source(
    output_dir: Path,
    pmcid: str,
    expected_pmid: str,
    text: str,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    candidate = _canonical_source_manifest_entry(
        pmcid, expected_pmid, text, receipt
    )
    path = output_dir / "r3_source_manifest.json"
    with _WRITE_LOCK:
        manifest = load_json(path, {})
        if not isinstance(manifest, dict):
            raise RuntimeError("Gemini R3 source manifest is malformed")
        existing = manifest.get(candidate["pmcid"])
        if existing:
            if existing != candidate:
                raise OperationalProblem(
                    "Verified PMC source or exact receipt changed after canonicalization: "
                    + candidate["pmcid"]
                )
            return existing
        manifest[candidate["pmcid"]] = candidate
        save_json(path, dict(sorted(manifest.items())))
    return candidate


def _r3_source_binding(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "pmc_source_status": source.get("status", "verified_full_text"),
        **{
            result_field: source.get(source_field)
            for result_field, source_field in R3_SOURCE_BINDING_FIELDS.items()
        },
    }


def _validate_r3_source_proofs(
    results: Iterable[dict[str, Any]],
    source_manifest: dict[str, dict[str, Any]],
    *,
    exact_coverage: bool,
) -> None:
    rows = list(results)
    malformed_manifest: list[str] = []
    for manifest_pmcid, source in source_manifest.items():
        receipt = source.get("receipt") if isinstance(source, dict) else None
        if isinstance(source, dict) and source.get("status") == pdf_only_policy.STATUS:
            try:
                if source != _policy_source_manifest_entry(manifest_pmcid, source.get("pmid"), receipt):
                    raise ValueError("PDF-only policy source manifest changed")
            except (ValueError, RuntimeError, KeyError, TypeError):
                malformed_manifest.append(str(manifest_pmcid))
            continue
        try:
            canonical_pmcid = _normalise_pmcid(manifest_pmcid)
            canonical_pmid = _normalise_pmid(source.get("pmid"))
        except (AttributeError, ValueError):
            malformed_manifest.append(str(manifest_pmcid))
            continue
        if not isinstance(receipt, dict):
            malformed_manifest.append(str(manifest_pmcid))
            continue
        receipt_without_digest = {
            key: value for key, value in receipt.items() if key != "receipt_digest"
        }
        if (
            canonical_pmcid != manifest_pmcid
            or source.get("pmcid") != canonical_pmcid
            or receipt.get("pmcid") != canonical_pmcid
            or receipt.get("pmid") != canonical_pmid
            or source.get("status") != "verified_full_text"
            or receipt.get("status") != "verified_full_text"
            or receipt.get("identity_verified") is not True
            or receipt.get("direct_article_body_verified") is not True
            or source.get("source_format")
            not in {"jats_xml", "pmc_html", "pmc_pdf"}
            or source.get("source_format") != receipt.get("source_format")
            or source.get("source_route") != receipt.get("source_route")
            or source.get("characters") != receipt.get("characters")
            or int(source.get("characters") or 0)
            < monthly_evidence_update.PMC_MINIMUM_TEXT_CHARACTERS
            or source.get("sha256") != receipt.get("text_sha256")
            or source.get("raw_sha256") != receipt.get("raw_sha256")
            or source.get("receipt_digest") != receipt.get("receipt_digest")
            or receipt.get("receipt_digest") != stable_digest(receipt_without_digest)
            or not re.fullmatch(r"[0-9a-f]{64}", str(source.get("sha256") or ""))
            or not re.fullmatch(
                r"[0-9a-f]{64}", str(source.get("raw_sha256") or "")
            )
        ):
            malformed_manifest.append(str(manifest_pmcid))
    if malformed_manifest:
        raise RuntimeError(
            "Gemini R3 source manifest has invalid exact proof(s): "
            + ", ".join(malformed_manifest[:10])
        )
    completed_pmcids = {str(row.get("pmcid") or "") for row in rows}
    missing = completed_pmcids - set(source_manifest)
    extra = set(source_manifest) - completed_pmcids if exact_coverage else set()
    if missing or extra:
        raise RuntimeError(
            "Gemini R3 source-manifest coverage differs from completed results: "
            f"missing={sorted(missing)}, extra={sorted(extra)}"
        )
    stale: list[str] = []
    for row in rows:
        source = source_manifest[str(row.get("pmcid") or "")]
        if source.get("status") == pdf_only_policy.STATUS:
            _validate_policy_r3_result(row, source)
        mismatches = [
            field
            for field, value in _r3_source_binding(source).items()
            if row.get(field) != value
        ]
        if row.get("pmid") != source.get("pmid"):
            mismatches.append("pmid")
        if row.get("source_identifier") != source.get("pmcid"):
            mismatches.append("source_identifier")
        if mismatches:
            stale.append(f"{row.get('context_id')}:{','.join(mismatches)}")
    if stale:
        raise RuntimeError(
            "Gemini R3 result/source proof mismatch: " + " | ".join(stale[:5])
        )


def _validate_r3_progress_lineage(
    progress: Iterable[dict[str, Any]],
    gated: dict[str, dict[str, Any]],
) -> None:
    stale: list[str] = []
    for row in progress:
        context_id = str(row.get("context_id") or "")
        source = gated.get(context_id)
        if source is None:
            stale.append(f"{context_id}:not_gated")
            continue
        mismatches = [
            field
            for field in ("pmid", "pmcid", "exposure", "cancer", "outcome")
            if row.get(field) != source.get(field)
        ]
        if row.get("source_claude_r2_context_digest") != stable_digest(source):
            mismatches.append("source_claude_r2_context_digest")
        if row.get("pmc_source_status") == pdf_only_policy.STATUS and (
                not _PDF_ONLY_R3_POLICY_ENABLED or source.get("eligibility") != "INCLUDE"
                or source.get("full_text_eligible") is not True):
            mismatches.append("source_policy_gate")
        if mismatches:
            stale.append(f"{context_id}:{','.join(mismatches)}")
    if stale:
        raise RuntimeError(
            "Gemini R3 progress is detached from its sealed Claude R2 contexts: "
            + " | ".join(stale[:5])
        )


def _revalidate_completed_r3_sources(
    output_dir: Path,
    progress: Iterable[dict[str, Any]],
    source_manifest: dict[str, dict[str, Any]],
) -> None:
    """Re-read every completed raw PMC artifact and reproduce its exact proof."""
    progress = list(progress)
    identities: dict[str, set[str]] = defaultdict(set)
    for row in progress:
        identities[str(row.get("pmcid") or "")].add(str(row.get("pmid") or ""))
    for pmcid, pmids in sorted(identities.items()):
        if len(pmids) != 1:
            raise RuntimeError(
                f"Completed PMCID has ambiguous PMID lineage: {pmcid} -> {sorted(pmids)}"
            )
        expected_pmid = next(iter(pmids))
        if source_manifest.get(pmcid, {}).get("status") == pdf_only_policy.STATUS:
            if not _PDF_ONLY_R3_POLICY_ENABLED:
                raise OperationalProblem("PDF-only comparison source policy is not enabled")
            receipt = pdf_only_policy.load_pdf_only_source(
                output_dir / "verified_pmc_sources" / pmcid,
                pmcid=pmcid, pmid=expected_pmid,
                identity=_source_identity(output_dir, expected_pmid))
            if receipt is None or source_manifest[pmcid] != _policy_source_manifest_entry(
                    pmcid, expected_pmid, receipt):
                raise OperationalProblem("Completed PDF-only policy source proof changed: " + pmcid)
            continue
        with _source_lock(_normalise_pmcid(pmcid)):
            loaded = _load_cached_verified_source(
                output_dir, _normalise_pmcid(pmcid), _normalise_pmid(expected_pmid)
            )
        if loaded is None:
            raise OperationalProblem(
                f"Completed R3 source artifacts are missing for {pmcid}/{expected_pmid}"
            )
        text, receipt = loaded
        reproduced = _canonical_source_manifest_entry(
            pmcid, expected_pmid, text, receipt
        )
        if source_manifest.get(_normalise_pmcid(pmcid)) != reproduced:
            raise OperationalProblem(
                f"Completed R3 source proof no longer matches raw artifacts for {pmcid}/{expected_pmid}"
            )
    replay_dir = output_dir / "gemini_response_replay"
    if any(row.get("gemini_cached_response_replay") for row in progress) or any(replay_dir.glob("*.json")):
        from scripts.ibd_gemini_cache_replay import revalidate_replay_proofs
        revalidate_replay_proofs(output_dir, sys.modules[__name__], progress, source_manifest)


def _exact_pmc_get(
    url: str,
    *,
    accept: str,
    cookie: str = "",
) -> tuple[bytes, dict[str, Any]]:
    headers = {
        "Accept": accept,
        "User-Agent": "MetaGut-ClaudeGemini-source-audit/1.0",
    }
    if cookie:
        headers["Cookie"] = cookie
    response = httpx.get(
        url,
        headers=headers,
        follow_redirects=False,
        timeout=httpx.Timeout(60.0),
    )
    body = response.content
    receipt = {
        "url": url,
        "status": response.status_code,
        "content_type": re.sub(r"\s+", " ", str(response.headers.get("content-type") or "")).strip(),
        "bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "redirected": bool(response.is_redirect),
        "location": re.sub(r"\s+", " ", str(response.headers.get("location") or "")).strip(),
        "accept": accept,
        "cookie_sent": bool(cookie),
    }
    if response.status_code != 200 or response.is_redirect:
        raise OperationalProblem(
            f"Official PMC GET failed closed: {response.status_code} {url}"
        )
    return body, receipt


def _download_official_pmc_pdf_once(
    pdf_url: str,
) -> tuple[bytes, dict[str, Any]]:
    challenge_raw, challenge_transport = _exact_pmc_get(
        pdf_url, accept="application/pdf"
    )
    if "application/pdf" in challenge_transport["content_type"].casefold():
        return challenge_raw, {
            "download_transport": challenge_transport,
            "challenge": None,
            "pow_solved": False,
            "cookie_name": None,
            "cookie_value_sha256": None,
            "direct_pdf_without_pow": True,
        }
    challenge = validate_pow_challenge(challenge_raw)
    solution = solve_pow_challenge(challenge)
    cookie = f"{POW_COOKIE_NAME}={pow_cookie_value(challenge, solution)}"
    pdf_bytes, pdf_transport = _exact_pmc_get(
        pdf_url, accept="application/pdf", cookie=cookie
    )
    if "application/pdf" not in pdf_transport["content_type"].casefold():
        raise OperationalProblem("Official PMC PDF content type is invalid")
    return pdf_bytes, {
        "challenge_transport": challenge_transport,
        "challenge": challenge,
        "pow_solved": True,
        "download_transport": pdf_transport,
        "cookie_name": POW_COOKIE_NAME,
        "cookie_value_sha256": hashlib.sha256(cookie.encode("utf-8")).hexdigest(),
    }


def _save_verified_source(
    source_dir: Path,
    *,
    raw_path: Path,
    raw_bytes: bytes,
    text: str,
    receipt: dict[str, Any],
    extra_files: Iterable[tuple[Path, bytes]] = (),
) -> tuple[str, dict[str, Any]]:
    normalized = text.rstrip() + "\n"
    _save_bytes(raw_path, raw_bytes)
    for path, material in extra_files:
        _save_bytes(path, material)
    _save_bytes(source_dir / "body.txt", normalized.encode("utf-8"))
    save_json(source_dir / "receipt.json", receipt)
    return normalized, receipt


def _load_cached_verified_source(
    output_dir: Path,
    pmcid: str,
    expected_pmid: str,
) -> tuple[str, dict[str, Any]] | None:
    source_dir = output_dir / "verified_pmc_sources" / pmcid
    receipt = load_json(source_dir / "receipt.json", {})
    text_path = source_dir / "body.txt"
    if not text_path.exists():
        return None
    text_bytes = text_path.read_bytes()
    source_format = str(receipt.get("source_format") or "")
    embedded = receipt.get("embedded_source_receipt")
    try:
        if source_format == "jats_xml" and (source_dir / "article.xml").exists():
            raw = (source_dir / "article.xml").read_bytes()
            extracted, expected_embedded = screening_contract.validate_pmc_receipt(
                raw,
                text_bytes,
                embedded,
                expected_pmcid=pmcid,
                expected_pmid=expected_pmid,
                minimum_characters=monthly_evidence_update.PMC_MINIMUM_TEXT_CHARACTERS,
            )
        elif source_format == "pmc_html" and (source_dir / "article.html").exists():
            raw = (source_dir / "article.html").read_bytes()
            extracted, expected_embedded = screening_contract.validate_pmc_html_receipt(
                raw,
                text_bytes,
                embedded,
                expected_pmcid=pmcid,
                expected_pmid=expected_pmid,
                minimum_characters=monthly_evidence_update.PMC_MINIMUM_TEXT_CHARACTERS,
            )
        elif source_format == "pmc_pdf" and (source_dir / "article.pdf").exists() and (source_dir / "source.html").exists():
            raw = (source_dir / "article.pdf").read_bytes()
            identity = _source_identity(output_dir, expected_pmid)
            extracted, expected_embedded = validate_pmc_pdf_receipt(
                (source_dir / "source.html").read_bytes(),
                raw,
                text_bytes,
                embedded,
                expected_pmcid=pmcid,
                expected_pmid=expected_pmid,
                expected_title=identity["title"],
                expected_doi=identity["doi"],
            )
        else:
            return None
    except (ValueError, PmcPdfContractError) as exc:
        raise OperationalProblem(
            f"Cached verified source failed revalidation for {pmcid}/{expected_pmid}: {safe_error(exc)}"
        ) from exc
    expected_unified = _unified_source_receipt(
        pmcid=pmcid,
        pmid=expected_pmid,
        source_format=source_format,
        source_route=str(receipt.get("source_route") or "cached_revalidation"),
        text=extracted,
        raw_bytes=raw,
        embedded_receipt=expected_embedded,
        retrieval_requests=int(receipt.get("retrieval_requests") or 0),
    )
    # The normalized scientific source must be identical; transport metadata
    # may be upgraded without changing the reviewed text.
    if receipt.get("receipt_digest") and receipt != expected_unified:
        raise OperationalProblem(
            f"Cached verified source receipt differs for {pmcid}/{expected_pmid}"
        )
    if not receipt.get("receipt_digest"):
        save_json(source_dir / "receipt.json", expected_unified)
    return extracted.rstrip() + "\n", expected_unified


def _verified_pmc_text_unlocked(
    output_dir: Path,
    pmcid: str,
    expected_pmid: str,
) -> tuple[str, dict[str, Any]]:
    source_dir = output_dir / "verified_pmc_sources" / pmcid
    legacy_xml = source_dir / "article.xml"
    if legacy_xml.exists() and not (source_dir / "receipt.json").exists():
        raw = legacy_xml.read_bytes()
        try:
            text, embedded = screening_contract.validate_and_extract_jats(
                raw,
                expected_pmcid=pmcid,
                expected_pmid=expected_pmid,
                minimum_characters=monthly_evidence_update.PMC_MINIMUM_TEXT_CHARACTERS,
            )
        except ValueError as exc:
            raise OperationalProblem(
                f"Cached JATS failed exact revalidation for {pmcid}/{expected_pmid}: {safe_error(exc)}"
            ) from exc
        receipt = _unified_source_receipt(
            pmcid=pmcid,
            pmid=expected_pmid,
            source_format="jats_xml",
            source_route="cached_jats_revalidation",
            text=text,
            raw_bytes=raw,
            embedded_receipt=embedded,
            retrieval_requests=0,
        )
        return _save_verified_source(
            source_dir,
            raw_path=legacy_xml,
            raw_bytes=raw,
            text=text,
            receipt=receipt,
        )
    cached = _load_cached_verified_source(output_dir, pmcid, expected_pmid)
    if cached is not None and (not _PDF_ONLY_R3_POLICY_ENABLED
                               or cached[1].get("source_format") != "pmc_pdf"):
        return cached
    if _PDF_ONLY_R3_POLICY_ENABLED:
        policy_receipt = pdf_only_policy.load_pdf_only_source(
            source_dir, pmcid=pmcid, pmid=expected_pmid,
            identity=_source_identity(output_dir, expected_pmid))
        if policy_receipt is not None:
            return "", policy_receipt
    source_dir.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    request_count = 0
    jats_raw: bytes | None = None

    try:
        with _configured_local_entrez():
            raw, requests = monthly_evidence_update.fetch_pmc_full_text(pmcid)
        jats_raw = raw
        request_count += int(requests)
        text, embedded = screening_contract.validate_and_extract_jats(
            raw,
            expected_pmcid=pmcid,
            expected_pmid=expected_pmid,
            minimum_characters=monthly_evidence_update.PMC_MINIMUM_TEXT_CHARACTERS,
        )
        receipt = _unified_source_receipt(
            pmcid=pmcid,
            pmid=expected_pmid,
            source_format="jats_xml",
            source_route="ncbi_pmc_efetch_jats",
            text=text,
            raw_bytes=raw,
            embedded_receipt=embedded,
            retrieval_requests=request_count,
        )
        return _save_verified_source(
            source_dir,
            raw_path=source_dir / "article.xml",
            raw_bytes=raw,
            text=text,
            receipt=receipt,
        )
    except Exception as exc:
        failures.append("jats=" + safe_error(exc))

    html_raw: bytes | None = None
    try:
        html_raw, requests = monthly_evidence_update.fetch_pmc_html_full_text(pmcid)
        request_count += int(requests)
        text, embedded = screening_contract.validate_and_extract_pmc_html(
            html_raw,
            expected_pmcid=pmcid,
            expected_pmid=expected_pmid,
            minimum_characters=monthly_evidence_update.PMC_MINIMUM_TEXT_CHARACTERS,
        )
        receipt = _unified_source_receipt(
            pmcid=pmcid,
            pmid=expected_pmid,
            source_format="pmc_html",
            source_route="canonical_official_pmc_html",
            text=text,
            raw_bytes=html_raw,
            embedded_receipt=embedded,
            retrieval_requests=request_count,
        )
        return _save_verified_source(
            source_dir,
            raw_path=source_dir / "article.html",
            raw_bytes=html_raw,
            text=text,
            receipt=receipt,
        )
    except Exception as exc:
        failures.append("html=" + safe_error(exc))

    if _PDF_ONLY_R3_POLICY_ENABLED:
        identity = _source_identity(output_dir, expected_pmid)
        for material, source_format in ((jats_raw, "xml"), (html_raw, "html")):
            if material is not None:
                policy_receipt = pdf_only_policy.persist_pdf_only_source(
                    source_dir, material, source_format, pmcid=pmcid,
                    pmid=expected_pmid, identity=identity)
                if policy_receipt is not None:
                    return "", policy_receipt

    try:
        identity = _source_identity(output_dir, expected_pmid)
        if html_raw is None:
            html_raw, _transport = _exact_pmc_get(
                f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/",
                accept="text/html,application/xhtml+xml",
            )
            request_count += 1
        link = validate_pmc_pdf_link_html(
            html_raw,
            expected_pmcid=pmcid,
            expected_pmid=expected_pmid,
            expected_title=identity["title"],
            expected_doi=identity["doi"],
        )
        pdf_url = str(link["pdf_url"])
        first_pdf, _first_transport = _download_official_pmc_pdf_once(pdf_url)
        request_count += 2
        time.sleep(0.36)
        second_pdf, _second_transport = _download_official_pmc_pdf_once(pdf_url)
        request_count += 2
        if first_pdf != second_pdf:
            raise OperationalProblem(
                "Two independent official PMC PDF downloads differ"
            )
        text, embedded = validate_and_extract_pmc_pdf(
            html_raw,
            first_pdf,
            expected_pmcid=pmcid,
            expected_pmid=expected_pmid,
            expected_title=identity["title"],
            expected_doi=identity["doi"],
        )
        receipt = _unified_source_receipt(
            pmcid=pmcid,
            pmid=expected_pmid,
            source_format="pmc_pdf",
            source_route="canonical_pmc_html_declared_verified_pdf",
            text=text,
            raw_bytes=first_pdf,
            embedded_receipt=embedded,
            retrieval_requests=request_count,
        )
        return _save_verified_source(
            source_dir,
            raw_path=source_dir / "article.pdf",
            raw_bytes=first_pdf,
            text=text,
            receipt=receipt,
            extra_files=((source_dir / "source.html", html_raw),),
        )
    except Exception as exc:
        failures.append("pdf=" + safe_error(exc))
    raise OperationalProblem(
        f"No verified official full text for {pmcid}/{expected_pmid}: "
        + " | ".join(failures)
    )


def _verified_pmc_text(
    output_dir: Path,
    pmcid: str,
    expected_pmid: str,
) -> tuple[str, dict[str, Any]]:
    canonical = _normalise_pmcid(pmcid)
    normalized_pmid = _normalise_pmid(expected_pmid)
    with _source_lock(canonical):
        return _verified_pmc_text_unlocked(
            output_dir, canonical, normalized_pmid
        )


def _r3_prompt(contexts: dict[str, dict[str, Any]], full_text: str) -> str:
    compact = [
        {
            "context_id": item["context_id"],
            "pmid": item["pmid"],
            "pmcid": item["pmcid"],
            "title": item["title"],
            "exposure": item["exposure"],
            "cancer": item["cancer"],
            "outcome": item.get("outcome") or "Incidence",
            "abstract_screen_reason": item.get("reason") or "",
            "r2_estimate_identity_digest": (
                screening_contract.estimate_identity_digest(
                    item.get("extraction") or {}
                )
            ),
            "r2_extraction": item.get("extraction") or {},
            "parallel_r3_gate_reasons": item.get("parallel_r3_gate_reasons") or [],
            "missing_quantitative_fields": item.get("missing_quantitative_fields") or [],
            "abstract_jbi_grade": (item.get("jbi") or {}).get("grade"),
        }
        for item in contexts.values()
    ]
    return (
        monthly_evidence_update.FULL_TEXT_INSTRUCTIONS
        + monthly_evidence_update.RECLASSIFICATION_ROLE_INSTRUCTIONS
        + "\n\nCONTEXTS:\n"
        + json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        + "\n\nFULL ARTICLE TEXT:\n"
        + full_text
    )


def _normalise_r3_payload(
    payload: dict[str, Any],
    expected: dict[str, dict[str, Any]],
    *,
    pmcid: str,
    source_sha256: str,
    full_text_characters: int,
) -> list[dict[str, Any]]:
    rows = screening_contract.exact_model_results(payload, expected)
    results: list[dict[str, Any]] = []
    for raw in rows:
        context_id = str(raw.get("context_id") or "")
        base = expected[context_id]
        status = re.sub(
            r"[^A-Z]+", "_", str(raw.get("status") or "").strip().upper()
        ).strip("_")
        if (
            base.get("is_mendelian_randomization")
            or monthly_evidence_update.GENETIC_FOCUS_TITLE_PATTERN.search(
                str(base.get("title") or "")
            )
        ):
            status = "EXCLUDE"
            raw["exclusion_code"] = "S2-GENETIC-FOCUS"
        if status not in {"INCLUDE_META", "ELIGIBLE_NOT_POOLABLE", "EXCLUDE"}:
            raise ValueError(f"Invalid full-text status for {context_id}: {status!r}")
        code = str(raw.get("exclusion_code") or "").strip().upper() or None
        code = R3_EXPOSURE_MISMATCH_CODE_ALIASES.get(code, code)
        if status == "EXCLUDE" and code not in monthly_evidence_update.EXCLUSION_CODES:
            raise ValueError(f"Invalid full-text exclusion code for {context_id}: {code!r}")
        reason = re.sub(r"\s+", " ", str(raw.get("reason") or "")).strip()
        if status == "EXCLUDE":
            reason = monthly_evidence_update.context_specific_exclusion_reason(
                reason, base["exposure"], base["cancer"]
            )
            if not reason:
                raise ValueError(
                    f"Full-text excluded context {context_id} lacks a reason"
                )
            extraction = None
            jbi = None
            reaffirmed = False
            estimate_source = None
        else:
            if not reason:
                raise ValueError(f"Eligible full-text context {context_id} lacks a reason")
            reaffirmed = screening_contract.strict_bool(
                raw.get("reaffirms_r2_estimate"),
                "reaffirms_r2_estimate",
            )
            extraction, estimate_source = screening_contract.merge_r3_estimate_bundle(
                base.get("extraction") or {},
                (monthly_evidence_update.normalize_effective_extraction(raw.get("extraction"), raw)
                 if _GEMINI_CACHE_REPLAY_ENABLED and not reaffirmed else raw.get("extraction")),
                reaffirms_r2_estimate=reaffirmed,
                claimed_r2_identity_digest=raw.get("r2_estimate_identity_digest"),
            )
            jbi = monthly_evidence_update.normalise_jbi(raw.get("jbi"))
            holder = {"extraction": extraction}
            monthly_evidence_update.add_wald_confidence_interval(holder)
            monthly_evidence_update.add_wald_p_value(holder)
            extraction["estimate_identity_digest"] = (
                screening_contract.estimate_identity_digest(extraction)
            )
            extraction["estimate_bundle_digest"] = (
                screening_contract.estimate_bundle_digest(extraction)
            )
            status = (
                "INCLUDE_META"
                if monthly_evidence_update.is_poolable(extraction, jbi)
                else "ELIGIBLE_NOT_POOLABLE"
            )
        results.append(
            {
                **base,
                "full_text_status": status,
                "final_status": status,
                "exclusion_code": code if status == "EXCLUDE" else None,
                "reason": reason,
                "extraction": extraction,
                "jbi": jbi,
                "reaffirms_r2_estimate": reaffirmed,
                "r2_estimate_identity_digest": (
                    screening_contract.estimate_identity_digest(
                        base.get("extraction") or {}
                    )
                ),
                "r3_estimate_source": estimate_source,
                "full_text_characters_reviewed": full_text_characters,
                "pmc_source_status": "verified_full_text",
                "pmc_source_sha256": source_sha256,
                "source_identifier": pmcid,
            }
        )
    return sorted(results, key=lambda item: item["context_id"])


def _make_r3_units(
    gated: dict[str, dict[str, Any]],
    completed_context_ids: set[str],
    *,
    max_contexts_per_unit: int = R3_MAX_CONTEXTS_PER_UNIT,
) -> list[dict[str, Any]]:
    """Split each canonical PMCID into deterministic bounded context units."""
    if max_contexts_per_unit < 1:
        raise ValueError("max_contexts_per_unit must be positive")
    grouped: dict[str, list[str]] = defaultdict(list)
    pmids_by_pmcid: dict[str, set[str]] = defaultdict(set)
    for context_id, row in gated.items():
        if context_id in completed_context_ids:
            continue
        pmcid = _normalise_pmcid(row.get("pmcid"))
        grouped[pmcid].append(context_id)
        pmids_by_pmcid[pmcid].add(str(row.get("pmid") or ""))
    units: list[dict[str, Any]] = []
    for pmcid in sorted(grouped):
        if len(pmids_by_pmcid[pmcid]) != 1:
            raise OperationalProblem(
                f"One canonical PMCID mapped to multiple PMIDs: {pmcid} -> "
                f"{sorted(pmids_by_pmcid[pmcid])}"
            )
        contexts = sorted(grouped[pmcid])
        for offset in range(0, len(contexts), max_contexts_per_unit):
            units.append(
                {
                    "pmcid": pmcid,
                    "pmid": next(iter(pmids_by_pmcid[pmcid])),
                    "context_ids": contexts[offset : offset + max_contexts_per_unit],
                }
            )
    flattened = [context_id for unit in units for context_id in unit["context_ids"]]
    expected_pending = sorted(set(gated) - completed_context_ids)
    if sorted(flattened) != expected_pending or len(flattened) != len(set(flattened)):
        raise RuntimeError("Bounded R3 units do not exactly partition pending contexts")
    return units


def policy_r3_resume_view(r2, routed, progress_packet, *, protected_context_ids=()):
    """Keep accepted Gemini reviews and retire only quantitatively solved R2 gaps."""
    original_gated = {r["context_id"]: r for r in routed if r.get("full_text_eligible")}
    original_lineage = _r3_lineage(r2, routed)
    old_rows = [r for r in progress_packet.get("results", []) if isinstance(r, dict)]
    completed = {str(r.get("context_id")) for r in old_rows}
    gated = {cid: row for cid, row in original_gated.items() if cid in completed or cid in protected_context_ids or r3_gate_reasons(row)}
    lineage = _r3_lineage(r2, gated.values())
    matches = any(all(progress_packet.get(k) == v for k, v in candidate.items()) for candidate in (original_lineage, lineage))
    if old_rows and not matches:
        raise RuntimeError("Saved Gemini reviews do not match original or current policy lineage")
    progress = {str(r["context_id"]): r for r in old_rows if str(r.get("context_id")) in gated} if matches else {}
    _validate_r3_progress_lineage(progress.values(), original_gated)
    return gated, lineage, progress, sorted(set(original_gated) - set(gated))


def run_r3(
    output_dir: Path = OUTPUT_DIR,
    *,
    workers: int = 1,
    max_units: int = 0,
    max_contexts_per_unit: int = R3_MAX_CONTEXTS_PER_UNIT,
    client: OpenAI | None = None,
    source_loader: Callable[[Path, str, str], tuple[str, dict[str, Any]]] = _verified_pmc_text,
) -> dict[str, Any]:
    _assert_no_live_gateway_writer(output_dir)
    r2, routed_r2 = _sealed_complete_r2_for_r3(output_dir)
    _initialize_first_r3_problem_ledger(output_dir, r2)
    migrate_source_verification_failures(output_dir)
    _assert_no_live_gateway_writer(output_dir)
    _reconcile_all_gateway_cache_receipts(output_dir)
    audit_model_cache_acceptance(output_dir)
    progress_path = output_dir / "gemini_r3_progress.json"
    progress_packet = load_json(progress_path, {})
    protected = set()
    for problem in load_json(output_dir / "screening_problem_ledger.json", {}).get("unresolved", []):
        if re.search(r"changed|contradict|incoherent|different.*(?:estimate|identity)|identity.*changed|invalid exclusion", str(problem.get("error") or ""), re.I):
            protected.update(problem.get("context_ids") or [])
    gated, lineage, progress, bypassed = policy_r3_resume_view(r2, routed_r2, progress_packet, protected_context_ids=protected)
    save_json(output_dir / "r3_poolability_route_migration.json", {
        "policy_version": monthly_evidence_update.poolability_policy.VERSION,
        "source_claude_r2_results_digest": stable_digest(r2),
        "accepted_gemini_reviews_preserved": len(progress),
        "r2_sufficient_without_new_r3_context_ids": bypassed,
        "original_machine_answers_modified": False,
        "new_lineage": lineage,
    })
    _validate_r3_progress_lineage(progress.values(), gated)
    source_manifest = load_json(output_dir / "r3_source_manifest.json", {})
    if not isinstance(source_manifest, dict):
        raise RuntimeError("Gemini R3 source manifest is malformed")
    _validate_r3_source_proofs(
        progress.values(), source_manifest, exact_coverage=False
    )
    _revalidate_completed_r3_sources(
        output_dir, progress.values(), source_manifest
    )
    recover_interrupted_active_dispatch(
        output_dir,
        stage="gemini_r3",
        model=GEMINI_R3_MODEL,
        expected=gated,
        completed_context_ids=progress,
    )
    units = _make_r3_units(
        gated,
        set(progress),
        max_contexts_per_unit=max_contexts_per_unit,
    )
    total_pending_units = len(units)
    if max_units > 0:
        units = units[:max_units]
    gateway = client or (_configure_client() if units and not _PDF_ONLY_R3_POLICY_ENABLED else None)
    gateway_lock = threading.Lock()

    def process(unit: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        nonlocal gateway
        pmcid = str(unit["pmcid"])
        context_ids = list(unit["context_ids"])
        expected = {context_id: gated[context_id] for context_id in context_ids}
        expected_pmid = str(unit["pmid"])
        try:
            text, source_receipt = source_loader(output_dir, pmcid, expected_pmid)
            canonical_source = _register_r3_source(
                output_dir, pmcid, expected_pmid, text, source_receipt
            )
        except SourceVerificationProblem:
            raise
        except Exception as exc:
            raise SourceVerificationProblem(str(exc)) from exc
        if canonical_source.get("status") == pdf_only_policy.STATUS:
            results = [_policy_r3_result(context, canonical_source) for context in expected.values()]
            _validate_r3_source_proofs(results, {pmcid: canonical_source}, exact_coverage=True)
            _update_pmc_receipt_index(output_dir)
            return _work_unit_key("gemini_r3", context_ids), results
        if gateway is None:
            with gateway_lock:
                if gateway is None:
                    gateway = _configure_client()
        source_sha256 = str(canonical_source["sha256"])

        def validate_and_bind(payload: dict[str, Any]) -> list[dict[str, Any]]:
            rows = _normalise_r3_payload(
                payload,
                expected,
                pmcid=pmcid,
                source_sha256=source_sha256,
                full_text_characters=len(text),
            )
            binding = _r3_source_binding(canonical_source)
            for result in rows:
                result.update(binding)
                result["third_round_status"] = "COMPLETED"
                result["third_round_model"] = GEMINI_R3_MODEL
                result["source_claude_r2_context_digest"] = stable_digest(
                    gated[result["context_id"]]
                )
            return rows

        results = _call_gateway_json(
            gateway,
            output_dir=output_dir,
            stage="gemini_r3",
            model=GEMINI_R3_MODEL,
            system=monthly_evidence_update.FULL_TEXT_SYSTEM,
            prompt=_r3_prompt(expected, text),
            context_ids=context_ids,
            exposure_weights=dict(Counter(item["exposure"] for item in expected.values())),
            source_sha256=source_sha256,
            validator=validate_and_bind,
        )
        _validate_r3_source_proofs(
            results, {pmcid: canonical_source}, exact_coverage=True
        )
        _update_pmc_receipt_index(output_dir)
        # Problem identity intentionally omits the source digest, so a later
        # successful verified retrieval resolves an earlier retrieval failure.
        return _work_unit_key("gemini_r3", context_ids), results

    def persist(stopped_reason: str) -> None:
        manifest = load_json(output_dir / "r3_source_manifest.json", {})
        if not isinstance(manifest, dict):
            raise RuntimeError("Gemini R3 source manifest is malformed")
        complete = len(progress) == len(gated)
        _validate_r3_source_proofs(
            progress.values(), manifest, exact_coverage=complete
        )
        packet = {
            "schema_version": 2,
            "updated_at": now(),
            "track": "gemini",
            "model": GEMINI_R3_MODEL,
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "protocol_version": PROTOCOL_VERSION,
            **lineage,
            "max_contexts_per_work_unit": max_contexts_per_unit,
            "pending_work_units_at_invocation": total_pending_units,
            "known_gated_contexts": len(gated),
            "completed_contexts": len(progress),
            "status": "complete" if complete else "partial",
            "stopped_reason": stopped_reason,
            "source_manifest_digest": stable_digest(manifest),
            "results": sorted(progress.values(), key=lambda item: item["context_id"]),
        }
        save_json(progress_path, packet)
        r2_complete = (output_dir / "claude_r2_results.json").exists()
        if r2_complete and len(progress) == len(gated):
            if set(progress) != set(gated):
                raise RuntimeError(
                    "Gemini R3 final context IDs do not exactly equal the sealed gate"
                )
            final = dict(packet)
            final["created_at"] = now()
            final["status_counts"] = dict(Counter(item.get("full_text_status") for item in progress.values()))
            save_json(output_dir / "gemini_r3_results.json", final)
        write_outputs_and_state(output_dir, stopped_reason=stopped_reason)

    def success(key: str, results: list[dict[str, Any]]) -> None:
        with _WRITE_LOCK:
            progress.update({item["context_id"]: item for item in results})
            _resolve_problems_by_completed_contexts(
                output_dir,
                stage="gemini_r3",
                completed_context_ids=progress,
            )
            persist("r3_running")

    def error(unit: dict[str, Any], exc: BaseException) -> None:
        context_ids = list(unit["context_ids"])
        # Retrieval failures lack a source digest, so their durable key remains stable.
        key = _work_unit_key("gemini_r3", context_ids)
        classification = _problem_classification(output_dir, key, exc)
        _record_problem(
            output_dir,
            stage="gemini_r3",
            model=GEMINI_R3_MODEL,
            work_unit_key=key,
            context_ids=context_ids,
            error=exc,
            **classification,
        )
        with _WRITE_LOCK:
            persist("r3_unresolved_operational_problems")

    def active(active_units: list[dict[str, Any]]) -> None:
        _write_active_dispatch(
            output_dir,
            stage="gemini_r3",
            model=GEMINI_R3_MODEL,
            units=[
                {
                    "pmcid": unit["pmcid"],
                    "context_ids": list(unit["context_ids"]),
                    "work_unit_key": _work_unit_key(
                        "gemini_r3", unit["context_ids"]
                    ),
                }
                for unit in active_units
            ],
        )

    budget_exhausted = _run_units(
        units, process, success, error, workers, on_active=active
    )
    stopped = (
        "r3_complete"
        if len(progress) == len(gated) and (output_dir / "claude_r2_results.json").exists()
        else "r3_gateway_budget_exceeded" if budget_exhausted
        else "r3_bounded_max_units" if max_units > 0 and total_pending_units > len(units)
        else "r3_waiting_for_r2" if not (output_dir / "claude_r2_results.json").exists()
        else "r3_unresolved_operational_problems"
    )
    with _WRITE_LOCK:
        persist(stopped)
    return load_json(progress_path, {})


def _update_pmc_receipt_index(output_dir: Path) -> None:
    receipts = [
        load_json(path, {})
        for path in sorted((output_dir / "verified_pmc_sources").glob("*/receipt.json"))
    ]
    receipts = [item for item in receipts if isinstance(item, dict) and item.get("pmcid")]
    packet = {
            "schema_version": 1,
            "updated_at": now(),
            "verified_sources": len(receipts),
            "sources": receipts,
        }
    if _PDF_ONLY_R3_POLICY_ENABLED:
        policy_receipts = [load_json(path, {}) for path in sorted(
            (output_dir / "verified_pmc_sources").glob("*/PMC*.pdf_only_policy.json"))]
        packet.update(source_policy_exclusions=len(policy_receipts), policy_sources=policy_receipts)
    save_json(output_dir / "pmc_source_receipts.json", packet)


def _allocated_tokens(total: int, weights: dict[str, int]) -> dict[str, int]:
    positive = {
        str(name): int(weight)
        for name, weight in weights.items()
        if str(name) and int(weight) > 0
    }
    denominator = sum(positive.values())
    if total <= 0 or denominator <= 0:
        return {name: 0 for name in positive}
    allocated = {
        name: total * weight // denominator for name, weight in positive.items()
    }
    remainder = total - sum(allocated.values())
    order = sorted(
        positive,
        key=lambda name: (
            -(total * positive[name] % denominator),
            name.casefold(),
        ),
    )
    for name in order[:remainder]:
        allocated[name] += 1
    return allocated


def _write_cost_files(output_dir: Path) -> None:
    exposures = catalog_exposures()
    receipts_packet = load_json(output_dir / "gateway_receipts.json", {})
    receipts = [item for item in receipts_packet.get("receipts", []) if isinstance(item, dict)]
    unknown_packet = load_json(output_dir / "unknown_billing_receipts.json", {})
    unknown_receipts = [
        item
        for item in unknown_packet.get("receipts", [])
        if isinstance(item, dict)
    ]
    receipts.extend(unknown_receipts)
    totals: dict[str, dict[str, Any]] = {
        exposure: {
            "claude_r2_calls": 0,
            "claude_r2_input_tokens": 0,
            "claude_r2_cached_input_tokens": 0,
            "claude_r2_output_tokens": 0,
            "claude_r2_reasoning_tokens": 0,
            "claude_r2_cost_usd": Decimal("0"),
            "claude_r2_cost_unavailable_calls": 0,
            "gemini_r3_calls": 0,
            "gemini_r3_input_tokens": 0,
            "gemini_r3_cached_input_tokens": 0,
            "gemini_r3_output_tokens": 0,
            "gemini_r3_reasoning_tokens": 0,
            "gemini_r3_cost_usd": Decimal("0"),
            "gemini_r3_cost_unavailable_calls": 0,
        }
        for exposure in exposures
    }
    for receipt in receipts:
        stage = str(receipt.get("stage") or "")
        prefix = "claude_r2" if stage == "claude_r2" else "gemini_r3" if stage == "gemini_r3" else ""
        if not prefix:
            continue
        weights = {
            str(name): int(weight)
            for name, weight in (receipt.get("exposure_weights") or {}).items()
            if str(name) in totals and int(weight) > 0
        }
        usage = receipt.get("usage") or {}
        for exposure in weights:
            totals[exposure][f"{prefix}_calls"] += 1
        for field in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"):
            allocated = _allocated_tokens(int(usage.get(field) or 0), weights)
            for exposure, value in allocated.items():
                totals[exposure][f"{prefix}_{field}"] += value
        cost_raw = receipt.get("response_cost_usd")
        if cost_raw in (None, ""):
            for exposure in weights:
                totals[exposure][f"{prefix}_cost_unavailable_calls"] += 1
        else:
            try:
                cost = Decimal(str(cost_raw))
            except InvalidOperation:
                for exposure in weights:
                    totals[exposure][f"{prefix}_cost_unavailable_calls"] += 1
            else:
                if not cost.is_finite() or cost < 0:
                    for exposure in weights:
                        totals[exposure][f"{prefix}_cost_unavailable_calls"] += 1
                else:
                    denominator = Decimal(sum(weights.values()))
                    for exposure, weight in weights.items():
                        totals[exposure][f"{prefix}_cost_usd"] += cost * Decimal(weight) / denominator

    lines: list[str] = []
    json_rows: list[dict[str, Any]] = []
    for exposure in exposures:
        row = totals[exposure]
        serial: dict[str, Any] = {"exposure": exposure}
        fields: list[str] = [exposure]
        for prefix in ("claude_r2", "gemini_r3"):
            for field in ("calls", "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"):
                value = int(row[f"{prefix}_{field}"])
                serial[f"{prefix}_{field}"] = value
                fields.append(f"{prefix}_{field}={value}")
            unavailable = int(row[f"{prefix}_cost_unavailable_calls"])
            cost = row[f"{prefix}_cost_usd"]
            cost_text = "NA" if unavailable else format(cost.quantize(Decimal("0.0000000001")), "f")
            serial[f"{prefix}_cost_usd"] = None if unavailable else cost_text
            serial[f"{prefix}_cost_unavailable_calls"] = unavailable
            fields.append(f"{prefix}_cost_usd={cost_text}")
            fields.append(f"{prefix}_cost_unavailable_calls={unavailable}")
        lines.append("\t".join(fields))
        json_rows.append(serial)
    _durable_atomic_write_text(COST_PATH, "\n".join(lines) + "\n")
    save_json(
        output_dir / "cost_accounting.json",
        {
            "schema_version": 1,
            "updated_at": now(),
            "exposure_rows": len(json_rows),
            "token_provenance": "gateway response usage as reported; no token approximation",
            "cost_provenance": "x-litellm-response-cost when present; otherwise unavailable, never estimated",
            "unknown_billing_receipts": len(unknown_receipts),
            "unknown_interrupted_active_receipts": sum(
                item.get("billing_status") == "unknown_after_process_interruption"
                for item in unknown_receipts
            ),
            "unknown_gateway_exception_receipts": sum(
                item.get("billing_status") == "unknown_after_gateway_exception"
                for item in unknown_receipts
            ),
            "invalid_or_unaccepted_receipts_retained_for_cost": sum(
                receipt.get("scientific_result_accepted") is False
                for receipt in receipts
            ),
            "rows": json_rows,
        },
    )


def _safe_gateway_identity() -> dict[str, Any]:
    """Return a correlation-safe gateway identity without persisting a secret."""
    values = _allowed_credential_values(
        names=GATEWAY_KEY_NAMES + GATEWAY_BASE_URL_NAMES
    )
    try:
        key_name = next(
            (name for name in GATEWAY_KEY_NAMES if str(values.get(name) or "").strip()),
            "",
        )
        key = _first_credential_value(values, GATEWAY_KEY_NAMES)
        base_url = _first_credential_value(values, GATEWAY_BASE_URL_NAMES)
        if not key or not base_url:
            raise RuntimeError("MetaGut gateway identity is not configured")
        return {
            "credential_file": ("monthly_environment" if os.getenv("MONTHLY_AUTOMATION_REQUIRE_GATE", "").strip().lower() == "true" else "mykey.env"),
            "credential_name": key_name,
            "key_sha256_prefix": hashlib.sha256(key.encode("utf-8")).hexdigest()[:16],
            "base_url": _validated_cornell_base_url(base_url),
            "secret_persisted": False,
        }
    finally:
        values.clear()


def seal_r2_restart_checkpoint(output_dir: Path = OUTPUT_DIR) -> dict[str, Any]:
    """Seal an exact, no-call restart point after infrastructure exhaustion."""
    _assert_no_live_gateway_writer(output_dir)
    migration = migrate_budget_exhaustion_deferrals(output_dir)
    candidates = _load_required_json_object(
        output_dir / "r2_input_candidates.json", "Sealed R2 input candidates"
    )
    first = _load_required_json_object(
        output_dir / "r1_pass_packet.json", "R1 PASS packet"
    )
    progress = _load_required_json_object(
        output_dir / "claude_r2_progress.json", "Claude R2 progress packet"
    )
    expected = _expected_contexts(candidates)
    expected_ids = set(expected)
    rows = [item for item in progress.get("results", []) if isinstance(item, dict)]
    completed_ids = {str(item.get("context_id") or "") for item in rows}
    if (
        not expected_ids
        or int(first.get("pass") or 0) != len(expected_ids)
        or int(progress.get("expected_contexts") or 0) != len(expected_ids)
        or len(completed_ids) != len(rows)
        or "" in completed_ids
        or not completed_ids <= expected_ids
    ):
        raise RuntimeError("Cannot seal restart checkpoint from inconsistent R2 lineage")
    recovered_active = recover_interrupted_active_dispatch(
        output_dir,
        stage="claude_r2",
        model=CLAUDE_R2_MODEL,
        expected=expected,
        completed_context_ids=completed_ids,
    )
    acceptance = audit_model_cache_acceptance(output_dir)
    problem_packet = _load_required_json_object(
        output_dir / "screening_problem_ledger.json", "Screening problem ledger"
    )
    problems = [
        item for item in problem_packet.get("unresolved", []) if isinstance(item, dict)
    ]
    remaining_ids = expected_ids - completed_ids
    problem_ids = {
        str(value)
        for item in problems
        for value in item.get("context_ids", [])
        if str(value)
    }
    if not problem_ids <= remaining_ids:
        raise RuntimeError("Unresolved checkpoint contexts are not pending R2 contexts")
    budget_rows = [
        item
        for item in problems
        if item.get("failure_type") == "infrastructure_budget_exhausted"
    ]
    unknown_rows = [
        item
        for item in problems
        if item.get("failure_type") == "process_interrupted_unknown_billing"
    ]
    budget_ids = {
        str(value)
        for item in budget_rows
        for value in item.get("context_ids", [])
        if str(value)
    }
    unknown_ids = {
        str(value)
        for item in unknown_rows
        for value in item.get("context_ids", [])
        if str(value)
    }
    receipt_packet = _load_required_json_object(
        output_dir / "gateway_receipts.json", "Gateway receipt ledger"
    )
    receipts = [
        item for item in receipt_packet.get("receipts", []) if isinstance(item, dict)
    ]
    cost = sum(
        (
            Decimal(str(item["response_cost_usd"]))
            for item in receipts
            if item.get("response_cost_usd") not in (None, "")
        ),
        Decimal("0"),
    )
    r2_complete = bool(
        not remaining_ids
        and progress.get("status") == "complete"
        and (output_dir / "claude_r2_results.json").exists()
    )
    if r2_complete:
        # Reproduce the post-Wald gate from the authoritative final packet
        # before labeling this checkpoint complete.
        _sealed_complete_r2_for_r3(output_dir)
    checkpoint_status = (
        "r2_complete_sealed"
        if r2_complete
        else "paused_infrastructure_budget_exhausted"
    )
    restart_guard = (
        "R2 is complete; do not dispatch additional Claude R2 calls."
        if r2_complete
        else (
            "Do not dispatch until the authorized Cornell key has renewed budget "
            "or the user authorizes a replacement credential."
        )
    )
    restart_command = (
        ""
        if r2_complete
        else (
            "python scripts/run_claude_gemini_parallel_review.py --stage r2 "
            "--batch-size 8 --workers 4 --max-units 0"
        )
    )
    core = {
        "schema_version": 1,
        "status": checkpoint_status,
        "protocol_version": PROTOCOL_VERSION,
        "publication_date_end": PUBLICATION_DATE_END,
        "model": CLAUDE_R2_MODEL,
        "catalog_exposures": len(catalog_exposures()),
        "source_first_input_digest": first.get("input_digest"),
        "source_r2_input_digest": progress.get("source_r2_input_digest"),
        "source_r2_progress_sha256": file_digest(
            output_dir / "claude_r2_progress.json"
        ),
        "expected_contexts": len(expected_ids),
        "completed_contexts": len(completed_ids),
        "remaining_contexts": len(remaining_ids),
        "completed_context_ids_digest": stable_digest(sorted(completed_ids)),
        "remaining_context_ids_digest": stable_digest(sorted(remaining_ids)),
        "unresolved_units": len(problems),
        "unresolved_contexts": len(problem_ids),
        "unattempted_contexts": len(remaining_ids - problem_ids),
        "budget_deferred_units": len(budget_rows),
        "budget_deferred_contexts": len(budget_ids),
        "budget_deferred_context_ids_digest": stable_digest(sorted(budget_ids)),
        "interrupted_unknown_billing_units": len(unknown_rows),
        "interrupted_unknown_billing_contexts": len(unknown_ids),
        "interrupted_unknown_billing_context_ids_digest": stable_digest(
            sorted(unknown_ids)
        ),
        "other_unresolved_units": len(problems) - len(budget_rows) - len(unknown_rows),
        "normal_gateway_receipts": len(receipts),
        "valid_accepted_receipts": sum(
            item.get("validation_status") == "valid" for item in receipts
        ),
        "invalid_unaccepted_receipts": sum(
            item.get("validation_status") == "invalid" for item in receipts
        ),
        "recorded_gateway_cost_usd": str(cost),
        "model_cache_acceptance_consistency": acceptance,
        "stale_active_units_recovered_as_unknown": recovered_active,
        "budget_classification_migration": migration,
        "gateway_identity": _safe_gateway_identity(),
        "scientific_decisions_changed": False,
        "restart_permitted_now": False,
        "restart_guard": restart_guard,
        "restart_command_after_guard_clears": restart_command,
        "next_stage_command": (
            "python scripts/run_claude_gemini_parallel_review.py --stage r3 "
            "--workers 4 --r3-max-contexts-per-unit 8 --max-units 0"
            if r2_complete
            else ""
        ),
    }
    checkpoint = {
        **core,
        "created_at": now(),
        "checkpoint_digest": stable_digest(core),
    }
    save_json(output_dir / "r2_restart_checkpoint.json", checkpoint)
    write_outputs_and_state(
        output_dir,
        stopped_reason=(
            "r2_checkpoint_complete"
            if r2_complete
            else "paused_infrastructure_budget_exhausted"
        ),
    )
    return checkpoint


def write_outputs_and_state(output_dir: Path, *, stopped_reason: str) -> dict[str, Any]:
    acceptance_consistency = audit_model_cache_acceptance(output_dir)
    r1 = load_json(output_dir / "r1_pass_packet.json", {})
    r2_final = load_json(output_dir / "claude_r2_results.json", {})
    r2_progress = load_json(output_dir / "claude_r2_progress.json", {})
    r2 = (
        r2_final
        if r2_final.get("source_first_input_digest") == r1.get("input_digest")
        else r2_progress
        if r2_progress.get("source_first_input_digest") == r1.get("input_digest")
        else {}
    )
    r3_final = load_json(output_dir / "gemini_r3_results.json", {})
    r3_progress = load_json(output_dir / "gemini_r3_progress.json", {})
    routed_r2 = _canonical_parallel_r3_routes(
        item for item in r2.get("results", []) if isinstance(item, dict)
    )
    current_r3_lineage = _r3_lineage(r2, routed_r2) if r2 else {}
    r3: dict[str, Any] = {}
    for candidate in (r3_final, r3_progress):
        if candidate and all(
            candidate.get(key) == value
            for key, value in current_r3_lineage.items()
        ):
            r3 = candidate
            break
    problem_packet = load_json(output_dir / "screening_problem_ledger.json", {})
    problems = [item for item in problem_packet.get("unresolved", []) if isinstance(item, dict)]
    problem_type_counts = dict(
        sorted(Counter(str(item.get("failure_type") or "unknown") for item in problems).items())
    )
    restart_checkpoint = load_json(output_dir / "r2_restart_checkpoint.json", {})
    unknown_billing_receipts = [
        item
        for item in load_json(
            output_dir / "unknown_billing_receipts.json", {}
        ).get("receipts", [])
        if isinstance(item, dict)
    ]
    r2_results = routed_r2
    r3_results = [item for item in r3.get("results", []) if isinstance(item, dict)]
    claude_exclusions = [
        {
            "context_id": item.get("context_id"),
            "pmid": item.get("pmid"),
            "exposure": item.get("exposure"),
            "cancer": item.get("cancer"),
            "stage": "claude_r2",
            "model": CLAUDE_R2_MODEL,
            "exclusion_code": item.get("exclusion_code"),
            "reason": item.get("reason"),
        }
        for item in r2_results
        if item.get("eligibility") == "EXCLUDE"
    ]
    gemini_exclusions = [
        {
            "context_id": item.get("context_id"),
            "pmid": item.get("pmid"),
            "exposure": item.get("exposure"),
            "cancer": item.get("cancer"),
            "stage": ("r3_source_format_policy" if item.get("pmc_source_status") == pdf_only_policy.STATUS
                      else "gemini_r3"),
            "model": (None if item.get("pmc_source_status") == pdf_only_policy.STATUS else GEMINI_R3_MODEL),
            "exclusion_code": item.get("exclusion_code"),
            "reason": item.get("reason"),
            **({"decision_origin": "user_source_format_policy", "model_calls": 0, "model_cost_usd": 0}
               if item.get("pmc_source_status") == pdf_only_policy.STATUS else {}),
        }
        for item in r3_results
        if item.get("full_text_status") == "EXCLUDE"
    ]
    no_pmcid_deferrals = [
        {
            "context_id": item.get("context_id"),
            "pmid": item.get("pmid"),
            "pmcid": "",
            "pmcid_input": item.get("pmcid_input") or "",
            "exposure": item.get("exposure"),
            "cancer": item.get("cancer"),
            "stage": "gemini_r3",
            "model": GEMINI_R3_MODEL,
            "gate_reasons": item.get("parallel_r3_gate_reasons") or [],
            "disposition": "decision_free_deferred_no_pmcid",
            "source_deferral_code": item.get("r3_source_deferral_code")
            or "MISSING_PMCID",
            "reason": (
                item.get("r3_source_deferral_detail")
                or "The context meets the scientific Gemini R3 gate but has no PMCID, "
                "so no verified PMC full-text decision can be made."
            ),
        }
        for item in r2_results
        if item.get("needs_full_text") and not item.get("full_text_eligible")
    ]
    save_json(output_dir / "claude_r2_exclusions.json", {
        "schema_version": 1,
        "updated_at": now(),
        "exclusions": claude_exclusions,
    })
    save_json(output_dir / "gemini_r3_exclusions.json", {
        "schema_version": 1,
        "updated_at": now(),
        "exclusions": gemini_exclusions,
    })
    save_json(output_dir / "exclusions.json", {
        "schema_version": 1,
        "updated_at": now(),
        "exclusions": claude_exclusions + gemini_exclusions,
        "note": "Operational failures are unresolved work, never exclusions.",
    })
    save_json(output_dir / "r3_source_deferrals.json", {
        "schema_version": 1,
        "updated_at": now(),
        "decision_free_no_pmcid_count": len(no_pmcid_deferrals),
        "decision_free_missing_pmcid_count": sum(
            item.get("source_deferral_code") == "MISSING_PMCID"
            for item in no_pmcid_deferrals
        ),
        "decision_free_invalid_pmcid_count": sum(
            item.get("source_deferral_code") == "INVALID_PMCID"
            for item in no_pmcid_deferrals
        ),
        "deferrals": no_pmcid_deferrals,
        "note": "These contexts remain included at R2 and have no fabricated R3 decision.",
    })
    for stage, path in (
        ("claude_r2", output_dir / "claude_r2_errors.json"),
        ("gemini_r3", output_dir / "gemini_r3_errors.json"),
    ):
        stage_problems = [item for item in problems if item.get("stage") == stage]
        save_json(path, {
            "schema_version": 1,
            "updated_at": now(),
            "unresolved_count": len(stage_problems),
            "unresolved": stage_problems,
            "disposition": "retry_later_not_excluded",
        })
    _write_cost_files(output_dir)
    expected_r2 = int(r1.get("pass") or 0)
    science_gated = [item for item in r2_results if item.get("needs_full_text")]
    gated = [item for item in science_gated if item.get("full_text_eligible")]
    gated_context_ids = {str(item.get("context_id") or "") for item in gated}
    r3_context_ids = {str(item.get("context_id") or "") for item in r3_results}
    complete = bool(
        expected_r2
        and r2.get("status") == "complete"
        and len(r2_results) == expected_r2
        and len(gated_context_ids) == len(gated)
        and len(r3_context_ids) == len(r3_results)
        and r3_context_ids == gated_context_ids
        and not problems
    )
    terminal_status = (
        "complete_with_decision_free_source_deferrals"
        if complete and no_pmcid_deferrals
        else "complete"
        if complete
        else "in_progress"
    )
    state = {
        "schema_version": 1,
        "updated_at": now(),
        "protocol_version": PROTOCOL_VERSION,
        "publication_date_end": PUBLICATION_DATE_END,
        "models": {"r2": CLAUDE_R2_MODEL, "r3": GEMINI_R3_MODEL},
        "model_transport": {
            "api_style": "chat_completions",
            "schema_transport": "prompt_embedded_schema_with_strict_local_validation",
            "response_format_omitted": True,
        },
        "work_unit_limits": {
            "claude_r2_max_contexts": R2_MAX_CONTEXTS_PER_UNIT,
            "gemini_r3_max_contexts": R3_MAX_CONTEXTS_PER_UNIT,
        },
        "catalog_exposures": len(catalog_exposures()),
        "r1_pass_contexts": expected_r2,
        "claude_r2_completed_contexts": len(r2_results),
        "claude_r2_exclusions": len(claude_exclusions),
        "gemini_r3_science_gate_contexts": len(science_gated),
        "gemini_r3_pmc_eligible_contexts": len(gated),
        "gemini_r3_completed_contexts": len(r3_results),
        "gemini_r3_exclusions": len(gemini_exclusions),
        "gemini_r3_decision_free_no_pmcid_deferrals": len(no_pmcid_deferrals),
        "unresolved_operational_problems": len(problems),
        "unresolved_problem_types": problem_type_counts,
        "unknown_billing_receipts": len(unknown_billing_receipts),
        "interrupted_active_unknown_billing_receipts": sum(
            item.get("billing_status") == "unknown_after_process_interruption"
            for item in unknown_billing_receipts
        ),
        "gateway_exception_unknown_billing_receipts": sum(
            item.get("billing_status") == "unknown_after_gateway_exception"
            for item in unknown_billing_receipts
        ),
        "model_cache_acceptance_consistency": acceptance_consistency,
        "r3_lineage": current_r3_lineage,
        "status": terminal_status,
        "stopped_reason": stopped_reason,
        "resume_command": (
            "python scripts/run_claude_gemini_parallel_review.py --stage all "
            "--batch-size 8 --workers 4"
        ),
        "canonical_chatgpt_artifacts_modified": False,
        "r2_restart_checkpoint": (
            {
                "status": restart_checkpoint.get("status"),
                "remaining_contexts": restart_checkpoint.get("remaining_contexts"),
                "checkpoint_digest": restart_checkpoint.get("checkpoint_digest"),
            }
            if restart_checkpoint
            else None
        ),
        "provider_route": {
            "r2": {
                "requested_provider_model": CLAUDE_R2_MODEL,
                "route": "Cornell gateway Chat Completions API",
                "direct_provider_credential": "absent",
                "direct_provider_note": "No usable direct Anthropic credential is available.",
            },
            "r3": {
                "requested_provider_model": GEMINI_R3_MODEL,
                "route": "Cornell gateway Chat Completions API",
                "direct_provider_credential": "absent",
                "direct_provider_note": "No usable direct Google Gemini credential is available.",
            },
            "authorization": "User approved Cornell gateway credentials for Claude R2 and Gemini R3.",
            "token_accounting": (
                "Provider-reported response usage through Cornell is retained when present; "
                "missing usage is unavailable and never approximated."
            ),
        },
    }
    save_json(output_dir / "run_state.json", state)
    return state


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stage",
        choices=("prepare", "r2", "r3", "all", "status", "checkpoint"),
        default="status",
    )
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument(
        "--r3-max-contexts-per-unit",
        type=int,
        default=R3_MAX_CONTEXTS_PER_UNIT,
        help="Hard Gemini R3 context ceiling for each split PMCID call unit.",
    )
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument(
        "--max-units",
        type=int,
        default=0,
        help="Bound newly attempted work units for smoke/resume; 0 means unlimited.",
    )
    args = parser.parse_args(argv)
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    if not 1 <= args.workers <= 16:
        parser.error("--workers must be between 1 and 16")
    if args.r3_max_contexts_per_unit < 1:
        parser.error("--r3-max-contexts-per-unit must be positive")
    if args.max_units < 0:
        parser.error("--max-units cannot be negative")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.stage == "checkpoint":
            print(json.dumps(seal_r2_restart_checkpoint(args.output_dir), indent=2))
            return 0
        if args.stage in {"prepare", "all"}:
            prepare_r1_lineage(args.output_dir)
        if args.stage in {"r2", "all"}:
            r2 = run_r2(
                args.output_dir,
                batch_size=args.batch_size,
                workers=args.workers,
                max_units=args.max_units,
            )
            if args.stage == "all" and r2.get("status") != "complete":
                print(json.dumps(write_outputs_and_state(args.output_dir, stopped_reason=r2.get("stopped_reason") or "r2_partial"), indent=2))
                return 2
        if args.stage in {"r3", "all"}:
            run_r3(
                args.output_dir,
                workers=args.workers,
                max_units=args.max_units,
                max_contexts_per_unit=args.r3_max_contexts_per_unit,
            )
        state = write_outputs_and_state(args.output_dir, stopped_reason=(
            "status_only" if args.stage == "status" else f"{args.stage}_invocation_finished"
        ))
        print(json.dumps(state, indent=2))
        return 0 if str(state.get("status") or "").startswith("complete") or args.stage in {"prepare", "status"} else 2
    except KeyboardInterrupt:
        state = write_outputs_and_state(
            args.output_dir,
            stopped_reason="interrupted_by_operator_after_bounded_active_dispatch",
        )
        print(json.dumps(state, indent=2))
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
