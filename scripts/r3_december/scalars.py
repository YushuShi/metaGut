"""Apply one R3 field decision to an unnormalised complete estimate.

This is deliberately independent of eligibility, pooling and estimate selection.
Apply in discrepancy order, before any imputation, inversion or standardisation.
Both-distinct decisions require separate records at the caller, never a hybrid.
"""
from copy import deepcopy
import math
import re


SINGLE = {
    'Total sample size': 'total_n', 'Case count': 'cases',
    'Effect estimate': 'effect_size', 'Effect measure': 'effect_type',
    'CI lower limit': 'ci_lower', 'CI upper limit': 'ci_upper',
    'P value': 'p_value', 'Study design': 'design', 'Continent': 'continent',
    'Contrast direction': 'comparison_direction', 'Inversion required': 'needs_inversion',
    'Exposure timing': 'timing', 'Exposure measurement': 'exposure_measurement_type',
    'Model adjustment': 'adjusted_model', 'Primary adjustment model': 'adjusted_model',
    'Exposure category': 'comparison_group', 'Reference category': 'reference_group',
}
PAIRS = {
    'Primary contrast': ('comparison_group', 'reference_group'),
    'Primary population': ('stratum', 'subgroup'),
    'Primary unit or scale': ('unit', 'scale'),
}
PROVENANCE = {'CI': 'ci_provenance', 'P value': 'p_value_provenance'}
MISSING = {'', '-', 'na', 'n/a', 'null', 'none', 'not reported', 'unreported',
           'unavailable', 'unknown', 'not available', 'not stated'}


def _clean(value):
    if not isinstance(value, str):
        return value
    value = value.strip()
    if value.casefold() in MISSING or value.casefold().startswith('not reported ('):
        return None
    return value


def _bool(value):
    return {'true': True, 'yes': True, 'false': False, 'no': False}.get(str(value).lower())


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(str(value).strip().replace('−', '-').replace(',', ''))
    except ValueError:
        return None
    return n if math.isfinite(n) else None


# These corrections contain two counts in A/B order for different contrasts.
# Bind by comparison_group rather than the ratio: both rows of 13669 have RR 0.87.
_SPLIT_COUNTS = {
    '4461': ('cases', 15, 22),
    '13669': ('cases', 414, 626),
    '18190': ('total_n', 1040, 739),
    '18191': ('cases', 558, 94),
}


def _count(value, field, key, ex, a, b):
    text = str(value)
    n = _num(value)
    if n is None and key in _SPLIT_COUNTS:
        expected, left, right = _SPLIT_COUNTS[key]
        if expected == field and all(re.search(rf'\b{i}\b', text) for i in (left, right)):
            group = ex.get('comparison_group')
            if group and a.get('comparison_group') != b.get('comparison_group'):
                if group == a.get('comparison_group'):
                    return left
                if group == b.get('comparison_group'):
                    return right
    if n is None:
        # Preserve a published contrast count, not the conflicting parent total.
        match = re.fullmatch(r'(\d+) (?:participants in the joint polytomous regression|'
                             r'cases in the two reported extreme categories|'
                             r'cases by published quartile counts, inconsistent with the study total of \d+)', text)
        n = _num(match[1]) if match else None
    if n is not None and n.is_integer() and (n > 0 or (n == 0 and field == 'cases')):
        return int(n)
    return None


def _pair(field, text):
    if text is None:
        return None, None
    if '|' in text:
        left, right = map(_clean, text.split('|', 1))
        if field == 'Primary unit or scale' and 'not reported' in str(left).lower():
            left = None
        return left, right
    if field == 'Primary unit or scale':
        unit = re.match(r'^(mg/day|g/day|IU/day|μg/day|ml/day)(?:, |$)', text, re.I)
        return (unit[1], _clean(text[unit.end():])) if unit else (None, text)
    if field == 'Primary contrast':
        if text.startswith('Aggregate processed-meat contrast not reported'):
            return None, None
        pieces = re.split(r'\s+(?:versus|vs\.?)\s+', text, maxsplit=1, flags=re.I)
        if len(pieces) == 2:
            return tuple(map(_clean, pieces))
    return text, None


def apply_scalar(ex, field, decision, a, b, *, key=''):
    """Copy and amend only the named field, plus its directly linked metadata."""
    result = deepcopy(ex or {})
    a, b = a or {}, b or {}
    pick = decision['pick']
    if pick in ('Both distinct', 'Duplicate'):
        return result
    if pick not in ('A', 'B', 'Unresolved', 'Omit', 'Corrected', 'Equivalent'):
        raise ValueError(f'{key}: unknown scalar decision {pick}')
    source = {'A': a, 'B': b, 'Unresolved': a}.get(pick)
    if pick == 'Equivalent':
        # Either rendering is valid. Preserve the selected record's native
        # fields (especially HR instead of prose such as "HR per 25 nmol/L").
        source = result if result else (a or b)
    text = _clean(decision.get('value')) if pick == 'Corrected' else None
    head, sep, tail = field.partition(' – ')
    if sep and head in PROVENANCE:
        attr = PROVENANCE[head]
        part = tail.replace(' ', '_')
        if part not in ('level', 'two_sided', 'exact', 'same_estimate', 'same_model', 'same_stratum'):
            raise ValueError(f'{key}: unknown provenance field {part}')
        prov = result.get(attr)
        if not isinstance(prov, dict):
            prov = {'supporting_text': prov} if prov else {}
        if source is not None:
            selected = source.get(attr)
            text = selected.get(part) if isinstance(selected, dict) else None
        if part == 'level':
            prov[part] = _num(str(text).rstrip('%'))
            result.pop('ci_level', None)  # normalized alias must not override a correction
        else:
            prov[part] = _bool(text)
        result[attr] = prov
        return result
    if field in PAIRS:
        names = PAIRS[field]
        vals = ([_clean(source.get(name)) for name in names] if source is not None
                else _pair(field, text))
        result.update(zip(names, vals))
        if field == 'Primary contrast':
            result['comparison_type'] = ((source or {}).get('comparison_type')
                                         or ' versus '.join(str(x) for x in vals if x) or None)
        return result
    if field not in SINGLE:
        raise ValueError(f'{key}: not a matched scalar field: {field}')
    attr = SINGLE[field]
    value = _clean(source.get(attr)) if source is not None else text
    if attr in ('total_n', 'cases'):
        value = _count(value, attr, str(key), result, a, b)
    elif attr in ('effect_size', 'ci_lower', 'ci_upper'):
        match = re.fullmatch(r'B=([+-]?[\d.]+) per 1 g/day ethanol increase, all pairs', str(value))
        value = _num(match[1] if match else value)
    elif attr == 'needs_inversion':
        value = _bool(value)
    elif attr == 'comparison_direction':
        result['needs_inversion'] = value == 'lower_vs_higher'
    elif attr == 'p_value':
        # Keep inequalities and rounded values verbatim. They are not exact p.
        if value != result.get(attr):
            for name in ('p_value_relation', 'p_value_reported_as', 'p_value_evidence'):
                result.pop(name, None)
            result['p_value_provenance'] = deepcopy((source or {}).get('p_value_provenance'))
        if value is None:
            result['p_value_provenance'] = None
    elif attr == 'exposure_measurement_type' and value not in (
            None, 'unclear', 'human_biospecimen', 'dietary_intake'):
        if not isinstance(result.get('evidence'), dict):
            result['evidence'] = {}
        result['evidence']['exposure_measurement'] = {
            'excerpt': value, 'source_location': decision.get('loc')}
        value = 'unclear'
    result[attr] = value
    return result
