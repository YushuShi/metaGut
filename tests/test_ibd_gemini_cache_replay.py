"""Receipt-bound comparison replay tests; no network or model calls."""
import copy
import hashlib
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from scripts import ibd_gemini_cache_replay as replay
from scripts import monthly_evidence_update as monthly
from scripts import run_claude_gemini_parallel_review as review


def extraction(p_value=.04):
    return dict(effect_size=.90, effect_type='OR', ci_lower=.85, ci_upper=.94,
                p_value=p_value, total_n=234, cases=71,
                comparison_type='highest versus lowest intake', comparison_direction='higher_vs_lower',
                comparison_group='highest intake', reference_group='lowest intake', unit=None, scale=None,
                adjusted_model='adjusted model', subgroup=None, stratum=None, design='cohort',
                timing='prediagnostic', continent='Europe', exposure_measurement_type='dietary_intake',
                needs_inversion=False, supporting_text='The adjusted incidence odds ratio was reported.')


class GeminiCachedReplayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name)
        review.configure_screening_profile(models={'claude_r2': 'claude-opus-5-5', 'gemini_r3': 'gemini-3.8-flash'},
                                           efforts={'claude_r2': 'high', 'gemini_r3': 'high'})
        review.enable_gemini_cache_replay()
        self.addCleanup(review.clear_screening_profile)
        rows = [review.apply_parallel_r3_gate(dict(
            context_id=f'123|Fiber{i}|Ulcerative colitis (UC)', pmid='123', pmcid='PMC123',
            title='Diet and bowel disease', exposure=f'Fiber{i}', cancer='Ulcerative colitis (UC)',
            outcome='Incidence', eligibility='INCLUDE', reason='Full-text review required.',
            extraction=monthly.normalize_effective_extraction(extraction()), jbi={'grade': 'Fair'}))
            for i in range(6)]
        self.expected = {row['context_id']: row for row in rows[:5]}
        self.ids = sorted(self.expected)
        self.r2 = dict(status='complete', source_first_input_digest='r1', expected_contexts=6,
                       completed_contexts=6, results=rows)
        review.save_json(self.output / 'r1_pass_packet.json', {'pass': 6, 'input_digest': 'r1'})
        review.save_json(self.output / 'claude_r2_results.json', self.r2)
        body = 'Methods and results from the complete official article. ' * 150
        xml = (f'<article><front><article-meta><article-id pub-id-type="pmc">PMC123</article-id>'
               '<article-id pub-id-type="pmid">123</article-id><title-group>'
               '<article-title>Diet and bowel disease</article-title></title-group></article-meta></front>'
               f'<body><sec><p>{body}</p></sec></body></article>').encode()
        self.text, embedded = review.screening_contract.validate_and_extract_jats(
            xml, expected_pmcid='PMC123', expected_pmid='123', minimum_characters=5000)
        receipt = review._unified_source_receipt(
            pmcid='PMC123', pmid='123', source_format='jats_xml', source_route='fixture_official_jats',
            text=self.text, raw_bytes=xml, embedded_receipt=embedded, retrieval_requests=0)
        self.text, receipt = review._save_verified_source(self.output / 'verified_pmc_sources/PMC123',
                                    raw_path=self.output / 'verified_pmc_sources/PMC123/article.xml',
                                    raw_bytes=xml, text=self.text, receipt=receipt)
        self.source = review._register_r3_source(self.output, 'PMC123', '123', self.text, receipt)
        self.raw_rows = [dict(context_id=cid, status='INCLUDE_META', reason='Valid full-text result.',
                             reaffirms_r2_estimate=False, r2_estimate_identity_digest=None,
                             extraction=extraction('<.001'),
                             jbi={'checklist_type': 'case_control', 'answers': {
                                 f'q{i}': 'Yes' if i <= 8 else 'Unclear' for i in range(1, 11)}})
                         for cid in self.ids]
        accepted_expected = {rows[5]['context_id']: rows[5]}
        accepted_raw = copy.deepcopy(self.raw_rows[0]); accepted_raw['context_id'] = rows[5]['context_id']
        self.accepted = replay._normalize(review, json.dumps({'results': [accepted_raw]}),
                                         accepted_expected, self.text, self.source)[0]
        self.progress = dict(schema_version=2, status='partial', known_gated_contexts=6, completed_contexts=1,
                             source_manifest_digest=review.stable_digest({'PMC123': self.source}),
                             **review._r3_lineage(self.r2, rows), results=[self.accepted])
        review.save_json(self.output / 'gemini_r3_progress.json', self.progress)
        problem = dict(stage='gemini_r3', work_unit_key=review._work_unit_key('gemini_r3', self.ids),
                       context_ids=self.ids, error='Prior strict validation failed')
        review.save_json(self.output / 'screening_problem_ledger.json',
                         dict(schema_version=1, unresolved_count=1, unresolved=[problem], events=[]))
        self.records = []
        self.build_caches()

    def build_caches(self, *, first=None, second=None):
        payloads = [copy.deepcopy(first if first is not None else self.raw_rows),
                    copy.deepcopy(second if second is not None else self.raw_rows)]
        for row in payloads[1]:
            row['jbi']['answers']['q9'] = 'Yes'
        base = review._work_unit_key('gemini_r3', self.ids, self.source['sha256'])
        feedback = ''
        self.records = []
        for attempt, rows in enumerate(payloads, 1):
            _, digest = review._gateway_prompt_contract(
                stage='gemini_r3', model=review.GEMINI_R3_MODEL, system=monthly.FULL_TEXT_SYSTEM,
                prompt=review._r3_prompt(self.expected, self.text), schema=review._response_schema('gemini_r3'),
                last_feedback=feedback)
            raw = json.dumps({'results': rows})
            record = dict(schema_version=1, requested_at='2026-10-25T12:00:00-04:00',
                          received_at='2026-10-25T12:00:01-04:00', api_style='chat_completions',
                          schema_transport='prompt_embedded_schema_with_strict_local_validation',
                          response_format_omitted=True, request_id=f'request-{attempt}', safe_gateway_headers={},
                          stage='gemini_r3', model_requested=review.GEMINI_R3_MODEL,
                          model_reported=review.GEMINI_R3_MODEL,
                          request_parameters=review.screening_request_parameters('gemini_r3'),
                          reasoning_effort_reported='high', work_unit_key=base,
                          dispatch_work_unit_key=review._work_unit_key('gemini_r3', self.ids),
                          attempt=attempt, context_ids=self.ids,
                          exposure_weights=dict(Counter(row['exposure'] for row in self.expected.values())),
                          input_digest=digest, usage={'input_tokens': 100, 'output_tokens': 50},
                          token_provenance='provider_reported', response_cost_usd='.25',
                          cost_header_status='validated', cost_provenance='gateway',
                          validation_status='invalid', scientific_result_accepted=False,
                          validation_error=f'Original strict error {attempt}', output_text=raw,
                          output_sha256=hashlib.sha256(raw.encode()).hexdigest(),
                          receipt_id=review.stable_digest({'unit': base, 'attempt': attempt, 'input': digest}))
            review.save_json(self.output / 'model_response_cache/gemini_r3' / f'{base}_{attempt:04d}.json', record)
            self.records.append(record)
            feedback = record['validation_error']
        review.save_json(self.output / 'gateway_receipts.json',
                         {'receipt_count': 2, 'receipts': [{k: v for k, v in r.items() if k != 'output_text'}
                                                          for r in self.records]})

    def snapshot(self):
        return {str(p.relative_to(self.output)): p.read_bytes() for p in self.output.rglob('*') if p.is_file()}

    def plan(self, apply=False):
        with patch.object(review, '_configure_client', side_effect=AssertionError('No model calls')):
            return replay.replay_cached_responses(self.output, review, context_ids=self.ids, apply=apply)

    def test_plan_is_read_only_and_selects_first_whole_response_without_jbi_selection(self):
        before = self.snapshot()
        decision = self.plan()
        self.assertEqual(before, self.snapshot())
        self.assertTrue(decision['selected_cache'].endswith('_0001.json'))
        self.assertEqual(len(decision['derived_results']), 5)
        self.assertEqual(decision['additional_gateway_calls'], 0)
        self.assertTrue(all(row['jbi']['score_percent'] == 80 for row in decision['derived_results']))
        estimate = decision['derived_results'][0]['extraction']
        self.assertEqual(estimate['total_n'], 234)
        self.assertEqual(estimate['reported_p_value_not_used'], '<.001')
        self.assertEqual(estimate['p_value_relation'], 'derived_exact')
        self.assertIn('log-Wald', estimate['p_value_method'])
        self.assertIsInstance(estimate['p_value'], float)

    def test_apply_preserves_original_rejections_costs_and_accepted_row_then_revalidates(self):
        before = self.snapshot()
        decision = self.plan(apply=True)
        for name, raw in before.items():
            if name.startswith('model_response_cache/') or name in ('gateway_receipts.json', 'claude_r2_results.json'):
                self.assertEqual((self.output / name).read_bytes(), raw)
        current = review.load_json(self.output / 'gemini_r3_progress.json', {})
        self.assertEqual(current['completed_contexts'], 6)
        self.assertEqual(next(r for r in current['results'] if r['context_id'] == self.accepted['context_id']), self.accepted)
        self.assertEqual(review.load_json(self.output / 'screening_problem_ledger.json', {})['unresolved_count'], 0)
        review.audit_model_cache_acceptance(self.output)
        review._revalidate_completed_r3_sources(self.output, current['results'], {'PMC123': self.source})
        self.assertEqual(self.plan(apply=True), decision)

    def test_raw_source_tamper_fails_resume_before_any_dispatch(self):
        self.plan(apply=True)
        path = self.output / 'verified_pmc_sources/PMC123/article.xml'
        path.write_bytes(path.read_bytes().replace(b'Methods', b'Altered', 1))
        current = review.load_json(self.output / 'gemini_r3_progress.json', {})
        with self.assertRaises(RuntimeError):
            review._revalidate_completed_r3_sources(self.output, current['results'], {'PMC123': self.source})

    def test_native_r3_resume_accepts_separate_replay_proof_without_model_or_source_calls(self):
        decision = self.plan(apply=True)
        with (patch.object(review, '_configure_client', side_effect=AssertionError('No new model')),
             patch.object(review, '_call_gateway_json', side_effect=AssertionError('No paid dispatch')),
             patch.object(review, 'write_outputs_and_state')):
            result = review.run_r3(self.output,
                source_loader=lambda *args: (_ for _ in ()).throw(AssertionError('No retrieval')))
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['completed_contexts'], 6)
        self.assertEqual(self.plan(apply=True), decision)
        self.assertTrue(all(row['validation_status'] == 'invalid' for row in
                            review.load_json(self.output / 'gateway_receipts.json', {})['receipts']))

    def test_decision_before_progress_crash_can_resume_offline(self):
        decision = self.plan(apply=True)
        review.save_json(self.output / 'gemini_r3_progress.json', decision['progress_before'])
        self.assertEqual(self.plan(apply=True), decision)
        current = review.load_json(self.output / 'gemini_r3_progress.json', {})
        replay.revalidate_replay_proofs(self.output, review, current['results'], {'PMC123': self.source})

    def test_progress_before_problem_resolution_crash_recovers_without_new_call(self):
        with patch.object(review, '_resolve_problems_by_completed_contexts', side_effect=RuntimeError('Simulated crash')):
            with self.assertRaisesRegex(RuntimeError, 'Simulated crash'):
                self.plan(apply=True)
        self.assertEqual(review.load_json(self.output / 'gemini_r3_progress.json', {})['completed_contexts'], 6)
        self.assertEqual(review.load_json(self.output / 'screening_problem_ledger.json', {})['unresolved_count'], 1)
        self.plan(apply=True)
        self.assertEqual(review.load_json(self.output / 'screening_problem_ledger.json', {})['unresolved_count'], 0)

    def test_renamed_decision_cannot_be_adopted_on_offline_resume(self):
        self.plan(apply=True)
        path = next((self.output / 'gemini_response_replay').glob('*.json'))
        path.rename(path.with_name('renamed.json'))
        with self.assertRaisesRegex(RuntimeError, 'decision path changed'):
            self.plan(apply=True)

    def test_original_rejected_cache_tamper_fails_resume(self):
        self.plan(apply=True)
        path = next((self.output / 'model_response_cache/gemini_r3').glob('*_0002.json'))
        record = review.load_json(path, {}); record['validation_error'] = 'Changed original rejection'
        review.save_json(path, record)
        current = review.load_json(self.output / 'gemini_r3_progress.json', {})
        with self.assertRaisesRegex(RuntimeError, 'receipt differ|historical request|original response'):
            replay.revalidate_replay_proofs(self.output, review, current['results'], {'PMC123': self.source})

    def test_bad_historical_feedback_digest_or_reasoning_effort_is_rejected(self):
        path = next((self.output / 'model_response_cache/gemini_r3').glob('*_0002.json'))
        record = review.load_json(path, {}); record['input_digest'] = 'wrong-feedback'
        review.save_json(path, record)
        ledger = review.load_json(self.output / 'gateway_receipts.json', {})
        ledger['receipts'][1]['input_digest'] = 'wrong-feedback'
        review.save_json(self.output / 'gateway_receipts.json', ledger)
        with self.assertRaisesRegex(RuntimeError, 'historical request'):
            self.plan()

    def test_missing_n_in_both_whole_responses_is_not_filled_from_r2(self):
        raw = copy.deepcopy(self.raw_rows)
        raw[0]['extraction']['total_n'] = None
        self.build_caches(first=raw, second=raw)
        self.plan(apply=True)
        current = review.load_json(self.output / 'gemini_r3_progress.json', {})
        row = next(r for r in current['results'] if r['context_id'] == raw[0]['context_id'])
        self.assertIsNone(row['extraction']['total_n'])
        self.assertEqual(row['final_status'], 'INCLUDE_META')

    def test_changed_effort_financial_receipt_or_request_id_is_rejected(self):
        ledger_path = self.output / 'gateway_receipts.json'
        original = review.load_json(ledger_path, {})
        path = next((self.output / 'model_response_cache/gemini_r3').glob('*_0001.json'))
        raw = path.read_bytes()
        for field, value in (('request_parameters', {'reasoning_effort': 'medium', 'drop_params': False}),
                             ('model_reported', 'different-model'), ('request_id', 'different-request'),
                             ('response_cost_usd', '.99')):
            with self.subTest(field=field):
                record = json.loads(raw)
                record[field] = value
                review.save_json(path, record)
                with self.assertRaises(RuntimeError):
                    self.plan()
                path.write_bytes(raw)
                review.save_json(ledger_path, original)

    def test_no_context_splicing_between_incomplete_responses(self):
        first, second = copy.deepcopy(self.raw_rows), copy.deepcopy(self.raw_rows)
        first[0]['extraction']['effect_type'] = None
        second[1]['extraction']['effect_type'] = None
        self.build_caches(first=first, second=second)
        with self.assertRaisesRegex(RuntimeError, 'No independently valid whole'):
            self.plan()

    def test_different_context_or_source_cannot_reuse_cache(self):
        for ids in ([self.ids[0]], [*self.ids, self.accepted['context_id']]):
            with self.subTest(ids=ids), self.assertRaises(RuntimeError):
                replay.replay_cached_responses(self.output, review, context_ids=ids)

    def test_replayed_row_or_missing_decision_fails_resume(self):
        self.plan(apply=True)
        current = review.load_json(self.output / 'gemini_r3_progress.json', {})
        row = next(r for r in current['results'] if replay.FIELD in r)
        row['jbi']['grade'] = 'Good'
        with self.assertRaisesRegex(RuntimeError, 'detached from progress'):
            replay.revalidate_replay_proofs(self.output, review, current['results'], {'PMC123': self.source})

    def test_prior_accepted_row_cannot_change_after_replay(self):
        self.plan(apply=True)
        current = review.load_json(self.output / 'gemini_r3_progress.json', {})
        old = next(r for r in current['results'] if r['context_id'] == self.accepted['context_id'])
        old['reason'] = 'Changed an already accepted result'
        with self.assertRaisesRegex(RuntimeError, 'previously accepted scientific result'):
            replay.revalidate_replay_proofs(self.output, review, current['results'], {'PMC123': self.source})
        for p in (self.output / 'gemini_response_replay').glob('*.json'):
            p.unlink()
        with self.assertRaisesRegex(RuntimeError, 'lacks its exact immutable decision'):
            replay.revalidate_replay_proofs(self.output, review, current['results'], {'PMC123': self.source})

    def test_legacy_default_is_unchanged_and_requires_explicit_replay_opt_in(self):
        review.clear_screening_profile()
        with self.assertRaisesRegex(RuntimeError, 'explicit campaign opt-in'):
            self.plan()
        with self.assertRaises(ValueError):
            review._normalise_r3_payload({'results': copy.deepcopy(self.raw_rows)}, self.expected,
                pmcid='PMC123', source_sha256=self.source['sha256'], full_text_characters=len(self.text))


if __name__ == '__main__':
    unittest.main()
