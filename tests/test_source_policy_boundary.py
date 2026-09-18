import copy
import pytest
from scripts.resume_after_source_policy_audit import verify_boundary


def test_boundary_requires_zero_paid_work_and_exact_completed_stage():
    receipt = {'status': 'paused_at_drained_validation_boundary', 'active_comparison_requests': 0, 'primary_r3_requests': 0}
    state = {'stages': {'validation-r2': {'status': 'complete'}, 'r3': {'status': 'running'}}}
    ledger = {'units': {'source': {'identity': {'kind': 'ncbi'}, 'attempts': 1}}}
    saved = copy.deepcopy((receipt, state, ledger))
    assert verify_boundary(receipt, state, ledger) == {'validation-r2': {'status': 'complete'}}
    assert (receipt, state, ledger) == saved  # Source attempts are never reset.
    ledger['units']['paid'] = {'identity': {'kind': 'primary_model'}, 'attempts': 1}
    with pytest.raises(RuntimeError, match='already began'):
        verify_boundary(receipt, state, ledger)
    ledger['units'].pop('paid')
    state['stages']['validation-r3'] = {'status': 'running'}
    with pytest.raises(RuntimeError, match='advanced beyond'):
        verify_boundary(receipt, state, ledger)
    state['stages'].pop('validation-r3')
    receipt['active_comparison_requests'] = 1
    with pytest.raises(RuntimeError, match='drained'):
        verify_boundary(receipt, state, ledger)
