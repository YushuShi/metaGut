"""New-scope retrieval, saved UI, and numerical guards without live requests."""
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

import app as web_app
import meta_analysis
from digestive_cancer_config import (
    baseline_risk_for_disease, digestive_cancer_queries, get_disease_alias,
)
from nonmalignant_disease_config import DISEASES, NEW_DISEASES, disease_queries
from scripts import monthly_evidence_update as monthly


class NewDiseaseSearchTests(unittest.TestCase):
    def test_each_supplied_alias_and_mesh_uses_the_existing_query_builder(self):
        expected_alias_counts = (12, 13, 8, 10)
        queries = disease_queries()
        for (name, record), count in zip(DISEASES.items(), expected_alias_counts):
            with self.subTest(disease=name):
                self.assertEqual(len(record['aliases']), count)
                self.assertEqual(get_disease_alias(name)['query'], queries[name])
                for alias in record['aliases']:
                    self.assertIn(f'"{alias}"[Title/Abstract]', queries[name])
                for mesh in record['mesh_terms']:
                    self.assertIn(f'"{mesh}"[MeSH Terms]', queries[name])
                jobs = monthly.build_search_jobs({'Coffee': ['coffee', 'caffeine']}, {name: queries[name]})
                self.assertEqual(jobs, [('Coffee', name, monthly.build_query(['coffee', 'caffeine'], queries[name]))])

    def test_forbidden_standalone_terms_are_not_retrieval_aliases(self):
        forbidden = {'fatty liver', 'hepatic steatosis', 'MASH', 'NASH',
                     'cholecystitis', 'diverticulosis', 'pancreatitis'}
        for record in DISEASES.values():
            self.assertFalse({value.casefold() for value in record['aliases']} & {value.casefold() for value in forbidden})
        for broad in forbidden:
            self.assertNotIn(f'"{broad}"[Title/Abstract]', '\n'.join(disease_queries().values()))

    def test_default_campaign_remains_the_same_23_cancer_scopes(self):
        self.assertEqual(len(digestive_cancer_queries()), 23)
        self.assertEqual(monthly.CANCER_QUERIES, digestive_cancer_queries())
        self.assertFalse(set(NEW_DISEASES) & set(monthly.CANCER_QUERIES))

    def test_new_ui_scopes_are_appended_without_invented_reference_risks(self):
        scopes = web_app.load_disease_scopes()
        original_scopes = [row for row in scopes if row['value'] in NEW_DISEASES]
        self.assertEqual([row['value'] for row in original_scopes], list(NEW_DISEASES))
        for row in original_scopes:
            self.assertIsNone(row['incidence_percent'])
            self.assertIsNone(baseline_risk_for_disease(row['value']))
            self.assertEqual(row['children'], [])
            self.assertTrue(row['nonmalignant'])


def study(pmid, status='include', effect=.8):
    return {'Study': f'Author et al. (2025) [{pmid}]', 'PMID': str(pmid),
            'Reference': 'Coffee consumption and acute pancreatitis incidence',
            'Link': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/', 'Design': 'Prospective cohort',
            'Effect Size': effect, 'Lower CI': effect * .8, 'Upper CI': effect * 1.2,
            'Effect Type': 'RR', 'SE': .1, 'Sample Size': 1000, 'Cases': 100,
            'Quality Score': 'Good', 'Quality %': 90, 'final_status': status,
            'policy_poolable': True, 'pool': True, 'scientific_pooling_eligible': True,
            'subexposure_pooling_selected': True, 'Primary Estimate': True}


