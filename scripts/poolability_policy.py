"""User-approved deterministic completion policy, 2026-09-05.

This module changes effective estimates only. It never supplies scientific
eligibility or quality judgments, and every assumption remains distinguishable
from the machine/human source. Numeric p bounds are never treated as exact p.
"""
from __future__ import annotations
from copy import deepcopy
import math
import re
from statistics import NormalDist
from scripts import p_value_guard
from typing import Any
from scripts.relaxed_poolability import prefer_adjusted

VERSION = "manual-poolability-2026-09-05-v1"
RATIOS = {"OR", "RR", "HR", "IRR"}
Z95 = NormalDist().inv_cdf(.975)
OPTIONAL_FIELDS = ("cases", "exposure_unit", "exposure_scale", "unit", "scale", "adjusted_model", "subgroup_or_stratum", "subgroup", "stratum", "exposure_measurement_type")
PROMPT = """
USER-APPROVED QUANTITATIVE POLICY (2026-12-21; supersedes older numerical completeness instructions):
A usable reported ratio CI allows pooling without total sample size, including
when code derives the point from the CI. Leave unreported total_n null. A CI
reconstructed from a p value still requires total sample size.
Exact case count, exposure unit/scale, adjustment-model
label, subgroup/stratum label, and direct exposure measurement are optional (NA).
Prefer the adjusted RR/OR/HR to its unadjusted version only for the same population,
outcome, exposure contrast and time point. aRR/ARR, aOR/AOR, aHR/AHR mean adjusted
RR, OR, HR. Do not replace one estimand with a different stratum or contrast.
A CI OR an exact target coefficient p value is sufficient, assuming a two-sided
Wald test; do not use bounded, trend, interaction, global, or one-sided p values
as exact target p. Code computes reciprocal uncertainty. Leave unreported
confidence level null: code assumes 95% and marks it. With CI only, code infers
the ratio estimate from its log midpoint. Identify explicitly log-scale bounds
as ci_scale=log; otherwise ratio CI bounds are on original scale. Missing or
unclear direction receives the visibly imputed higher/yes versus lower/no
default. Explicit reverse contrasts still require correct reciprocal inversion.
Return source-reported facts as reported; code marks all assumptions and derives
estimated cases separately from total N and the configured lifetime risk.
Scientific scope, exposure/outcome relevance, design exclusions and JBI quality
rules remain in force. Quantitative imputation cannot resolve a scientific conflict.
"""


def number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace(",", "").replace("−", "-")
    if re.search(r"[<>≤≥]", text):
        return None
    try:
        result = float(text)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def missing(value: Any) -> bool:
    return value is None or str(value).strip().casefold() in {"", "na", "n/a", "unknown", "unclear", "not reported", "none", "null", "-"}


def effect_family(value: Any) -> tuple[str | None, bool]:
    text = str(value or "").strip()
    key = re.sub(r"[\s._()-]+", "", text).upper()
    aliases = {"ARR": "RR", "AOR": "OR", "AHR": "HR", "ADJUSTEDRR": "RR", "ADJUSTEDOR": "OR", "ADJUSTEDHR": "HR", "ADJUSTEDRISKRATIO": "RR", "ADJUSTEDODDSRATIO": "OR", "ADJUSTEDHAZARDRATIO": "HR"}
    if key in aliases:
        return aliases[key], True
    names = {"RISKRATIO": "RR", "RELATIVERISK": "RR", "ODDSRATIO": "OR", "HAZARDRATIO": "HR", "INCIDENCERATERATIO": "IRR", "RATERATIO": "IRR"}
    return (key if key in RATIOS else names.get(key)), False


def _mark(ext: dict, field: str, method: str, source: Any = None) -> None:
    entries = ext.setdefault("policy_derivations", [])
    entry = {"field": field, "method": method, "policy_version": VERSION}
    if source is not None:
        entry["source"] = deepcopy(source)
    if entry not in entries:
        entries.append(entry)


def exact_target_p(ext: dict) -> float | None:
    if p_value_guard.trend_evidence(ext):
        return None
    p = number(ext.get("p_value"))
    if p is None or not 0 < p < 1:
        return None
    provenance = ext.get("p_value_provenance") or {}
    if not isinstance(provenance, dict): provenance = {"supporting_text": str(provenance)}
    relation = str(ext.get("p_value_relation") or "").casefold()
    evidence = (ext.get("evidence") or {}).get("p_value") or {}
    if not isinstance(evidence, dict): evidence = {"excerpt": str(evidence)}
    desc = " ".join([*(str(provenance.get(k) or "") for k in ("kind", "test", "supporting_text")), str(ext.get("p_value_reported_as") or ""), str(evidence.get("excerpt") or ""), str(ext.get("p_value_evidence") or "")])
    if relation in {"less_than", "greater_than", "bounded", "<", ">", "<=", ">="} or re.search(r"[<>≤≥]|\b(?:trend|global|interaction|heterogeneity|one[- ]sided|one[- ]tailed)\b", desc, re.I):
        return None
    if (provenance.get("kind") or provenance.get("test")) and any(provenance.get(k) is False for k in ("exact", "same_estimate", "same_model", "same_stratum", "two_sided")):
        return None
    # False assertion flags in old records usually mean unreported evidence.
    # An explicitly labelled non-target coefficient remains unusable.
    if any(provenance.get(k) is False for k in ("same_estimate",)) and str(provenance.get("kind") or "").casefold() in {"non_target", "different_estimate"}:
        return None
    return p


