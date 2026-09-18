import copy
from unittest.mock import patch

import pytest

from tests.test_incomplete_screening_projection import source
from scripts import continue_incomplete_screening as projection
from scripts import monthly_evidence_update_pre_policy_20260905 as legacy

engine, campaign = projection.engine, projection.campaign


def test_current_empty_bundle_uses_sealed_current_contract(source):
    run, _ = source
    packet = campaign.read(run / 'second_screen_progress.json')
    row = next(iter(packet['results_by_context'].values()))
    extraction = engine.discard_unsafe_quantitative_bundle({})
    extraction['estimate_identity_digest'] = engine.estimate_identity_digest(extraction)
    extraction['estimate_bundle_digest'] = engine.estimate_bundle_digest(extraction)
    row.update(eligibility='INCLUDE', exclusion_code=None, extraction=extraction, jbi=engine.normalise_jbi({}),
        abstract_sufficient_for_meta=False, abstract_sufficient_before_wald=False,
        exposure_classification_ambiguous=False, wald_confidence_interval_added_after_second_screen=False,
        wald_p_value_added_after_second_screen=False, quantitative_bundle_discarded_after_validation=True,
        missing_quantitative_fields=engine.important_missing_fields(extraction))
    row['needs_full_text'] = engine.requires_full_text('INCLUDE', extraction, row['jbi'], False, False)
    first = campaign.read(run / 'first_screen.json')
    expected = {r['context_id'] for r in first['results'] if r['decision'] == 'PASS'}
    engine.seal_stage_packet(packet, stage='second', results=[row], expected_context_ids=expected, progress=True)
    before = copy.deepcopy(packet)
    with patch.object(legacy, '_validate_second_result', side_effect=AssertionError('modern packet must not use legacy row heuristic')):
        result = engine.validate_second_screen_packet(campaign.read(run / 'candidates.json'), first, packet, progress=True)
    assert result == {row['context_id']: row}
    assert packet == before
    row['missing_quantitative_fields'] = []
    engine.seal_stage_packet(packet, stage='second', results=[row], expected_context_ids=expected, progress=True)
    with pytest.raises(RuntimeError, match='missing-field list is stale'):
        engine.validate_second_screen_packet(campaign.read(run / 'candidates.json'), first, packet, progress=True)


def test_legacy_seal_still_routes_to_legacy_validator(source):
    run, _ = source
    packet = campaign.read(run / 'second_screen_progress.json')
    first = campaign.read(run / 'first_screen.json')
    expected = {r['context_id'] for r in first['results'] if r['decision'] == 'PASS'}
    row = next(iter(packet['results_by_context'].values()))
    legacy.seal_stage_packet(packet, stage='second', results=[row], expected_context_ids=expected, progress=True)
    before = copy.deepcopy(packet)
    with patch.object(legacy, '_validate_second_result', wraps=legacy._validate_second_result) as validator:
        engine.validate_second_screen_packet(campaign.read(run / 'candidates.json'), first, packet, progress=True)
    assert validator.call_count == 1
    assert packet == before
