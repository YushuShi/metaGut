"""One effect per study population, followed by one report per named cohort."""
import json

import pandas as pd
import pytest

from estimate_selection import estimate_sex, filter_latest_cohort_frame, select_estimates


def row(pmid, effect=1.1, sex=None, **extra):
    return {'PMID': str(pmid), 'Study': f'Report {pmid}', 'Gender': sex, 'Effect Size': effect,
            'Effect Type': 'RR', 'Lower CI': effect * .8, 'Upper CI': effect * 1.25, **extra}


@pytest.mark.parametrize('contrast', [
    {'comparison_type': 'highest vs lowest'},
    {'comparison_group': 'highest quintile', 'reference_group': 'lowest quintile'},
    {'comparison_type': 'Q5 vs Q1'},
    {'comparison_type': 'tertiles', 'comparison_group': 'T3', 'reference_group': 'T1'},
    {'comparison_type': 'fourth versus first quartile'},
])
def test_exposure_extremes_then_adjustment_without_selecting_largest_effect(contrast):
    studies = pd.DataFrame([
        row(1, 6, comparison_type='continuous per 1 g', adjusted_model='fully adjusted'),
        row(1, 4, comparison_type='Q2 vs Q1', adjusted_model='fully adjusted'),
        row(1, 2, **contrast, adjusted_model='age-adjusted'),
        row(1, 1.05, **contrast, adjusted_model='most fully adjusted'),
        row(1, 5, **contrast, adjusted_model='crude'),
    ])
    for frame in (studies, studies.iloc[::-1]):
        assert select_estimates(frame)['Effect Size'].tolist() == [1.05]


def test_more_adjustments_and_disjoint_populations():
    frame = pd.DataFrame([
        row(1, 4, independent_population_id='A', adjusted_model='adjusted for age'),
        row(1, 2, independent_population_id='A', adjusted_model='adjusted for age, sex and BMI'),
        row(1, .8, independent_population_id='B', effect_is_adjusted=True),
        row(1, 4, independent_population_id='B', effect_is_adjusted=False),
    ])
    assert select_estimates(frame)['Effect Size'].tolist() == [2, .8]


def test_unknown_papers_and_cohorts_remain_independent(tmp_path):
    frame = pd.DataFrame([{'PMID': pmid, 'cohort_name': cohort} for pmid, cohort in
                          [(None, None), (None, 'N/A'), ('-', 'N/A'), ('-', 'Unknown')]])
    selected = filter_latest_cohort_frame(select_estimates(frame), repo_root=tmp_path)
    assert len(selected) == 4
    assert selected.attrs['cohort_selection_audit']['unknown_cohort_rows'] == 4


@pytest.mark.parametrize('fields, expected', [
    ({'Gender': 'Both', 'stratum': 'Male smokers'}, 'male'),
    ({'Gender': 'Both', 'subgroup': 'women'}, 'female'),
    ({'Gender': 'Men and women'}, 'both'),
    ({'Gender': 'Both, predominantly male'}, 'both'),
    ({'combined_source_extraction': {'stratum': 'postmenopausal women'}}, 'female'),
    ({'comparison_type': 'highest vs lowest intake in men'}, 'male'),
    ({'Population': 'Chinese women'}, 'female'),
    ({'Title': 'Risk in men and women', 'adjusted_model': 'Table 3 (women)'}, 'unspecified'),
])
def test_sex_uses_estimate_level_fields(fields, expected):
    assert estimate_sex(fields) == expected


def test_sex_priority_and_no_cross_sex_fallback():
    frame = pd.DataFrame([
        row(1, 1.6, 'Mixed', comparison_type='highest versus lowest'),
        row(1, 1.2, 'Male'), row(1, .9, 'Female'), row(1, 1.5),
        row(2, 1.1, 'Men'), row(3, .8, 'Women'),
        row(4, 2.0), row(4, 2.3, 'Mixed'), row(5, 2.4),
    ])
    assert select_estimates(frame, 'Female')['Effect Size'].tolist() == [.9, .8, 2.3, 2.4]
    assert select_estimates(frame, 'male')['Effect Size'].tolist() == [1.2, 1.1, 2.3, 2.4]
    assert select_estimates(frame)['Effect Size'].tolist() == [1.6, 1.1, .8, 2.3, 2.4]
    assert select_estimates(frame.iloc[[4]], 'female').empty
    assert select_estimates(frame.iloc[[5]], 'male').empty