def normalize(raw: Any) -> dict:
    ext = deepcopy(raw) if isinstance(raw, dict) else {}
    p_value_guard.retract_trend_ci(ext)
    ext["poolability_policy_version"] = VERSION
    for key in OPTIONAL_FIELDS:
        if missing(ext.get(key)):
            ext[key] = None
    family, adjusted = effect_family(ext.get("effect_type"))
    if family:
        if adjusted:
            ext.setdefault("reported_effect_type", ext.get("effect_type"))
            ext["effect_adjusted"] = True
        ext["effect_type"] = family
    # Do not turn a malformed reported count into an optional missing value.
    if not missing(ext.get("total_n")) and number(ext["total_n"]) is None:
        ext["invalid_reported_total_n"] = True
    for key in ("effect_size", "ci_lower", "ci_upper", "total_n", "cases"):
        ext[key] = number(ext.get(key))
    if ext.get("cases") is not None and (ext["cases"] <= 0 or (ext.get("total_n") is not None and ext["cases"] > ext["total_n"])):
        ext["reported_cases_not_used"] = ext["cases"]
        ext["cases"] = None

    direction = re.sub(r"[^a-z]+", "_", str(ext.get("comparison_direction") or "").casefold()).strip("_")
    direction = {"yes_vs_no": "higher_vs_lower", "large_vs_small": "higher_vs_lower", "high_vs_low": "higher_vs_lower", "larger_vs_smaller": "higher_vs_lower", "highest_versus_lowest": "higher_vs_lower", "higher_versus_lower": "higher_vs_lower", "highest_vs_lowest": "higher_vs_lower", "no_vs_yes": "lower_vs_higher", "lowest_vs_highest": "lower_vs_higher", "lower_versus_higher": "lower_vs_higher", "smaller_vs_larger": "lower_vs_higher", "low_vs_high": "lower_vs_higher"}.get(direction, direction)
    if direction not in {"higher_vs_lower", "lower_vs_higher", "per_unit_increase"}:
        direction = "higher_vs_lower"
        ext["comparison_direction_imputed"] = True
        _mark(ext, "comparison_direction", "default_higher_or_yes_versus_lower_or_no", raw.get("comparison_direction") if isinstance(raw, dict) else None)
    ext["comparison_direction"] = direction
    ext.setdefault("needs_inversion", direction == "lower_vs_higher")
    if ext.get("needs_inversion") is None:
        ext["needs_inversion"] = direction == "lower_vs_higher"
    binary = bool(re.search(r"\b(?:yes|no|ever|never|use|users?|nonusers?|supplementation)\b", str(ext.get("comparison_type") or ""), re.I))
    high, low = ("Yes/present exposure", "No/absent exposure") if binary else ("Higher/greater exposure", "Lower/smaller exposure")
    if direction == "higher_vs_lower" and not ext.get("inversion_applied"):
        for field, value in (("comparison_type", f"{high} versus {low}"), ("comparison_group", high), ("reference_group", low), ("reference_category", low)):
            if missing(ext.get(field)):
                ext[field] = value
                ext[field + "_imputed"] = True
    elif direction == "per_unit_increase" and missing(ext.get("comparison_type")):
        ext["comparison_type"] = "Per-unit increase"
        ext["comparison_type_imputed"] = True
    if any(ext.get(k) for k in ("comparison_direction_imputed", "comparison_type_imputed", "reference_category_imputed", "reference_group_imputed")):
        ext["comparison_imputation_method"] = "default_higher_or_yes_versus_lower_or_no"

    if ext.get("effect_type") not in RATIOS:
        return ext
    lower, upper = ext.get("ci_lower"), ext.get("ci_upper")
    ci_source = ext.get("ci_provenance") or {}
    if not isinstance(ci_source, dict): ci_source = {"supporting_text": str(ci_source)}
    scale = str(ext.get("ci_scale") or ext.get("confidence_interval_scale") or ci_source.get("scale") or "").casefold()
    if lower is not None and upper is not None and lower < upper and scale in {"log", "ln", "log_ratio", "log scale", "log-scale"}:
        _mark(ext, "confidence_interval", "exponentiate_reported_log_ci", {"lower": lower, "upper": upper})
        ext["reported_log_ci_lower"], ext["reported_log_ci_upper"] = lower, upper
        if ext.get("effect_size") is None:
            ext["effect_size"] = math.exp((lower + upper) / 2)
            ext["effect_size_imputed"] = True
            _mark(ext, "effect_size", "exp_midpoint_reported_log_ci", {"lower": lower, "upper": upper})
        elif str(ext.get("effect_scale") or "").casefold() in {"log", "ln"}:
            ext["reported_log_effect_size"] = ext["effect_size"]
            ext["effect_size"] = math.exp(ext["effect_size"])
            ext["effect_scale"] = "ratio"
        lower, upper = math.exp(lower), math.exp(upper)
        ext["ci_lower"], ext["ci_upper"], ext["ci_scale"] = lower, upper, "ratio"
    if lower is not None and upper is not None and 0 < lower < upper:
        level = number(ext.get("ci_level") or ci_source.get("level"))
        if level is None:
            level = 95
            ext["ci_level_imputed"] = True
            _mark(ext, "ci_level", "unreported_confidence_level_assumed_95")
        if 0 < level < 1:
            level *= 100
        ext["ci_level"] = level
        if ext.get("effect_size") is None:
            ext["effect_size"] = math.exp((math.log(lower) + math.log(upper)) / 2)
            ext["effect_size_imputed"] = True
            _mark(ext, "effect_size", "geometric_midpoint_ratio_ci", {"lower": lower, "upper": upper})
        # Explicit other confidence levels are converted using their own z.
        if 0 < level < 100 and level != 95:
            effect = ext.get("effect_size")
            if effect and lower <= effect <= upper:
                se = (math.log(upper) - math.log(lower)) / (2 * NormalDist().inv_cdf(.5 + level / 200))
                ext["ci_lower"], ext["ci_upper"] = math.exp(math.log(effect) - Z95 * se), math.exp(math.log(effect) + Z95 * se)
                ext["ci_level"] = 95
                _mark(ext, "confidence_interval", "convert_reported_level_to_95_two_sided_log_wald", {"level": level, "lower": lower, "upper": upper})
                lower, upper = ext["ci_lower"], ext["ci_upper"]
    effect = ext.get("effect_size")
    if effect is not None and effect > 0:
        if lower is None and upper is None:
            p = exact_target_p(ext)
            if p is not None and effect != 1:
                se = abs(math.log(effect)) / -NormalDist().inv_cdf(p / 2)
                try:
                    lower, upper = math.exp(math.log(effect) - Z95 * se), math.exp(math.log(effect) + Z95 * se)
                except OverflowError:
                    lower = upper = None
                if lower is not None and upper is not None and 0 < lower < upper:
                    ext.update(ci_lower=lower, ci_upper=upper, ci_level=95, ci_method="two-sided log-Wald CI from exact target p (user assumption)")
                    _mark(ext, "confidence_interval", "two_sided_log_wald_from_exact_target_p", {"effect_size": effect, "p_value": p})
        if lower is not None and upper is not None and 0 < lower < upper and lower <= effect <= upper and number(ext.get("p_value")) is None and missing(ext.get("p_value")):
            se = (math.log(upper) - math.log(lower)) / (2 * Z95)
            ext["p_value"] = math.erfc(abs(math.log(effect)) / se / math.sqrt(2))
            ext["p_value_relation"] = "derived_exact"
            ext["p_value_method"] = "two-sided log-Wald p from CI (user assumption)"
            _mark(ext, "p_value", "two_sided_log_wald_from_ci", {"effect_size": effect, "lower": lower, "upper": upper})
    return ext


