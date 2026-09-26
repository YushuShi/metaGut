from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import study_selection as selection


def first(pmid, context, decision='PASS'):
    return {'pmid': pmid, 'context_id': context, 'decision': decision}


def final(pmid, context, status, reason=None):
    return {'pmid': pmid, 'context_id': context, 'final_status': status, 'exclusion_code': reason}


def test_reports_reconcile_with_overlapping_contexts_additions_and_pending_decisions():
    initial = [first('1', 'a'), first('1', 'b', 'FAIL'), first('2', 'c'),
               first('2', 'd'), first('3', 'e', 'FAIL'), first('4', 'f'),
               first('5', 'g'), first('5', 'h')]
    detailed = [final('1', 'a', 'INCLUDE_META'), final('1', 'a', 'INCLUDE_META'),
                final('2', 'c', 'EXCLUDE', 'S2-ANIMAL'), final('2', 'd', 'EXCLUDE', 'S2-REVIEW'),
                final('4', 'f', 'UNRESOLVED_R3'), final('5', 'g', 'EXCLUDE'),
                final('6', 'i', 'ELIGIBLE_NOT_POOLABLE')]
    flow = selection._report_counts(initial, detailed, {'1'})
    assert (flow['screened'], flow['screening_excluded'], flow['additional_reports'], flow['assessed']) == (5, 1, 1, 5)
    assert (flow['eligibility_excluded'], flow['pending_reports'], flow['included_reports']) == (1, 2, 2)
    assert (flow['poolable_reports'], flow['nonpoolable_reports']) == (1, 1)
    assert sum(row['count'] for row in flow['reasons']) == 1
    assert flow['reasons'][0]['label'] == 'Multiple recorded eligibility reasons'


@pytest.mark.parametrize('initial,detailed,pool', [
    ([first('1', 'a'), first('1', 'a')], [], set()),
    ([first('1', 'a', 'FAIL')], [final('1', 'a', 'INCLUDE_META')], {'1'}),
    ([first('1', 'a')], [final('2', 'a', 'INCLUDE_META')], {'2'}),
    ([first('1', 'a')], [], {'1'}),
])
def test_unreconciled_audits_are_rejected(initial, detailed, pool):
    with pytest.raises(ValueError):
        selection._report_counts(initial, detailed, pool)


def test_all_current_cancer_pools_reconcile_with_screening_without_regenerating_results():
    pools = selection._pools()
    first_groups, _ = selection._initial_packet(selection.ROOT / selection.AUDIT)
    final_groups, _ = selection._audit_packet(*selection._stamp(selection.ROOT / 'combined/provisional_ui/effective_results.json'))
    checked = 0
    for key, packet in pools.items():
        if packet['incomplete']:
            continue
        flow = selection._report_counts(first_groups.get(key, []), final_groups.get(key, []),
                                        packet['pool'], packet['nonpooling_evidence'])
        assert flow['screened'] + flow['additional_reports'] == flow['screening_excluded'] + flow['assessed']
        assert flow['assessed'] == flow['eligibility_excluded'] + flow['pending_reports'] + flow['included_reports']
        assert flow['included_reports'] == flow['poolable_reports'] + flow['nonpoolable_reports']
        assert sum(reason['count'] for reason in flow['reasons']) == flow['eligibility_excluded']
        assert sum(reason['count'] for reason in flow['nonpoolable_reasons']) == flow['nonpoolable_reports']
        checked += 1
    assert checked > 100


def test_interim_flows_do_not_invent_detailed_exclusions_or_final_inclusion_totals():
    for key, packet in selection._pools().items():
        if packet['incomplete']:
            flow = selection.build_selection_flow(*key)
            assert flow['available'] and flow['partial']
            assert flow['eligibility_excluded'] is None
            assert flow['pending_reports'] is None
            assert flow['poolable_reports'] > 0
            assert sum(reason['count'] for reason in flow['nonpoolable_reasons']) == flow['nonpoolable_reports']
            assert 'not a final inclusion total' in flow['notes'][0]
            assert all(len(item['sha256']) == 64 for item in flow['provenance'])
            return
    pytest.fail('Expected a current nonmalignant interim pool')


