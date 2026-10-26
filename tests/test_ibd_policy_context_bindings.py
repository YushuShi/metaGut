"""Source-unavailability receipts must belong to the original human context."""
import copy
import csv
import json
import tempfile
import unittest
from pathlib import Path

from scripts import ibd_policy_release as policy
from scripts.screening_contract import digest_json


class SourceContextBindingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run = Path(temporary.name) / 'campaign'
        self.cid = '100|Tea|Ulcerative colitis (UC)'
        article = {'context_id': self.cid, 'pmid': '100', 'pmcid': '', 'exposure': 'Tea',
                   'disease': 'Ulcerative colitis (UC)', 'title': 'Study 100', 'doi': '10.1/100'}
        self.response = {'status': 'unavailable', 'verified': True, 'reason': policy.UNAVAILABLE_REASON,
                         'receipts': {'pmid': '100', 'route': 'NCBI ELink pubmed_pmc', 'checked_at': '2026-10-25'}}
        request = {'article': article, 'version': 'test'}
        self.operation = {'status': 'complete', 'request': request, 'request_digest': digest_json(request),
                          'response': self.response, 'response_digest': digest_json(self.response)}
        self.path = (self.run / 'reconciliation/astra' / digest_json(self.cid) / 'source' /
                     self.operation['request_digest'] / 'attempt-0001.json')
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(self.operation))
        reason = 'Abstract insufficient; full text verified unavailable: ' + policy.UNAVAILABLE_REASON
        self.record = {**article, 'manual_review_pending': True, 'final_decision_source': 'human_review',
                       'reconciliation': {'full_text_available': False, 'full_text_required': True,
                          'unresolved_reason': reason, 'full_text_source': copy.deepcopy(self.response),
                          'receipts': [{'path': str(self.path), 'request_digest': self.operation['request_digest'],
                                        'response_digest': self.operation['response_digest'], 'cached': False}]}}
        with (self.run / 'reconciliation/human_review.csv').open('w', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=['context_id', 'pmid', 'full_text_available', 'unresolved_reason'])
            writer.writeheader()
            writer.writerow({'context_id': self.cid, 'pmid': '100', 'full_text_available': 'False',
                             'unresolved_reason': reason})

    def test_native_and_compact_projection_bind_without_mutating_any_file(self):
        before = {p: p.read_bytes() for p in self.run.rglob('*') if p.is_file()}
        report = policy.validate_source_context_bindings(self.run, iter([self.record]))
        self.assertTrue(report['valid'])
        self.assertEqual(report['validated_contexts'], 1)
        self.assertEqual(report['validated_articles'], 1)
        policy._verify_digest(report)
        articles, _, _ = policy.verified_unavailable_articles(self.run)
        derived = policy.apply_article_source_skip(self.record, articles['100'])
        self.assertFalse(derived['manual_review_pending'])
        self.assertEqual(policy.validate_source_context_bindings(self.run, [derived]), report)
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_every_human_context_must_be_encountered_exactly_once(self):
        for records in ([], [self.record, self.record]):
            with self.subTest(records=len(records)), self.assertRaises(ValueError):
                policy.validate_source_context_bindings(self.run, records)

    def test_wrong_identity_pending_source_status_or_original_reason_is_rejected(self):
        for field, value in (('pmid', '101'), ('manual_review_pending', False),
                             ('final_decision_source', 'agreement')):
            record = copy.deepcopy(self.record); record[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                policy.validate_source_context_bindings(self.run, [record])
        for field, value in (('full_text_available', True), ('full_text_required', False),
                             ('unresolved_reason', 'Another reason')):
            record = copy.deepcopy(self.record); record['reconciliation'][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                policy.validate_source_context_bindings(self.run, [record])

    def test_source_reference_and_saved_source_body_must_exactly_match(self):
        for field, value in (('path', str(self.run / 'another.json')), ('request_digest', 'wrong'),
                             ('response_digest', 'wrong')):
            record = copy.deepcopy(self.record)
            record['reconciliation']['receipts'][0][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'exact sealed source-operation'):
                policy.validate_source_context_bindings(self.run, [record])
        record = copy.deepcopy(self.record)
        record['reconciliation']['full_text_source']['receipts']['checked_at'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'exact sealed source-operation'):
            policy.validate_source_context_bindings(self.run, [record])

    def test_native_context_directory_is_required(self):
        target = self.run / 'reconciliation/astra/wrong/source' / self.path.parent.name / self.path.name
        target.parent.mkdir(parents=True)
        self.path.rename(target)
        with self.assertRaisesRegex(ValueError, 'non-native context path'):
            policy.validate_source_context_bindings(self.run, [self.record])

    def test_self_consistent_new_operation_cannot_replace_sealed_source_response(self):
        altered = copy.deepcopy(self.operation)
        altered['response']['receipts']['checked_at'] = 'changed'
        altered['response_digest'] = digest_json(altered['response'])
        self.path.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError, 'exact sealed source-operation'):
            policy.validate_source_context_bindings(self.run, [self.record])

    def test_source_request_article_and_projection_original_disposition_are_bound(self):
        altered = copy.deepcopy(self.record); altered['title'] = 'Another article'
        with self.assertRaisesRegex(ValueError, 'request article differs'):
            policy.validate_source_context_bindings(self.run, [altered])
        articles, _, _ = policy.verified_unavailable_articles(self.run)
        derived = policy.apply_article_source_skip(self.record, articles['100'])
        derived['source_availability_policy']['original_disposition']['manual_review_pending'] = False
        with self.assertRaisesRegex(ValueError, 'original human-review disposition'):
            policy.validate_source_context_bindings(self.run, [derived])


if __name__ == '__main__':
    unittest.main()
