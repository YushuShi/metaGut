from copy import deepcopy
from scripts.trend_ci_review import synchronize_decision, synchronize_selection
from scripts.trend_ci_policy import guard_row


def decision():
    return {'pending': True, 'selected_track': 'chatgpt', 'selection_poolable_candidate': True,
            'reason': 'Original selection reason', 'review_ids': ['review-1'],
            'extraction': {'effect_size': .6, 'ci_lower': .38, 'ci_upper': .93, 'p_value': .023,
                           'ci_method': 'Wald CI computed from p value'}}


def proof():
    return {'Effect Size': .6, 'Lower CI': None, 'Upper CI': None,
            'p_value_ci_retraction': {'removed': {'Lower CI': .38, 'Upper CI': .93},
                'source_evidence': [{'excerpt': 'P for trend = .023'}]}}


def test_exact_current_projection_proof_corrects_snapshot_idempotently():
    row = dict(proof(), provisional_ui_selection=decision())
    assert synchronize_selection(row)
    selected = row['provisional_ui_selection']
    assert selected['extraction']['ci_lower'] is None
    assert selected['selection_poolable_candidate'] is False
    assert selected['pending'] is True and selected['selected_track'] == 'chatgpt'
    assert selected['trend_ci_review_correction']['previous']['reason'] == 'Original selection reason'
    before = deepcopy(row)
    assert not synchronize_selection(row)
    assert row == before


def test_projection_proof_cannot_clear_a_different_estimate():
    selected = decision(); selected['extraction']['ci_lower'] = .4
    before = deepcopy(selected)
    assert not synchronize_decision(selected, proof())
    assert selected == before


def test_reported_interval_is_preserved():
    selected = decision(); selected['extraction'].pop('ci_method')
    selected['extraction']['supporting_text'] = 'P for trend = .023; reported CI .38 to .93'
    before = deepcopy(selected)
    assert not synchronize_decision(selected, proof())
    assert selected == before


def test_runtime_guard_updates_current_selection_without_mutating_source():
    row = dict(proof(), provisional_ui_selection=decision())
    before = deepcopy(row)
    result = guard_row(row)
    assert result['provisional_ui_selection']['extraction']['ci_lower'] is None
    assert row == before


def test_snapshot_own_proof_is_corrected_without_changing_visible_reported_ci():
    selected = decision()
    selected["extraction"]["supporting_text"] = "P for trend = .023"
    row = {"Effect Size": .6, "Lower CI": .4, "Upper CI": .9, "provisional_ui_selection": selected}
    result = guard_row(row)
    assert result["provisional_ui_selection"]["extraction"]["ci_lower"] is None
    assert result["Lower CI"] == .4 and result["Upper CI"] == .9