def test_invalid_query_uses_valid_options_and_returns_independent_results():
    flow = selection.build_selection_flow('../invalid', '<script>', 'unknown')
    assert flow['available'] and flow['disease'] in flow['catalog']
    flow['notes'].append('caller mutation')
    assert 'caller mutation' not in selection.build_selection_flow('../invalid')['notes']


def test_page_and_home_navigation():
    import app as web
    web.app.testing = True
    client = web.app.test_client()
    response = client.get('/study-selection')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'Disease scope' in html and 'Exposure' in html
    assert 'prisma-figure' in html and 'SHA-256' in html
    assert 'unique publications identified by PMID' in html
    assert 'data-study-selection-link href="/study-selection?' in client.get('/').get_data(as_text=True)
    assert client.get('/static/study-selection.css').status_code == 200
    assert client.get('/static/study-selection.js').status_code == 200


def test_repository_adapter_is_independent_of_checkout_directory_name(tmp_path, monkeypatch):
    import hashlib
    import json
    monkeypatch.setattr(selection, 'ROOT', tmp_path)
    if selection.SITE == 'metaBreath':
        release = tmp_path / 'combined' / 'nonmalignant_extension_2026-09-10_interim_example'
        pointer = tmp_path / 'combined/nonmalignant_active_view.json'
        payload = {'namespace': release.name}
    else:
        release = tmp_path / 'combined' / selection.CAMPAIGN / 'interim_views/example'
        pointer = tmp_path / 'combined' / selection.CAMPAIGN / 'active_interim_view.json'
        payload = {'view_path': 'interim_views/example'}
    release.mkdir(parents=True)
    raw = b'{"screening_complete": false}'
    (release / 'interim_manifest.json').write_bytes(raw)
    payload['manifest_sha256'] = hashlib.sha256(raw).hexdigest()
    pointer.write_text(json.dumps(payload))
    assert selection._interim_root() == release.resolve()


def test_nonpooled_reasons_count_unique_reports_and_do_not_invent_missing_data():
    rows = [
        {'pmid': '1', 'display_only_reason': 'No validated disease baseline is available for the existing ratio-to-RR conversion.'},
        {'pmid': '1', 'missing_key_fields': ['effect_size']},
        {'pmid': '2', 'missing_key_fields': ['ci_lower'], 'requires_key_review': True},
        {'pmid': '2', 'missing_key_fields': ['ci_upper']},
        {'pmid': '3', 'manual_review_pending': True},
        {'pmid': '4', 'final_status': 'ELIGIBLE_NOT_POOLABLE'},
        {'pmid': '5', 'missing_key_fields': ['effect_size']},
    ]
    reasons = selection._nonpoolable_reason_counts(rows, {'1', '2', '3', '4', '6'})
    assert {r['label']: r['count'] for r in reasons} == {
        'No validated disease baseline for risk conversion': 1,
        'Required quantitative inputs missing or invalid': 1,
        'Estimate selection or human review pending': 1,
        'Specific pooling reason not recorded': 2,
    }
    assert selection._nonpoolable_reason_counts(rows, set()) == []


def test_pooled_or_excluded_contexts_cannot_add_nonpooling_reasons():
    initial = [first('1', 'a'), first('2', 'b'), first('2', 'c')]
    detailed = [final('1', 'a', 'INCLUDE_META'), final('2', 'b', 'INCLUDE_META'),
                {**final('2', 'c', 'EXCLUDE'), 'missing_key_fields': ['effect_size']}]
    cache_rows = [{'pmid': '1', 'missing_key_fields': ['effect_size']},
                  {'pmid': '2', 'display_only_reason': 'No validated disease baseline is available for the existing ratio-to-RR conversion.'}]
    flow = selection._report_counts(initial, detailed, {'1'}, cache_rows)
    assert flow['nonpoolable_reasons'] == [{'label': 'No validated disease baseline for risk conversion', 'count': 1}]


