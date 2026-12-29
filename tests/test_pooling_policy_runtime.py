"""Regression checks for saved evidence, reanalysis, and offline summaries."""
import json
from pathlib import Path

import pandas as pd
import pytest

import analysis_settings_backend as settings
import app as web
import meta_analysis
from scripts import build_summary_plots, subexposure_policy as hierarchy


def row(pmid, value, sex='Both', **extra):
    return {'Study': f'Example {pmid}', 'PMID': str(pmid), 'Gender': sex,
            'Effect Size': value, 'Lower CI': .85 * value, 'Upper CI': 1.15 * value,
            'Effect Type': 'RR', 'Quality Score': 'Good', 'Design': 'cohort',
            'Year': 2020, 'SE': .1, 'exposure_measurement_type': 'dietary_intake', **extra}


def cache(tmp_path, monkeypatch, rows):
    params = dict(disease='Colorectal cancer', exposure='Tea', exclude_meta=True)
    path = tmp_path/'cache.json'
    path.write_text(json.dumps(dict(**params, canonical_track='combined', studies=rows)))
    monkeypatch.setattr(web, 'get_cache_path', lambda *args, **kwargs: str(path))
    monkeypatch.setattr(web, 'CACHE_DIR', str(tmp_path))
    monkeypatch.setattr(web, 'adapt_trusted_source_rows', lambda rows, *args: rows)
    monkeypatch.setattr(settings, '_forest_plots', lambda *args: {})
    monkeypatch.setattr(settings, '_diagnostic_plots', lambda *args: {})
    return params, path


@pytest.mark.parametrize('sex,expected', [('both', 1.2), ('male', 1.4), ('female', .9)])
def test_analysis_and_reanalysis_select_one_matched_estimate(tmp_path, monkeypatch, sex, expected):
    alternatives = dict(subexposure_pooling_selected=False,
                        subexposure_pooling_reason=hierarchy.OVERLAP_REASON)
    rows = [row(88110001, 1.2), row(88110001, 1.4, 'Male', **alternatives),
            row(88110001, 1.8, 'Female', comparison_type='per unit', **alternatives),
            row(88110001, .9, 'Female', comparison_type='Q5 vs Q1',
                adjusted_model='fully adjusted', **alternatives),
            row(88110001, 2.6, 'Female', comparison_type='Q5 vs Q1',
                adjusted_model='age-adjusted', **alternatives)]
    params, path = cache(tmp_path, monkeypatch, rows)
    original = path.read_bytes()
    params.update(analysis_settings={'sex': sex, 'keep_latest_cohort': False})
    client = web.app.test_client()
    for route in ('/analyze', '/reanalyze'):
        response = client.post(route, json=params)
        assert response.status_code == 200
        data = response.get_json()
        assert not data.get('error')
        assert data['canonical_rr']['pooled_es'] == pytest.approx(expected)
        assert len(data['forest_annotations']) == 2
        assert data['forest_annotations'][0]['estimate'] == pytest.approx(expected)
        assert data['analysis_settings']['keep_latest_cohort'] is True
        assert [r['Effect Size'] for r in data['studies'] if r['Settings Pooling Selected']] == [expected]
        if route == '/analyze':
            assert len(data['studies']) == len(rows)
            params['studies'] = data['studies']
            for study in params['studies']:
                study['Gender'] = 'Both'  # untrusted client cannot reassign a stratum
    assert path.read_bytes() == original


def test_no_match_does_not_reuse_an_old_headline(tmp_path, monkeypatch):
    params, path = cache(tmp_path, monkeypatch, [row(99110001, .8, 'Male')])
    params['analysis_settings'] = {'sex': 'female'}
    data = web.app.test_client().post('/analyze', json=params).get_json()
    assert data['headline'] is None
    assert data['studies'][0]['sex_ineligible']
    assert data['forest_annotations'] == []


