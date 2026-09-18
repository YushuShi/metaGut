import copy
import pytest
from scripts import prepare_review_working_copies as report
from scripts import nonmalignant_reconciliation as native
from tests.test_completed_adjudication_projection import adjudication


def test_all_astra_results_including_auto_resolved_are_reviewable(adjudication):
    run, primary, validation, candidates, criteria, calls = adjudication
    path = run / 'reconciliation/combined_final_screening.json'
    packet = report.campaign.read(path)
    hashes = {str(path): report.campaign.file_hash(path)}
    before = copy.deepcopy(packet)
    rows = [report.review_row(row, run, path, hashes) for row in packet['results']]
    assert {row['review_status'] for row in rows} == {'native_astra_adjudicated', 'human_review_pending', 'operationally_deferred'}
    resolved = next(row for row in rows if row['pmid'] == '1')
    assert resolved['astra_recommendation'] == 'include'
    assert resolved['selected_request_digest'] and resolved['reviewed_source_sha256']
    assert packet == before and len(calls) == 3
    assert all(row['human_decision'] == row['reviewer'] == row['comment'] == '' for row in rows)


def test_agreed_quantitative_jbi_difference_does_not_invent_astra_or_change_pooling(adjudication):
    run, primary, validation, candidates, criteria, calls = adjudication
    left = copy.deepcopy(primary['results'][0])
    right = copy.deepcopy(left)
    left.update(extraction={'effect_type': 'RR', 'effect_size': 1.1}, jbi={'grade': 'Good'})
    right.update(extraction={'effect_type': 'RR', 'effect_size': 1.2}, jbi={'grade': 'Fair'})
    out = run / 'agreed'
    packet = native.reconcile({'results': [left]}, {'results': [right]}, {'articles': [candidates['articles'][0]]}, out,
        lambda _: pytest.fail('Agreement must not call Astra'), lambda _: pytest.fail('Agreement must not fetch a source'),
        criteria=criteria, poolability_check=lambda _: True)
    result = packet['results'][0]
    before = copy.deepcopy(result)
    path = out / 'combined_final_screening.json'
    row = report.review_row(result, run, path, {str(path): report.campaign.file_hash(path)})
    assert report.discrepancy_types(result) == ['quantitative_estimate', 'jbi_assessment']
    assert row['review_status'] == 'not_adjudicated_by_native_policy'
    assert row['resolution'] == 'Native primary retained for agreed classification.'
    assert row['astra_recommendation'] == row['astra_stage'] == row['selected_request_digest'] == ''
    assert row['primary_effect_size'] == 1.1 and row['validation_effect_size'] == 1.2
    assert result['pool'] is True and result['extraction']['effect_size'] == 1.1 and result == before


def test_existing_human_inputs_are_keyed_and_preserved():
    rows = [{'context_id': 'b'}, {'context_id': 'a'}]
    report.preserve_humans(rows, [{'context_id': 'a', 'human_review_notes': 'Native note'}],
        [{'context_id': 'a', 'human_decision': 'include', 'reviewer': 'Reviewer', 'comment': 'Keep this'},
         {'context_id': 'b', 'human_review_decision': 'exclude'}])
    assert rows[0]['human_review_decision'] == 'exclude'
    assert rows[1]['human_decision'] == 'include' and rows[1]['human_review_notes'] == 'Native note'
    assert rows[1]['comment'] == 'Keep this'
    with pytest.raises(RuntimeError, match='duplicate'):
        report.preserve_humans(rows, [], [{'context_id': 'a'}, {'context_id': 'a'}])


def test_changed_astra_receipt_cannot_enter_review_table(adjudication):
    run, primary, validation, candidates, criteria, calls = adjudication
    path = run / 'reconciliation/combined_final_screening.json'
    packet = report.campaign.read(path)
    row = next(row for row in packet['results'] if row['pmid'] == '1')
    reference = row['reconciliation']['receipts'][0]
    from pathlib import Path
    receipt_path = Path(reference['path'])
    receipt = report.campaign.read(receipt_path)
    receipt['response']['decision'] = 'exclude'
    report.campaign.write(receipt_path, receipt)
    with pytest.raises(RuntimeError, match='source hashes'):
        report.review_row(row, run, path, {str(path): report.campaign.file_hash(path)})
