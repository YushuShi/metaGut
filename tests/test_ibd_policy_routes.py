"""Completed IBD policy views keep review CSVs in the folder only."""
import builtins
import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

import app as web
from nonmalignant_disease_config import IBD_DISEASES, NEW_DISEASES


def sha(value):
    return hashlib.sha256(value).hexdigest()


@pytest.fixture
def policy_release(tmp_path, monkeypatch, request):
    r3 = getattr(request, "param", False)
    root, old, historical = (tmp_path / name for name in ('ibd', 'old', 'historical'))
    root.mkdir(); old.mkdir(); historical.mkdir()
    monkeypatch.setattr(web, 'IBD_RESULTS_DIR', str(root))
    monkeypatch.setattr(web, 'NONMALIGNANT_RESULTS_DIR', str(old))
    monkeypatch.setattr(web, 'CACHE_DIR', str(tmp_path / 'cache'))
    monkeypatch.setattr(web, 'PLOT_DIR', str(historical))
    monkeypatch.setattr(web, 'SUBEXPOSURE_ROOT', str(tmp_path / 'subexposure'))
    monkeypatch.setattr(web, 'LOG_FILE', str(tmp_path / 'runtime.log'))
    monkeypatch.setattr(web.meta_analysis, 'get_canonical_name', lambda exposure: 'Coffee')
    relative = 'policy_views/r3_2026-12-21' if r3 else 'policy_views/source_skips_2026-10-25'
    view = root / relative
    (view / 'review').mkdir(parents=True)
    csv = b'context_id,resolution,human_review_required\r\n123|Coffee|CD,user_source_policy,false\r\n'
    (view / 'review/discrepancies.csv').write_bytes(csv)
    (view / 'review/skipped_articles.csv').write_bytes(b'pmid,reason\r\n123,Full text unavailable\r\n')
    disease = IBD_DISEASES[1]
    filename = web.summary_scope_key(disease) + '_incidence_true_core.json'
    payload = {'success': True, 'canonical_track': 'combined', 'disease': disease, 'exposure': 'Coffee',
               'headline': None, 'studies': []}
    for mode in ('yes', 'no'):
        target = view / 'subexposure_views' / mode / 'Cached_results/coffee' / filename
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(payload))
        # Old scopes must not be resurrected when the policy generation omits them.
        original = root / 'subexposure_views' / mode / 'Cached_results/coffee'
        original.mkdir(parents=True)
        for scope in IBD_DISEASES:
            (original / (web.summary_scope_key(scope) + '_incidence_true_core.json')).write_text(
                json.dumps({**payload, 'disease': scope, 'studies': [{'PMID': '999'}]}))
    manifest = {'schema_version': 1, 'campaign': 'ibd_extension_2026-10-24', 'view_path': relative,
                'publication_status': 'complete', 'policy_id': 'full-text-unavailable-skip-2026-10-25-v1',
                'source_packet_sha256': 'a' * 64, 'excluded_pmids': [str(i) for i in range(1, 14)],
                'files': {str(path.relative_to(view)): sha(path.read_bytes())
                          for path in view.rglob('*') if path.is_file()}}
    if r3:
        manifest.update(policy_id='full-text-unavailable-skip-2026-12-21-v2', excluded_pmids=['37160856'])
    pointer = {key: manifest[key] for key in ('schema_version', 'campaign', 'view_path')}

    def seal():
        raw = json.dumps(manifest).encode()
        (view / 'policy_manifest.json').write_bytes(raw)
        pointer['manifest_sha256'] = sha(raw)
        (root / 'active_policy_view.json').write_text(json.dumps(pointer))

    seal()
    return root, old, view, manifest, pointer, seal, csv


def test_completed_policy_pins_root_over_interim_and_has_no_incomplete_coverage(policy_release):
    root, old, view, manifest, pointer, seal, csv = policy_release
    (root / 'active_interim_view.json').write_text('[]')
    with web.app.test_request_context('/summary'):
        for disease in IBD_DISEASES:
            assert web.nonmalignant_result_root(disease) == str(view)
            assert web.nonmalignant_screening_coverage(disease) is None
        assert web.nonmalignant_result_root(NEW_DISEASES[0]) == str(old)
        (root / 'active_policy_view.json').write_text('[]')
        assert web.nonmalignant_result_root(IBD_DISEASES[1]) == str(view)
    with web.app.test_request_context('/summary'):
        with pytest.raises(web.InvalidInterimView):
            web.nonmalignant_result_root(IBD_DISEASES[0])


@pytest.mark.parametrize('disease', IBD_DISEASES)
@pytest.mark.parametrize('kind', ('review-discrepancies', 'skipped-articles'))
def test_review_csvs_are_not_served_by_the_ui(policy_release, disease, kind):
    root, old, view, manifest, pointer, seal, csv = policy_release
    response = web.app.test_client().get(f'/summary/{kind}/{web.summary_scope_key(disease)}.csv')
    assert response.status_code == 404
    assert (view / 'review/discrepancies.csv').read_bytes() == csv
    assert (view / 'review/skipped_articles.csv').is_file()
    response.close()


