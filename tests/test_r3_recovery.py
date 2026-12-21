import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import build_poolability_effective_results as effective
from scripts import retry_unresolved_r3 as recovery
from scripts import run_claude_gemini_parallel_review as parallel


class EffectiveRecoveryPolicyTests(unittest.TestCase):
    def source(self):
        return {'context_id': '1|Coffee|Colorectal cancer', 'pmid': '1', 'pmcid': 'PMC1',
                'exposure': 'Coffee', 'cancer': 'Colorectal cancer', 'eligibility': 'INCLUDE',
                'needs_full_text': True, 'jbi': {'grade': 'Fair'},
                'extraction': {'effect_type': 'RR', 'effect_size': 1.4,
                               'ci_lower': 1.1, 'ci_upper': 1.8, 'total_n': 500}}

    def project(self, row, unresolved=None):
        return effective.effective(row, row, 'R2', effective.ROOT/'data/test.json', unresolved)

    def test_complete_fair_record_is_displayable_without_redundant_r3(self):
        row = self.source(); before = copy.deepcopy(row)
        result = self.project(row)
        self.assertEqual(result['final_status'], 'ELIGIBLE_NOT_POOLABLE')
        self.assertFalse(result['poolable_after_policy'])
        self.assertFalse(result['effective_r3_required'])
        self.assertTrue(result['r3_not_required_after_policy'])
        self.assertEqual(row, before)

    def test_fair_missing_quantitative_data_and_conflicts_stay_pending(self):
        row = self.source(); row['extraction']['ci_upper'] = None
        self.assertTrue(self.project(row)['effective_r3_required'])
        conflict = self.project(self.source(), [{'error': 'R3 changed an estimate it claimed to reaffirm'}])
        self.assertTrue(conflict['effective_r3_required'])
        self.assertEqual(conflict['final_status'], 'UNRESOLVED_R3')

    def test_astra_is_not_an_allowed_recovery_model(self):
        self.assertEqual(recovery.MODELS, {'chatgpt': 'gpt-5.6-luna', 'claude_gemini': 'gemini-3.7-flash'})

    def test_embargo_never_reads_or_fetches_full_text(self):
        with patch.object(parallel, '_configured_local_entrez') as network:
            with self.assertRaisesRegex(parallel.SourceVerificationProblem, 'SOURCE_EMBARGO'):
                recovery.source_for({'pmid':'41391639','pmcid':'PMC12917217'}, 'claude_gemini')
        network.assert_not_called()

    def test_continuous_r3_estimate_does_not_require_categorical_groups(self):
        base = effective.monthly.normalize_effective_extraction(self.source()['extraction'])
        estimate = {**base, 'comparison_direction': 'per_unit_increase',
                    'comparison_type': 'per 1 unit', 'comparison_group': None,
                    'reference_group': None, 'needs_inversion': False}
        result, source = parallel.screening_contract.merge_r3_estimate_bundle(
            base, estimate, reaffirms_r2_estimate=False, claimed_r2_identity_digest=None)
        self.assertEqual(source, 'r3_new_estimate')
        self.assertEqual(result['effect_size'], 1.4)

    def test_recovery_flag_repair_never_accepts_changed_key_numbers(self):
        base = self.source(); base['extraction']['total_n'] = None
        raw = {'context_id': base['context_id'], 'reaffirms_r2_estimate': True,
               'extraction': {**base['extraction'], 'total_n': 500, 'effect_size': 1.7}}
        with patch.object(parallel, '_normalise_r3_payload', side_effect=ValueError('R3 changed an estimate it claimed to reaffirm')):
            with self.assertRaisesRegex(ValueError, 'changed an estimate'):
                recovery.normalize_recovery_payload({'results': [raw]}, {base['context_id']: base},
                    pmcid='PMC1', source_sha256='abc', full_text_characters=10000)

    def test_explicit_incomplete_r3_is_completed_without_inventing_n(self):
        base = self.source()
        raw = {'context_id': base['context_id'], 'status': 'ELIGIBLE_NOT_POOLABLE', 'reason': 'No confidence interval or total sample size reported.',
               'extraction': {**base['extraction'], 'total_n': None, 'ci_lower': None, 'ci_upper': None}, 'jbi': {'grade': 'Fair'}}
        with patch.object(parallel, '_normalise_r3_payload', side_effect=ValueError('new R3 estimate lacks atomic identity fields: total_n')):
            with patch.object(recovery.monthly, 'normalise_jbi', return_value={'grade': 'Fair'}):
                result = recovery.normalize_recovery_payload({'results': [raw]}, {base['context_id']: base},
                    pmcid='PMC1', source_sha256='abc', full_text_characters=10000)[0]
        self.assertIsNone(result['extraction']['total_n'])
        self.assertEqual(result['final_status'], 'ELIGIBLE_NOT_POOLABLE')


if __name__ == '__main__':
    unittest.main()
