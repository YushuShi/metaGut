"""Auditable, exposure-level usage accounting for the screening pipeline."""

from __future__ import annotations

import copy
import threading
from typing import Any


# OpenAI list prices verified 2026-08-16. Cornell gateway response-cost headers
# remain authoritative because institutional routing or discounts may differ.
MODEL_PRICING_USD_PER_MILLION = {
    "gpt-5.6-luna": {"input": 0.20, "cached_input": 0.02, "output": 1.20},
    "gpt-5.6-sol": {"input": 5.00, "cached_input": 0.50, "output": 30.00},
    # New campaign rates verified 2026-10-24. The historical 5.6 fallback
    # above stays pinned so saved/replayed historical accounting is stable.
    "gpt-6-luna": {"input": 0.10, "cached_input": 0.01, "output": 0.50},
    "gpt-6.1-sol": {"input": 2.00, "cached_input": 0.10, "output": 10.00},
    "gpt-6-astra": {"input": 10.00, "cached_input": 1.00, "output": 50.00},
}

_USAGE_LOCK = threading.Lock()


def canonical_pricing_model(model: str) -> str:
    """Resolve supported snapshots without silently pricing another model."""
    normalized = str(model or "").strip().lower()
    for canonical in MODEL_PRICING_USD_PER_MILLION:
        if normalized == canonical or normalized.startswith(canonical + "-"):
            return canonical
    raise ValueError(
        f"No screening price is configured for {model!r}; "
        "add an explicit rate before making paid calls"
    )


def calculated_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_write_12h_tokens: int = 0,
) -> float:
    """Calculate the published list-price fallback for one response."""
    canonical = canonical_pricing_model(model)
    rates = MODEL_PRICING_USD_PER_MILLION[canonical]
    cached = max(0, min(int(input_tokens), int(cached_input_tokens)))
    writes = max(0, min(int(input_tokens) - cached, int(cache_write_tokens)))
    long_writes = max(0, min(writes, int(cache_write_12h_tokens)))
    uncached = max(0, int(input_tokens) - cached - writes)
    long_context = canonical.startswith("gpt-6") and int(input_tokens) > 272_000
    input_multiplier, output_multiplier = (2, 1.5) if long_context else (1, 1)
    return (
        (uncached * rates["input"]
         + cached * rates["cached_input"]
         + (writes - long_writes) * rates["input"] * 1.25
         + long_writes * rates["input"] * 2.5) * input_multiplier
        + max(0, int(output_tokens)) * rates["output"] * output_multiplier
    ) / 1_000_000


def _empty_bucket(model: str) -> dict[str, Any]:
    canonical_pricing_model(model)
    return {
        "model": model,
        "calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "calculated_cost_usd": 0.0,
        "gateway_reported_cost_usd": 0.0,
        "effective_cost_usd": 0.0,
        "gateway_cost_calls": 0,
        "fallback_cost_calls": 0,
    }


def empty_usage(model: str) -> dict[str, Any]:
    """Return a stage usage packet with exact per-exposure buckets."""
    usage = _empty_bucket(model)
    usage["by_exposure"] = {}
    usage["call_ledger"] = []
    usage["accounting_method"] = (
        "Exposure-homogeneous calls; gateway cost header when present, "
        "otherwise published list-price fallback"
    )
    return usage


def snapshot_usage(usage: dict[str, Any]) -> dict[str, Any]:
    """Copy a live usage packet without observing a half-applied call."""
    with _USAGE_LOCK:
        return copy.deepcopy(usage)


