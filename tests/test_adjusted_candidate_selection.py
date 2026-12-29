"""Preserve independent populations and sex-specific alternatives before pooling."""
from copy import deepcopy

import pandas as pd
import pytest

from estimate_selection import select_estimates
from scripts.fair_quality_selection import prepare_quality_opt_in_rows
from scripts.relaxed_poolability import prefer_adjusted


def extraction(**changes):
    return dict({'pmid': '917', 'exposure': 'Coffee', 'cancer': 'Colorectal cancer',
                 'effect_type': 'RR', 'comparison_type': 'Q4 vs Q1', 'effect_size': 1.1,
                 'ci_lower': .8, 'ci_upper': 1.4}, **changes)


def test_adjustment_is_compared_within_contrast_without_using_n():
    per_cup = extraction(comparison_type='per cup', adjusted_model='fully adjusted')
    crude = extraction(total_n=1050, adjusted_model='crude')
    partial = extraction(total_n=1000, adjusted_model='age-adjusted')
    full = extraction(total_n=None, adjusted_model='fully adjusted')
    assert prefer_adjusted([per_cup, partial, full, crude]) == [full, per_cup]
    assert crude['superseded_by_adjusted'] and partial['superseded_by_adjusted']


@pytest.mark.parametrize('change', [
    {'gender': 'female'}, {'subgroup': 'postmenopausal women'}, {'independent_population_id': 'B'},
    {'timing': 'Postdiagnostic'}, {'exposure_measurement_type': 'human_biospecimen'},
    {'manual_poolable': False}, {'policy_poolable': False}, {'pmid': None}, {'ci_upper': None},
])
def test_another_population_or_ineligible_model_cannot_displace_estimate(change):
    first = extraction(gender='male', independent_population_id='A')
    second = dict(first, effect_type='aRR', **change)
    results = prefer_adjusted([first, second])
    assert len(results) == 2 and first in results and second in results
    assert not first.get('superseded_by_adjusted')


def fair(label, **changes):
    return dict({'PMID': '917', 'Effect ID': label, 'Quality Score': 'Fair',
                 'Effect Type': 'RR', 'Effect Size': 1.1, 'Lower CI': .8, 'Upper CI': 1.4,
                 'Direct Exposure': 'Coffee', 'comparison_type': 'Q4 vs Q1',
                 'policy_poolable': False, 'Primary Estimate': False, 'display_only': True,
                 'display_only_reason': 'Eligible study; JBI Fair is below the default pooling threshold.'},
                **changes)


def prepare(rows):
    return prepare_quality_opt_in_rows(rows, 'Fair+', allow_fair_quality=True, target_exposure='Coffee')


def test_fair_sensitivity_preserves_sex_and_ranks_extremes_then_adjustment():
    studies = [
        fair('dose', Gender='Female', comparison_type='per unit', adjusted_model='fully adjusted'),
        fair('partial', Gender='Female', adjusted_model='age-adjusted', **{'Sample Size': 240}),
        fair('full', Gender='Female', adjusted_model='fully adjusted'),
        fair('male', Gender='Male'), fair('overall', Gender='Mixed'),
        fair('held', Gender='Male', adjusted_model='fully adjusted', manual_review=True),
    ]
    original = deepcopy(studies)
    chosen = [r for r in prepare(studies) if r.get('fair_quality_opted_in')]
    assert [row['Effect ID'] for row in chosen] == ['full', 'male', 'overall']
    for sex, winner in [('both', 'overall'), ('male', 'male'), ('female', 'full')]:
        assert select_estimates(pd.DataFrame(chosen), sex)['Effect ID'].tolist() == [winner]
    assert studies == original
    assert not any(row.get('fair_quality_opted_in') for row in prepare_quality_opt_in_rows(studies))


def test_ordinary_record_only_occupies_matching_population_and_sex():
    good = {'PMID': '917', 'Gender': 'Male', 'Quality Score': 'Good', 'independent_population_id': 'A',
            'Effect Type': 'RR', 'Effect Size': 1.1, 'Lower CI': .8, 'Upper CI': 1.4}
    studies = [good, fair('same', Gender='Male', independent_population_id='A'),
               fair('women', Gender='Female', independent_population_id='A'),
               fair('other', Gender='Male', independent_population_id='B')]
    assert [r['Effect ID'] for r in prepare(studies) if r.get('fair_quality_opted_in')] == ['women', 'other']


def test_unknown_article_identifiers_do_not_define_a_shared_population():
    records = [fair('one', PMID='-'), fair('two', PMID='-')]
    assert [r['Effect ID'] for r in prepare(records) if r.get('fair_quality_opted_in')] == ['one', 'two']
