"""Choose independent estimates from already eligible rows of a single analysis.

The persisted cohort registry and historical releases stay unchanged. All
preferences here use study metadata, never effect magnitude or significance.
"""
from collections import defaultdict
from datetime import date
import hashlib
import json
import math
import re

from cohort_identity import _cohorts, _date_interval, _identity, _pmid, _stratum, _text, load_registry

_MISSING = {'', '-', 'na', 'n/a', 'nr', 'unknown', 'unreported', 'not reported', 'not specified',
            'unspecified', 'nan', 'none', '<na>', 'null'}

# These UK Biobank reports share the 2025-11-01 issue date in the registry.
# PubMed's electronic publication dates resolve the tie without modifying the
# sealed registry. Explicit row-level electronic publication dates take priority.
_ONLINE_PUBLICATION = {
    '40515575': '2025-06-14',  # https://pubmed.ncbi.nlm.nih.gov/40515575/
    '40611365': '2025-07-03',  # https://pubmed.ncbi.nlm.nih.gov/40611365/
}


def _value(row, *keys):
    for source in (row, row.get('combined_source_extraction')):
        if not hasattr(source, 'get'):
            continue
        for key in keys:
            value = _text(source.get(key)).casefold()
            if value not in _MISSING:
                return value
    return ''


def _sex_label(value):
    value = value.replace('_', ' ')
    men = re.search(r'\b(?:men|man|males?)\b', value) or value == 'm'
    women = re.search(r'\b(?:women|woman|females?)\b', value) or value == 'f'
    if (men and women or value in {'both', 'mixed', 'm/f', 'f/m'}
            or re.search(r'\b(?:(?:both|mixed|combined)[ -](?:sex(?:es)?|genders?)|sexes combined|both, predominantly)\b', value)):
        return 'both'
    if re.search(r'%\s*(?:men|women|males?|females?)\b|\b(?:predominantly|mostly|majority|proportion)\b', value):
        return ''
    if men or women:
        return 'male' if men else 'female'
    return ''


def _effect_support_sex(row):
    """Accept explicit sex-specific effect wording, never an article-wide mention."""
    support = row.get('extraction_supporting_text')
    text = _value(support, 'effect_size') if isinstance(support, dict) else ''
    extraction = row.get('combined_source_extraction')
    if not text and isinstance(extraction, dict):
        text = _value(extraction, 'supporting_text')
    if not text or not re.search(r'\b(?:men|women|males?|females?)\b', text):
        return ''
    # A passage can contain both estimates. Require the estimate's own value in
    # an unambiguous clause, ignoring mentions of sex as a covariate or percentage.
    try:
        point = float(_value(row, 'Original Effect Size', 'Effect Size', 'effect_size'))
    except ValueError:
        return ''
    labels = set()
    boundaries = (r'(?<=[.;])\s+|\s+(?:and|but|while|whereas)\s+'
                  r'(?=(?:in |among |a?(?:rr|or|hr|irr)\b|(?:men|women|males?|females?)\s*[:(]))')
    for clause in re.split(boundaries, text):
        label = _sex_label(clause)
        if label not in {'male', 'female'}:
            continue
        if not re.search(r'\b(?:(?:among|in|for) (?:men|women|males?|females?)|'
                         r'(?:men|women) (?:consuming|reporting|taking|who|only)|'
                         r'(?:men|women|males?|females?)\s*[:(]\s*(?:\d|rr|or|hr))\b', clause):
            continue
        if any(math.isclose(float(n), point) for n in re.findall(r'(?<![\d.])\d+(?:\.\d+)?', clause)):
            labels.add(label)
    return labels.pop() if len(labels) == 1 else ''


def estimate_sex(row):
    """Use effect-level strata before broad population labels or study metadata."""
    overall = False
    for keys in (('stratum', 'Stratum'), ('subgroup', 'Subgroup', 'subgroup_or_stratum'),
                 ('effect_sex', 'estimate_sex', 'Gender', 'gender', 'Sex', 'sex'),
                 ('comparison_type', 'Comparison'),
                 ('Population', 'population')):
        value = _value(row, *keys)
        label = _sex_label(value)
        if label:
            return label
        overall |= value in {'overall', 'overall population', 'all', 'combined', 'general population',
                             'all participants', 'total population', 'whole population'}
    return 'both' if overall else _effect_support_sex(row) or 'unspecified'


