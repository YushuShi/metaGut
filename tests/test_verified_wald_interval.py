"""Use the reported test and the exact coefficient that supplied it."""
from copy import deepcopy

import pytest

from scripts import monthly_evidence_update as monthly, poolability_policy as policy
from scripts import relaxed_poolability as relaxed
from scripts.wald_interval import complete_ratio_row, exact_target_p, ratio_interval


def source(**changes):
    proof = dict(exact=True, two_sided=True, same_estimate=True, same_model=True,
                 same_stratum=True, test='two-sided Wald test')
    return dict({'effect_size': 1.2, 'effect_type': 'RR', 'p_value': .05,
                 'ci_lower': None, 'ci_upper': None, 'p_value_provenance': proof}, **changes)


@pytest.mark.parametrize('field,value', [
    ('test', 'one-sided Wald'), ('test', 'Wald interaction'), ('test', 'Wald trend test'),
    ('test', 'two-sided likelihood ratio test'), ('test', 'non-Wald'), ('test', None),
    ('kind', 'p_for_trend'), ('kind', 'global'), ('kind', 'p for heterogeneity'),
    ('same_estimate', False), ('same_model', False), ('same_stratum', False),
    ('two_sided', None), ('exact', False), ('supporting_text', 'p < .05'),
])
def test_reject_without_a_verified_wald_test(field, value):
    raw = source()
    raw['p_value_provenance'][field] = value
    assert not monthly.add_wald_confidence_interval({'extraction': deepcopy(raw)})
    assert not monthly.is_poolable(raw, {'grade': 'Good'})
    assert relaxed.complete(deepcopy(raw))['ci_lower'] is None
    assert policy.normalize(raw)['ci_lower'] is None
    reported = dict(raw, ci_lower=1., ci_upper=1.5)
    assert not policy.issues(reported)


@pytest.mark.parametrize('p', ['<.05', 'P≤0.05', '0.1 to 0.2', 0, 1, -1, True, .9999999, 5e-324])
def test_inexact_or_noninvertible(p):
    assert ratio_interval(1.2, p) is None


def test_stable_numerical_inversion_and_provenance():
    assert ratio_interval(1., .03) is None
    assert ratio_interval(1.2, .05) == pytest.approx((1., 1.44))
    assert ratio_interval(1.2, 1e-100)[1] < ratio_interval(1.2, 1e-25)[1]
    row = source()
    raw = deepcopy(row)
    completed = policy.normalize(row)
    assert row == raw
    assert completed['ci_imputed'] and completed['ci_source_p_value'] == .05
    assert policy.normalize(completed) == completed
    assert not policy.issues(completed)
    assert policy.issues(dict(completed, ci_source_p_value='<0.05'))
    assert policy.issues(dict(completed, ci_upper=1.6))
    assert exact_target_p(source(p_value_relation='derived_exact')) is None
    assert exact_target_p(source(ci_source_p_value='.01')) is None
    partial = source(ci_lower=.9)
    assert policy.normalize(partial)['ci_upper'] is None


def test_inverted_and_mismatched_sources_cannot_lend_unverified_uncertainty():
    extraction = policy.normalize(source(stratum='men'))
    visible = {'Effect Size': 1.2, 'Effect Type': 'RR', 'Lower CI': 1., 'Upper CI': 1.44,
               'stratum': 'women', 'combined_source_extraction': dict(extraction, ci_lower=1., ci_upper=1.44)}
    assert complete_ratio_row(visible)['ci_verification_failed']
    matched = dict(visible, stratum='men')
    assert complete_ratio_row(matched)['ci_imputed']
    inverted = dict(matched, effect_inverted=True, **{'Effect Size': 1/1.2, 'Lower CI': 1/1.44, 'Upper CI': 1.})
    assert complete_ratio_row(inverted)['ci_imputed']
    inverted['combined_source_extraction'] = dict(extraction, ci_source_p_value='<0.05')
    assert complete_ratio_row(inverted)['ci_verification_failed']
