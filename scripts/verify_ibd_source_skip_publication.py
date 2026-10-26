"""Read-only scientific equivalence checks for the additive IBD source policy.

Checks cache membership and selected pooling inputs, rather than volatile plot
paths, timestamps, narrative text, or workbook formatting. JSON report is sent
to stdout; this script never writes release files or calls an analysis/model.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.subexposure_policy import pooling_rows


EXCLUDED_PMIDS = (
    "15677909", "19628674", "20216220", "25666936", "27120568", "28837515",
    "30821862", "31900290", "36521021", "37160856", "37464899", "40398635", "7977277",
)
NUMERIC_FIELDS = {"Effect Size", "Lower CI", "Upper CI", "Sample Size", "Cases", "Quality %"}
SCIENTIFIC_FIELDS = (
    "PMID", "context_id", "Effect Type", "Effect Size", "Lower CI", "Upper CI", "Sample Size", "Cases",
    "Quality Score", "Quality %", "JBI", "comparison_type", "comparison_direction", "comparison_group",
    "reference_group", "unit", "scale", "adjusted_model", "subgroup", "stratum", "Design", "Timing",
    "Gender", "exposure_measurement_type", "effect_inverted", "needs_inversion", "inversion_applied",
    "policy_poolable", "scientific_pooling_eligible", "manual_poolable", "manual_pooling_eligible",
    "Primary Estimate", "subexposure_pooling_selected", "independent_population_id", "Independent Population ID",
)
HEADLINE_FIELDS = ("pooled_es", "ci_low", "ci_upp", "pi_low", "pi_upp", "i2", "tau2", "eggers_p")


def _scientific_rows(rows):
    signatures = []
    for row in rows:
        signature = {key: row.get(key) for key in SCIENTIFIC_FIELDS}
        signature["Direct Exposure"] = row.get("Direct Exposure") or row.get("direct_exposure")
        signature["PMID"] = str(row.get("PMID") or row.get("pmid") or "")
        for key in NUMERIC_FIELDS:
            value = signature[key]
            if value is not None:
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError(f"Nonfinite scientific field {key}")
                signature[key] = number
        signatures.append(json.dumps(signature, sort_keys=True, ensure_ascii=False, allow_nan=False))
    return Counter(signatures)


def _same_number(left, right, *, rtol, atol):
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    try:
        return math.isfinite(float(left)) and math.isfinite(float(right)) and math.isclose(
            float(left), float(right), rel_tol=rtol, abs_tol=atol)
    except (TypeError, ValueError, OverflowError):
        return False


def _headline_errors(old, new, label, *, rtol, atol):
    errors = []
    before, after = old.get("headline"), new.get("headline")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return [f"{label}: pooled scope lacks a numeric headline"]
    for prefix, values in (("old", before), ("new", after)):
        if any(values.get(field) is None or not _same_number(values[field], values[field], rtol=rtol, atol=atol)
               for field in HEADLINE_FIELDS[:3]):
            errors.append(f"{label}: {prefix} pooled estimate/CI is unavailable or nonfinite")
    for field in HEADLINE_FIELDS:
        if not _same_number(before.get(field), after.get(field), rtol=rtol, atol=atol):
            errors.append(f"{label}: headline.{field} changed")
    left, right = before.get("canonical_rr"), after.get("canonical_rr")
    if left is not None or right is not None:
        if not isinstance(left, dict) or not isinstance(right, dict):
            errors.append(f"{label}: headline.canonical_rr availability changed")
        else:
            for field in HEADLINE_FIELDS[:5]:
                if not _same_number(left.get(field), right.get(field), rtol=rtol, atol=atol):
                    errors.append(f"{label}: headline.canonical_rr.{field} changed")
    return errors


def _inventory(root, errors, label):
    result = {}
    for mode in ("yes", "no"):
        directory = root / "subexposure_views" / mode / "Cached_results"
        if not directory.is_dir():
            errors.append(f"{label}: missing {mode} cache directory")
        scopes = {}
        for path in sorted(directory.glob("*/*_incidence_true_core.json")):
            try:
                cache = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(cache, dict) or not isinstance(cache.get("studies"), list):
                    raise ValueError("cache lacks a studies array")
                if not all(isinstance(row, dict) for row in cache["studies"]):
                    raise ValueError("cache has a nonobject study")
                scopes[str(path.relative_to(directory))] = cache
            except (OSError, ValueError, TypeError) as exc:
                errors.append(f"{label}/{mode}/{path.name}: {exc}")
        result[mode] = scopes
    return result


def verify_publication(old_root, new_root, excluded_pmids=EXCLUDED_PMIDS, *,
                       expected_displayed_rows=302, expected_pooling_rows=5,
                       rtol=1e-12, atol=1e-12) -> dict:
    """Return a JSON-compatible report; never mutate either publication root."""
    old_root, new_root = Path(old_root), Path(new_root)
    excluded_values = [str(value) for value in excluded_pmids]
    excluded = set(excluded_values)
    errors = []
    if old_root.resolve() == new_root.resolve():
        errors.append("Old and new publication roots must be different")
    if len(excluded) != 13 or len(excluded_values) != 13 or any(not re.fullmatch(r"[1-9][0-9]*", value) for value in excluded):
        errors.append("Exactly thirteen unique excluded PMIDs are required")
    old = _inventory(old_root, errors, "old")
    new = _inventory(new_root, errors, "new")
    scanned = 0
    excluded_hits = []
    # Scan every flag/core/all copy and the default no-view mirror, not only
    # the canonical files used for denominator and scientific comparisons.
    for directory, mode in ((new_root / "Cached_results", "no"),
                            *((new_root / "subexposure_views" / mode / "Cached_results", mode) for mode in ("yes", "no"))):
        for path in sorted(directory.glob("*/*_incidence_*.json")):
            scanned += 1
            try:
                cache = json.loads(path.read_text(encoding="utf-8"))
                rows = cache.get("studies")
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    raise ValueError("cache lacks an object studies array")
                hits = sorted({str(row.get("PMID") or row.get("pmid") or "") for row in rows} & excluded)
                if hits:
                    excluded_hits.append({"file":str(path.relative_to(new_root)), "pmids":hits})
                match = re.fullmatch(r"(.+)_incidence_(?:true|false)_(?:core|all)\.json", path.name)
                if match:
                    key = str(Path(path.parent.name) / (match[1]+"_incidence_true_core.json"))
                    canonical = new[mode].get(key)
                    if canonical is None or _scientific_rows(rows) != _scientific_rows(canonical["studies"]):
                        errors.append(f"new/{path.relative_to(new_root)}: cache copy differs from its selected view")
                    elif pooling_rows(rows):
                        errors.extend(_headline_errors(canonical, cache, str(path.relative_to(new_root)), rtol=rtol, atol=atol))
            except (OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
                errors.append(f"new/{path.relative_to(new_root)}: {exc}")
    if excluded_hits:
        errors.append("Excluded PMIDs remain in published cache copies")
    displayed = sum(len(cache["studies"]) for cache in new["no"].values())
    selected_count = sum(len(pooling_rows(cache["studies"])) for cache in new["no"].values())
    if displayed != expected_displayed_rows:
        errors.append(f"No-view displayed rows: expected {expected_displayed_rows}, found {displayed}")
    if selected_count != expected_pooling_rows:
        errors.append(f"No-view selected pooling rows: expected {expected_pooling_rows}, found {selected_count}")
    checked = []
    for mode in ("yes", "no"):
        for key in sorted(set(old[mode]) | set(new[mode])):
            before, after = old[mode].get(key), new[mode].get(key)
            old_rows = pooling_rows(before["studies"]) if before else []
            new_rows = pooling_rows(after["studies"]) if after else []
            if not old_rows and not new_rows:
                continue
            label = mode + "/" + key
            try:
                if _scientific_rows(old_rows) != _scientific_rows(new_rows):
                    errors.append(f"{label}: selected pooling scientific tuples changed")
            except (ValueError, TypeError, OverflowError) as exc:
                errors.append(f"{label}: {exc}")
            if before is None or after is None:
                errors.append(f"{label}: pooled scope appeared or disappeared")
            else:
                errors.extend(_headline_errors(before, after, label, rtol=rtol, atol=atol))
            checked.append({"scope":label,"old_selected_rows":len(old_rows),"new_selected_rows":len(new_rows)})
    return {
        "valid": not errors, "read_only": True, "errors": errors,
        "old_root": str(old_root), "new_root": str(new_root), "excluded_pmids": sorted(excluded),
        "excluded_hits": excluded_hits, "new_cache_files_scanned": scanned,
        "no_view_displayed_rows": displayed, "no_view_pooling_rows": selected_count,
        "pooling_selection_method": "scripts.subexposure_policy.pooling_rows",
        "pooled_scopes_checked": checked, "numeric_relative_tolerance":rtol,"numeric_absolute_tolerance":atol,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old-root", type=Path, required=True)
    parser.add_argument("--new-root", type=Path, required=True)
    args = parser.parse_args(argv)
    report = verify_publication(args.old_root, args.new_root)
    print(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
