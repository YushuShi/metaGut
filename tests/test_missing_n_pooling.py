"""Regression tests for reported CIs with an unknown analytic sample size."""
import unittest

import pandas as pd

import meta_analysis
from case_counts import meets_minimum
from scripts import apply_astra_adjudication as abstract
from scripts import astra_fulltext_common as fulltext
from scripts import fair_quality_selection as fair
from scripts import monthly_evidence_update as monthly
from scripts import reconcile_screening_tracks as reconcile
from scripts import screening_contract as contract
from scripts import subexposure_policy as hierarchy


VERIFIED = dict(exact=True, two_sided=True, same_estimate=True, same_model=True,
                same_stratum=True, test="two-sided Wald")


class MissingSampleSizeTests(unittest.TestCase):
    def test_usable_uncertainty_does_not_require_sample_size(self):
        for raw, expected in [
            (dict(effect_size=1.2, ci_lower=1.0, ci_upper=1.44), True),
            (dict(ci_lower=1.0, ci_upper=1.44), True),
            (dict(effect_size=1.2, p_value=.03, p_value_provenance=VERIFIED), True),
            (dict(effect_size=1.2, p_value=.03, p_value_provenance=VERIFIED, total_n=400), True),
            (dict(effect_size=1.2, ci_lower=1.0, ci_upper=1.44, total_n=0), False),
        ]:
            with self.subTest(raw=raw):
                ext = monthly.normalize_effective_extraction(dict(effect_type='RR', **raw))
                self.assertEqual(monthly.is_poolable(ext, {'grade': 'Moderate'}), expected)
                self.assertFalse(monthly.is_poolable(ext, {'grade': 'Fair'}))
                self.assertEqual(abstract.coherent(ext), expected)
                self.assertEqual(fulltext.coherent(ext), expected)
                record = reconcile.effective_for_combined(dict(
                    pmid='1', exposure='Tea', cancer='Colorectal cancer',
                    extraction=ext, jbi={'grade': 'Good'}))
                self.assertEqual(record['poolable_after_policy'], expected)
                item = reconcile.candidate(record, record['extraction'], 'chatgpt', 0)
                row = reconcile.app_row(item)
                self.assertEqual(row['policy_poolable'], expected)
                self.assertEqual(hierarchy.eligible_for_selection(row), expected)
                row.update({'Quality Score': 'Fair', 'policy_poolable': False,
                            'Primary Estimate': False,
                            'display_only_reason': 'Eligible study; JBI Fair is below the default pooling threshold.'})
                self.assertEqual(fair.eligible_for_user_selection(row), expected)
                self.assertFalse(fair.eligible_for_user_selection(dict(row, manual_review=True)))

    def test_standalone_interval_does_not_inherit_n_or_change_sealed_decisions(self):
        previous = monthly.normalize_effective_extraction(
            dict(effect_type='RR', effect_size=1.1, ci_lower=.9, ci_upper=1.3, total_n=400))
        ext, source = contract.merge_r3_estimate_bundle(
            previous, dict(effect_type='RR', ci_lower=1., ci_upper=1.44, needs_inversion=False),
            reaffirms_r2_estimate=False, claimed_r2_identity_digest=None)
        self.assertEqual(source, 'r3_new_estimate')
        self.assertIsNone(ext['total_n'])
        self.assertAlmostEqual(ext['effect_size'], 1.2)
        self.assertEqual(monthly.important_missing_fields(ext), [])
        self.assertEqual(monthly.important_missing_fields(ext, sealed_required_n=True), ['total_n'])
        completed, _ = contract.merge_r3_estimate_bundle(
                previous, dict(effect_type='RR', effect_size=1.2, p_value=.03, p_value_provenance=VERIFIED, needs_inversion=False),
                reaffirms_r2_estimate=False, claimed_r2_identity_digest=None)
        self.assertIsNone(completed['total_n'])
        self.assertEqual(monthly.important_missing_fields(completed), [])
        self.assertEqual(monthly.important_missing_fields(completed, sealed_p_required_n=True), ['total_n'])
        self.assertEqual(monthly.important_missing_fields(ext, sealed_p_required_n=True), [])

    def test_unknown_counts_preserve_inverse_variance_result(self):
        rows = [{'Study': f'Trial {i}', 'PMID': str(i+1), 'Effect Type': 'RR',
                 'Effect Size': ratio, 'Lower CI': ratio * .8, 'Upper CI': ratio * 1.2,
                 'SE': .1, 'Quality Score': 'Good', 'Design': 'Prospective cohort'}
                for i, ratio in enumerate((.75, 1.32))]
        def pool(records):
            result = meta_analysis.perform_meta_analysis(
                pd.DataFrame(records), 'Colorectal cancer', 'Tea',
                generate_plots=False, return_pooling_rows=True)
            self.assertTrue(result.get('success'), result.get('error'))
            self.assertEqual(len(result['pooling_rows']), len(records))
            return result
        for count in (1, 2):
            known = pool([{**row, 'Sample Size': 1000, 'Cases': 100} for row in rows[:count]])
            unknown = pool(rows[:count])
            for key in ('pooled_es', 'ci_low', 'ci_upp'):
                self.assertEqual(known['headline'][key], unknown['headline'][key])
            for row in unknown['studies']:
                self.assertIsNone(row['Sample Size'])
                self.assertIsNone(row['Cases'])
                self.assertTrue(meets_minimum(row, 0))
                self.assertFalse(meets_minimum(row, 1))

    def test_sparse_nonmalignant_flags_keep_native_ratios(self):
        rows = [{'PMID': str(i + 1), 'Study': f'Trial {i}', 'Effect Type': kind,
                 'Effect Size': 1.2, 'Lower CI': 1., 'Upper CI': 1.44,
                 'Quality Score': 'Good', 'Design': 'Prospective cohort',
                 'SE': .1, 'ui_display_only': float('nan'), 'poolability_reason': float('nan')}
                for i, kind in enumerate(('RR', 'OR'))]
        result = meta_analysis.perform_meta_analysis(
            pd.DataFrame(rows), 'Ulcerative colitis (UC)', 'Tea',
            generate_plots=False, return_pooling_rows=True)
        self.assertTrue(result.get('success'), result.get('error'))
        self.assertEqual([r['PMID'] for r in result['pooling_rows']], ['1'])
