"""Case thresholds apply to fresh estimates in cached and interactive requests."""
import copy
import json
import types

import pandas as pd
import pytest
from flask import Flask, jsonify, request

import analysis_settings_backend as backend


@pytest.fixture
def case_client(tmp_path, monkeypatch):
    rows = [{'Study': f'Study {index}', 'PMID': str(index), 'Effect Type': 'RR',
             'Effect Size': 1.2, 'Lower CI': 1, 'Upper CI': 1.4, 'Quality Score': 'Good',
             'Sample Size': 1000, 'Cases': cases, 'Estimated Cases': 999}
            for index, cases in enumerate([0, 1, 49, 50, 51, None])]
    saved = copy.deepcopy(rows)
    seen = []
    catalog = {'defaults': {'sex': 'female', 'race': 'all'},
               'diseases': [{'id': 'test', 'label': 'Test disease'}],
               'records': [{'disease': 'test', 'sex': sex, 'race': race, 'age': age, 'years': years,
                            'risk_percent': percent, 'source': 'fixture'}
                           for sex, race, age, years, percent in [
                               ('female', 'all', 60, 10, 3), ('male', 'all', 60, 10, 6),
                               ('female', 'asian', 60, 10, 7), ('female', 'all', 65, 10, 8),
                               ('female', 'all', 60, 15, 9)]]}
    (tmp_path / 'static').mkdir()
    (tmp_path / 'static/seer-baseline.json').write_text(json.dumps(catalog))

    def pool(frame, disease, exposure, **kwargs):
        seen.append(frame.to_dict('records'))
        backend.capture_pooling_rows(frame)
        return {'studies': kwargs['df_all'].to_dict('records'), 'headline': None}

    namespace = {'perform_meta_analysis': pool}
    backend.configure_meta_analysis(namespace)
    module = types.SimpleNamespace(**namespace)
    app = Flask(__name__)

    @app.post('/analyze')
    @app.post('/chatgpt/analyze')
    def analyze():
        return jsonify(studies=copy.deepcopy(rows), headline=None)

    @app.post('/reanalyze')
    @app.post('/chatgpt/reanalyze')
    def reanalyze():
        frame = pd.DataFrame(request.get_json()['studies'])
        return jsonify(module.perform_meta_analysis(frame, 'Test disease', 'Test exposure', df_all=frame))

    monkeypatch.setattr(backend, '_forest_plots', lambda *args: {})
    monkeypatch.setattr(backend, '_diagnostic_plots', lambda *args: {})
    backend.install_app(app, module, str(tmp_path / 'app.py'))
    yield app.test_client(), rows, seen
    assert rows == saved
    assert not backend.settings_active()


@pytest.mark.parametrize('route', ['/analyze', '/reanalyze', '/chatgpt/analyze', '/chatgpt/reanalyze'])
def test_default_zero_and_positive_cutoff(case_client, route):
    client, rows, seen = case_client
    data = {'disease': 'Test disease', 'studies': rows}
    response = client.post(route, json=data)
    assert response.status_code == 200
    assert response.get_json()['min_cases'] == 0
    assert len(seen[-1]) == 6
    data['min_cases'] = 50
    response = client.post(route, json=data)
    assert [row['Cases'] for row in seen[-1]] == [50, 51]
    assert response.get_json()['studies'][-1]['Estimated Cases'] == 30
    data['analysis_settings'] = {'baseline_source': 'manual', 'manual_risk_percent': 10}
    response = client.post(route, json=data)
    assert len(seen[-1]) == 3
    assert response.get_json()['studies'][-1]['Estimated Cases'] == 100
    data['min_cases'] = 1001
    response = client.post(route, json=data)
    assert response.status_code == 200
    assert seen[-1] == []
    assert response.get_json()['headline'] is None


@pytest.mark.parametrize('settings,expected', [({}, 30), ({'sex': 'male'}, 60),
    ({'race': 'asian'}, 70), ({'age': 65}, 80), ({'years': 15}, 90), ({'race': 'unknown'}, None)])
def test_population_changes_update_case_estimates(case_client, settings, expected):
    client, _, seen = case_client
    response = client.post('/analyze', json={'disease': 'Test disease', 'analysis_settings': settings})
    assert response.status_code == 200
    assert response.get_json()['studies'][-1]['Estimated Cases'] == expected
    assert len(seen[-1]) == 6


@pytest.mark.parametrize('value', [-1, .5, True, 'invalid'])
def test_invalid_cutoff_is_rejected(case_client, value):
    client, _, seen = case_client
    assert client.post('/analyze', json={'min_cases': value}).status_code == 400
    assert seen == []
