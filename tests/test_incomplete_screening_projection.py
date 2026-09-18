import copy

import pytest

from scripts import continue_incomplete_screening as projection
engine = projection.engine
campaign = projection.campaign


@pytest.fixture
def source(tmp_path):
    run = tmp_path / 'campaign'
    run.mkdir()
    candidates = {'articles': [
        {'pmid': str(index), 'title': 'Synthetic screening fixture', 'abstract': 'Synthetic source text.',
         'candidate_contexts': [{'exposure': 'Tomato', 'cancer': 'Acute pancreatitis'}]}
        for index in (1, 2, 3)]}
    campaign.write(run / 'campaign_manifest.json', {'campaign': campaign.RUN_NAME})
    campaign.write(run / 'candidates.json', candidates)
    candidate_hash = campaign.file_hash(run / 'candidates.json')
    expected = engine.candidate_context_map(candidates)
    first_rows = []
    for cid, record in expected.items():
        item = copy.deepcopy(record)
        item.update(decision='FAIL' if item['pmid'] == '3' else 'PASS',
                    exclusion_code='S1-REVIEW' if item['pmid'] == '3' else None,
                    reason='Synthetic original first-round decision.')
        first_rows.append(item)
    first = {'protocol_version': engine.SCREENING_PROTOCOL_VERSION, 'model': 'gpt-5.6-luna',
             'source_candidates_sha256': candidate_hash,
             'input_digest': engine.stage_input_digest('first', 'gpt-5.6-luna', {'candidates_sha256': candidate_hash}),
             'source_candidates': 3, 'source_contexts': 3, 'pass': 2, 'fail': 1,
             'usage': engine.empty_usage('gpt-5.6-luna'), 'results': first_rows}
    engine.seal_stage_packet(first, stage='first', results=first_rows, expected_context_ids=expected)
    engine.validate_first_screen_packet(candidates, first)
    campaign.write(run / 'first_screen.json', first)
    first_hash = campaign.file_hash(run / 'first_screen.json')
    row = copy.deepcopy(expected['1|Tomato|Acute pancreatitis'])
    row.update(eligibility='EXCLUDE', exclusion_code='S2-ANIMAL', extraction=None, jbi=None,
               reason='Synthetic original second-round decision.', is_mendelian_randomization=False,
               first_screen_reason=first_rows[0]['reason'], needs_full_text=False)
    progress = {'protocol_version': engine.SCREENING_PROTOCOL_VERSION, 'model': 'gpt-5.6-sol',
                'source_candidates_sha256': candidate_hash, 'source_first_screen_sha256': first_hash,
                'input_digest': engine.stage_input_digest('second', 'gpt-5.6-sol',
                    {'candidates_sha256': candidate_hash, 'first_screen_sha256': first_hash}),
                'usage': engine.empty_usage('gpt-5.6-sol'), 'results_by_context': {row['context_id']: row}}
    engine.seal_stage_packet(progress, stage='second', results=[row],
                             expected_context_ids={r['context_id'] for r in first_rows if r['decision'] == 'PASS'}, progress=True)
    engine.validate_second_screen_packet(candidates, first, progress, progress=True)
    campaign.write(run / 'second_screen_progress.json', progress)
    campaign.write(run / 'second_screen_errors.json', {'failures': [
        {'status': 'unresolved', 'context_ids': ['2|Tomato|Acute pancreatitis'], 'error_type': 'TimeoutError'}]})
    return run, run / 'operational_continuations' / 'r2'


def test_projection_preserves_accepted_rows_and_original_source_bytes(source):
    run, destination = source
    before = {name: (run / name).read_bytes() for name in projection.SOURCE_FILES}
    coverage = projection.prepare_partial_r2(run, destination)
    assert coverage['publication_allowed'] is False
    assert coverage['deferred_context_ids'] == ['2|Tomato|Acute pancreatitis']
    assert coverage['completed_r2_contexts'] == 1
    assert coverage['retained_contexts'] == 2
    assert all((run / name).read_bytes() == value for name, value in before.items())
    assert projection.verify_partial_r2(destination) == coverage
    assert 'not_assessed_operational_error' in (destination / 'operational_errors_for_later.csv').read_text()
    assert projection.prepare_partial_r2(run, destination) == coverage


def test_missing_error_ledger_cannot_be_converted_to_a_deferral(source):
    run, destination = source
    campaign.write(run / 'second_screen_errors.json', {'failures': []})
    with pytest.raises(RuntimeError, match='explicit operational error ledger'):
        projection.prepare_partial_r2(run, destination)


def test_source_snapshot_tampering_is_rejected(source):
    run, destination = source
    projection.prepare_partial_r2(run, destination)
    (destination / 'source_snapshot' / 'second_screen_progress.json').write_text('{}')
    with pytest.raises(RuntimeError, match='snapshot changed'):
        projection.verify_partial_r2(destination)


def test_projected_source_text_cannot_change(source):
    run, destination = source
    projection.prepare_partial_r2(run, destination)
    candidates = campaign.read(destination / 'candidates.json')
    candidates['articles'][0]['abstract'] = 'Changed source evidence.'
    campaign.write(destination / 'candidates.json', candidates)
    with pytest.raises(RuntimeError, match='source text'):
        projection.verify_partial_r2(destination)


def test_resealed_changed_scientific_row_is_rejected(source):
    run, destination = source
    projection.prepare_partial_r2(run, destination)
    packet = campaign.read(destination / 'second_screen.json')
    packet['results'][0]['reason'] = 'Altered accepted scientific reasoning.'
    engine.seal_stage_packet(packet, stage='second', results=packet['results'],
                             expected_context_ids={packet['results'][0]['context_id']})
    campaign.write(destination / 'second_screen.json', packet)
    with pytest.raises(RuntimeError, match='scientific records changed'):
        projection.verify_partial_r2(destination)


def test_projection_cannot_overwrite_parent_scientific_tree(source):
    run, _ = source
    with pytest.raises(RuntimeError, match='isolated'):
        projection.prepare_partial_r2(run, run)
