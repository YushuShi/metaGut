"""IBD parent and child results stay isolated from existing saved campaigns."""
import hashlib
import json
from pathlib import Path

import pytest

import app as web
from nonmalignant_disease_config import IBD_DISEASES, NEW_DISEASES


@pytest.fixture
def campaign_roots(tmp_path, monkeypatch):
    old, ibd, cancer = (tmp_path / name for name in ('old', 'ibd', 'cancer'))
    monkeypatch.setattr(web, 'NONMALIGNANT_RESULTS_DIR', str(old))
    monkeypatch.setattr(web, 'IBD_RESULTS_DIR', str(ibd))
    monkeypatch.setattr(web, 'PLOT_DIR', str(cancer))
    monkeypatch.setattr(web, 'CACHE_DIR', str(tmp_path / 'cache'))
    for root, diseases in ((old, NEW_DISEASES), (ibd, IBD_DISEASES)):
        for mode in ('yes', 'no'):
            target = root / 'subexposure_views' / mode / 'Plot'
            target.mkdir(parents=True)
            scopes = {web.summary_scope_key(disease): {'disease': disease}
                      for disease in diseases}
            (target / 'summary_manifest.json').write_text(json.dumps({'scopes': scopes}))
    cancer.mkdir()
    (cancer / 'summary_manifest.json').write_text(json.dumps({
        'scopes': {'colorectal_cancer': {'disease': 'Colorectal cancer'}}}))
    return old, ibd, cancer


@pytest.mark.parametrize('disease', IBD_DISEASES)
@pytest.mark.parametrize('mode', ('yes', 'no'))
def test_ibd_parent_and_children_use_their_own_campaign(campaign_roots, disease, mode):
    old, ibd, cancer = campaign_roots
    with web.app.test_request_context('/summary?include_subexposures=' + mode):
        path = Path(web.get_cache_path(disease, 'Coffee', 'Incidence', True))
        assert path.is_relative_to(ibd)
        assert not path.is_relative_to(old)
        assert web.summary_plot_root(web.summary_scope_key(disease)) == str(
            ibd / 'subexposure_views' / mode / 'Plot')
        assert web.summary_plot_root(web.summary_scope_key(NEW_DISEASES[0])) == str(
            old / 'subexposure_views' / mode / 'Plot')
        scopes = web.load_summary_manifest()['scopes']
        for scope in (*IBD_DISEASES, *NEW_DISEASES):
            assert scopes[web.summary_scope_key(scope)]['disease'] == scope
        assert scopes['colorectal_cancer']['disease'] == 'Colorectal cancer'


def test_ibd_manifest_cannot_override_other_campaigns(campaign_roots):
    old, ibd, cancer = campaign_roots
    target = ibd / 'subexposure_views' / 'yes' / 'Plot' / 'summary_manifest.json'
    data = json.loads(target.read_text())
    data['scopes']['colorectal_cancer'] = {'disease': 'wrong'}
    data['scopes'][web.summary_scope_key(NEW_DISEASES[0])] = {'disease': 'wrong'}
    target.write_text(json.dumps(data))
    with web.app.test_request_context('/summary'):
        scopes = web.load_summary_manifest()['scopes']
        assert scopes['colorectal_cancer']['disease'] == 'Colorectal cancer'
        assert scopes[web.summary_scope_key(NEW_DISEASES[0])]['disease'] == NEW_DISEASES[0]


def test_interim_pins_and_integrity_are_independent_between_campaigns(campaign_roots):
    old, ibd, cancer = campaign_roots
    view = ibd / 'interim_views' / 'verified-001'
    view.mkdir(parents=True)
    coverage = {'incomplete': True, 'original_contexts': 5,
                'retained_contexts': 4, 'deferred_contexts': 1}
    manifest = {'schema_version': 1, 'campaign': 'ibd_extension_2026-10-24',
                'view_path': 'interim_views/verified-001',
                'publication_status': 'interim_screening_incomplete',
                'screening_coverage': coverage}
    data = json.dumps(manifest).encode()
    (view / 'interim_manifest.json').write_bytes(data)
    pointer = {**manifest, 'manifest_sha256': hashlib.sha256(data).hexdigest()}
    pointer_path = ibd / 'active_interim_view.json'
    pointer_path.write_text(json.dumps(pointer))
    with web.app.test_request_context('/summary'):
        assert web.nonmalignant_result_root(NEW_DISEASES[0]) == str(old)
        assert web.nonmalignant_result_root(IBD_DISEASES[0]) == str(view)
        pointer_path.write_text('[]')
        assert web.nonmalignant_result_root(IBD_DISEASES[1]) == str(view)
    with web.app.test_request_context('/summary'):
        with pytest.raises(web.InvalidInterimView):
            web.nonmalignant_result_root(IBD_DISEASES[0])
        assert web.nonmalignant_result_root(NEW_DISEASES[0]) == str(old)
        assert 'colorectal_cancer' in web.load_summary_manifest()['scopes']


def test_ibd_hierarchy_is_available_through_existing_config_endpoint(campaign_roots):
    response = web.app.test_client().get('/api/disease-scopes')
    assert response.status_code == 200
    parent = next(scope for scope in response.get_json()['scopes']
                  if scope['value'] == IBD_DISEASES[0])
    assert [child['value'] for child in parent['children']] == list(IBD_DISEASES[1:])


@pytest.mark.parametrize('disease', IBD_DISEASES)
def test_analyze_reads_matching_ibd_scope_without_mutating_saved_evidence(
        campaign_roots, disease, monkeypatch, tmp_path):
    old, ibd, cancer = campaign_roots
    monkeypatch.setattr(web, 'LOG_FILE', str(tmp_path / 'runtime.log'))
    monkeypatch.setattr(web.meta_analysis, 'get_canonical_name', lambda exposure: 'Coffee')
    with web.app.test_request_context('/analyze'):
        cache = Path(web.get_cache_path(disease, 'Coffee', 'Incidence', True))
    cache.parent.mkdir(parents=True, exist_ok=True)
    payload = {'success': True, 'canonical_track': 'combined', 'disease': disease,
               'exposure': 'Coffee', 'headline': None, 'studies': [
                   {'PMID': '12345', 'Study': 'Example', 'Quality Score': 'Good',
                    'Effect Type': 'RR', 'Effect Size': 0.8, 'Lower CI': 0.6,
                    'Upper CI': 1.0, 'SE': 0.1, 'Sample Size': 1000, 'Cases': 100,
                    'Design': 'Prospective cohort', 'final_status': 'include'}]}
    cache.write_text(json.dumps(payload))
    wrong = old / 'Cached_results' / 'coffee' / cache.name
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_text(json.dumps({**payload, 'studies': [{'PMID': '99999'}]}))
    hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (cache, wrong)}
    response = web.app.test_client().post('/analyze', json={
        'disease': disease, 'exposure': 'Coffee', 'exclude_meta': True})
    assert response.status_code == 200
    assert [row['PMID'] for row in response.get_json()['studies']] == ['12345']
    for path, before in hashes.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == before
