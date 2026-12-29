"""Reconstruct missing ratio limits only for an identified target Wald test."""
from __future__ import annotations

import math
import re
from statistics import NormalDist

from scripts import p_value_guard

METHOD = "95% Wald CI from effect and two-sided p value on the log scale"
Z95 = NormalDist().inv_cdf(.975)
_FLAGS = ("exact", "two_sided", "same_estimate", "same_model", "same_stratum")
_INVALID = re.compile(
    r"[<>≤≥≈~]|\b(?:trend|p[- ]?trend|interaction|heterogeneity|global|omnibus|"
    r"nonlinearity|overall test|one[- ]?(?:sided|tailed)|1[- ]?(?:sided|tailed)|"
    r"likelihood[- ]?ratio|lrt|log[- ]?rank|score test|non[- ]?wald|not (?:a )?wald|"
    r"bound(?:ed)?|threshold|less than|greater than|approximately|imputed|assumed|from (?:95% )?ci)\b", re.I)


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) else None


def exact_p_input(value):
    """Do not extract a number embedded in prose, an inequality or a range."""
    if isinstance(value, str):
        value = re.sub(r"^\s*p\s*[=:]\s*", "", value.strip().replace("−", "-"), flags=re.I)
        if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value):
            return None
    p = _number(value)
    return p if p is not None and 0 < p < 1 else None


def exact_target_p(source):
    """Require affirmative provenance for all five attributes of the same test."""
    provenance = source.get("p_value_provenance")
    if not isinstance(provenance, dict) or not all(provenance.get(k) is True for k in _FLAGS):
        return None
    if source.get("p_value_imputed") is True or any(source.get(k) is False for k in (
            "p_value_is_exact", "p_value_targets_selected_estimate", "wald_inputs_same_estimate")):
        return None
    relation = str(source.get("p_value_relation") or "").strip().casefold()
    if relation not in {"", "nan", "=", "==", "exact", "equal", "equals", "eq", "equal_to"}:
        return None
    test = str(provenance.get("test") or "").replace("_", " ")
    if not re.search(r"\bwald\b", test, re.I):
        return None
    labels = [test, provenance.get("kind"), provenance.get("supporting_text"),
              source.get("p_value_reported_as"), source.get("p_value_evidence"),
              source.get("p_value_test"), source.get("p_value_kind"), source.get("p_value_type"),
              source.get("p_value_method")]
    for key in ("evidence", "extraction_evidence", "extraction_supporting_text"):
        evidence = source.get(key)
        if isinstance(evidence, dict):
            detail = evidence.get("p_value")
            labels.append(detail.get("excerpt") if isinstance(detail, dict) else detail)
    if any(_INVALID.search(str(v or "").replace("_", " ")) for v in labels) or p_value_guard.trend_evidence(source):
        return None
    reported = source.get("p_value")
    if _missing(reported):
        reported = source.get("P Value")
    original = source.get("ci_source_p_value")
    if not _missing(original):
        if not _missing(reported) and exact_p_input(original) != exact_p_input(reported):
            return None
        reported = original
    return exact_p_input(reported)


def ratio_interval(effect, p_value):
    """Invert a two-sided coefficient test, using the lower tail for tiny p."""
    effect, p = _number(effect), exact_p_input(p_value)
    if effect is None or effect <= 0 or effect == 1 or p is None or p / 2 == 0:
        return None
    z = -NormalDist().inv_cdf(p / 2)
    if not math.isfinite(z) or z <= 0:
        return None
    log_effect = math.log(effect)
    margin = Z95 * abs(log_effect) / z
    try:
        lo, hi = math.exp(log_effect - margin), math.exp(log_effect + margin)
    except OverflowError:
        return None
    return (lo, hi) if 0 < lo < effect < hi and math.isfinite(hi) else None


def verified_interval(extraction):
    """Reported limits stand on their own. Recheck any p-derived pair."""
    if not p_value_guard.ci_is_p_derived(extraction):
        return True
    limits = ratio_interval(extraction.get("effect_size"), exact_target_p(extraction))
    return limits is not None and all(
        math.isclose(_number(extraction.get(key)) or 0, limit, rel_tol=1e-6)
        for key, limit in zip(("ci_lower", "ci_upper"), limits))