def reconcile_usage_from_ledger(usage: dict[str, Any]) -> dict[str, Any]:
    """Rebuild aggregate totals from the durable per-call ledger when available.

    Older checkpoints may not have a call ledger and are returned unchanged.  For
    current packets the ledger is authoritative, allowing a checkpoint captured
    by an older concurrent writer to repair a torn aggregate safely on resume.
    """
    saved = snapshot_usage(usage)
    ledger = saved.get("call_ledger")
    if not isinstance(ledger, list) or not ledger:
        return saved

    model = str(saved.get("model") or "")
    rebuilt = empty_usage(model)
    if saved.get("accounting_method"):
        rebuilt["accounting_method"] = saved["accounting_method"]
    if "request_parameters" in saved:
        rebuilt["request_parameters"] = copy.deepcopy(saved["request_parameters"])

    for index, entry in enumerate(ledger, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"Usage ledger entry {index} is not an object")
        exposure = str(entry.get("exposure") or "").strip()
        if not exposure:
            raise ValueError(f"Usage ledger entry {index} has no exposure")
        entry_model = str(entry.get("model") or model)
        if entry_model != model:
            raise ValueError(
                f"Usage ledger entry {index} model {entry_model!r} "
                f"does not match stage model {model!r}"
            )
        if "request_parameters" in saved and entry.get("request_parameters") != saved["request_parameters"]:
            raise ValueError(f"Usage ledger entry {index} reasoning contract differs from its stage")
        gateway_value = entry.get("gateway_reported_cost_usd")
        gateway_cost = (
            None if gateway_value is None else float(gateway_value)
        )
        values = {
            "input_tokens": int(entry.get("input_tokens") or 0),
            "cached_input_tokens": int(entry.get("cached_input_tokens") or 0),
            "output_tokens": int(entry.get("output_tokens") or 0),
            "reasoning_tokens": int(entry.get("reasoning_tokens") or 0),
            "calculated_cost": float(entry.get("calculated_cost_usd") or 0),
            "gateway_cost": gateway_cost,
        }
        _add_call(rebuilt, **values)
        bucket = rebuilt["by_exposure"].setdefault(exposure, _empty_bucket(model))
        _add_call(bucket, **values)
        rebuilt["call_ledger"].append(
            {
                "call": index,
                "exposure": exposure,
                "model": model,
                "input_tokens": values["input_tokens"],
                "cached_input_tokens": values["cached_input_tokens"],
                "output_tokens": values["output_tokens"],
                "reasoning_tokens": values["reasoning_tokens"],
                "calculated_cost_usd": round(values["calculated_cost"], 9),
                "gateway_reported_cost_usd": (
                    round(gateway_cost, 9) if gateway_cost is not None else None
                ),
                "effective_cost_usd": round(
                    gateway_cost
                    if gateway_cost is not None
                    else values["calculated_cost"],
                    9,
                ),
            }
        )
        if "request_parameters" in saved:
            rebuilt["call_ledger"][-1]["request_parameters"] = copy.deepcopy(saved["request_parameters"])
            rebuilt["call_ledger"][-1]["reasoning_effort_reported"] = entry.get("reasoning_effort_reported")
            rebuilt["call_ledger"][-1]["model_reported"] = entry.get("model_reported")
        for field in ("cache_write_tokens", "cache_write_12h_tokens"):
            if field in entry:
                rebuilt["call_ledger"][-1][field] = entry[field]
    return rebuilt


def _response_cost_header(headers: Any) -> float | None:
    if not headers:
        return None
    for key in ("x-litellm-response-cost", "x-response-cost", "x-cost"):
        try:
            value = headers.get(key)
        except AttributeError:
            value = None
        if value in (None, ""):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _usage_value(container: Any, key: str, default: Any = None) -> Any:
    if isinstance(container, dict):
        return container.get(key, default)
    return getattr(container, key, default)


def _add_call(
    bucket: dict[str, Any],
    *,
    input_tokens: int,
    cached_input_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
    calculated_cost: float,
    gateway_cost: float | None,
) -> None:
    bucket["calls"] = int(bucket.get("calls") or 0) + 1
    bucket["input_tokens"] = int(bucket.get("input_tokens") or 0) + input_tokens
    bucket["cached_input_tokens"] = (
        int(bucket.get("cached_input_tokens") or 0) + cached_input_tokens
    )
    bucket["output_tokens"] = int(bucket.get("output_tokens") or 0) + output_tokens
    bucket["reasoning_tokens"] = (
        int(bucket.get("reasoning_tokens") or 0) + reasoning_tokens
    )
    bucket["calculated_cost_usd"] = round(
        float(bucket.get("calculated_cost_usd") or 0) + calculated_cost, 9
    )
    if gateway_cost is None:
        bucket["fallback_cost_calls"] = int(bucket.get("fallback_cost_calls") or 0) + 1
        effective = calculated_cost
    else:
        bucket["gateway_cost_calls"] = int(bucket.get("gateway_cost_calls") or 0) + 1
        bucket["gateway_reported_cost_usd"] = round(
            float(bucket.get("gateway_reported_cost_usd") or 0) + gateway_cost, 9
        )
        effective = gateway_cost
    bucket["effective_cost_usd"] = round(
        float(bucket.get("effective_cost_usd") or 0) + effective, 9
    )


