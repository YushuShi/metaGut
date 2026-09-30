"""Keep current provisional review decisions consistent with trend-CI retractions."""
from __future__ import annotations
import copy
from scripts import p_value_guard as guard
from scripts.trend_ci_projection import retract_projection, _same_number

VERSION = 'trend-ci-review-2026-09-29-v1'


def synchronize_decision(decision, row=None):
    """Correct a current decision only with its own proof or an exact saved copy."""
    if not isinstance(decision, dict) or not isinstance(decision.get('extraction'), dict):
        return False
    extraction = decision['extraction']
    corrected = copy.deepcopy(extraction)
    changed = retract_projection(corrected)
    if not changed and isinstance(row, dict):
        receipt = row.get('p_value_ci_retraction')
        if not isinstance(receipt, dict):
            return False
        identity = receipt.get('source_numerical_identity') or {}
        removed = receipt.get('removed') or {}
        source = {
            'effect_size': identity.get('effect_size', row.get('Effect Size')),
            'ci_lower': identity.get('ci_lower', removed.get('Lower CI')),
            'ci_upper': identity.get('ci_upper', removed.get('Upper CI')),
        }
        if (guard.ci_is_p_derived(extraction)
                and all(_same_number(extraction.get(k), source[k]) for k in source)
                and receipt.get('source_evidence')):
            corrected['p_value_context'] = {
                **(corrected.get('p_value_context') or {}),
                'current_projection_retraction': [e['excerpt'] for e in receipt['source_evidence']
                                                   if isinstance(e, dict) and e.get('excerpt')],
            }
            changed = retract_projection(corrected)
    if not changed:
        return False
    if 'estimate_bundle_digest' in corrected:
        from scripts.screening_contract import estimate_bundle_digest
        corrected['estimate_bundle_digest'] = estimate_bundle_digest(corrected)
    decision['extraction'] = corrected
    decision['trend_ci_review_correction'] = {
        'version': VERSION,
        'previous': {k: copy.deepcopy(decision[k]) for k in
                     ('selection_poolable_candidate', 'display_only', 'reason') if k in decision},
        'reason': guard.REASON,
    }
    decision['selection_poolable_candidate'] = False
    decision['display_only'] = True
    decision['reason'] = guard.REASON
    return True


def synchronize_selection(row):
    return synchronize_decision(row.get('provisional_ui_selection'), row)