def test_latest_eligible_publication_per_cohort_per_exposure(tmp_path):
    frame = pd.DataFrame([
        row(1, .9, 'Male', cohort_name='NHS II', Year=2021, Exposure='Coffee'),
        row(2, 1.8, 'Female', cohort_name='Nurses’ Health Study 2', Year=2019, Exposure='Coffee'),
        row(3, .7, 'Female', cohort_name='NHS II', Year=2018, Exposure='Tea'),
        row(4, 1.2, 'Female', cohort_name='NHS III', Year=2018, Exposure='Coffee'),
    ])
    women = filter_latest_cohort_frame(select_estimates(frame, 'female'), repo_root=tmp_path)
    assert women.PMID.tolist() == ['2', '3', '4']
    both = filter_latest_cohort_frame(select_estimates(frame, 'both'), repo_root=tmp_path)
    assert both.PMID.tolist() == ['1', '3', '4']
    assert not both.attrs['cohort_selection_audit']['excluded'][0]['date_order_uncertain']


def test_date_ties_and_missing_dates_have_one_auditable_winner(tmp_path):
    frame = pd.DataFrame([row(8, cohort_name='EPIC', Year=2018),
                          row(25, cohort_name='EPIC', Year=2018),
                          row(9, cohort_name='EPIC')])
    for rows in (frame, frame.iloc[::-1]):
        selected = filter_latest_cohort_frame(rows, repo_root=tmp_path)
        assert selected.PMID.tolist() == ['25']
        audit = selected.attrs['cohort_selection_audit']
        assert audit['unknown_date_rows'] == 1
        assert all(r['date_order_uncertain'] for r in audit['excluded'])


def test_registry_dates_and_multi_cohort_overlap(tmp_path):
    root = tmp_path / 'data'
    root.mkdir()
    (root / 'cohort_registry.json').write_text(json.dumps({'records': {
        '3': {'cohort_names': ['NHS', 'HPFS'], 'publication_date': '2020-04'},
        '1': {'cohort_names': ['NHS'], 'publication_date': '2020-11'},
        '2': {'cohort_names': ['HPFS'], 'publication_date': '2019'},
    }}))
    frame = pd.DataFrame([row(1), row(2), row(3)])
    selected = filter_latest_cohort_frame(frame, repo_root=tmp_path)
    assert selected.PMID.tolist() == ['1', '2']
    assert selected.attrs['cohort_selection_audit']['excluded'][0]['overlapping_cohort_ids'] == ['nhs 1']


def test_online_publication_date_breaks_print_issue_tie(tmp_path):
    frame = pd.DataFrame([
        row(20, cohort_name='Cohort X', publication_date='2025-11-01', epub_date='2025-06-14'),
        row(10, cohort_name='Cohort X', publication_date='2025-11-01', epub_date='2025-07-03'),
    ])
    selected = filter_latest_cohort_frame(frame, repo_root=tmp_path)
    assert selected.PMID.tolist() == ['10']
    excluded = selected.attrs['cohort_selection_audit']['excluded'][0]
    assert excluded['online_date_tiebreak'] == ['2025-06-14', '2025-07-03']
    assert not excluded['date_order_uncertain']


@pytest.mark.parametrize('effect, support, expected', [
    (1.04, 'In men, HR was 1.04 (95% CI 0.95–1.13); the corresponding estimate in women was 0.97.', 'male'),
    (.97, 'In men, HR was 1.04 (95% CI 0.95–1.13); the corresponding estimate in women was 0.97.', 'female'),
    (.92, 'Among women only, the adjusted RR was 0.92.', 'female'),
    (1.4, 'Participants (59% males) had HR 1.4.', 'unspecified'),
    (1.4, 'Adjusted for male sex. HR 1.4.', 'unspecified'),
    (1.4, 'In men, HR was 1.2. HR was 1.4.', 'unspecified'),
])
def test_estimate_support_requires_explicit_matching_sex_label(effect, support, expected):
    assert estimate_sex(row(1, effect, extraction_supporting_text={'effect_size': support})) == expected


def test_one_source_per_paper_while_respecting_requested_sex():
    frame = pd.DataFrame([
        row(1, .7, 'male', subexposure_source='Tea', subexposure_inherited=False,
            independent_population_id='main:Male'),
        row(1, 2, 'male', subexposure_source='Green tea', subexposure_inherited=True,
            independent_population_id='child:Male', comparison_type='highest versus lowest'),
        row(1, 1.3, 'female', subexposure_source='Black tea', subexposure_inherited=True,
            independent_population_id='sibling:Female'),
    ])
    assert select_estimates(frame)['Effect Size'].tolist() == [.7]
    assert select_estimates(frame, 'male')['Effect Size'].tolist() == [.7]
    assert select_estimates(frame, 'female')['Effect Size'].tolist() == [1.3]


