"""Durable Astra billing receipts and read-only normalization of old attempts."""
from __future__ import annotations

import hashlib
import json
import math
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from scripts.screening_usage import calculated_cost_usd


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def _read(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError("Astra billing source must contain an object")
    return value


def _save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    value = {key: item for key, item in value.items() if key != "receipt_digest"}
    value["receipt_digest"] = _digest(value)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, allow_nan=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)
    return value


def plain_usage(usage):
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return {key: plain_usage(value) if isinstance(value, dict) or hasattr(value, "__dict__") else value
                for key, value in usage.items()}
    if hasattr(usage, "model_dump"):
        return usage.model_dump()
    if hasattr(usage, "__dict__"):
        return plain_usage(vars(usage))
    return usage


def _money(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def gateway_cost(headers):
    if not headers:
        return None
    normalized = {str(key).casefold(): value for key, value in headers.items()}
    for name in ("x-litellm-response-cost", "x-response-cost", "x-cost"):
        value = _money(normalized.get(name))
        if value is not None:
            return value
    return None


def _exposure(request):
    article = request.get("article") or {}
    if not isinstance(article, dict):
        return ""
    exposure = str(article.get("exposure") or "").strip()
    context_id = str(article.get("context_id") or "")
    return exposure or (context_id.split("|")[1] if context_id.count("|") >= 2 else "")


def begin_astra_cost_receipt(run, request, *, model, effort, contract_digest):
    """Persist a financial attempt before dispatch without copying article text."""
    run = Path(run) if run is not None else None
    request_digest = _digest(request)
    stage = str(request.get("stage") or "unknown")
    native = None
    if run is not None and stage in {"abstract", "full_text"}:
        paths = sorted((run / "reconciliation" / "astra").glob(
            f"*/{stage}/{request_digest}/attempt-*.json"))
        if paths:
            latest = paths[-1]
            original = _read(latest)
            if original.get("request_digest") != request_digest or _digest(original.get("request")) != request_digest:
                raise RuntimeError("Astra native attempt request digest changed")
            if original.get("status") == "pending":
                native = str(latest.relative_to(run))
    call_id = uuid.uuid4().hex
    path = (run / "reconciliation" / "astra_cost_receipts" / request_digest / (call_id + ".json")
            if run is not None else None)
    record = {"schema_version": 1, "kind": "astra_gateway_cost", "call_id": call_id,
              "request_digest": request_digest, "native_attempt_path": native,
              "exposure": _exposure(request), "stage": stage,
              "model_requested": model, "reasoning_effort_requested": effort,
              "screening_contract_digest": contract_digest,
              "started_at": datetime.now(timezone.utc).isoformat(),
              "status": "pending", "usage": {}, "response_id": "",
              "model_reported": "", "gateway_reported_cost_usd": None}
    return path, _save(path, record) if path is not None else record


def record_astra_cost_response(path, record, response=None, headers=None, *, status="received"):
    """Persist received token counts and gateway charge before science validation."""
    record = {**record, "status": status,
              "received_at": datetime.now(timezone.utc).isoformat(),
              "usage": plain_usage(getattr(response, "usage", None)),
              "response_id": str(getattr(response, "id", "") or ""),
              "model_reported": str(getattr(response, "model", "") or ""),
              "gateway_reported_cost_usd": gateway_cost(headers)}
    if response is not None:
        reasoning = getattr(response, "reasoning", None)
        record["reasoning_effort_reported"] = (
            getattr(response, "reasoning_effort", None)
            or (reasoning.get("effort") if isinstance(reasoning, dict) else getattr(reasoning, "effort", None)))
    if path is not None:
        return _save(path, record)
    return record


def _tokens(usage):
    usage = usage if isinstance(usage, dict) else {}
    input_value = usage.get("input_tokens", usage.get("prompt_tokens"))
    output_value = usage.get("output_tokens", usage.get("completion_tokens"))
    input_details = usage.get("input_tokens_details", usage.get("prompt_tokens_details")) or {}
    output_details = usage.get("output_tokens_details", usage.get("completion_tokens_details")) or {}
    writes_details = input_details.get("cache_write_tokens_details") or {}
    values = {"input_tokens": input_value, "output_tokens": output_value,
              "cached_input_tokens": input_details.get("cached_tokens", 0),
              "reasoning_tokens": output_details.get("reasoning_tokens", 0),
              "cache_write_tokens": input_details.get("cache_write_tokens", 0),
              "cache_write_12h_tokens": writes_details.get("ttl_12h_tokens", 0)}
    for field, value in values.items():
        if value is not None and (type(value) is not int or value < 0):
            raise RuntimeError(f"Astra billing source contains invalid {field}")
    if (input_value is not None and values["cached_input_tokens"] + values["cache_write_tokens"] > input_value
            or values["cache_write_12h_tokens"] > values["cache_write_tokens"]):
        raise RuntimeError("Astra billing input/cache token counts are inconsistent")
    complete = input_value is not None and output_value is not None
    return {key: value or 0 for key, value in values.items()}, complete


def _normalize(record, *, source_path, call_id, scientific_status=None):
    tokens, available = _tokens(record.get("usage"))
    gateway = _money(record.get("gateway_reported_cost_usd"))
    calculated = None
    if available:
        pricing_model = record.get("model_reported") or record.get("model_requested") or "gpt-6-astra"
        try:
            calculated = calculated_cost_usd(pricing_model, tokens["input_tokens"], tokens["output_tokens"],
                tokens["cached_input_tokens"], tokens["cache_write_tokens"], tokens["cache_write_12h_tokens"])
        except ValueError:
            pass
    effective = gateway if gateway is not None else calculated
    return {"call_id": call_id, "model": record.get("model_requested") or "gpt-6-astra",
            "model_reported": record.get("model_reported") or "", "exposure": record.get("exposure") or "",
            "stage": "astra_" + str(record.get("stage") or "unknown"),
            "request_digest": record["request_digest"], "response_id": record.get("response_id") or "",
            **tokens, "token_usage_available": available,
            "gateway_reported_cost_usd": gateway, "calculated_cost_usd": calculated,
            "effective_cost_usd": effective, "cost_usd": effective,
            "cost_source": ("gateway_reported" if gateway is not None else
                            "published_rate_estimate" if calculated is not None else "unavailable"),
            "billing_status": "reported" if gateway is not None else "estimated" if calculated is not None else "unknown",
            "scientific_status": scientific_status or record.get("status") or "unknown",
            "started_at": record.get("started_at"), "source_paths": [str(source_path)]}


def collect_astra_costs(run: Path) -> list[dict]:
    """Read old/current Astra attempts once, preferring authoritative sidecar costs."""
    run = Path(run)
    rows = {}
    for path in sorted((run / "reconciliation" / "astra").glob("**/attempt-*.json")):
        packet = _read(path)
        request = packet.get("request") or {}
        if not isinstance(request, dict) or request.get("stage") not in {"abstract", "full_text"} or request.get("model") != "gpt-6-astra":
            continue
        request_digest = packet.get("request_digest")
        if request_digest != _digest(request):
            raise RuntimeError("Astra billing native request digest changed")
        response = packet.get("response") or {}
        if response and packet.get("response_digest") is not None and packet["response_digest"] != _digest(response):
            raise RuntimeError("Astra billing native response digest changed")
        response = response if isinstance(response, dict) else {}
        relative = str(path.relative_to(run))
        record = {"request_digest": request_digest, "model_requested": request["model"],
                  "model_reported": response.get("model"), "exposure": _exposure(request),
                  "stage": request["stage"], "usage": response.get("usage") or {},
                  "response_id": response.get("response_id"), "started_at": packet.get("started_at"),
                  "gateway_reported_cost_usd": response.get("gateway_reported_cost_usd")}
        rows[relative] = _normalize(record, source_path=relative, call_id=_digest(relative),
                                    scientific_status=packet.get("status"))
    native_keys = set(rows)
    attached_native = set()
    seen_sidecars = {}
    for path in sorted((run / "reconciliation" / "astra_cost_receipts").glob("*/*.json")):
        packet = _read(path)
        unsigned = {key: value for key, value in packet.items() if key != "receipt_digest"}
        if packet.get("receipt_digest") != _digest(unsigned):
            raise RuntimeError("Astra cost receipt digest changed")
        relative = str(path.relative_to(run))
        call_id = packet.get("call_id")
        if not call_id:
            raise RuntimeError("Astra cost receipt has no call identity")
        if call_id in seen_sidecars:
            before, key = seen_sidecars[call_id]
            if before != packet["receipt_digest"]:
                raise RuntimeError("Astra cost receipts disagree for the same call")
            rows[key]["source_paths"].append(relative)
            continue
        native_path = packet.get("native_attempt_path")
        match = native_path if native_path in native_keys else None
        if match is None and packet.get("response_id"):
            matches = [key for key, row in rows.items() if key in native_keys
                       and row["request_digest"] == packet["request_digest"]
                       and row["response_id"] == packet["response_id"]]
            if len(matches) > 1:
                raise RuntimeError("Astra cost receipt matches multiple paid attempts")
            match = matches[0] if matches else None
        if match is not None:
            original = rows[match]
            if (original["request_digest"] != packet["request_digest"]
                    or original["exposure"] != packet.get("exposure")
                    or original["model"] != packet.get("model_requested")):
                raise RuntimeError("Astra sidecar and native attempt identities disagree")
            key = match if match not in attached_native else relative
            updated = _normalize(packet, source_path=relative,
                                 call_id=original["call_id"] if key == match else call_id,
                                 scientific_status=original["scientific_status"])
            updated["source_paths"] = [match, relative]
            rows[key] = updated
            attached_native.add(match)
        else:
            key = relative
            rows[key] = _normalize(packet, source_path=relative, call_id=call_id)
        seen_sidecars[call_id] = packet["receipt_digest"], key
    return sorted(rows.values(), key=lambda row: (str(row.get("started_at") or ""), row["call_id"]))
