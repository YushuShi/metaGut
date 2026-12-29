"""Offline, auditable quantitative completion under the 2026-09-05 protocol.

No source excerpts are invented and no eligibility/JBI decisions are changed.
The saved raw extraction remains the source; these are effective assumptions.
"""
from __future__ import annotations
import copy
import math
import re
from statistics import NormalDist
from scripts import p_value_guard
from scripts.wald_interval import METHOD, exact_target_p, ratio_interval

VERSION = 'relaxed-poolability-2026-09-05-v2'
Z95 = NormalDist().inv_cdf(.975)
POLICY_INSTRUCTIONS = '''
QUANTITATIVE POOLABILITY POLICY (2026-12-28, takes precedence over older field requirements):
A usable ratio with valid uncertainty does not require total sample size.
Within each population, prefer the highest versus lowest eligible categories
and then the most fully adjusted model. Never rank estimates by significance
or effect magnitude. Record which sex each estimate represents.
Leave unknown sample sizes and case counts null.
Exposure unit and scale, adjustment model, subgroup/stratum and direct exposure
measurement may be null/NA. Missing optional fields never alone require R3.
For RR/OR/HR/IRR, a CI OR an exact two-sided Wald p-value for the same estimate,
model and stratum suffices. Document those attributes in p_value_provenance. Preserve inequalities; never turn a bound, trend, interaction or
one-sided p into an exact coefficient p. Code completes Wald uncertainty.
Assume an unstated CI level is 95%. When only CI bounds are available code uses
the geometric midpoint on the ratio scale. For a CI reported on the log-ratio
scale, return exponentiated bounds (and exponentiated midpoint if no estimate).
Leave absent direction null; code assumes higher versus lower or yes versus no
and marks it imputed in the UI. Preserve explicit direction, including inversion.
aRR/ARR, aOR/AOR and aHR/AHR are adjusted RR, OR and HR. Prefer the adjusted
estimate over the raw estimate only for the same outcome, exposure, comparison,
time and stratum; do not mix numerical fields from different estimates.
R3 runs only when quantitative fields are still inadequate after these
assumptions or the existing JBI quality rule requires full-text review.
All relevance, study design, endpoint and JBI rules remain in force.
'''


def number(value):
    if isinstance(value, bool): return None
    try: v=float(str(value).replace(',','').strip())
    except (TypeError, ValueError): return None
    return v if math.isfinite(v) else None


def canonical_ratio(value):
    label=re.sub(r'[^A-Z]+',' ',str(value or '').upper()).strip()
    if label in {'AOR','ARR','AHR','AIRR'}: return label[1:]
    label=re.sub(r'\b(?:ADJUSTED|MULTIVARIABLE|MULTIVARIATE|FULLY|CRUDE|UNADJUSTED)\b','',label).strip()
    return {'RR':'RR','RISK RATIO':'RR','RELATIVE RISK':'RR','OR':'OR','ODDS RATIO':'OR','HR':'HR','HAZARD RATIO':'HR','IRR':'IRR','INCIDENCE RATE RATIO':'IRR','RATE RATIO':'IRR','RRR':'RR'}.get(label)


def is_adjusted(record):
    label=str(record.get('reported_effect_type') or record.get('effect_type') or '')
    model=str(record.get('adjusted_model') or record.get('adjustment_model') or '')
    return bool(record.get('effect_is_adjusted') or re.fullmatch(r'a(?:OR|RR|HR|IRR)',label,re.I) or re.search(r'\badjusted\b', label,re.I) or (model.strip().lower() not in {'','na','n/a','none','unadjusted','crude'}))