def _comparison_rank(row):
    contrast = ' | '.join((
        _value(row, 'comparison_type', 'Comparison Type', 'Comparison', 'contrast'),
        _value(row, 'comparison_group', 'Comparison Group', 'exposure_category'),
        _value(row, 'reference_group', 'Reference Group', 'reference_category'),
    ))
    contrast = re.sub(r'[_-]+', ' ', contrast)
    high = re.search(r'\b(?:highest|uppermost|top|upper|max(?:imum)?|last)\b', contrast)
    low = re.search(r'\b(?:lowest|bottom|lower|first|min(?:imum)?|non ?(?:use|users?|drinkers?|consumers?)|never|none)\b', contrast)
    # Numeric quantiles are meaningful only as category labels, not in dose,
    # text about adjustment, or an estimate's value.
    groups = [int(k) for k in re.findall(r'\b(?:q|t|d|quintile|quartile|tertile|decile|category|group)\s*(\d+)\b', contrast)]
    groups.extend(int(k) for k in re.findall(r'\b(\d+)(?:st|nd|rd|th)\s+(?:quintile|quartile|tertile|decile)\b', contrast))
    for label, n, ordinal in [('tertile', 3, 'third'), ('quartile', 4, 'fourth'),
                              ('quintile', 5, 'fifth'), ('decile', 10, 'tenth')]:
        if label in contrast and (n in groups or re.search(r'\b' + ordinal + r'\b', contrast)):
            high = True
    if re.search(r'\b(?:extreme (?:categories|\w+tiles)|\w+tile extremes)\b', contrast):
        return 3, 100
    low = low or 1 in groups or (groups and re.search(r'\b(?:vs\.?|versus|to) +1\b', contrast))
    if low and (high or groups and max(groups) > 1):
        return 3, max(groups) if groups and not high else 100
    if re.search(r'\b(?:continuous|per|increment|increase|decrease)\b', contrast):
        return 0, 0
    if (high or groups or re.search(r'\b(?:high|low|categorical|categor(?:y|ies)|(?:ter|quar|quin|dec)tiles?|vs|versus)\b', contrast)):
        return 2, 0
    return 1, 0


def _adjustment_rank(row):
    model = _value(row, 'adjusted_model', 'Adjusted Model', 'adjustment_model', 'model', 'Model',
                   'adjustment', 'Adjustment').replace('_', ' ').replace('-', ' ')
    adjusted = _value(row, 'effect_is_adjusted', 'effect_adjusted', 'Effect Is Adjusted', 'adjusted')
    variables = _value(row, 'covariates', 'adjusted_for', 'adjustment_variables')
    if re.search(r'\b(?:crude|unadjusted|univariable|not adjusted)\b', model):
        return 0, 0
    if (_value(row, 'fully_adjusted', 'is_fully_adjusted') in {'true', 'yes', '1'}
            or re.search(r'\b(?:(?:fully|most|maximally) adjusted|full model|final model)\b', model)):
        return 4, 0
    if re.search(r'\b(?:minimally|partially|age only|age adjusted|age and sex adjusted)\b', model):
        return 2, 0
    if not variables and re.search(r'adjusted (?:for|by) ', model):
        variables = re.sub(r'^.*?adjusted (?:for|by) ', '', model)
    if (variables or adjusted in {'true', 'yes', '1'} or re.search(r'\b(?:adjusted|multivaria(?:te|ble))\b', model)
            or _value(row, 'Effect Type', 'effect_type') in {'arr', 'aor', 'ahr', 'airr'}):
        return 3, len(re.split(r'[,;]|\band\b', variables)) if variables else 0
    return (0 if adjusted in {'false', 'no', '0'} else 1), 0


def estimate_preference(row):
    """Larger keys prefer extreme contrasts, then adjustment, then primary flags."""
    return (_comparison_rank(row), _adjustment_rank(row),
            _value(row, 'Primary Estimate', 'primary_estimate') in {'true', 'yes', '1'})


def _publication(row, index):
    pmid = _pmid(row)
    if pmid.casefold() not in _MISSING and pmid != '0':
        return 'pmid', pmid
    doi = _value(row, 'DOI', 'doi')
    return ('doi', doi) if doi else ('unidentified', str(index))


def _population(row):
    # Several saved records use e.g. NIH-AARP:Male and NIH-AARP:Female.
    # These are disjoint sex strata of the same study population.
    population = _value(row, 'independent_population_id', 'Independent Population ID')
    return re.sub(r'(?:^|[:|/_ -])(?:male|female|men|women|both|overall)$', '', population)


