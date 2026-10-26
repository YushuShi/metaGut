"""Opt-in R3 variation adjudication preserves all reviews without new inference."""
import copy
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from scripts import nonmalignant_reconciliation as nr


class ReviewVariationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name) / 'reconciliation'
        self.cid = '35206479|Tea|Ulcerative colitis (UC)'
        self.abstract = 'The study assessed diet before incident ulcerative colitis.'
        self.full_quote = 'The complete article reports the adjusted estimate and appraisal evidence.'
        self.candidates = {'articles': [{
            'pmid': '35206479', 'pmcid': 'PMC8872579', 'title': 'Tea and ulcerative colitis',
            'abstract': self.abstract, 'published_date': '2022',
            'candidate_contexts': [{'exposure': 'Tea', 'cancer': 'Ulcerative colitis (UC)'}]}]}
        self.primary = {'results': [self.record('primary')]}
        self.validation = {'results': [self.record('validation')]}
        self.criteria = {'eligibility': 'Existing incidence criteria.', 'poolability': 'Existing JBI and ratio criteria.'}
        self.reviews = {'context_id': self.cid, 'trigger': 'r3_review_variation',
                        'reviews': [{
                            'usage_call_ordinal': index, 'raw_response_sha256': str(index) * 64,
                            'reason': 'RAW_FULL_TEXT_REVIEW_PROSE',
                            'extraction': {'effect_type': 'OR', 'effect_size': .53,
                                           'ci_lower': .35, 'ci_upper': .79, 'total_n': 571,
                                           'cases': 171, 'supporting_text': 'RAW_FULL_TEXT_QUOTE',
                                           'adjusted_model': 'FULL_TEXT_MODEL_DESCRIPTION'},
                            'jbi': {'answers': {'q1': 'FULL_TEXT_ANSWER_EXPLANATION'}},
                            'grade': 'Fair' if index in (2, 4) else 'Moderate',
                            'score_percent': 50 if index in (2, 4) else 60}
                                    for index in range(1, 7)]}
        self.model = Mock(side_effect=lambda request: self.decision(request['stage']))
        self.loader = Mock(return_value={'status': 'full_text', 'text': self.full_quote,
                                         'receipts': {'verified_source_sha256': 'verified-source'}})

    def record(self, label):
        return {'context_id': self.cid, 'pmid': '35206479', 'exposure': 'Tea',
                'cancer': 'Ulcerative colitis (UC)', 'final_status': nr.NATIVE[nr.INCLUDE],
                'reason': label + ' canonical rationale',
                'extraction': {'effect_type': 'OR', 'effect_size': .53, 'ci_lower': .35,
                               'ci_upper': .79, 'total_n': 571, 'cases': 171,
                               'adjusted_model': label + ' intact model'},
                'jbi': {'grade': 'Moderate', 'score_percent': 60},
                'pipeline_rounds': {'round2': {'reason': label + ' abstract review'},
                                    'round3': {'reason': label + ' canonical full review'}}}

    def decision(self, stage, *, confidence='high'):
        return {'decision': nr.INCLUDE, 'confidence': confidence,
                'reason': 'The verified source supports the decision.', 'full_text_needed': False,
                'evidence_quote': self.abstract if stage == 'abstract' else self.full_quote,
                'selected_pipeline': 'validation'}

    def reconcile(self, additional=True):
        return nr.reconcile(self.primary, self.validation, self.candidates, self.output,
                            self.model, self.loader, criteria=self.criteria,
                            poolability_check=lambda row: True,
                            additional_reviews_by_context={self.cid: self.reviews} if additional else None)

    def test_no_opt_in_preserves_original_digest_and_agreement_without_astra(self):
        expected = nr.digest({'primary': self.primary, 'validation': self.validation, 'candidates': self.candidates})
        self.assertEqual(nr.reconciliation_source_digest(self.primary, self.validation, self.candidates), expected)
        self.assertEqual(nr.reconciliation_source_digest(self.primary, self.validation, self.candidates, {}), expected)
        packet = self.reconcile(additional=False)
        self.assertEqual(packet['source_digest'], expected)
        self.assertFalse(packet['results'][0]['astra_required'])
        self.model.assert_not_called()
        self.loader.assert_not_called()

    def test_variation_forces_full_text_astra_despite_agreement_and_confident_abstract(self):
        before = copy.deepcopy((self.primary, self.validation, self.reviews))
        packet = self.reconcile()
        self.assertEqual([call.args[0]['stage'] for call in self.model.call_args_list], ['abstract', 'full_text'])
        self.loader.assert_called_once()
        row = packet['results'][0]
        self.assertTrue(row['astra_required'])
        self.assertEqual(row['reconciliation_scenario'], 'include_include')
        self.assertEqual(row['final_decision_source'], 'astra_full_text')
        self.assertEqual(row['selected_record'], self.validation['results'][0])
        self.assertEqual(row['extraction'], self.validation['results'][0]['extraction'])
        self.assertEqual(row['pipeline_records'], {'chatgpt': self.primary['results'][0],
                                                  'validation': self.validation['results'][0]})
        self.assertEqual((self.primary, self.validation, self.reviews), before)

    def test_abstract_has_six_numeric_grade_score_summaries_without_raw_prose(self):
        self.reconcile()
        request = self.model.call_args_list[0].args[0]
        summary = request['additional_reviews']
        self.assertEqual(summary['review_count'], 6)
        self.assertEqual([row['jbi_grade'] for row in summary['reviews']],
                         ['Moderate', 'Fair', 'Moderate', 'Fair', 'Moderate', 'Moderate'])
        self.assertEqual([row['jbi_score_percent'] for row in summary['reviews']], [60, 50, 60, 50, 60, 60])
        self.assertTrue(all(row['extraction']['effect_size'] == .53 for row in summary['reviews']))
        self.assertNotIn('RAW_FULL_TEXT', json.dumps(request))
        self.assertNotIn('FULL_TEXT_MODEL_DESCRIPTION', json.dumps(request))
        self.assertNotIn('FULL_TEXT_ANSWER_EXPLANATION', json.dumps(request))
        self.assertNotIn('full_text', request)

    def test_full_text_request_and_local_audit_retain_the_exact_six_raw_reviews(self):
        result = self.reconcile()
        request = self.model.call_args_list[1].args[0]
        self.assertEqual(request['additional_reviews'], self.reviews)
        self.assertEqual(request['additional_reviews_digest'], nr.digest(self.reviews))
        self.assertEqual(request['full_text'], self.full_quote)
        self.assertEqual(result['results'][0]['reconciliation']['additional_reviews'], self.reviews)
        saved = [json.loads(path.read_text()) for path in self.output.glob('astra/**/attempt-*.json')]
        self.assertTrue(any(item['request'].get('additional_reviews_digest') == nr.digest(self.reviews)
                            and item['request'].get('stage') == 'full_text' for item in saved))
        source_request = next(item['request'] for item in saved if 'stage' not in item['request'])
        self.assertEqual(source_request['additional_reviews_digest'], nr.digest(self.reviews))
        self.assertEqual(source_request['source_digest'], request['source_digest'])

    def test_legacy_attempts_key_also_yields_all_six_safe_summaries(self):
        self.reviews['attempts'] = self.reviews.pop('reviews')
        self.reconcile()
        self.assertEqual(self.model.call_args_list[0].args[0]['additional_reviews']['review_count'], 6)

    def test_uncertain_full_text_retains_variation_and_all_reviews_for_human_review(self):
        self.model.side_effect = lambda request: self.decision(
            request['stage'], confidence='medium' if request['stage'] == 'full_text' else 'high')
        result = self.reconcile()
        row = result['results'][0]
        self.assertTrue(row['manual_review_pending'])
        self.assertIsNone(row['final_status'])
        self.assertIn('R3 review variation', row['reconciliation']['unresolved_reason'])
        with (self.output / 'human_review.csv').open() as source:
            human = next(csv.DictReader(source))
        self.assertEqual(human['additional_review_trigger'], 'r3_review_variation')
        self.assertEqual(json.loads(human['additional_reviews_json']), self.reviews)
        self.assertEqual(human['additional_reviews_digest'], nr.digest(self.reviews))

    def test_unavailable_full_text_goes_to_human_even_after_high_confidence_abstract(self):
        self.loader.return_value = {'status': 'unavailable', 'verified': True,
                                   'reason': 'Official source unavailable.', 'receipts': {'source': 'proof'}}
        result = self.reconcile()
        self.assertEqual(self.model.call_count, 1)
        self.assertTrue(result['results'][0]['manual_review_pending'])
        self.assertIn('R3 review variation', result['results'][0]['reconciliation']['unresolved_reason'])

    def test_unchanged_variation_reuses_both_astra_receipts_without_new_calls(self):
        first = self.reconcile()
        second = self.reconcile()
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(self.loader.call_count, 1)
        self.assertEqual(first['source_digest'], second['source_digest'])
        self.assertTrue(all(receipt['cached'] for receipt in second['results'][0]['reconciliation']['receipts']))

    def test_changed_review_payload_changes_source_binding_and_blocks_cached_reconciliation(self):
        first = self.reconcile()
        self.reviews['reviews'][0]['raw_response_sha256'] = 'changed-raw-evidence-hash'
        changed = nr.reconciliation_source_digest(self.primary, self.validation, self.candidates,
                                                {self.cid: self.reviews})
        self.assertNotEqual(changed, first['source_digest'])
        with self.assertRaisesRegex(ValueError, 'input/criteria changed'):
            self.reconcile()
        self.assertEqual(self.model.call_count, 2)

    def test_invalid_mapping_fails_before_writes_or_model_calls(self):
        for mapping in ({'unknown-context': self.reviews}, {self.cid: {}},
                        {self.cid: {'context_id': 'wrong-context'}},
                        {self.cid: {'score': float('nan')}}, []):
            with self.subTest(mapping=mapping), self.assertRaises((ValueError, TypeError)):
                nr.reconcile(self.primary, self.validation, self.candidates, self.output,
                             self.model, self.loader, criteria=self.criteria,
                             additional_reviews_by_context=mapping)
        self.model.assert_not_called()
        self.assertFalse(self.output.exists())


if __name__ == '__main__':
    unittest.main()
