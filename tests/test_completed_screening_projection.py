import copy
import hashlib
import json

import pytest

from scripts import project_completed_screening as projection
from scripts import continue_incomplete_screening as partial
from scripts import comparison_checkpoint_proof as proof
from tests.test_incomplete_screening_projection import source

campaign, engine, review = projection.campaign, projection.engine, projection.comparison


def validation_fixture(run):
    first = campaign.prepare_validation(run, engine, review, engine, True)
    directory = run / 'validation'
    candidates = campaign.read(directory / 'r1_pass_candidates.json')
    expected = review._expected_contexts(candidates)
    ids = sorted(expected)
    key = review._work_unit_key('claude_r2', ids)
    campaign.write(directory / 'r2_input_candidates.json', candidates)
    campaign.write(directory / 'r2_official_metadata_repair.json', {'status': 'complete', 'target_pmids': [],
        'source_r1_candidates_digest': review.stable_digest(candidates), 'r2_input_candidates_digest': review.stable_digest(candidates)})
    raw = {'results': [{'context_id': cid, 'eligibility': 'EXCLUDE', 'exclusion_code': 'S2-ANIMAL',
        'reason': 'Tomato and Acute pancreatitis were assessed only in animals.', 'is_mendelian_randomization': False,
        'abstract_sufficient_for_meta': False, 'exposure_classification_ambiguous': False, 'extraction': None, 'jbi': None}
        for cid in ids]}
    accepted = review._normalise_r2_payload(raw, expected)
    _, input_digest = review._gateway_prompt_contract(stage='claude_r2', model=review.CLAUDE_R2_MODEL,
        system=engine.SECOND_SCREEN_SYSTEM, prompt=review._r2_prompt(candidates['articles'], expected),
        schema=review._response_schema('claude_r2'), last_feedback='')
    text = json.dumps(raw)
    record = {'schema_version': 1, 'receipt_id': 'receipt-1', 'requested_at': '2026-09-14T00:00:00Z',
        'received_at': '2026-09-14T00:00:01Z', 'stage': 'claude_r2', 'api_style': 'chat_completions',
        'schema_transport': 'prompt_embedded_schema_with_strict_local_validation', 'response_format_omitted': True,
        'model_requested': review.CLAUDE_R2_MODEL, 'model_reported': review.CLAUDE_R2_MODEL,
        'work_unit_key': key, 'dispatch_work_unit_key': key, 'attempt': 1, 'context_ids': ids,
        'exposure_weights': {'Tomato': len(ids)}, 'input_digest': input_digest, 'request_id': 'request-1',
        'validation_status': 'valid', 'scientific_result_accepted': True, 'validation_error': '',
        'output_text': text, 'output_sha256': hashlib.sha256(text.encode()).hexdigest(), 'validated_results': accepted}
    campaign.write(directory / 'gateway_receipts.json', {'receipt_count': 1, 'receipts': [record]})
    campaign.write(directory / 'model_response_cache/claude_r2' / (key + '_0001.json'), record)
    packet = {'status': 'complete', 'model': review.CLAUDE_R2_MODEL, 'protocol_version': review.PROTOCOL_VERSION,
        'source_first_input_digest': first['input_digest'], 'expected_contexts': len(ids), 'completed_contexts': len(ids),
        'results': accepted}
    campaign.write(directory / 'claude_r2_results.json', packet)
    return packet


def test_terminal_subset_reproduces_native_lineage_and_preserves_rows(source):
    original, run = source
    partial.prepare_partial_r2(original, run)
    validation_fixture(run)
    proven = proof.audit_r2(run / 'validation')
    assert len(proven['accepted_rows']) == 1
    assert proven['rejected_cache_records'] == []
    before = {name: (run / name).read_bytes() for name in ('candidates.json', 'first_screen.json', 'second_screen.json', 'validation/claude_r2_results.json')}
    destination = run / 'operational_continuations/common'
    coverage = projection.prepare_subset(run, destination, terminal=True)
    assert coverage['retained_contexts'] == 2
    assert coverage['original_contexts'] == 3
    assert coverage['deferred_contexts'] == 1
    assert coverage['publication_allowed'] is False
    assert all((run / name).read_bytes() == value for name, value in before.items())
    engine.finalize_evidence(destination, destination / 'reports')
    campaign.validate_validation_packets(destination, engine, review, engine, True)
    assert projection.verify_projection(destination) == coverage
    assert projection.prepare_subset(run, destination, terminal=True) == coverage


def test_unverified_source_is_held_and_not_given_an_exclusion(source):
    original, run = source
    partial.prepare_partial_r2(original, run)
    first, second = campaign.read(run / 'first_screen.json'), campaign.read(run / 'second_screen.json')
    native_row = second['results'][0]
    row = copy.deepcopy(native_row)
    row.update(eligibility='INCLUDE', needs_full_text=True, pmcid='PMC99999999')
    cid = row['context_id']
    candidates = campaign.read(run / 'candidates.json')
    candidates['articles'][0]['pmcid'] = 'PMC99999999'
    campaign.write(run / 'candidates.json', candidates)
    retained, holds = projection.ready_contexts(run, projection.rows(first), {cid: row},
        {cid: {'full_text_eligible': False}}, {}, {}, terminal=False)
    assert cid not in retained
    assert holds[cid] == 'primary_r3_source_not_verified'
    assert native_row['eligibility'] == 'EXCLUDE'  # original object unchanged


def test_terminal_projection_detects_source_snapshot_tampering(source):
    original, run = source
    partial.prepare_partial_r2(original, run)
    validation_fixture(run)
    destination = run / 'operational_continuations/common'
    projection.prepare_subset(run, destination, terminal=True)
    (destination / 'source_snapshot/validation/claude_r2_results.json').write_text('{}')
    with pytest.raises(RuntimeError, match='snapshot/source proof'):
        projection.verify_projection(destination)


def test_ready_subset_does_not_repeat_exhausted_full_text_calls(source):
    original, run = source
    partial.prepare_partial_r2(original, run)
    first, second = campaign.read(run / 'first_screen.json'), campaign.read(run / 'second_screen.json')
    row = second['results'][0]
    cid = row['context_id']
    campaign.write(run / 'full_text_review_errors.json', {'failures': [
        {'status': 'unresolved', 'failed_context_ids': [cid], 'error_type': 'ScreeningBatchError'}]})
    retained, holds = projection.ready_contexts(run, projection.rows(first), {cid: row},
        {cid: {'full_text_eligible': False}}, {}, {}, terminal=False)
    assert cid not in retained
    assert holds[cid] == 'primary_r3_retry_exhausted'


def test_terminal_child_reuses_inherited_r2_proofs_without_new_calls(source):
    original, run = source
    partial.prepare_partial_r2(original, run)
    validation_fixture(run)
    ready = run / 'operational_continuations/ready'
    projection.prepare_subset(run, ready, terminal=False)
    terminal = ready / 'operational_continuations/terminal'
    coverage = projection.prepare_subset(ready, terminal, terminal=True)
    assert coverage['retained_contexts'] == 2
    assert coverage['original_contexts'] == 3
    assert not (terminal / 'validation/model_response_cache').exists()
    assert projection.verify_projection(terminal) == coverage