def _source(row):
    return _value(row, 'Direct Exposure', 'direct_exposure', 'subexposure_source',
                  'Displayed Exposure', 'Exposure', 'exposure')


def _direct(row):
    inherited = _value(row, 'subexposure_inherited', 'hierarchy_inherited')
    if inherited:
        return inherited not in {'true', 'yes', '1'}
    displayed = _value(row, 'Displayed Exposure', 'displayed_exposure')
    return not displayed or displayed == _source(row)


_SEXES = ('male', 'female')


def _measurement(row):
    """Recover intake subtypes grouped together for the website filter."""
    policy = row.get('exposure_measurement_policy')
    subtype = _value(policy, 'intake_type') if isinstance(policy, dict) else ''
    return subtype or _value(row, 'exposure_measurement_type')


def _comparable(male, female):
    """Reject known mismatches, allowing sex-specific quantile cutoffs."""
    if any(row.get('sex_pair_unverified') is True for row in (male, female)):
        return False
    measured = {_measurement(male), _measurement(female)} - {'', 'unclear'}
    if len(measured) > 1:
        return False
    for fields in (('reported_outcome', 'Reported Outcome'),
                   ('Endpoint', 'endpoint'), ('follow_up',), ('exposure_subtype',)):
        a, b = (_value(r, *fields) for r in (male, female))
        if a and b and a != b and 'unclear' not in (a, b):
            return False
    ranks = [_comparison_rank(r) for r in (male, female)]
    if ranks[0][0] == ranks[1][0] == 3 and 100 not in (ranks[0][1], ranks[1][1]):
        return ranks[0] == ranks[1]
    contrasts = [_value(r, 'comparison_type', 'Comparison Type', 'Comparison') for r in (male, female)]
    continuous = [rank[0] == 0 or _value(r, 'comparison_direction') == 'per_unit_increase'
                  for r, rank in zip((male, female), ranks)]
    if any(continuous):
        if not all(continuous) and all(contrasts):
            return False
        units = [_value(r, 'unit', 'exposure_unit') for r in (male, female)]
        if all(units) and units[0] != units[1]:
            return False
        dose = [re.search(r'\bper\s*(\d+(?:\.\d+)?)?\s*([a-zμ]+)', c) for c in contrasts]
        if all(dose):
            return len({(float(d.group(1) or 1), d.group(2).rstrip('s')) for d in dose}) == 1
    return True


def _risk(value, percent=False):
    if isinstance(value, bool):
        return None
    raw = _text(value)
    try:
        number = float(raw.rstrip('%')) / (100 if percent or raw.endswith('%') else 1)
    except (TypeError, ValueError):
        return None
    return number if 0 <= number < 1 else None


def _article_risk(row, sex, *, explicit_only=False):
    """Read explicit reference risks only, never cases/N, treated rates or UI conversions."""
    labels = (sex, 'men' if sex == 'male' else 'women')
    for source in (row, row.get('combined_source_extraction')):
        if not isinstance(source, dict):
            continue
        values = {re.sub(r'[^a-z0-9]+', '_', key.casefold()).strip('_'): value
                  for key, value in source.items() if isinstance(key, str)}
        group = _value(values, 'baseline_group', 'baseline_risk_group', 'baseline_incidence_group')
        if re.search(r'\b(?:exposed|treated|treatment|intervention|highest)\b', group.replace('_', ' ')):
            continue
        for field in ('baseline_incidence', 'baseline_risk', 'unexposed_incidence', 'unexposed_risk',
                      'reference_incidence', 'reference_risk', 'reference_group_risk',
                      'reference_group_incidence', 'article_baseline_incidence', 'article_baseline_risk'):
            for key in (f'{field}_by_sex', *(f'{s}_{field}' for s in labels),
                        *(f'{field}_{s}' for s in labels), field):
                for suffix in ('', '_percent'):
                    value = values.get(key + suffix)
                    if isinstance(value, dict):
                        indexed = {str(k).casefold(): v for k, v in value.items()}
                        value = next((indexed[s] for s in labels if s in indexed), None)
                    elif key.endswith('_by_sex') or explicit_only and key == field:
                        continue
                    risk = _risk(value, percent=bool(suffix))
                    if risk is not None:
                        return risk
    return None


