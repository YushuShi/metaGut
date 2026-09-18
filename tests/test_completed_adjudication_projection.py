import copy

import pytest

from scripts import project_completed_adjudication as replay
from scripts import project_completed_screening as projection
from scripts import nonmalignant_reconciliation as native

campaign = projection.campaign


@pytest.fixture
def adjudication(tmp_path):
    run = tmp_path / 'source'
    candidates = {'articles': []}
    primary, validation = {'results': []}, {'results': []}
    quote = 'A prospective cohort measured incidence.'
    for pmid in ('1', '2', '3'):
        cid = pmid + '|Tomato|Acute pancreatitis'
        candidates['articles'].append({'pmid': pmid, 'title': 'Synthetic study ' + pmid,
            'abstract': quote, 'candidate_contexts': [{'exposure': 'Tomato', 'cancer': 'Acute pancreatitis'}]})
        for packet, status in ((primary, 'INCLUDE_META'), (validation, 'EXCLUDE')):
            packet['results'].append({'context_id': cid, 'pmid': pmid, 'exposure': 'Tomato',
                'cancer': 'Acute pancreatitis', 'final_status': status, 'reason': 'Synthetic original reasoning.',
                'pipeline_rounds': {'round1': {'decision': 'PASS'}, 'round2': {'eligibility': 'INCLUDE'}}})
    calls = []
    def model(request):
        calls.append(request)
        pmid = request['article']['pmid']
        if pmid == '2':
            raise TimeoutError('Synthetic operational failure')
        return {'decision': 'include', 'confidence': 'low' if pmid == '3' else 'high',
            'reason': 'Synthetic source-based decision.', 'full_text_needed': pmid == '3',
            'evidence_quote': quote, 'selected_pipeline': 'chatgpt'}
    criteria = {'eligibility': 'Synthetic fixed eligibility.', 'poolability': 'Synthetic fixed poolability.'}
    campaign.write(run / 'candidates.json', candidates)
    packet = native.reconcile(primary, validation, candidates, run / 'reconciliation', model,
        lambda _: {'status': 'unavailable', 'verified': True, 'reason': 'Verified unavailable.', 'receipts': {'source': 'fixture'}},
        criteria=criteria, poolability_check=lambda _: True)
    assert packet['sealed'] is False
    assert packet['summary']['human_review'] == 1
    assert packet['summary']['operational_errors'] == 1
    return run, primary, validation, candidates, criteria, calls


def selected(adjudication):
    run, primary, validation, candidates, criteria, calls = adjudication
    primary, validation, candidates = copy.deepcopy(primary), copy.deepcopy(validation), copy.deepcopy(candidates)
    for packet in (primary, validation):
        packet['results'] = [row for row in packet['results'] if row['pmid'] != '2']
    candidates['articles'] = [row for row in candidates['articles'] if row['pmid'] != '2']
    return run, primary, validation, candidates, criteria, calls


def test_cache_only_replay_preserves_accepted_and_human_review_rows(adjudication, tmp_path):
    run, primary, validation, candidates, criteria, calls = selected(adjudication)
    before = {str(p): p.read_bytes() for p in run.rglob('*') if p.is_file()}
    packet = replay.replay_cached(primary, validation, candidates, run / 'reconciliation', tmp_path / 'subset',
        criteria=criteria, poolability_check=lambda _: True)
    assert packet['sealed'] is True
    assert packet['summary']['human_review'] == 1
    assert len(calls) == 3  # Only initial fixture requests, none during replay.
    assert all(p.read_bytes() == before[str(p)] for p in run.rglob('*') if p.is_file())
    receipt = campaign.read(tmp_path / 'subset/cached_projection_receipt.json')
    assert receipt['model_calls'] == receipt['source_requests'] == 0
    assert all(not row['operational_pending'] for row in packet['results'])
    human = next(row for row in packet['results'] if row['pmid'] == '3')
    assert human['manual_review_pending'] and not human['pool'] and not human['display']


def test_changed_request_cannot_dispatch_or_become_completed(adjudication, tmp_path):
    run, primary, validation, candidates, criteria, calls = selected(adjudication)
    candidates['articles'][0]['abstract'] = 'Changed scientific input.'
    with pytest.raises(RuntimeError, match='did not reproduce'):
        replay.replay_cached(primary, validation, candidates, run / 'reconciliation', tmp_path / 'subset',
            criteria=criteria, poolability_check=lambda _: True)
    assert len(calls) == 3
    assert not (tmp_path / 'subset/cached_projection_receipt.json').exists()
    assert campaign.read(tmp_path / 'subset/combined_final_screening.json')['sealed'] is False


def test_changed_pipeline_record_is_rejected_before_replay(adjudication, tmp_path):
    run, primary, validation, candidates, criteria, calls = selected(adjudication)
    primary['results'][0]['reason'] = 'Changed accepted reasoning.'
    with pytest.raises(RuntimeError, match='scientific inputs changed'):
        replay.replay_cached(primary, validation, candidates, run / 'reconciliation', tmp_path / 'subset',
            criteria=criteria, poolability_check=lambda _: True)
    assert len(calls) == 3
    assert not (tmp_path / 'subset').exists()


def test_operational_holds_require_exact_native_source_and_error_set(adjudication, monkeypatch):
    run, primary, validation, candidates, criteria, calls = adjudication
    monkeypatch.setattr(campaign, 'normalized_packets', lambda *args: (primary, validation))
    assert projection.reconciliation_operational_holds(run) == {'2|Tomato|Acute pancreatitis': 'astra_operationally_unresolved'}
    path = run / 'reconciliation/combined_final_screening.json'
    packet = campaign.read(path)
    packet['operational_errors'][0]['context_id'] = '1|Tomato|Acute pancreatitis'
    packet['packet_digest'] = native.digest({k: v for k, v in packet.items() if k != 'packet_digest'})
    campaign.write(path, packet)
    with pytest.raises(RuntimeError, match='explicit error ledger'):
        projection.reconciliation_operational_holds(run)
