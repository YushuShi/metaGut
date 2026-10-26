"""Offline comparison R3 source-policy coverage; no model/retrieval calls."""
import copy
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly
from scripts import pdf_only_r3_policy as policy
from scripts import run_claude_gemini_parallel_review as review


TITLE = 'Diet and incident bowel disease'


def source_xml(pmid='123', *, complete=False, wrong_identity=False):
    body = ('Methods and results of an original human incidence study. ' * 150
            if complete else 'Full text is available in PDF format only.')
    return (f'<pmc-articleset><article><front><article-meta>'
            f'<article-id pub-id-type="pmc">PMC{pmid}</article-id>'
            f'<article-id pub-id-type="pmid">{"999" if wrong_identity else pmid}</article-id>'
            f'<title-group><article-title>{TITLE}</article-title></title-group>'
            f'</article-meta></front><body><sec><p>{body}</p></sec></body>'
            f'</article></pmc-articleset>').encode()


def source_html(pmid='123'):
    return (f'<html><head><link rel="canonical" href="https://pmc.ncbi.nlm.nih.gov/articles/PMC{pmid}/">'
            f'<meta name="citation_fulltext_html_url" content="https://pmc.ncbi.nlm.nih.gov/articles/PMC{pmid}/">'
            f'<meta name="citation_pdf_url" content="https://pmc.ncbi.nlm.nih.gov/articles/PMC{pmid}/pdf/source.pdf">'
            f'<meta name="citation_pmid" content="{pmid}"><meta name="citation_title" content="{TITLE}">'
            f'</head><body><div class="pmc-article-section" data-article-id="PMC{pmid}">'
            '<p>Full text is available in PDF format only.</p></div></body></html>').encode()


class ComparisonPdfPolicyTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name)
        review.configure_screening_profile(
            models={'claude_r2': 'claude-opus-5-5', 'gemini_r3': 'gemini-3.8-flash'},
            efforts={'claude_r2': 'high', 'gemini_r3': 'high'})
        review.enable_pdf_only_r3_policy()
        self.addCleanup(review.clear_screening_profile)
        self.stack.enter_context(patch.object(review, 'COST_PATH', self.output / 'cost.txt'))
        self.stack.enter_context(patch.object(review, 'catalog_exposures', return_value=['Fiber']))
        self.stack.enter_context(patch.object(review, '_configured_local_entrez', return_value=nullcontext()))
        self.fetch = self.stack.enter_context(patch.object(monthly, 'fetch_pmc_full_text',
                                                        return_value=(source_xml(), 1)))
        self.html = self.stack.enter_context(patch.object(monthly, 'fetch_pmc_html_full_text',
                                                       return_value=(source_html(), 1)))
        self.gateway = self.stack.enter_context(patch.object(review, '_configure_client',
            side_effect=AssertionError('Source policy must not configure a Gemini client')))
        self.model = self.stack.enter_context(patch.object(review, '_call_gateway_json',
            side_effect=AssertionError('Source policy must not make a model call')))
        self.pdf = self.stack.enter_context(patch.object(review, '_download_official_pmc_pdf_once',
            side_effect=AssertionError('Source policy must not download/review PDF scans')))

    def inputs(self, pmids=('123',)):
        rows = []
        for pmid in pmids:
            rows.append(review.apply_parallel_r3_gate({
                'context_id': f"{pmid}|Fiber|Crohn's disease (CD)", 'pmid': pmid,
                'pmcid': 'PMC' + pmid, 'title': TITLE, 'exposure': 'Fiber',
                'cancer': "Crohn's disease (CD)", 'outcome': 'Incidence',
                'eligibility': 'INCLUDE',
                'extraction': {'poolability_policy_version': monthly.poolability_policy.VERSION},
                'jbi': {'grade': 'Fair'},
                'reason': 'Eligible original study needs quantitative full-text review.'}))
        packet = {'status': 'complete', 'model': review.CLAUDE_R2_MODEL,
                  'protocol_version': review.PROTOCOL_VERSION,
                  'source_first_input_digest': 'sealed-r1', 'expected_contexts': len(rows),
                  'completed_contexts': len(rows), 'results': rows}
        review.save_json(self.output / 'r1_pass_packet.json', {'pass': len(rows), 'input_digest': 'sealed-r1'})
        review.save_json(self.output / 'r1_pass_candidates.json', {'articles': [
            {'pmid': pmid, 'pmcid': 'PMC' + pmid, 'title': TITLE, 'doi': ''} for pmid in pmids]})
        review.save_json(self.output / 'claude_r2_results.json', packet)
        return packet, rows

    def test_policy_completes_exact_gate_with_zero_model_calls_and_unchanged_r2(self):
        self.inputs()
        for stage in ('claude_r2', 'gemini_r3'):
            review.save_json(self.output / (stage + '_errors.json'),
                             {'schema_version': 1, 'unresolved_count': 0, 'unresolved': []})
        review.save_json(self.output / 'gemini_r3_exclusions.json', {'exclusions': []})
        review.save_json(self.output / 'active_dispatch.json',
                         {'stage': 'claude_r2', 'active_count': 0, 'active_units': [], 'recovery_history': []})
        self.assertFalse((self.output / 'screening_problem_ledger.json').exists())
        r2_before = (self.output / 'claude_r2_results.json').read_bytes()
        result = review.run_r3(self.output)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['completed_contexts'], 1)
        row = result['results'][0]
        self.assertEqual(row['full_text_status'], 'EXCLUDE')
        self.assertEqual(row['final_status'], 'EXCLUDE')
        self.assertEqual(row['exclusion_code'], policy.CODE)
        self.assertEqual(row['decision_origin'], 'user_source_format_policy')
        self.assertEqual(row['third_round_status'], 'SOURCE_POLICY_EXCLUDED')
        self.assertIsNone(row['third_round_model'])
        self.assertIsNone(row['source_model'])
        self.assertIsNone(row['extraction'])
        self.assertIsNone(row['jbi'])
        self.assertEqual(row['model_calls'], 0)
        self.assertEqual(row['model_cost_usd'], 0)
        self.gateway.assert_not_called()
        self.model.assert_not_called()
        self.pdf.assert_not_called()
        self.assertEqual((self.output / 'claude_r2_results.json').read_bytes(), r2_before)
        manifest = review.load_json(self.output / 'r3_source_manifest.json', {})
        review._validate_r3_source_proofs(result['results'], manifest, exact_coverage=True)
        review._revalidate_completed_r3_sources(self.output, result['results'], manifest)
        exclusion = review.load_json(self.output / 'gemini_r3_exclusions.json', {})['exclusions'][0]
        self.assertIsNone(exclusion['model'])
        self.assertEqual(exclusion['stage'], 'r3_source_format_policy')
        self.assertFalse((self.output / 'gateway_receipts.json').exists())
        ledger = review.load_json(self.output / 'screening_problem_ledger.json', {})
        self.assertEqual(ledger['schema_version'], 1)
        self.assertEqual(ledger['unresolved_count'], 0)
        self.assertEqual(ledger['unresolved'], [])
        self.assertEqual(ledger['events'], [])
        self.assertIn('first_r3_initialization', ledger)

    def test_completed_policy_source_resumes_without_network_or_model_dispatch(self):
        self.inputs()
        first = review.run_r3(self.output)
        self.fetch.reset_mock()
        self.html.reset_mock()
        resumed = review.run_r3(self.output)
        self.assertEqual(resumed['results'], first['results'])
        self.fetch.assert_not_called()
        self.html.assert_not_called()
        self.gateway.assert_not_called()
        self.model.assert_not_called()

    def test_raw_source_tampering_blocks_a_completed_policy_result(self):
        self.inputs()
        result = review.run_r3(self.output)
        source = self.output / 'verified_pmc_sources/PMC123/PMC123.pdf_only_policy.xml'
        source.write_bytes(source_xml(wrong_identity=True))
        manifest = review.load_json(self.output / 'r3_source_manifest.json', {})
        with self.assertRaisesRegex(RuntimeError, 'stale/tampered'):
            review._revalidate_completed_r3_sources(self.output, result['results'], manifest)
        self.gateway.assert_not_called()

    def test_policy_result_cannot_claim_a_model_review_charge_or_extraction(self):
        self.inputs()
        result = review.run_r3(self.output)
        manifest = review.load_json(self.output / 'r3_source_manifest.json', {})
        row = result['results'][0]
        for change in ({'third_round_model': review.GEMINI_R3_MODEL}, {'model_calls': 1},
                       {'model_cost_usd': .01}, {'extraction': {'effect_size': .8}},
                       {'full_text_characters_reviewed': 6000}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                review._validate_r3_source_proofs([{**row, **change}], manifest, exact_coverage=True)

    def test_policy_progress_must_remain_bound_to_original_gated_r2(self):
        _, rows = self.inputs()
        result = review.run_r3(self.output)
        changed = copy.deepcopy(result['results'])
        changed[0]['source_claude_r2_context_digest'] = 'different-r2'
        with self.assertRaisesRegex(RuntimeError, 'detached from its sealed Claude R2'):
            review._validate_r3_progress_lineage(changed, {row['context_id']: row for row in rows})

    def test_complete_jats_takes_precedence_and_is_saved_as_readable_full_text(self):
        self.inputs()
        self.fetch.return_value = (source_xml(complete=True), 1)
        text, receipt = review._verified_pmc_text(self.output, 'PMC123', '123')
        self.assertGreater(len(text), 5000)
        self.assertEqual(receipt['status'], 'verified_full_text')
        self.assertEqual(receipt['source_format'], 'jats_xml')
        self.assertFalse(list((self.output / 'verified_pmc_sources').glob('*/*.pdf_only_policy.json')))
        self.html.assert_not_called()

    def test_wrong_identity_or_generic_failures_do_not_become_policy_exclusions(self):
        self.inputs()
        self.fetch.return_value = (source_xml(wrong_identity=True), 1)
        self.html.return_value = (b'<html><body>Download PDF. Access unavailable.</body></html>', 1)
        with self.assertRaisesRegex(review.OperationalProblem, 'No verified official full text'):
            review._verified_pmc_text(self.output, 'PMC123', '123')
        self.assertFalse(list((self.output / 'verified_pmc_sources').glob('*/*.pdf_only_policy.json')))

    def test_legacy_default_remains_opted_out_and_rejects_policy_manifests(self):
        self.inputs()
        review.run_r3(self.output)
        manifest = review.load_json(self.output / 'r3_source_manifest.json', {})
        review.clear_screening_profile()
        with self.assertRaisesRegex(RuntimeError, 'explicit screening profile'):
            review.enable_pdf_only_r3_policy()
        with self.assertRaisesRegex(RuntimeError, 'invalid exact proof'):
            review._validate_r3_source_proofs([], manifest, exact_coverage=False)

    def test_existing_gemini_review_and_its_source_are_preserved(self):
        r2, rows = self.inputs(('123', '456'))
        review._initialize_first_r3_problem_ledger(self.output, r2)
        context = rows[1]
        raw = source_xml('456', complete=True)
        text, embedded = review.screening_contract.validate_and_extract_jats(
            raw, expected_pmcid='PMC456', expected_pmid='456')
        receipt = review._unified_source_receipt(pmcid='PMC456', pmid='456',
            source_format='jats_xml', source_route='prior_verified_source', text=text,
            raw_bytes=raw, embedded_receipt=embedded, retrieval_requests=1)
        directory = self.output / 'verified_pmc_sources/PMC456'
        review._save_verified_source(directory, raw_path=directory / 'article.xml',
                                      raw_bytes=raw, text=text, receipt=receipt)
        canonical = review._register_r3_source(self.output, 'PMC456', '456', text, receipt)
        previous = review._normalise_r3_payload({'results': [{
            'context_id': context['context_id'], 'status': 'EXCLUDE',
            'exclusion_code': 'S2-WRONG-OUTCOME', 'reason': 'Only a postdiagnosis outcome was reported.'}]},
            {context['context_id']: context}, pmcid='PMC456', source_sha256=canonical['sha256'],
            full_text_characters=len(text))[0]
        previous.update(review._r3_source_binding(canonical), third_round_status='COMPLETED',
                        third_round_model=review.GEMINI_R3_MODEL,
                        source_claude_r2_context_digest=review.stable_digest(context))
        progress = {**review._r3_lineage(r2, rows), 'status': 'partial', 'results': [previous]}
        review.save_json(self.output / 'gemini_r3_progress.json', progress)
        old_raw = (directory / 'article.xml').read_bytes()
        result = review.run_r3(self.output)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(next(row for row in result['results'] if row['pmid'] == '456'), previous)
        self.assertEqual((directory / 'article.xml').read_bytes(), old_raw)
        self.assertEqual(review.load_json(self.output / 'r3_source_manifest.json', {})['PMC456'], canonical)
        self.gateway.assert_not_called()
        self.model.assert_not_called()

    def test_lost_ledger_after_completed_r3_cannot_be_reinitialized(self):
        self.inputs()
        review.run_r3(self.output)
        (self.output / 'screening_problem_ledger.json').unlink()
        self.fetch.reset_mock()
        self.html.reset_mock()
        with self.assertRaisesRegex(RuntimeError, 'missing despite prior R3/problem evidence'):
            review.run_r3(self.output)
        self.assertFalse((self.output / 'screening_problem_ledger.json').exists())
        self.fetch.assert_not_called()
        self.html.assert_not_called()
        self.model.assert_not_called()

    def test_missing_ledger_with_prior_dispatch_billing_or_problem_traces_is_fail_closed(self):
        r2, _ = self.inputs()
        traces = [
            ('gemini_r3_progress.json', {'results': []}),
            ('r3_source_manifest.json', {}),
            ('gateway_receipts.json', {'receipts': [{'stage': 'gemini_r3'}]}),
            ('unknown_billing_receipts.json', {'receipts': [{'stage': 'claude_r2'}]}),
            ('active_dispatch.json', {'stage': 'gemini_r3', 'active_count': 0, 'active_units': []}),
            ('active_dispatch.json', {'stage': 'claude_r2', 'recovery_history': [{'event': 'interrupted'}]}),
            ('gemini_r3_errors.json', {'unresolved_count': 1, 'unresolved': [{'work_unit_key': 'old'}]}),
            ('claude_r2_errors.json', {'unresolved_count': 1, 'unresolved': []}),
            ('run_state.json', {'gemini_r3_completed_contexts': 1}),
        ]
        for index, (name, payload) in enumerate(traces):
            directory = self.output / ('lost-' + str(index))
            review.save_json(directory / name, payload)
            with self.subTest(name=name, index=index), self.assertRaisesRegex(
                    RuntimeError, 'missing despite prior R3/problem evidence'):
                review._initialize_first_r3_problem_ledger(directory, r2)
            self.assertFalse((directory / 'screening_problem_ledger.json').exists())
        directory = self.output / 'empty-gemini-cache'
        (directory / 'model_response_cache/gemini_r3').mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, 'missing despite prior R3/problem evidence'):
            review._initialize_first_r3_problem_ledger(directory, r2)

    def test_inner_r2_validation_repair_does_not_imply_a_lost_problem_ledger(self):
        r2, _ = self.inputs()
        receipts = {'receipts': [
            {'stage': 'claude_r2', 'work_unit_key': 'same-unit', 'attempt': 1,
             'validation_status': 'invalid', 'scientific_result_accepted': False},
            {'stage': 'claude_r2', 'work_unit_key': 'same-unit', 'attempt': 2,
             'validation_status': 'valid', 'scientific_result_accepted': True}]}
        path = self.output / 'gateway_receipts.json'
        review.save_json(path, receipts)
        before = path.read_bytes()
        review._initialize_first_r3_problem_ledger(self.output, r2)
        ledger = review.load_json(self.output / 'screening_problem_ledger.json', {})
        self.assertEqual(ledger['unresolved'], [])
        self.assertEqual(ledger['events'], [])
        self.assertEqual(path.read_bytes(), before)

    def test_incomplete_r2_cannot_initialize_a_fresh_r3_ledger(self):
        r2, _ = self.inputs()
        r2['status'] = 'partial'
        review.save_json(self.output / 'claude_r2_results.json', r2)
        with self.assertRaisesRegex(RuntimeError, 'sealed, complete'):
            review.run_r3(self.output)
        self.assertFalse((self.output / 'screening_problem_ledger.json').exists())

    def test_malformed_existing_ledger_is_not_overwritten_as_empty(self):
        self.inputs()
        path = self.output / 'screening_problem_ledger.json'
        review.save_json(path, {})
        before = path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'ledger is malformed'):
            review.run_r3(self.output)
        self.assertEqual(path.read_bytes(), before)

    def test_existing_native_problem_history_survives_resolution(self):
        r2, rows = self.inputs()
        review._initialize_first_r3_problem_ledger(self.output, r2)
        context_ids = [rows[0]['context_id']]
        review._record_problem(self.output, stage='gemini_r3', model=review.GEMINI_R3_MODEL,
                               work_unit_key='prior-source-problem', context_ids=context_ids,
                               error='Official source was temporarily unavailable.',
                               failure_type='source_verification_failure')
        first_event = copy.deepcopy(review.load_json(
            self.output / 'screening_problem_ledger.json', {})['events'][0])
        result = review.run_r3(self.output)
        self.assertEqual(result['status'], 'complete')
        ledger = review.load_json(self.output / 'screening_problem_ledger.json', {})
        self.assertEqual(ledger['unresolved_count'], 0)
        self.assertEqual(ledger['events'][0], first_event)
        self.assertEqual(ledger['events'][-1]['event'], 'resolved')


if __name__ == '__main__':
    unittest.main()