def add_usage(
    usage: dict[str, Any],
    response: Any,
    headers: Any,
    *,
    exposure: str,
) -> None:
    """Record one model response against exactly one exposure."""
    exposure = str(exposure or "").strip()
    if not exposure:
        raise ValueError("Every paid screening call must identify one exposure")
    model = str(usage.get("model") or "")
    canonical_pricing_model(model)
    response_usage = _usage_value(response, "usage")
    input_tokens = int(
        _usage_value(response_usage, "input_tokens")
        or _usage_value(response_usage, "prompt_tokens")
        or 0
    )
    output_tokens = int(
        _usage_value(response_usage, "output_tokens")
        or _usage_value(response_usage, "completion_tokens")
        or 0
    )
    input_details = (
        _usage_value(response_usage, "input_tokens_details")
        or _usage_value(response_usage, "prompt_tokens_details")
    )
    cached_input_tokens = int(
        _usage_value(input_details, "cached_tokens", 0) or 0
    )
    output_details = (
        _usage_value(response_usage, "output_tokens_details")
        or _usage_value(response_usage, "completion_tokens_details")
    )
    reasoning_tokens = int(
        _usage_value(output_details, "reasoning_tokens", 0) or 0
    )
    cache_write_tokens = int(_usage_value(input_details, "cache_write_tokens", 0) or 0)
    cache_write_12h_tokens = int(_usage_value(
        _usage_value(input_details, "cache_write_tokens_details"), "ttl_12h_tokens", 0
    ) or 0)
    calculated_cost = calculated_cost_usd(
        model, input_tokens, output_tokens, cached_input_tokens,
        cache_write_tokens, cache_write_12h_tokens,
    )
    gateway_cost = _response_cost_header(headers)

    with _USAGE_LOCK:
        by_exposure = usage.setdefault("by_exposure", {})
        bucket = by_exposure.setdefault(exposure, _empty_bucket(model))
        values = {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_input_tokens,
            "output_tokens": output_tokens,
            "reasoning_tokens": reasoning_tokens,
            "calculated_cost": calculated_cost,
            "gateway_cost": gateway_cost,
        }
        _add_call(usage, **values)
        _add_call(bucket, **values)
        usage.setdefault("call_ledger", []).append(
            {
                "call": len(usage.get("call_ledger", [])) + 1,
                "exposure": exposure,
                "model": model,
                "input_tokens": input_tokens,
                "cached_input_tokens": cached_input_tokens,
                "output_tokens": output_tokens,
                "reasoning_tokens": reasoning_tokens,
                "calculated_cost_usd": round(calculated_cost, 9),
                "gateway_reported_cost_usd": (
                    round(gateway_cost, 9) if gateway_cost is not None else None
                ),
                "effective_cost_usd": round(
                    gateway_cost if gateway_cost is not None else calculated_cost, 9
                ),
            }
        )
        if "request_parameters" in usage:
            usage["call_ledger"][-1]["request_parameters"] = copy.deepcopy(usage["request_parameters"])
            usage["call_ledger"][-1]["reasoning_effort_reported"] = (
                _usage_value(_usage_value(response, "reasoning"), "effort")
                or _usage_value(response, "reasoning_effort")
            )
            usage["call_ledger"][-1]["model_reported"] = _usage_value(response, "model")
        if cache_write_tokens or cache_write_12h_tokens:
            usage["call_ledger"][-1]["cache_write_tokens"] = cache_write_tokens
            usage["call_ledger"][-1]["cache_write_12h_tokens"] = cache_write_12h_tokens


def effective_cost(usage: dict[str, Any]) -> float:
    """Read new packets and remain compatible with pre-ledger packets."""
    if "effective_cost_usd" in usage:
        return float(usage.get("effective_cost_usd") or 0)
    if int(usage.get("gateway_cost_calls") or 0):
        return float(usage.get("gateway_reported_cost_usd") or 0)
    return float(usage.get("calculated_cost_usd") or 0)