class NewDiseasePoolingTests(unittest.TestCase):
    def test_nonpoolable_and_excluded_cannot_change_numerical_result(self):
        rows = [study(1), study(2, 'eligible but not poolable', 4), study(3, 'EXCLUDE', 8)]
        original = copy.deepcopy(rows)
        frame = pd.DataFrame(rows)
        with mock.patch.object(meta_analysis, 'get_funnel_interpretation', side_effect=AssertionError('No model request')):
            result = meta_analysis.perform_meta_analysis(frame, 'Acute pancreatitis', 'Coffee',
                df_all=frame, generate_plots=False)
        self.assertTrue(result['success'])
        self.assertAlmostEqual(result['headline']['pooled_es'], .8)
        self.assertEqual([row['PMID'] for row in result['studies']], ['1', '2'])
        self.assertEqual(result['studies'][1]['final_status'], 'eligible but not poolable')
        conversion = result['effect_size_conversion']
        self.assertIsNone(conversion['baseline_risk'])
        self.assertIsNone(conversion['baseline_risk_percent'])
        self.assertEqual(conversion['baseline_source'], 'No supplied reference risk')
        self.assertEqual(rows, original)

    def test_entirely_nonpoolable_evidence_still_displays(self):
        row = study(2, 'ELIGIBLE_NOT_POOLABLE')
        row.update(pool=False, policy_poolable=False, scientific_pooling_eligible=False)
        result = meta_analysis.perform_meta_analysis(pd.DataFrame([row]), NEW_DISEASES[0],
            'Coffee', generate_plots=False)
        self.assertTrue(result['success'])
        self.assertIsNone(result['headline'])
        self.assertEqual(result['studies'][0]['PMID'], '2')

    def test_explicit_false_flags_block_even_an_include_status(self):
        for field in ('pool', 'policy_poolable', 'scientific_pooling_eligible', 'Primary Estimate'):
            with self.subTest(field=field):
                row = study(1)
                row[field] = False
                result = meta_analysis.perform_meta_analysis(pd.DataFrame([row]),
                    'Acute pancreatitis', 'Coffee', generate_plots=False)
                self.assertIsNone(result['headline'])
                self.assertEqual(len(result['studies']), 1)

    def test_native_rr_and_irr_work_for_all_four_new_diseases(self):
        for disease in NEW_DISEASES:
            for kind in ('RR', 'IRR'):
                with self.subTest(disease=disease, kind=kind):
                    self.assertEqual(meta_analysis.convert_effect_to_rr(.8, kind, disease), .8)

    def test_no_baseline_or_hr_studies_remain_visible_without_pooling(self):
        for kind in ('OR', 'HR'):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(ValueError, 'reference risk'):
                    meta_analysis.convert_effect_to_rr(.8, kind, NEW_DISEASES[0])
                row = study(1)
                row['Effect Type'] = kind
                result = meta_analysis.perform_meta_analysis(pd.DataFrame([row]), NEW_DISEASES[0],
                    'Coffee', generate_plots=False)
                self.assertIsNone(result['headline'])
                self.assertEqual(result['studies'][0]['Effect Type'], kind)
                self.assertTrue(result['studies'][0]['ui_display_only'])

    def test_supplied_reference_risk_keeps_existing_conversion_available(self):
        with mock.patch.object(meta_analysis, 'baseline_risk_for_disease', return_value=.1):
            self.assertAlmostEqual(meta_analysis.convert_effect_to_rr(.8, 'OR', NEW_DISEASES[0]), .8 / (.9 + .08))

    def test_saved_new_scope_results_load_without_touching_old_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / 'historical' / 'unchanged.json'
            legacy.parent.mkdir()
            legacy.write_text('{"saved": "immutable"}')
            before = hashlib.sha256(legacy.read_bytes()).hexdigest()
            with (mock.patch.object(web_app, 'NONMALIGNANT_RESULTS_DIR', str(root / 'new')),
                  mock.patch.object(web_app, 'CACHE_DIR', str(root / 'historical')),
                  mock.patch.object(web_app, 'LOG_FILE', str(root / 'runtime.log')),
                  mock.patch.object(web_app.meta_analysis, 'get_canonical_name', return_value='Coffee')):
                cache = Path(web_app.get_cache_path('Acute pancreatitis', 'Coffee', 'Incidence', True))
                self.assertEqual(cache, root / 'new/Cached_results/coffee/acute_pancreatitis_incidence_true_core.json')
                cache.parent.mkdir(parents=True)
                cache.write_text(json.dumps({'success': True, 'canonical_track': 'combined',
                    'disease': 'Acute pancreatitis', 'exposure': 'Coffee', 'endpoint': 'Incidence',
                    'studies': [study(2, 'ELIGIBLE_NOT_POOLABLE')], 'headline': None}))
                cache_before = hashlib.sha256(cache.read_bytes()).hexdigest()
                response = web_app.app.test_client().post('/analyze', json={
                    'disease': 'Acute pancreatitis', 'exposure': 'Coffee', 'exclude_meta': True})
                self.assertEqual(response.status_code, 200, response.get_json())
                result = response.get_json()
                self.assertEqual(len(result['studies']), 1)
                self.assertIsNone(result['headline'])
                self.assertEqual(hashlib.sha256(cache.read_bytes()).hexdigest(), cache_before)
            self.assertEqual(hashlib.sha256(legacy.read_bytes()).hexdigest(), before)


if __name__ == '__main__':
    unittest.main()
