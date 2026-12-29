"""Regression checks for the December 28 review and its sealed source records."""
import json
from collections import Counter

import pandas as pd
import pytest

from estimate_selection import select_estimates
from scripts import chatgpt_review as release
from scripts import fair_quality_selection as quality
from scripts.r3_december import materialize as website


@pytest.fixture(scope='module')
def records():
    data = release.records()
    return {item['review_id']:data[item['context_id']] for item in release.choices()}


def test_only_named_comparisons(records):
    assert len(records) == 56
    pmids = {r['pmid'] for r in records.values()}
    assert len(pmids) == 47
    assert pmids.isdisjoint({'23864539','32285447','34271937'})
    assert not {'C0202','C0204','C1629'} & records.keys()
    assert Counter(x['domain'] for x in release.choices()) == dict(cancer=38,nonmalignant=17,ibd=1)


def test_astra_overrides_including_old_exclusions(records):
    male, female = website.website_rows(records['C1093'])
    for row, sex, point, bounds in [(male,'Male',4.38,[1.75,10.97]), (female,'Female',1.92,[1.13,3.26])]:
        assert (row['Gender'],row['Effect Size']) == (sex,point)
        assert row['combined_source_extraction']['reported_interval_90'] == bounds
        assert row['Lower CI'] is None and row['Upper CI'] is None
        assert not row['policy_poolable']
    assert website.website_row(records['C2299'])['Effect Size'] is None
    assert records['C0533']['extraction']['effect_size'] == 2.23
    assert records['C0533']['extraction']['total_n'] is None
    for key, point in [('C1258',.72), ('C1259',.57), ('C1105',1.31), ('N06562103ced2',1.619)]:
        row = website.website_row(records[key])
        assert row['Effect Size'] == point
        assert row['scientific_hold'] and not row['policy_poolable']
    for key in ('C1168','C1169','C2218'):
        row = website.website_row(records[key])
        assert not row['Lower CI'] and not row['Upper CI'] and not row['policy_poolable']


def test_separate_sex_results_and_same_population(records):
    frame = pd.DataFrame(website.website_rows(records['C2264']))
    assert select_estimates(frame,'both').empty
    assert list(select_estimates(frame,'male')['Effect Size']) == [0.76]
    assert list(select_estimates(frame,'female')['Effect Size']) == [0.77]
    assert len(website.website_rows(records['C1660'])) == 1
    assert records['C1660']['extraction']['effect_size'] == 0.52
    assert records['C1660']['additional_extractions'][0]['effect_size'] == 0.32


def test_fair_opt_in_cannot_release_an_independent_hold(records):
    for key in ('C1105','N7514b8d7b4c1','R31806','R24416'):
        row = website.website_row(records[key])
        annotated, = quality.adapt_trusted_source_rows([row],release.ROOT)
        assert quality.eligible_for_user_selection(annotated) == (key == 'R24416')
        prepared, = quality.prepare_quality_opt_in_rows([annotated], 'Fair+', allow_fair_quality=True)
        assert bool(prepared.get('fair_quality_opted_in')) == (key == 'R24416')


def test_all_saved_records_and_projections():
    assert release.verify() == json.loads((release.DEST/'application.json').read_text())


def test_deselecting_a_stratum_does_not_establish_a_population_estimate(monkeypatch, tmp_path):
    import app as web
    import analysis_settings_backend as settings

    monkeypatch.setattr(web, 'USAGE_FILE', str(tmp_path / 'usage.json'))
    monkeypatch.setattr(web, 'LOG_FILE', str(tmp_path / 'web.log'))
    for name in ('_forest_plots', '_diagnostic_plots'):
        monkeypatch.setattr(settings, name, lambda *args, **kwargs: {})
    client = web.app.test_client()
    data = dict(disease='Stomach cancer', exposure='Tea', outcome='Incidence',
                exclude_meta=True, include_subexposures='yes')
    result = client.post('/analyze', json=data).get_json()
    pair = [row for row in result['studies'] if str(row['PMID']) == '8640692']
    assert len(pair) == 2
    for row in pair:
        for sex in ('both', 'male', 'female'):
            selected = dict(data, studies=[row], analysis_settings={'sex':sex})
            response = client.post('/reanalyze', json=selected)
            assert response.status_code == 200
            study, = response.get_json()['studies']
            assert study['Settings Pooling Selected'] == (sex == row['Gender'].lower())