def _baseline_pair(pair, baselines):
    article = {sex: _article_risk(row, sex) for sex, row in zip(_SEXES, pair)}
    # A shared article-level table may be attached to just one of its rows.
    # Never reuse a generic single-stratum value for the other sex.
    for sex, other in zip(_SEXES, reversed(pair)):
        if article[sex] is None:
            article[sex] = _article_risk(other, sex, explicit_only=True)
    seer = {sex: _risk((baselines or {}).get(sex)) for sex in _SEXES}
    for source, risks in (('article', article), ('seer', seer)):
        if None not in risks.values() and sum(risks.values()) > 0:
            return source, risks, {sex: p / sum(risks.values()) for sex, p in risks.items()}
    return 'unavailable', dict.fromkeys(_SEXES), dict.fromkeys(_SEXES, .5)


def _reported_total(pair, field):
    """Add only counts documented for disjoint strata. Never double an article-wide N."""
    from case_counts import count

    values = [count(r.get(field), allow_zero=field == 'Cases') for r in pair]
    if None in values:
        return None
    scopes = [_value(r, 'cases_basis' if field == 'Cases' else 'total_n_basis',
                     'cases_scope' if field == 'Cases' else 'sample_size_basis') for r in pair]
    if any(re.search(r'\b(?:overall|article.wide|entire study|both sexes|combined)\b', scope) for scope in scopes):
        return values[0] if values[0] == values[1] and all(scopes) else None
    populations = [_value(r, 'independent_population_id', 'Independent Population ID') for r in pair]
    if (all(populations) and populations[0] != populations[1]
            or all(re.search(r'\b(?:sex.specific|stratum|disjoint)\b', scope) for scope in scopes)):
        return sum(values)
    return None


def _json_value(value):
    if isinstance(value, dict):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(v) for v in value]
    if hasattr(value, 'item'):
        return _json_value(value.item())
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return _text(value) or None


def _combine_sexes(pair, baselines):
    """Standardize to a population with equal numbers of men and women.

    The population RR is the mean exposed risk divided by the mean baseline
    risk. For independent strata and fixed baselines, the derivative of log
    population RR with respect to log RR_i is w_i * RR_i / population RR.
    """
    from analysis_settings_backend import ratio_to_rr
    from meta_analysis import normalize_effect_type

    source, risks, weights = _baseline_pair(pair, baselines)
    records, contributions, errors = [], [], []
    for sex, row in zip(_SEXES, pair):
        kind = normalize_effect_type(row['Effect Type'])
        # The local engine treats IRR as RR.
        effect, lo, hi = (ratio_to_rr(row[field], 'RR' if kind == 'IRR' else kind, risks[sex])
                          for field in ('Effect Size', 'Lower CI', 'Upper CI'))
        se = (math.log(hi) - math.log(lo)) / 3.92
        contribution = weights[sex] * effect
        contributions.append(contribution)
        errors.append(contribution * se)
        uncertainty = ('ci_method', 'ci_imputed', 'ci_provenance', 'p_value_provenance', 'ci_level',
                       'ci_source_p_value', 'ci_source_p_value_role', 'ci_confidence_level')
        fields = ('Cache Row ID', 'cohort_selection_record_id', 'disease_hierarchy_projection_id',
                  'Study', 'PMID', 'Effect ID', 'Record ID', 'effect_record_id', 'context_id',
                  'Effect Type', 'Effect Size', 'Lower CI', 'Upper CI', 'SE', 'Sample Size', 'Cases',
                  'comparison_type', 'adjusted_model', 'independent_population_id', 'Gender',
                  'exposure_measurement_policy', 'exposure_measurement_type', *uncertainty,
                  'cohort_name', 'Cohort Name', 'cohort_names', 'cohort_ids', 'cohort_id', 'Cohort ID',
                  'Cohort', 'cohort', 'Year', 'year', 'Cohort Publication Date', 'Publication Date',
                  'publication_date', 'epub_date')
        record = {k: _json_value(row.get(k)) for k in fields}
        extraction = row.get('combined_source_extraction')
        if isinstance(extraction, dict):
            for key in uncertainty:
                if record[key] is None:
                    record[key] = _json_value(extraction.get(key))
        record.update(estimate_sex=sex, converted_rr=effect, converted_log_se=se)
        records.append(record)
    rr = sum(contributions)
    log_se = math.hypot(*errors) / rr
    ident = 'combined-sex:' + hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()[:24]
    common = ('PMID', 'DOI', 'Title', 'Reference', 'Authors', 'Journal', 'Year', 'Link',
              'Design', 'Quality Score', 'Disease', 'Endpoint', 'Exposure', 'Displayed Exposure',
              'Direct Exposure', 'direct_exposure', 'subexposure_source', 'subexposure_inherited',
              'exposure_measurement_type', 'exposure_measurement_policy',
              'comparison_type', 'adjusted_model', 'preprint_derived')
    result = {k: pair[0][k] for k in common if k in pair[0] and _text(pair[0][k]) == _text(pair[1].get(k))}
    title = re.split(r'\s+— estimate|\s+· (?:male|female)', _text(pair[0].get('Study')), flags=re.I)[0]
    result.update({
        'Study': (title or 'PMID ' + _pmid(pair[0])) + ' (sex strata combined)',
        'Gender': 'Both', 'estimate_sex': 'both', 'Effect Type': 'RR', 'Effect Size': rr,
        'Lower CI': rr * math.exp(-1.96 * log_se), 'Upper CI': rr * math.exp(1.96 * log_se),
        'SE': log_se, 'Sample Size': _reported_total(pair, 'Sample Size'), 'Cases': _reported_total(pair, 'Cases'),
        'Effect ID': ident, 'Cache Row ID': ident, 'cohort_selection_record_id': ident,
        'sex_combination': {
            'method': 'arithmetic_mean_rr' if source == 'unavailable' else 'baseline_weighted_rr',
            'baseline_source': source, 'baseline_risks': risks, 'weights': weights,
            'population_fractions': dict.fromkeys(_SEXES, .5), 'source_records': records,
            'uncertainty_method': 'Log-scale delta method with independent sex strata and fixed baselines',
        },
    })
    return result