def _missing(value):
    return value is None or isinstance(value, float) and math.isnan(value) or (
        isinstance(value, str) and value.strip().lower() in {"", "-", "n/a", "na", "unknown", "not reported"})


def _same_source(row, source, inverted=False):
    """Borrow evidence only from the exact corresponding saved point and model."""
    if not inverted and _number(row.get("Effect Size")) != _number(source.get("effect_size")):
        return False
    from estimate_selection import estimate_sex
    left, right = estimate_sex(row), estimate_sex(source)
    if left != right and "unspecified" not in {left, right}:
        return False
    for name, field in (("Effect Type", "effect_type"), ("adjusted_model", "adjusted_model"),
                        ("stratum", "stratum"), ("Gender", "gender"), ("comparison_type", "comparison_type")):
        a, b = row.get(name), source.get(field)
        if not _missing(a) and not _missing(b) and str(a).casefold() != str(b).casefold():
            return False
    if _missing(row.get("Lower CI")) and not _missing(row.get("P Value")) and exact_p_input(row["P Value"]) != exact_p_input(source.get("p_value")):
        return False
    return True


def complete_ratio_row(row):
    """Project a saved study without changing its evidence or lifting any holds."""
    missing = [_missing(row.get(k)) for k in ("Lower CI", "Upper CI")]
    if missing[0] != missing[1] or isinstance(row.get("p_value_ci_retraction"), dict):
        return row
    from scripts.poolability_policy import effect_family
    if not effect_family(row.get("Effect Type"))[0] or _number(row.get("Effect Size")) is None:
        return row
    sources = [row]
    p_derived = p_value_guard.ci_is_p_derived(row)
    for name in ("combined_source_extraction", "extraction", "nonpoolable_source_extraction"):
        source = row.get(name)
        if not isinstance(source, dict):
            continue
        # Reverse contrasts may have been inverted in the saved table only.
        # Still check the original interval and its source p value.
        if not missing[0] and p_value_guard.ci_is_p_derived(source):
            pairs = [(row.get(k), source.get(v)) for k, v in
                     (("Effect Size", "effect_size"), ("Lower CI", "ci_lower"), ("Upper CI", "ci_upper"))]
            if all(_number(x) is not None and _number(y) is not None for x, y in pairs):
                a, b, c = (_number(x) for x, _ in pairs)
                x, y, z = (_number(y) for _, y in pairs)
                if (a, b, c) == (x, y, z) or (row.get("effect_inverted") is True
                        and all(math.isclose(u * v, 1., rel_tol=1e-5) for u, v in ((a,x), (b,z), (c,y)))):
                    p_derived = True
                    if _same_source(row, source, inverted=row.get("effect_inverted") is True):
                        sources.append(source)
                    continue
        if _same_source(row, source) and all(_missing(source.get(k)) if missing[0] else
                _number(row.get(field)) == _number(source.get(k))
                for k, field in (("ci_lower", "Lower CI"), ("ci_upper", "Upper CI"))):
            sources.append(source)
    if not missing[0] and not p_derived:
        return row
    for source in sources:
        p = exact_target_p(source)
        if not _missing(row.get("ci_source_p_value")) and p != exact_p_input(row["ci_source_p_value"]):
            continue
        limits = ratio_interval(row["Effect Size"], p)
        if not limits or p_value_guard.trend_evidence(source, row):
            continue
        if not missing[0] and not all(math.isclose(_number(row.get(field)) or 0, bound, rel_tol=1e-6)
                                       for field, bound in zip(("Lower CI", "Upper CI"), limits)):
            continue
        lo, hi = limits
        return {**row, "Lower CI": lo, "Upper CI": hi, "SE": (math.log(hi) - math.log(lo)) / (2 * Z95),
                "ci_method": METHOD, "ci_source_p_value": p, "ci_imputed": True,
                "p_value_provenance": source["p_value_provenance"]}
    if not missing[0]:
        reason = "The p-derived interval lacks a verified exact two-sided Wald test for this estimate."
        return {**row, "ui_display_only": True, "policy_poolable": False, "ui_display_reason": reason,
                "display_only_reason": reason, "ci_verification_failed": True}
    return row