@pytest.mark.parametrize('canonical', (True, False))
def test_review_directory_migration_preserves_exact_hash_bound_paths(policy_release, monkeypatch, canonical):
    root, old, view, manifest, pointer, seal, csv = policy_release
    monkeypatch.setattr(web, 'BASE_DIR', str(root.parent))
    source = view/'review'
    relative = source.relative_to(root.parent)
    target = root.parent/('manualReview' if canonical else 'unrelated')/relative
    target.parent.mkdir(parents=True)
    source.rename(target)
    source.symlink_to(os.path.relpath(target, source.parent), target_is_directory=True)
    with web.app.test_request_context('/summary'):
        if canonical:
            selected = web.active_nonmalignant_view(IBD_DISEASES[1])
            assert selected['kind'] == 'policy'
            assert web._verified_policy_artifact(selected, 'review/discrepancies.csv', required=True) == str(source/'discrepancies.csv')
            assert (source/'discrepancies.csv').read_bytes() == csv
        else:
            with pytest.raises(web.InvalidInterimView):
                web.active_nonmalignant_view(IBD_DISEASES[1])


def test_summary_does_not_show_review_csvs(policy_release):
    response = web.app.test_client().get('/summary', query_string={'disease': IBD_DISEASES[1]})
    assert response.status_code == 200
    assert b'Download IBD review audit (CSV)' not in response.data
    assert b'/summary/review-discrepancies/' not in response.data
    assert b'Screening incomplete' not in response.data
    old = web.app.test_client().get('/summary', query_string={'disease': NEW_DISEASES[0]})
    assert b'Download IBD review audit (CSV)' not in old.data


@pytest.mark.parametrize('damage', ('pointer_hash', 'pointer_shape', 'pointer_path', 'campaign',
                                   'manifest_shape', 'manifest_status', 'manifest_files', 'manifest_pmids',
                                   'csv_missing', 'csv_tamper', 'file_traversal'))
def test_damaged_policy_fails_closed_for_ibd_and_keeps_other_campaigns_available(policy_release, damage):
    root, old, view, manifest, pointer, seal, csv = policy_release
    if damage == 'pointer_hash': pointer['manifest_sha256'] = '0' * 64
    elif damage == 'pointer_path': pointer['view_path'] = '../old'
    elif damage == 'campaign': pointer['campaign'] = 'unrelated'
    elif damage == 'manifest_status': manifest['publication_status'] = 'interim_screening_incomplete'; seal()
    elif damage == 'manifest_files': manifest['files'].pop('review/discrepancies.csv'); seal()
    elif damage == 'manifest_pmids': manifest['excluded_pmids'].pop(); seal()
    elif damage == 'file_traversal': manifest['files']['../outside.csv'] = 'a' * 64; seal()
    elif damage == 'csv_missing': (view / 'review/discrepancies.csv').unlink()
    elif damage == 'csv_tamper': (view / 'review/discrepancies.csv').write_bytes(b'altered')
    elif damage == 'manifest_shape':
        (view / 'policy_manifest.json').write_bytes(b'[]'); pointer['manifest_sha256'] = sha(b'[]')
    if damage == 'pointer_shape':
        (root / 'active_policy_view.json').write_text('[]')
    else:
        (root / 'active_policy_view.json').write_text(json.dumps(pointer))
    client = web.app.test_client()
    assert client.post('/analyze', json={'disease': IBD_DISEASES[1], 'exposure': 'Coffee'}).status_code == 503
    assert client.get('/summary', query_string={'disease': IBD_DISEASES[1]}).status_code == 503
    assert client.get('/summary', query_string={'disease': NEW_DISEASES[0]}).status_code == 200


@pytest.mark.parametrize('scope', ('colorectal_cancer', 'gastric_cancer', 'unknown', '../review/discrepancies'))
def test_csv_route_accepts_only_fixed_ibd_scope_keys(policy_release, scope):
    response = web.app.test_client().get('/summary/review-discrepancies/' + scope + '.csv')
    assert response.status_code == 404


@pytest.mark.parametrize('mode', ('yes', 'no'))
def test_removed_scope_never_falls_back_to_original_scientific_cache(policy_release, mode):
    root, old, view, manifest, pointer, seal, csv = policy_release
    client = web.app.test_client()
    response = client.post('/analyze?include_subexposures=' + mode,
                           json={'disease': IBD_DISEASES[0], 'exposure': 'Coffee'})
    assert response.status_code == 200
    assert response.get_json()['studies'] == []
    assert 'screening_coverage' not in response.get_json()
    with web.app.test_request_context('/summary?include_subexposures=' + mode):
        assert Path(web.get_cache_path(IBD_DISEASES[0], 'Coffee', 'Incidence', True)).is_relative_to(view)