def prefer_adjusted(records):
    """Rank contrasts, suppressing weaker models only within a matching contrast.

    Keep alternatives for the final eligibility and sex-specific election.
    Adjustments can change the analytic N without changing the population.
    """
    from estimate_selection import estimate_preference, estimate_sex

    if len(records) < 2:
        return records
    fields = ('cancer', 'disease', 'endpoint', 'outcome', 'reported_outcome', 'exposure',
              'direct_exposure', 'exposure_subtype', 'exposure_measurement_type',
              'exposure_quantification', 'timing', 'follow_up', 'smoking_status', 'stratum',
              'subgroup', 'independent_population_id', 'Independent Population ID',
              'population_id', 'population', 'cohort_id', 'cohort_name')
    contrast = ('comparison_type', 'comparison_direction', 'comparison_group', 'reference_group',
                'unit', 'scale')
    groups = {}
    for i, row in enumerate(records):
        pmid = str(row.get('pmid') or row.get('PMID') or '').strip().removesuffix('.0')
        if pmid.casefold() in {'', '-', 'na', 'n/a', 'none', 'nan', 'unknown'}:
            pmid = ('unknown', i)
        identity = tuple(str(row.get(k) or '').strip().casefold() for k in fields)
        key = (pmid, identity, estimate_sex(row))
        groups.setdefault(key, []).append(row)

    def priority(row):
        if is_adjusted(row):
            row = dict(row, effect_is_adjusted=True)
        return estimate_preference(row)

    selected = []
    for group in groups.values():
        winners = {}
        ranked = [(priority(row), row) for row in group]
        for rank, row in sorted(ranked, key=lambda item: item[0], reverse=True):
            # A held candidate must not displace a usable alternative.
            if (any(row.get(field) is False for field in ('policy_poolable', 'manual_poolable',
                                                           'scientific_pooling_eligible', 'pool'))
                    or any(row.get(field) is True for field in ('display_only', 'ui_display_only',
                                                               'manual_review_hold'))):
                selected.append(row)
                continue
            labels = tuple(str(row.get(k) or '').strip().casefold() for k in contrast)
            family = canonical_ratio(row.get('effect_type')) or str(row.get('effect_type'))
            # Keep interval-bearing alternatives when the preferred model still
            # needs uncertainty review. Do not borrow bounds between models.
            low, point, high = (number(row.get(k)) for k in ('ci_lower', 'effect_size', 'ci_upper'))
            complete = (None not in (low, point, high) and 0 < low <= point <= high and low < high)
            key = (family, labels, complete)
            _, adjustment, _ = rank
            winner = winners.get(key)
            if winner is not None and winner > adjustment:
                row['superseded_by_adjusted'] = True
                row['adjusted_preference_reason'] = (
                    'A more fully adjusted model represents the same exposure, outcome, contrast and population.')
            else:
                if is_adjusted(row) or row.get('effect_adjusted') is True or row.get('fully_adjusted') is True:
                    winners.setdefault(key, adjustment)
                selected.append(row)
    return selected