def test_real_engine_applies_eligibility_before_preference_and_cohort_filter(monkeypatch):
    import analysis_settings_backend as backend
    import meta_analysis

    for name in ('_forest_plots', '_diagnostic_plots'):
        monkeypatch.setattr(backend, name, lambda *args: {})
    settings = backend.normalize_settings({'sex': 'female', 'keep_latest_cohort': False}, {})
    disease = 'Colorectal cancer'
    context = {'settings': settings, 'baseline': backend.resolve_baseline({}, disease, None, settings),
               'quality_filter': 'Moderate+', 'repository': 'metaGut', 'disease': disease, 'exposure': 'Tea'}
    rows = [
        row(890001, .9, 'Female', Year=2000),
        row(890002, 1.4, 'Both', Year=2001),
        row(890002, 1.3, 'Female', Year=2001, comparison_type='per cup'),
        row(890002, 1.2, 'Female', Year=2001, comparison_type='Q5 vs Q1'),
        row(890003, 2, 'Male', Year=2002),
        row(890004, 2.5, 'Female', Year=2003, **{'Upper CI': None}),
    ]
    frame = pd.DataFrame(rows)
    frame['cohort_name'] = 'Example cohort'
    frame['Quality Score'] = 'Good'
    frame['SE'] = .1
    frame['Effect ID'] = [f'id-{i}' for i in range(len(frame))]
    token = backend._ACTIVE.set(context)
    try:
        result = meta_analysis.perform_meta_analysis(frame, disease, 'Tea', generate_plots=False)
    finally:
        backend._ACTIVE.reset(token)
    assert result['canonical_rr']['pooled_es'] == pytest.approx(1.2)
    assert len(result['studies']) == len(frame)
    assert [r['Effect Size'] for r in result['studies'] if r['Settings Pooling Selected']] == [1.2]
    assert next(r for r in result['studies'] if r['PMID'] == '890003')['sex_ineligible']
    assert next(r for r in result['studies'] if r['PMID'] == '890001')['cohort_latest_excluded']


def test_both_uses_equal_populations_and_article_reference_risks_before_seer():
    import math
    frame = pd.DataFrame([
        row(1, .8, 'Female', baseline_incidence='10%', independent_population_id='C:Female',
            **{'Cache Row ID':'female', 'Sample Size': 750, 'Cases': 12}),
        row(1, 1.4, 'Male', baseline_incidence=.2, independent_population_id='C:Male',
            **{'Cache Row ID':'male', 'Sample Size': 250, 'Cases': 10}),
    ])
    original = frame.copy(deep=True)
    selected = select_estimates(frame, baselines={'male': .002, 'female': .01})
    assert len(selected) == 1
    result = selected.iloc[0]
    combined = result.sex_combination
    assert combined['method'] == 'baseline_weighted_rr'
    assert combined['baseline_source'] == 'article'
    assert combined['weights'] == pytest.approx({'male': 2/3, 'female': 1/3})
    assert result['Effect Size'] == pytest.approx(1.2)
    assert result['Sample Size'] == 1000 and result['Cases'] == 22
    # Each input has the same log-scale SE from its 95% CI.
    se = math.log(1.25 / .8) / 3.92
    expected = se * math.hypot(2/3 * 1.4, 1/3 * .8) / 1.2
    assert result['SE'] == pytest.approx(expected)
    assert result['Lower CI'] == pytest.approx(1.2 * math.exp(-1.96 * expected))
    assert result['Upper CI'] == pytest.approx(1.2 * math.exp(1.96 * expected))
    assert result['Gender'] == 'Both' and result['Effect Type'] == 'RR'
    assert result['cohort_selection_record_id'].startswith('combined-sex:')
    assert [r['Cache Row ID'] for r in combined['source_records']] == ['male', 'female']
    json.dumps(combined, allow_nan=False)
    pd.testing.assert_frame_equal(frame, original)


@pytest.mark.parametrize('provided, source, expected', [
    ({'male': .01, 'female': .03}, 'seer', .95),
    ({'male': .01, 'female': None}, 'unavailable', 1.1),
    ({'male': 0, 'female': 0}, 'unavailable', 1.1),
    (None, 'unavailable', 1.1),
])
def test_incomplete_article_pair_never_borrows_exposed_rates_or_one_seer_value(provided, source, expected):
    frame = pd.DataFrame([
        row(1, 1.4, 'Male', baseline_risk=.5, **{'Sample Size': 900, 'Cases': 200}),
        row(1, .8, 'Female', exposed_incidence=.03, treatment_risk=.02,
            **{'Sample Size': 900, 'Cases': 100, 'Conversion Baseline Risk': .06}),
    ])
    combined = select_estimates(frame, baselines=provided).iloc[0]
    assert combined.sex_combination['baseline_source'] == source
    assert combined['Effect Size'] == pytest.approx(expected)
    assert pd.isna(combined['Sample Size']) and pd.isna(combined['Cases'])