def test_offline_seer_age_60_for_ten_years_only_for_exact_matches(tmp_path, monkeypatch):
    params, path = cache(tmp_path, monkeypatch, [
        row(99110002, 2., **{'Effect Type': 'OR', 'Estimated Cases': 390, 'Sample Size': 10000}),
        row(99110003, 1.1, **{'Cases': 10}),
    ])
    disease = params['disease']
    baseline = settings.default_seer_baseline(disease)
    assert (baseline['age'], baseline['years'], baseline['sex']) == (60, 10, 'both')
    assert baseline['p0'] == pytest.approx(.00921)
    assert meta_analysis.convert_effect_to_rr(2., 'OR', disease) == pytest.approx(2 / 1.00921)
    assert not settings.default_seer_baseline('Stomach adenocarcinoma')['available']
    live = web.app.test_client().post('/analyze', json=params).get_json()
    offline = build_summary_plots.summarize_cache(path, disease, 'Tea', False)
    assert offline['Pooled RR'] == pytest.approx(live['canonical_rr']['pooled_es'])
    assert offline['total N'] is None
    assert offline['total Cases'] == 102
    assert live['studies'][0]['Estimated Cases'] == 92


def test_priority_uses_eligible_highest_contrast_and_then_adjustment():
    rows = [
        row(99110004, 3.1, comparison_type='Per 10 g', adjusted_model='fully adjusted'),
        row(99110004, 2., comparison_type='Q4 vs Q1', adjusted_model='fully adjusted'),
        row(99110004, .8, comparison_type='Q5 vs Q1', adjusted_model='crude'),
        row(99110004, 1.1, comparison_type='Q5 vs Q1', adjusted_model='fully adjusted'),
        row(99110004, 5., comparison_type='highest vs lowest', manual_poolable=False),
    ]
    selected = hierarchy.pooling_rows(hierarchy.project_rows({'Tea': rows}, 'Tea', {}))
    assert [r['Effect Size'] for r in selected] == [1.1]
    result = meta_analysis.perform_meta_analysis(pd.DataFrame(rows), 'Colorectal cancer',
        'Tea', generate_plots=False, return_pooling_rows=True)
    assert [r['Effect Size'] for r in result['pooling_rows']] == [1.1]


@pytest.mark.parametrize('source', ['article', 'seer', 'mean'])
def test_sex_standardization_and_reanalysis_count_one_effect(tmp_path, monkeypatch, source):
    rows = [row(99110005, 2., 'Male'), row(99110005, .8, 'Female')]
    if source == 'article':
        rows[0]['baseline_risk'], rows[1]['baseline_risk'] = .06, .02
        expected = 1.7
    elif source == 'seer':
        catalog = settings.seer_catalog(Path(web.BASE_DIR))
        base = settings.normalize_settings({}, catalog)
        m, f = [settings.resolve_baseline(catalog, 'Colorectal cancer', None, dict(base, sex=s))['p0']
                for s in ('male', 'female')]
        expected = (m * 2. + f * .8) / (m + f)
    else:
        rows[0]['baseline_risk'] = .06
        expected = 1.4
    params, path = cache(tmp_path, monkeypatch, rows)
    if source == 'mean':
        params['disease'] = 'Stomach adenocarcinoma'
        data = json.loads(path.read_text())
        data.update(params)
        path.write_text(json.dumps(data))
    client = web.app.test_client()
    for route in ('/analyze', '/reanalyze'):
        response = client.post(route, json=params)
        assert response.status_code == 200
        data = response.get_json()
        assert data['canonical_rr']['pooled_es'] == pytest.approx(expected)
        assert data['pooled_study_count'] == 1
        assert len(data['sex_combinations']) == 1
        combo = data['sex_combinations'][0]
        assert combo['baseline_source'] == ('unavailable' if source == 'mean' else source)
        assert len(data['forest_annotations']) == 2
        assert data['forest_annotations'][0]['estimate'] == pytest.approx(expected)
        assert [r['Effect Size'] for r in data['studies']] == [2., .8]
        assert all(r['Settings Pooling Selected'] for r in data['studies'])
        assert all(r['sex_combination']['combined_rr'] == pytest.approx(expected) for r in data['studies'])
        assert {r['Cache Row ID'] for r in combo['source_records']} == {r['Cache Row ID'] for r in data['studies']}
        params['studies'] = data['studies']
    offline = build_summary_plots.summarize_cache(path, params['disease'], 'Tea', False)
    assert offline['Pooled RR'] == pytest.approx(expected)
    assert offline['number studies'] == 1


