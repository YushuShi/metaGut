"""Bounded source-policy derivation with synthetic sealed records only."""
import copy
import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts import ibd_policy_release as policy
from scripts.screening_contract import digest_json


class StreamingReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'source.json'

    def test_every_tiny_chunk_boundary_preserves_escaped_unicode_and_numbers(self):
        rows = [{'text': 'quoted "braces}\\line\n café 🫖', 'nested': [True, None, {'x': 'a\\"b'}]},
                123456789, -1.2345e-12, '[]{} escaped \\', False]
        value = {'before': {'message': 'header'}, 'results': rows, 'after': {'count': len(rows)}}
        self.path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        for chunk in range(1, 31):
            metadata = {}
            with self.subTest(chunk=chunk):
                self.assertEqual(list(policy.iter_json_array_items(self.path, chunk_size=chunk,
                                                                  metadata=metadata)), rows)
                self.assertEqual(metadata['after'], value['after'])
                self.assertEqual(metadata['before'], value['before'])
                self.assertNotIn('results', metadata)
                self.assertEqual(metadata[policy._STREAM_HASH_KEY], hashlib.sha256(self.path.read_bytes()).hexdigest())

    def test_empty_array_and_other_nested_arrays_do_not_confuse_reader(self):
        self.path.write_text('{"other":[{"results":[1,2]}],"results":[],"tail":12345}')
        metadata = {}
        self.assertEqual(list(policy.iter_json_array_items(self.path, chunk_size=1, metadata=metadata)), [])
        self.assertEqual(metadata['tail'], 12345)

    def test_malformed_truncated_duplicate_and_trailing_data_fail(self):
        invalid = ('{"results":[{"x":"unterminated}', '{"results":[1,]}',
                   '{"results":[],"results":[]}', '{"results":[]} false',
                   '{"not_results":[]}', '{"results":{}}')
        for text in invalid:
            self.path.write_text(text)
            with self.subTest(text=text), self.assertRaises(ValueError):
                list(policy.iter_json_array_items(self.path, chunk_size=3))

    def test_one_oversized_value_is_rejected_without_unbounded_buffer(self):
        self.path.write_text(json.dumps({'results': [{'text': 'x'*10000}]}))
        with self.assertRaisesRegex(ValueError, 'streaming bound'):
            list(policy.iter_json_array_items(self.path, chunk_size=7, max_value_characters=100))
        self.path.write_text('{"results":[1x' + 'y'*10000 + ']}')
        with self.assertRaisesRegex(ValueError, 'streaming bound'):
            list(policy.iter_json_array_items(self.path, chunk_size=7, max_value_characters=100))


class PolicyReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name)/'campaign'
        self.run.mkdir()
        self.cid = '100|Tea|Ulcerative colitis (UC)'
        self.records = [self.record('100', 'Tea', display=False, pending=True),
                        self.record('100', 'Coffee', display=True),
                        self.record('200', 'Tea', display=True, numeric_difference=True),
                        self.record('300', 'Zinc', display=False),
                        self.record('400', 'Dairy', display=False, additional=True)]
        self.write_native()
        self.write_human()
        self.write_source_proof()

    def save(self, relative, value):
        path = self.run/relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n')
        return path

    @staticmethod
    def record(pmid, exposure, *, display, pending=False, numeric_difference=False, additional=False):
        cid = f'{pmid}|{exposure}|Ulcerative colitis (UC)'
        extraction = {'effect_type': 'OR', 'effect_size': .8, 'ci_lower': .6, 'ci_upper': 1.0,
                      'total_n': 100, 'cases': 20, 'comparison_type': 'Daily vs none',
                      'adjusted_model': 'Age and body mass index'}
        left = {'final_status': 'INCLUDE_META' if display or pending else 'EXCLUDE',
                'eligibility': 'INCLUDE' if display or pending else 'EXCLUDE',
                'reason': 'Primary saved reason', 'exclusion_code': None if display or pending else 'S1-REVIEW',
                'extraction': extraction if display or pending else None,
                'jbi': {'grade': 'Moderate', 'score_percent': 60, 'answers': {'q1': 'Yes'}} if display or pending else None}
        right = copy.deepcopy(left)
        right['reason'] = 'Comparison saved reason'
        if numeric_difference:
            right['extraction']['effect_size'] = .9
            right['extraction']['total_n'] = 101
            right['extraction']['adjusted_model'] = 'Age and BMI'
        if pending:
            right.update(final_status='EXCLUDE', eligibility='EXCLUDE', exclusion_code='S2-WRONG-OUTCOME')
        r2left, r2right = copy.deepcopy(left), copy.deepcopy(right)
        return {'context_id': cid, 'pmid': pmid, 'exposure': exposure,
                'disease': 'Ulcerative colitis (UC)', 'cancer': 'Ulcerative colitis (UC)',
                'title': 'Study ' + pmid, 'doi': '10.1/' + pmid, 'publication_year': '2020',
                'final_status': None if pending else 'INCLUDE_META' if display else 'EXCLUDE',
                'final_classification': None if pending else 'include' if display else 'exclude',
                'eligibility': None if pending else 'INCLUDE' if display else 'EXCLUDE',
                'display': display, 'display_eligible': display, 'pool': False, 'poolable': False,
                'scientific_pooling_eligible': False, 'manual_review_pending': pending,
                'operational_pending': False, 'reason': 'Saved reconciliation reason',
                'final_decision_source': 'human_review' if pending else 'agreement',
                'pipeline_records': {'chatgpt': left, 'validation': right},
                'pipeline_rounds': {'chatgpt': {'round2': r2left}, 'validation': {'round2': r2right}},
                'reconciliation': {'astra_abstract': {'decision': 'include', 'confidence': 'medium',
                                                       'reason': 'Saved Astra evidence'},
                                   'additional_reviews': {'source': 'retained variation'} if additional else None}}

    def write_native(self):
        packet = {'version': 'test-native', 'sealed': True, 'scientific_review_complete': False,
                  'summary': {'candidate_contexts': len(self.records), 'human_review': 1},
                  'results': self.records, 'operational_errors': []}
        packet['packet_digest'] = digest_json(packet)
        path = self.save('reconciliation/combined_final_screening.json', packet)
        sha = policy._sha(path)
        seal = {'schema_version': 1, 'stage': 'reconcile', 'campaign': self.run.name, 'outputs': {
            'run:reconciliation/combined_final_screening.json': sha}}
        seal['receipt_digest'] = digest_json(seal)
        self.save('stage_receipts/reconcile.json', seal)
        return sha

    def write_human(self):
        path = self.run/'reconciliation/human_review.csv'
        columns = ['context_id', 'pmid', 'full_text_available', 'human_review_decision', 'human_review_notes']
        with path.open('w', newline='') as out:
            writer = csv.DictWriter(out, fieldnames=columns)
            writer.writeheader()
            writer.writerow({'context_id': self.cid, 'pmid': '100', 'full_text_available': 'False',
                             'human_review_notes': 'Preserve prior reviewer note'})

    def write_source_proof(self, *, verified=True, route='NCBI ELink pubmed_pmc'):
        request = {'article': {'context_id': self.cid, 'pmid': '100', 'pmcid': ''}, 'version': 'test'}
        response = {'status': 'unavailable', 'verified': verified, 'reason': policy.UNAVAILABLE_REASON,
                    'receipts': {'pmid': '100', 'route': route, 'checked_at': '2026-10-25'}}
        packet = {'status': 'complete', 'request': request, 'request_digest': digest_json(request),
                  'response': response, 'response_digest': digest_json(response)}
        return self.save(f'reconciliation/astra/context/source/{packet["request_digest"]}/attempt-0001.json', packet)

    def prepare(self, **kwargs):
        return policy.prepare_source_skip_release(self.run, chunk_size=11, **kwargs)

    def test_article_policy_compact_projection_and_csv_intermediates_preserve_original(self):
        source = self.run/'reconciliation/combined_final_screening.json'
        source_bytes = source.read_bytes()
        human_bytes = (self.run/'reconciliation/human_review.csv').read_bytes()
        manifest = self.prepare(expected_counts={'source_total_contexts': 5,
            'policy_skipped_articles': 1, 'policy_skipped_contexts': 2,
            'displayed_contexts': 1, 'suppressed_display_contexts': 1,
            'suppressed_poolable_contexts': 0, 'human_review_pending_contexts': 0})
        generation = self.run/manifest['generation']
        projection = policy._read(generation/'publication_projection.json')
        self.assertEqual(projection['kind'], 'compact_publication_projection')
        self.assertFalse(projection['native_full_reconciliation'])
        self.assertEqual(projection['source_total_contexts'], 5)
        self.assertEqual(len(projection['results']), 3)
        self.assertNotIn('packet_digest', projection)
        policy._verify_digest(projection, 'projection_digest')
        skipped = [x for x in projection['results'] if x.get('policy_skip')]
        self.assertEqual(len(skipped), 2)
        for row in skipped:
            original = next(x for x in self.records if x['context_id'] == row['context_id'])
            self.assertEqual(row['pipeline_records'], original['pipeline_records'])
            self.assertEqual(row['reconciliation'], original['reconciliation'])
            self.assertEqual(row['final_status'], 'EXCLUDE')
            self.assertFalse(row['display'])
            self.assertFalse(row['pool'])
            self.assertFalse(row['manual_review_pending'])
            self.assertEqual(row['source_availability_policy']['user_instruction'], policy.USER_INSTRUCTION)
        table = policy._read(generation/'discrepancy_rows.json')
        self.assertEqual(table['row_count'], 4)
        self.assertFalse(table['csv_authored'])
        self.assertIn('chatgpt_r2_decision', table['columns'])
        self.assertIn('validation_r3_extraction_json', table['columns'])
        self.assertEqual(table['columns'][-2:], ['human_review_decision', 'human_review_notes'])
        pending = next(x for x in table['rows'] if x['context_id'] == self.cid)
        self.assertEqual(pending['human_review_notes'], 'Preserve prior reviewer note')
        self.assertFalse(pending['eligibility_review_blocking'])
        detail = next(x for x in table['rows'] if x['pmid'] == '200')
        self.assertEqual(detail['review_status'], 'detail_discrepancy_nonblocking')
        differences = json.loads(detail['differences_json'])
        self.assertIn('total_n', differences['final']['quantitative'])
        self.assertIn('adjusted_model', differences['final']['metadata_text'])
        self.assertEqual(next(x for x in projection['results'] if x['pmid']=='200'), self.records[2])
        skipped_table = policy._read(generation/'skipped_article_rows.json')
        self.assertEqual(skipped_table['row_count'], 1)
        self.assertEqual(skipped_table['rows'][0]['context_count'], 2)
        self.assertEqual(skipped_table['rows'][0]['prior_displayed_context_count'], 1)
        self.assertEqual(source.read_bytes(), source_bytes)
        self.assertEqual((self.run/'reconciliation/human_review.csv').read_bytes(), human_bytes)
        self.assertEqual(list(generation.glob('*.csv')), [])
        before = {p.name: p.read_bytes() for p in generation.iterdir()}
        self.assertEqual(self.prepare(), manifest)
        self.assertEqual(before, {p.name: p.read_bytes() for p in generation.iterdir()})

    def test_blank_pmcid_or_network_failure_is_not_unavailability_proof(self):
        source = next((self.run/'reconciliation/astra').glob('*/source/*/attempt-*.json'))
        source.unlink()
        with self.assertRaisesRegex(ValueError, 'own verified source receipt'):
            self.prepare()
        self.write_source_proof(verified=False)
        with self.assertRaisesRegex(ValueError, 'exact verified official'):
            self.prepare()
        self.assertFalse((self.run/'policy_generations').exists())

    def test_sealed_original_tamper_is_rejected_without_generation(self):
        source = self.run/'reconciliation/combined_final_screening.json'
        source.write_bytes(source.read_bytes()+b' ')
        with self.assertRaisesRegex(ValueError, 'differ from the sealed'):
            self.prepare()
        self.assertFalse((self.run/'policy_generations').exists())

    def test_wrong_expected_counts_and_policy_generation_escape_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'differs from expected'):
            self.prepare(expected_counts={'policy_skipped_contexts': 99})
        with self.assertRaisesRegex(ValueError, 'isolated under this run'):
            self.prepare(generation=self.run.parent/'outside')
        self.assertFalse((self.run/'policy_generations').exists())

    def test_source_stage_seal_identity_must_match_campaign_and_reconciliation(self):
        path = self.run/'stage_receipts/reconcile.json'
        original = policy._read(path)
        for field, value in (('stage', 'publish'), ('campaign', 'another-campaign')):
            changed = {**original, field: value}
            changed['receipt_digest'] = digest_json({key: value for key, value in changed.items()
                                                     if key != 'receipt_digest'})
            self.save('stage_receipts/reconcile.json', changed)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'another stage or campaign'):
                self.prepare()

    def test_changed_generation_and_changed_input_evidence_block_immutable_resume(self):
        manifest = self.prepare()
        output = self.run/manifest['generation']/'discrepancy_rows.json'
        original = output.read_bytes()
        output.write_bytes(original+b' ')
        with self.assertRaisesRegex(ValueError, 'artifact changed'):
            self.prepare()
        output.write_bytes(original)
        human = self.run/'reconciliation/human_review.csv'
        human.write_bytes(human.read_bytes()+b'\n')
        with self.assertRaisesRegex(ValueError, 'input evidence changed'):
            self.prepare()


if __name__ == '__main__':
    unittest.main()