def _preferred_strata(rows, indices, sex):
    best = {}
    strata = defaultdict(list)
    for i in indices:
        label = estimate_sex(rows[i])
        strata[label].append(i)
        if label not in best or estimate_preference(rows[i]) > estimate_preference(rows[best[label]]):
            best[label] = i
    if sex == 'both':
        if 'both' in best:
            return 3, [best['both']]
        if 'male' in best and 'female' in best:
            candidates = [(m, f) for m in strata['male'] for f in strata['female']
                          if _comparable(rows[m], rows[f])]
            if candidates:
                pair = max(candidates, key=lambda ids: sorted(estimate_preference(rows[i]) for i in ids))
                return 2, list(pair)
            if 'unspecified' not in best:
                return -2, []
        if 'unspecified' in best:
            return 1, [best['unspecified']]
        return 0, list(best.values())
    for priority, label in ((2, sex), (1, 'both'), (0, 'unspecified')):
        if label in best:
            return priority, [best[label]]
    return -1, []


def select_estimates(frame, sex='both', baselines=None):
    """Choose one exposure per publication, then one effect per independent population."""
    sex = sex.casefold()
    if sex not in {'both', 'male', 'female'}:
        raise ValueError('Invalid sex for study selection.')
    rows = frame.to_dict(orient='records')
    papers = defaultdict(lambda: defaultdict(list))
    for i, row in enumerate(rows):
        papers[_publication(row, i)][_source(row)].append(i)
    selected, derived, incompatible = [], {}, []
    for sources in papers.values():
        winning_rank, winning_groups = None, []
        for indices in sources.values():
            # Explicit population IDs are comparable within a source only. Do
            # not count siblings twice or pair men and women across exposures.
            populations = defaultdict(list)
            explicit = all(_population(rows[i]) for i in indices)
            for i in indices:
                populations[_population(rows[i]) if explicit else ''].append(i)
            groups = []
            for group in populations.values():
                priority, choices = _preferred_strata(rows, group, sex)
                if priority == -2:
                    incompatible.extend(group)
                groups.append((priority, choices))
            chosen = [i for _, group in groups for i in group]
            if not chosen:
                continue
            rank = (max(priority for priority, _ in groups), any(_direct(rows[i]) for i in chosen),
                    max(estimate_preference(rows[i]) for i in chosen))
            if winning_rank is None or rank > winning_rank:
                winning_rank, winning_groups = rank, groups
        for _, group in winning_groups:
            if len(group) == 2:
                derived[min(group)] = _combine_sexes([rows[i] for i in group], baselines)
                selected.append(min(group))
            else:
                selected.extend(group)
    selected.sort()
    if derived:
        result = frame.__class__.from_records([derived.get(i, rows[i]) for i in selected])
    else:
        result = frame.iloc[selected].copy()
    result.attrs['incompatible_sex_pair_indices'] = sorted(incompatible)
    return result