def test_cohort_exclusion_applies_to_both_sources_of_derived_estimate(tmp_path, monkeypatch):
    rows = [row(99110005, 2., 'Male', cohort_name='Example Study'),
            row(99110005, .8, 'Female', cohort_name='Example Study'),
            row(99110006, 1.1, cohort_name='Example Study', Year=2022)]
    params, _ = cache(tmp_path, monkeypatch, rows)
    data = web.app.test_client().post('/analyze', json=params).get_json()
    assert data['canonical_rr']['pooled_es'] == pytest.approx(1.1)
    assert [r['cohort_latest_excluded'] for r in data['studies']] == [True, True, False]
    assert data['sex_combinations'] == []


def test_same_numbers_do_not_mix_display_only_and_pooled_records(tmp_path, monkeypatch):
    rows = [row(99110009, 1.1, subexposure_pooling_selected=False),
            row(99110009, 1.1, subexposure_pooling_selected=True)]
    params, _ = cache(tmp_path, monkeypatch, rows)
    data = web.app.test_client().post('/analyze', json=params).get_json()
    assert [s['Settings Pooling Selected'] for s in data['studies']] == [False, True]
    assert len(data['forest_annotations']) == 2


def test_validate_n_and_quality_before_electing_winner(tmp_path, monkeypatch):
    rows = [row(99110011, 3., **{'Sample Size': 'invalid', 'comparison_type': 'highest vs lowest'}),
            row(99110011, .9, **{'Quality Score': 'Moderate', 'comparison_type': 'Q5 vs Q1'}),
            row(99110011, 1.3, **{'Sample Size': None})]
    params, path = cache(tmp_path, monkeypatch, rows)
    data = web.app.test_client().post('/analyze', json=dict(params, quality_filter='Good')).get_json()
    assert data['canonical_rr']['pooled_es'] == pytest.approx(1.3)
    assert build_summary_plots.summarize_cache(path, params['disease'], 'Tea', False)['Pooled RR'] == pytest.approx(.9)


def test_verified_ci_round_trip_without_a_denominator(tmp_path, monkeypatch):
    provenance = dict(exact=True, two_sided=True, same_estimate=True, same_model=True,
                      same_stratum=True, test='Wald')
    studies = [row(99110007, 1.2, **{'Lower CI': None, 'Upper CI': None, 'P Value': .05,
                                     'p_value_provenance': provenance})]
    params, path = cache(tmp_path, monkeypatch, studies)
    client = web.app.test_client()
    for route in ('/analyze', '/reanalyze'):
        data = client.post(route, json=params).get_json()
        assert data['canonical_rr']['pooled_es'] == pytest.approx(1.2)
        study, = data['studies']
        assert study['ci_imputed'] and study['ci_source_p_value'] == .05
        assert study['Lower CI'] == pytest.approx(1)
        assert study['Upper CI'] == pytest.approx(1.44)
        params['studies'] = [study]
    assert build_summary_plots.summarize_cache(path, params['disease'], 'Tea', False)['Pooled RR'] == pytest.approx(1.2)


def test_offline_rebuild_counts_only_eligible_cohort_winners(tmp_path):
    from scripts import subexposure_views as views
    provenance = dict(exact=True, two_sided=True, same_estimate=True, same_model=True,
                      same_stratum=True, test='Wald')
    rows = [row(99110031, .8, Year=2019, cohort_name='Example Study'),
            row(99110032, 1.2, Year=2020, cohort_name='Example Study',
                **{'Lower CI': None, 'Upper CI': None, 'P Value': .05, 'p_value_provenance': provenance}),
            row(99110033, 3., Year=2021, cohort_name='Example Study',
                **{'Lower CI': None, 'Upper CI': None, 'P Value': .05})]
    projected = hierarchy.project_rows({'Tea': rows}, 'Tea', {})
    assert [r['PMID'] for r in hierarchy.pooling_rows(projected)] == ['99110031', '99110032']
    result = views.calculate(projected, 'Colorectal cancer', 'Tea', 'yes', tmp_path)
    assert result['pooled_study_count'] == 1
    assert result['headline']['pooled_es'] == pytest.approx(1.2)
    assert rows[1]['Lower CI'] is None