def test_tampered_selected_scientific_cache_fails_before_returning_it(policy_release):
    root, old, view, manifest, pointer, seal, csv = policy_release
    path = next((view / 'subexposure_views/yes/Cached_results').rglob('*.json'))
    path.write_text('new unsealed payload')
    response = web.app.test_client().post('/analyze', json={'disease': IBD_DISEASES[1], 'exposure': 'Coffee'})
    assert response.status_code == 503


def test_policy_does_not_fall_back_to_direct_cache_when_requested_mode_is_absent(policy_release):
    root, old, view, manifest, pointer, seal, csv = policy_release
    original = next((view / 'subexposure_views/yes/Cached_results').rglob('*.json'))
    direct = view / 'Cached_results/coffee' / original.name
    direct.parent.mkdir(parents=True)
    direct.write_bytes(original.read_bytes())
    manifest['files'][str(direct.relative_to(view))] = sha(direct.read_bytes())
    shutil.rmtree(view / 'subexposure_views/yes')
    for path in list(manifest['files']):
        if path.startswith('subexposure_views/yes/'):
            manifest['files'].pop(path)
    seal()
    with web.app.test_request_context('/summary?include_subexposures=yes'):
        path = web.get_cache_path(IBD_DISEASES[1], 'Coffee', 'Incidence', True)
        assert path.startswith(str(view / 'subexposure_views/yes/Cached_results'))
        assert not Path(path).exists()
    response = web.app.test_client().post('/analyze?include_subexposures=yes',
                           json={'disease': IBD_DISEASES[1], 'exposure': 'Coffee'})
    assert response.status_code == 200
    assert response.get_json()['studies'] == []


@pytest.mark.parametrize('kind', ('plot', 'workbook'))
@pytest.mark.parametrize('damage', ('none', 'missing', 'tampered'))
def test_policy_summary_downloads_verify_declared_artifact(policy_release, kind, damage):
    root, old, view, manifest, pointer, seal, csv = policy_release
    target = view / 'subexposure_views/yes/Plot'
    target.mkdir(parents=True)
    key = web.summary_scope_key(IBD_DISEASES[1])
    filename = 'summary.pdf' if kind == 'plot' else 'summary.xlsx'
    artifact = target / filename
    artifact.write_bytes(b'declared summary bytes')
    summary = {'scopes': {key: {'disease': IBD_DISEASES[1],
        'plots': {'forest-protective': {'available': True, 'filename': filename}},
        'workbooks': {'combined': {'available': True, 'filename': filename, 'exposure_count': 1}}}}}
    (target / 'summary_manifest.json').write_text(json.dumps(summary))
    for path in target.iterdir():
        manifest['files'][str(path.relative_to(view))] = sha(path.read_bytes())
    seal()
    if damage == 'missing': artifact.unlink()
    if damage == 'tampered': artifact.write_bytes(b'altered summary bytes')
    route = f'/summary/plots/{key}/forest-protective' if kind == 'plot' else f'/summary/workbooks/{key}/combined'
    response = web.app.test_client().get(route + '?latest_cohort=no&include_subexposures=yes')
    assert response.status_code == (200 if damage == 'none' else 503)
    if damage == 'none': assert response.data == b'declared summary bytes'
    response.close()


def test_api_dates_and_status_use_completed_policy_manifest(policy_release, monkeypatch):
    root, old, view, manifest, pointer, seal, csv = policy_release
    monkeypatch.setattr(web, 'get_last_updated_time', lambda: None)
    os.utime(view / 'policy_manifest.json', (2000000000, 2000000000))
    response = web.app.test_client().get('/api/config')
    assert response.status_code == 200
    assert response.get_json()['last_updated'] == 2000000000
    status = response.get_json()['campaign_statuses']['ibd_extension_2026-10-24']
    assert status == {'publication_status': 'complete', 'policy_id': manifest['policy_id']}


def test_summary_does_not_read_reconciliation_and_preserves_all_release_bytes(policy_release, monkeypatch):
    root, old, view, manifest, pointer, seal, csv = policy_release
    before = {path: sha(path.read_bytes()) for path in root.rglob('*') if path.is_file()}
    original_open = builtins.open

    def guarded_open(file, *args, **kwargs):
        assert not str(file).endswith('combined_final_screening.json')
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', guarded_open)
    response = web.app.test_client().get('/summary', query_string={'disease':IBD_DISEASES[1]})
    assert response.status_code == 200
    assert b'/summary/review-discrepancies/' not in response.data
    response.close()
    assert before == {path: sha(path.read_bytes()) for path in before}


@pytest.mark.parametrize('policy_release', [True], indirect=True)
def test_december_policy_pins_skipped_pmid(policy_release):
    _, _, view, manifest, _, seal, _ = policy_release
    with web.app.test_request_context('/summary'):
        assert web.nonmalignant_result_root(IBD_DISEASES[0]) == str(view)
    manifest['excluded_pmids'] = ['7977277']
    seal()
    with web.app.test_request_context('/summary'), pytest.raises(web.InvalidInterimView):
        web.nonmalignant_result_root(IBD_DISEASES[0])