def test_retained_branch_and_pooled_row_have_print_controls():
    from bs4 import BeautifulSoup
    import app as web
    html = web.app.test_client().get('/study-selection').get_data(as_text=True)
    page = BeautifulSoup(html, 'html.parser')
    retained = page.select_one('[aria-labelledby="phase-included"]')
    assert retained.select_one('.flow-box--included.flow-next')
    assert retained.select_one('.flow-box--side .flow-reasons') is not None
    pooled = retained.find_next_sibling('section')
    assert 'flow-stage--pooled' in pooled['class']
    assert pooled.select_one('.flow-box--pool h3').text == 'Reports in the current pooled result'
    title = page.select_one('.selection-title-row')
    assert title.h1.find_next_sibling('button')['id'] == 'print-diagram'
    css = (selection.ROOT / 'static/study-selection.css').read_text()
    js = (selection.ROOT / 'static/study-selection.js').read_text()
    assert 'window.print()' in js
    assert '.flow-stage--pooled > .flow-box--pool { grid-column: 2; }' in css
    assert '@media screen and (max-width: 750px)' in css
    assert '@media (max-width: 750px)' not in css
    assert '@media print' in css and 'header, footer' in css


def test_current_saved_reason_precedes_assessment_flags_and_stale_flags_are_ignored():
    rows = [{'pmid': '1', 'missing_key_fields': ['effect_size']},
            {'pmid': '1', 'saved_pool': True, 'manual_review_pending': True}]
    assert selection._nonpoolable_reason_counts(rows, {'1'}) == [
        {'label': 'Estimate selection or human review pending', 'count': 1}]
    evidence = selection._pooling_evidence({
        'final_status': 'INCLUDE_META', 'missing_key_fields': ['effect_size'],
        'exposure_classification_ambiguous': True}, assessment=True)
    assert selection._primary_nonpoolable_reason([evidence]) is None


def test_initial_screen_release_indexes_preserve_all_flow_counts(monkeypatch):
    pools = selection._pools()
    monkeypatch.setattr(selection, '_pools', lambda: pools)
    for source_path, release in selection.INITIAL_SCREEN_RELEASES.items():
        source = selection.ROOT / source_path
        projection = selection.ROOT / 'data/study_selection' / release['filename']
        projected, _ = selection._audit_packet(*selection._stamp(projection))
        if source.exists():
            original, _ = selection._audit_packet(*selection._stamp(source))
            essential = lambda groups: {key: [(row['pmid'], row['context_id'], row['decision'])
                                             for row in rows] for key, rows in groups.items()}
            assert essential(original) == essential(projected)
    before = {key: selection.build_selection_flow(*key) for key in pools}
    def released_only(path):
        release = selection.INITIAL_SCREEN_RELEASES[str(path.relative_to(selection.ROOT))]
        return selection._audit_packet(*selection._stamp(selection.ROOT / 'data/study_selection' / release['filename']))
    monkeypatch.setattr(selection, '_initial_packet', released_only)
    for key, expected in before.items():
        actual = selection.build_selection_flow(*key)
        assert actual['available']
        actual.pop('provenance'); expected.pop('provenance')
        assert actual == expected


def test_missing_local_screen_uses_the_declared_release_index(tmp_path, monkeypatch):
    import shutil
    original_root = selection.ROOT
    monkeypatch.setattr(selection, 'ROOT', tmp_path)
    for source, release in selection.INITIAL_SCREEN_RELEASES.items():
        target = tmp_path / 'data/study_selection' / release['filename']
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original_root / 'data/study_selection' / release['filename'], target)
        groups, provenance = selection._initial_packet(tmp_path / source)
        assert sum(len(rows) for rows in groups.values()) == release['row_count']
        assert provenance['sha256'] == release['sha256']
        target.write_bytes(target.read_bytes() + b'tampered')
        with pytest.raises((ValueError, OSError)):
            selection._initial_packet(tmp_path / source)