def complete(extraction, *, direction=True):
    if not isinstance(extraction,dict): return extraction
    e=extraction
    p_value_guard.retract_trend_ci(e)
    e['poolability_policy_version']=VERSION
    raw=e.get('effect_type'); typ=canonical_ratio(raw)
    if typ:
        e.setdefault('reported_effect_type',raw)
        if is_adjusted(e): e['effect_is_adjusted']=True
        e['effect_type']=typ
    else:
        return e  # No standardized, beta or continuous effect is relabelled a ratio.
    # Replaying a fully inverted bundle must retain its exact numerical identity.
    frozen=e.get('inversion_applied') is True
    lo,hi=number(e.get('ci_lower')),number(e.get('ci_upper'))
    scale=str(e.get('ci_scale') or e.get('confidence_interval_scale') or '').lower()
    if not frozen and lo is not None and hi is not None and lo<hi and scale in {'log','ln','log_ratio','log scale','log-ratio'}:
        try: newlo,newhi=math.exp(lo),math.exp(hi)
        except OverflowError: newlo=newhi=None
        if newlo and newhi and math.isfinite(newhi):
            e['ci_original_log_bounds']=[lo,hi]
            e['ci_lower'],e['ci_upper']=lo,hi=newlo,newhi
            e['ci_scale']='ratio'
            e['ci_scale_conversion']='Exponentiated reported log-ratio CI bounds'
    valid_ci=lo is not None and hi is not None and 0<lo<hi
    level=number(e.get('ci_confidence_level'))
    if valid_ci and level is None:
        level=95.;e['ci_confidence_level']=95.;e['ci_level_assumed']=True
    if level is not None and 0<level<1: level*=100.;e['ci_confidence_level']=level
    effect=number(e.get('effect_size'))
    if not frozen and effect is None and valid_ci:
        effect=math.exp((math.log(lo)+math.log(hi))/2)
        e['effect_size']=effect;e['effect_size_imputed']=True
        e['effect_size_imputation_method']='exp((ln(CI lower) + ln(CI upper))/2), assuming log symmetry'
    coherent=e.get('wald_inputs_same_estimate') is not False and e.get('ci_targets_selected_estimate') is not False
    if not frozen and e.get('ci_lower') is None and e.get('ci_upper') is None:
        p = exact_target_p(e)
        limits = ratio_interval(effect, p)
        if limits:
            lo, hi = limits
            se = (math.log(hi) - math.log(lo)) / (2 * Z95)
            e.update(ci_lower=lo, ci_upper=hi, ci_confidence_level=95., standard_error=se,
                     ci_method=METHOD, ci_source_p_value=p, ci_source_p_value_role='exact_two_sided_target_effect',
                     ci_imputed=True)
            level, valid_ci = 95., True
    if valid_ci and level and 0<level<100 and effect is not None and lo<=effect<=hi and coherent:
        z=NormalDist().inv_cdf((1+level/100)/2)
        se=(math.log(hi)-math.log(lo))/(2*z)
        if not frozen and e.get('p_value') is None:
            p=math.erfc(abs(math.log(effect))/se/math.sqrt(2))
            # A positive machine number is required by the existing identity contract.
            e['p_value']=max(p,5e-324)
            e['p_value_method']='two-sided Wald test from effect and 95% CI on the log scale' if level==95 else f'two-sided Wald test from effect and {level:g}% CI on the log scale'
            e['p_value_relation']=None;e['p_source_ci_role']='approximately_log_symmetric_95_percent_target_effect' if level==95 else f'{level:g}_percent_target_effect'
            e['p_value_imputed']=True;e['standard_error']=se
    if direction and not frozen and not e.get('direction_imputed'):
        comparison=str(e.get('comparison_type') or '')
        d=str(e.get('comparison_direction') or '')
        explicit=d in {'higher_vs_lower','lower_vs_higher','per_unit_increase','yes_vs_no'} or bool(comparison and not re.search(r'\b(?:unclear|unknown|unspecified|not (?:reported|stated|specified)|NA)\b',comparison,re.I) and re.search(r'\b(?:versus|vs\.?|per|increase|decrease|increment|compared|relative)\b',comparison,re.I))
        if not explicit:
            binary=bool(re.search(r'\b(?:yes|no|binary|ever|never|users?|nonusers?|positive|negative|exposed|unexposed)\b',comparison,re.I))
            e.setdefault('direction_original_comparison',e.get('comparison_type'))
            e.setdefault('direction_original_value',e.get('comparison_direction'))
            e.update(comparison_type='Yes versus no' if binary else 'High versus low',comparison_direction='higher_vs_lower',needs_inversion=False,direction_imputed=True,direction_imputation_reason='Protocol default yes versus no' if binary else 'Protocol default high versus low')
        else:
            e['direction_imputed']=False
            if d not in {'higher_vs_lower','lower_vs_higher','per_unit_increase'}:
                if re.search(r'\bper\b|increment|increase',comparison,re.I): e['comparison_direction']='per_unit_increase'
                elif re.search(r'\b(?:low|lowest|lower|no|never|nonusers?)\b.*\b(?:versus|vs|compared)\b.*\b(?:high|highest|higher|yes|users?)\b',comparison,re.I): e['comparison_direction']='lower_vs_higher'
                else: e['comparison_direction']='higher_vs_lower'
        if e.get('comparison_direction') in {'higher_vs_lower','lower_vs_higher'}:
            reverse=e['comparison_direction']=='lower_vs_higher'
            for k,v in [('comparison_group','lower' if reverse else 'higher'),('reference_group','higher' if reverse else 'lower')]:
                if not e.get(k): e[k]=v;e['comparison_labels_imputed']=True
        e.setdefault('needs_inversion',False)
    return e