def test_both_converts_or_and_hr_using_correct_risk_for_each_sex():
    frame = pd.DataFrame([
        row(1, 2., 'Male', **{'Effect Type':'OR', 'Baseline Incidence Percent': 20}),
        row(1, 3., 'Female', **{'Effect Type':'HR', 'Baseline Incidence Percent': 10}),
    ])
    result = select_estimates(frame).iloc[0]
    expected = ((2 / 1.2) * .2 + (1 - .9 ** 3)) / .3
    assert result['Effect Size'] == pytest.approx(expected)
    assert result['Lower CI'] < expected < result['Upper CI']
    assert result.sex_combination['baseline_source'] == 'article'


@pytest.mark.parametrize('difference', [
    {'exposure_measurement_type':'human_biospecimen'},
    {'comparison_type':'per 5 g'},
    {'comparison_type':'Q3 vs Q1'},
    {'reported_outcome':'Rectal cancer'},
])
def test_no_synthetic_estimate_for_incompatible_strata(difference):
    fields = dict(exposure_measurement_type='dietary_intake', comparison_type='Q5 vs Q1',
                  reported_outcome='Colorectal cancer')
    frame = pd.DataFrame([row(1, 1.4, 'Male', **fields), row(1, .8, 'Female', **{**fields, **difference})],
                         index=[22,45])
    both = select_estimates(frame)
    assert both.empty
    assert both.attrs['incompatible_sex_pair_indices'] == [0,1]
    assert select_estimates(frame, 'female')['Effect Size'].tolist() == [.8]
    assert select_estimates(frame, 'male')['Effect Size'].tolist() == [1.4]


def test_selects_compatible_alternative_and_carries_both_cohort_identities(tmp_path):
    frame = pd.DataFrame([
        row(1, .8, 'Female', comparison_type='per 10 g', cohort_name='Cohort A', Year=2018),
        row(1, 2, 'Male', comparison_type='Q5 vs Q1', cohort_name='Cohort B', Year=2018),
        row(1, 1.1, 'Male', comparison_type='per 10 g', cohort_name='Cohort B', Year=2018),
        row(2, .7, 'Both', cohort_name='Cohort A', Year=2019),
    ])
    selected = select_estimates(frame)
    assert selected['Effect Size'].tolist() == pytest.approx([.95,.7])
    retained = filter_latest_cohort_frame(selected, repo_root=tmp_path)
    assert retained['PMID'].tolist() == ['2']
    assert retained.attrs['cohort_selection_audit']['excluded'][0]['cohort_ids'] == ['cohort a','cohort b']


@pytest.mark.parametrize('other_type, expected', [
    ('supplement', 1), ('dietary_intake', 0), ('total_intake', 0),
])
def test_website_intake_filter_does_not_create_incompatible_sex_combinations(other_type, expected):
    from scripts.dietary_only_policy import website_row
    records = [row(1, 1.3, 'Male', exposure_measurement_type='supplement'),
               row(1, .8, 'Female', exposure_measurement_type=other_type)]
    for source in (records, [website_row(r) for r in records]):
        assert len(select_estimates(pd.DataFrame(source))) == expected


def test_article_baseline_table_can_be_attached_to_one_row_but_exposed_rate_never_used():
    rows = [row(1, 1.4, 'Male', baseline_incidence_by_sex={'men': .02, 'women': .01}),
            row(1, .8, 'Female', baseline_risk=.12, baseline_group='exposed')]
    combined = select_estimates(pd.DataFrame(rows)).iloc[0]
    assert combined['Effect Size'] == pytest.approx(1.2)
    assert combined.sex_combination['baseline_risks'] == {'male': .02, 'female': .01}


def test_combination_sources_keep_uncertainty_and_identity_without_nan():
    frame = pd.DataFrame([
        row(1, .9, 'Female', combined_source_extraction={'ci_provenance': {'kind':'reported'}}),
        row(1, 1.8, 'Male', cohort_selection_record_id='men', ci_imputed=True, ci_source_p_value=.04),
    ])
    result = select_estimates(frame).iloc[0]
    first, second = result.sex_combination['source_records']
    assert first['cohort_selection_record_id'] == 'men'
    assert first['ci_imputed'] is True and first['ci_source_p_value'] == .04
    assert second['ci_source_p_value'] is None and second['ci_provenance']['kind'] == 'reported'
    json.dumps(result.sex_combination, allow_nan=False)