# These publication entries were never screened for identity in the sealed
# registry. The respective PubMed abstracts name their study populations.
_ABSTRACT_COHORTS = {
    '31428417': 'CHEF',           # https://pubmed.ncbi.nlm.nih.gov/31428417/
    '20950616': 'EPIC-Denmark',   # https://pubmed.ncbi.nlm.nih.gov/20950616/
}


def abstract_cohort(row, registry):
    pmid = _pmid(row)
    if registry.get(pmid, {}).get('status') == 'not_screened_not_pooled':
        return _ABSTRACT_COHORTS.get(pmid)
    return None


def _pool_identity(row, registry):
    combination = row.get('sex_combination')
    if isinstance(combination, dict) and combination.get('source_records'):
        identities = [_pool_identity(source, registry) for source in combination['source_records']]
        return tuple(sorted({name for names, _ in identities for name in names})), next(
            (interval for _, interval in identities if interval), None)
    names, interval = _identity(row, registry)
    if not names:
        names = _cohorts(_value(row, 'cohort_id', 'Cohort ID')) or _cohorts(row.get('cohort_ids'))
    names = tuple(name for name in names if name not in _MISSING | {'n a', 'n r'})
    return names or _cohorts(abstract_cohort(row, registry)), interval


def _online_date(row):
    value = _value(row, 'epub_date', 'online_publication_date', 'Electronic Publication Date')
    return _date_interval(value or _ONLINE_PUBLICATION.get(_pmid(row)))


def filter_latest_cohort_frame(frame, repo_root=None, group_fields=None):
    """Keep one publication per known cohort. Never split a multi-cohort estimate.

    A dated study outranks an undated study. When available dates cannot
    establish order, prefer the latest documented lower bound, then a more
    precise date, electronic publication date and a stable article identifier.
    Record any unresolved uncertainty.
    """
    rows = frame.to_dict(orient='records')
    registry = load_registry(repo_root)
    identities = [_pool_identity(row, registry) for row in rows]
    online = [_online_date(row) for row in rows]
    publications = [_publication(row, i) for i, row in enumerate(rows)]
    audit = {'enabled': True, 'input_rows': len(rows), 'unknown_cohort_rows': 0,
             'unknown_date_rows': 0, 'multi_cohort_rows': 0, 'excluded': [],
             'policy': 'One latest eligible publication per overlapping named cohort. '
                       'Ties use date precision, online publication date and publication identifier.'}

    def order(i):
        interval = identities[i][1]
        start, end = interval or (date.min, date.max)
        kind, key = publications[i]
        epub = online[i][0] if online[i] else date.min
        return start, (start - end).days, epub, kind, int(key) if key.isdecimal() else -1, key

    accepted = defaultdict(dict)
    excluded = set()
    for i in sorted(range(len(rows)), key=order, reverse=True):
        row = rows[i]
        names, interval = identities[i]
        if not names:
            audit['unknown_cohort_rows'] += 1
            continue
        audit['multi_cohort_rows'] += int(len(names) > 1)
        audit['unknown_date_rows'] += int(interval is None)
        retained = accepted[_stratum(row, group_fields)]
        overlap = [retained[name] for name in names if name in retained and publications[retained[name]] != publications[i]]
        if not overlap:
            for name in names:
                retained.setdefault(name, i)
            continue
        newest = max(overlap, key=order)
        other, other_interval = identities[newest]
        by_online = bool(interval == other_interval and online[i] and online[newest]
                         and online[newest][0] > online[i][1])
        ambiguous = not (by_online or interval and other_interval and other_interval[0] > interval[1])
        excluded.add(i)
        audit['excluded'].append({
            'row_index': i, 'pmid': _pmid(row), 'retained_pmid': _pmid(rows[newest]),
            'cohort_ids': list(names), 'retained_cohort_ids': list(other),
            'overlapping_cohort_ids': sorted(set(names).intersection(other)),
            'publication_date_interval': [str(x) for x in interval] if interval else None,
            'retained_publication_date_interval': [str(x) for x in other_interval] if other_interval else None,
            'date_order_uncertain': ambiguous,
            'online_date_tiebreak': ([str(online[i][0]), str(online[newest][0])] if by_online else None),
            'reason': ('Overlapping cohort with unresolved publication order. One report was retained by a deterministic tie-break.'
                       if ambiguous else 'A newer eligible publication includes the same cohort.'),
        })
    selected = frame.iloc[[i for i in range(len(rows)) if i not in excluded]].copy()
    audit.update(retained_rows=len(selected), excluded_rows=len(excluded))
    selected.attrs['cohort_selection_audit'] = audit
    return selected