def sample_size_allows_pooling(study: dict, size: Any, *, ratio: bool) -> bool:
    """Call alongside an independent effect and interval validity check.

    Only a reported ratio interval supports absent N. Recheck provenance after
    normalization, because a p-derived interval also has two numeric limits.
    """
    if not missing(size) and not (isinstance(size, float) and math.isnan(size)):
        n = number(size)
        return n is not None and n > 0 and n.is_integer()
    if not ratio or study.get("invalid_reported_total_n"):
        return False
    for source in (study, study.get("combined_source_extraction"), study.get("extraction")):
        if not isinstance(source, dict):
            continue
        # A heterogeneous DataFrame may fill missing list columns with NaN.
        if isinstance(source.get("policy_derivations"), float):
            source = dict(source, policy_derivations=[])
        if p_value_guard.ci_is_p_derived(source):
            return False
    return True


def issues(raw: Any, *, sealed_required_n: bool = False) -> list[str]:
    ext = normalize(raw)
    result = []
    if ext.get("effect_type") not in RATIOS:
        result.append("effect_type")
    lo, hi, effect = (ext.get(k) for k in ("ci_lower", "ci_upper", "effect_size"))
    if effect is None or effect <= 0:
        result.append("effect_size")
    valid_ci = (lo is not None and hi is not None and effect is not None
                and 0 < lo < hi and lo <= effect <= hi)
    if sealed_required_n:
        # Replay only. Earlier sealed packets always required a positive N.
        size_ok = ext.get("total_n") is not None and ext["total_n"] > 0
    else:
        size_ok = sample_size_allows_pooling(
            ext, ext.get("total_n"), ratio=valid_ci and ext.get("effect_type") in RATIOS
        )
    if not size_ok:
        result.append("total_n")
    if not valid_ci:
        result.append("confidence_interval_or_exact_target_p_value")
    return result
