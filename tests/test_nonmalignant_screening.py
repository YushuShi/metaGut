"""Exercise the native sealed screening stages using synthetic model/source IO."""
import copy
import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from nonmalignant_disease_config import NEW_DISEASES
from scripts import monthly_evidence_update as monthly
from scripts import run_claude_gemini_parallel_review as comparison
from scripts import run_bacterial_alias_delta as isolation
from scripts import run_nonmalignant_extension as runner
from scripts import screening_contract as contract
from test_downstream_hardening import canonical_extraction


class NonmalignantNativeScreeningTests(unittest.TestCase):
    def test_all_four_diseases_pass_native_three_round_lineage_and_three_statuses(self):
        with TemporaryDirectory() as temporary, ExitStack() as stack:
            run = Path(temporary)
            prompt_names = ('FIRST_SCREEN_SYSTEM', 'FIRST_SCREEN_INSTRUCTIONS',
                            'SECOND_SCREEN_SYSTEM', 'SECOND_SCREEN_INSTRUCTIONS',
                            'FULL_TEXT_SYSTEM', 'FULL_TEXT_INSTRUCTIONS')
            # configure_campaign is production code; restore every process-global
            # binding afterward so legacy disease tests retain their old contract.
            for name in (*prompt_names, 'CANCER_QUERIES', 'CANCER_SCOPE_SUMMARY',
                         'is_benign_digestive_adenoma_title', '_write_cost_text'):
                stack.enter_context(patch.object(monthly, name, getattr(monthly, name)))
            for name in prompt_names:
                stack.enter_context(patch.object(monthly, '_nonmalignant_original_' + name,
                                                getattr(monthly, name), create=True))
            for module, names in ((isolation, ('OUTPUT_DIR', 'REPORT_DIR')),
                                  (comparison, ('COST_PATH', 'PUBLICATION_DATE_END'))):
                for name in names:
                    stack.enter_context(patch.object(module, name, getattr(module, name)))
            runner.configure_campaign(run, '2026-08-29')
            stack.enter_context(patch.object(monthly, 'load_runtime_environment'))
            stack.enter_context(patch.object(monthly, 'write_run_cost_report'))
            stack.enter_context(patch.object(monthly, 'configure_entrez', return_value='synthetic-test'))
            stack.enter_context(patch.object(monthly, 'configure_cornell',
                side_effect=lambda stage: (object(), monthly.configured_screening_model(stage))))
            # Retry loops must not hide a deterministic fixture/validator error.
            stack.enter_context(patch.object(monthly, 'SCREENING_DEFERRED_RETRY_PASSES', 0))

            cases = {}
            articles = []
            for disease_index, disease in enumerate(NEW_DISEASES):
                for scenario_index, scenario in enumerate(('r3_include', 'r2_exclude', 'no_pmc_nonpoolable')):
                    pmid = str(91000 + disease_index * 10 + scenario_index)
                    cid = monthly.context_id(pmid, 'Tomato', disease)
                    cases[cid] = scenario
                    articles.append({
                        'pmid': pmid, 'pmcid': 'PMC' + pmid if scenario == 'r3_include' else '',
                        'published_date': '2025-01-02', 'title': f'Tomato intake and incident {disease}',
                        'abstract': 'Synthetic original human cohort; exposure preceded incident disease. '
                                    'Highest versus lowest intake RR 0.80, 95% CI 0.70 to 0.92.',
                        'authors': ['Example A'], 'journal': 'Synthetic Test Journal',
                        'pubmed_url': 'https://pubmed.ncbi.nlm.nih.gov/' + pmid + '/', 'mesh': [],
                        'candidate_contexts': [{'exposure': 'Tomato', 'cancer': disease, 'outcome': 'Incidence'}],
                    })
            candidates = {'publication_date_start': None, 'publication_date_end': '2026-08-29',
                          'ncbi_requests': {'esearch': 0, 'efetch': 0, 'total': 0},
                          'cancer_types': list(NEW_DISEASES), 'articles': articles}
            monthly.save_json(run / 'candidates.json', candidates)
            calls = {'first': set(), 'second': set(), 'full_text': set()}
            r2_raw = {}
            r3_raw = {}

            def jbi(fair=False):
                return {'checklist_type': 'cohort',
                        'answers': {f'q{i}': 'Yes' if not fair or i == 1 else 'Unclear' for i in range(1, 12)}}

            def fake_model(client, model, system, prompt, usage, *, stage, **kwargs):
                self.assertEqual(model, monthly.configured_screening_model(stage))
                self.assertIn('ADDITIVE DISEASE SCOPE', prompt)
                self.assertNotIn('must be a primary malignancy', prompt)
                if stage == 'full_text':
                    contexts = json.loads(prompt.split('\n\nCONTEXTS:\n', 1)[1].split('\n\nFULL ARTICLE TEXT:\n', 1)[0])
                else:
                    compact = json.loads(prompt.split('\n\nARTICLES:\n', 1)[1])
                    contexts = [context for article in compact for context in article['contexts']]
                    self.assertNotIn('FULL ARTICLE TEXT:', prompt)
                returned = []
                for context in contexts:
                    cid = context['context_id']
                    calls[stage].add(cid)
                    self.assertIn(context['cancer'], NEW_DISEASES)
                    if stage == 'first':
                        value = {'context_id': cid, 'decision': 'PASS', 'exclusion_code': None,
                                 'reason': 'Original human disease-incidence study merits detailed screening.'}
                    elif stage == 'second':
                        excluded = cases[cid] == 'r2_exclude'
                        incomplete = cases[cid] == 'no_pmc_nonpoolable'
                        extraction = canonical_extraction(ci_lower=None, ci_upper=None, p_value=None) if incomplete else canonical_extraction()
                        value = {'context_id': cid, 'eligibility': 'EXCLUDE' if excluded else 'INCLUDE',
                                 'exclusion_code': 'S2-WRONG-OUTCOME' if excluded else None,
                                 'reason': 'Only a post-diagnosis endpoint is available.' if excluded else 'Direct prediagnostic exposure and incident requested disease.',
                                 'is_mendelian_randomization': False, 'abstract_sufficient_for_meta': False,
                                 'exposure_classification_ambiguous': False, 'missing_quantitative_fields': [],
                                 'extraction': None if excluded else extraction,
                                 'jbi': None if excluded else jbi(fair=cases[cid] == 'r3_include')}
                        r2_raw[cid] = copy.deepcopy(value)
                    else:
                        self.assertEqual(cases[cid], 'r3_include')
                        value = {'context_id': cid, 'status': 'INCLUDE_META', 'exclusion_code': None,
                                 'reason': 'Complete source reappraisal confirms the coherent ratio estimate.',
                                 'reaffirms_r2_estimate': True,
                                 'r2_estimate_identity_digest': context['r2_estimate_identity_digest'],
                                 'extraction': context['r2_extraction'], 'jbi': jbi()}
                        r3_raw[cid] = copy.deepcopy(value)
                    returned.append(value)
                return {'results': returned}

            stack.enter_context(patch.object(monthly, 'cornell_json_call', side_effect=fake_model))
            first = monthly.first_screen(run, batch_size=4)
            second = monthly.second_screen(run, batch_size=4)
            for article in articles:
                if not article['pmcid']:
                    continue
                # Use native XML extraction and receipts, not a bypassed source validator.
                narrative = 'Synthetic complete methods and results for the human incident disease cohort. ' * 100
                xml = ('<pmc-articleset><article><front><article-meta>'
                       f'<article-id pub-id-type="pmc">{article["pmcid"]}</article-id>'
                       f'<article-id pub-id-type="pmid">{article["pmid"]}</article-id>'
                       '<title-group><article-title>Complete synthetic cohort</article-title></title-group>'
                       f'</article-meta></front><body><sec><p>{narrative}</p></sec></body></article></pmc-articleset>').encode()
                monthly.persist_verified_pmc_source(run / 'full_text', pmcid=article['pmcid'],
                                                  pmid=article['pmid'], xml_bytes=xml)
            with patch.object(monthly, 'fetch_pmc_full_text', side_effect=AssertionError('Unexpected network call')):
                third = monthly.full_text_review(run)
            final = monthly.finalize_evidence(run, run / 'reports')

            self.assertEqual(first['pass'], 12)
            self.assertEqual(calls['first'], set(cases))
            self.assertEqual(calls['second'], set(cases))
            self.assertEqual(calls['full_text'], {cid for cid, scenario in cases.items() if scenario == 'r3_include'})
            self.assertEqual(len(third['results']), 4)
            # Invoke native packet validators after the whole run to prove sealed
            # identities, source receipts, and decisions survive reconstruction.
            monthly.validate_first_screen_packet(candidates, first)
            monthly.validate_second_screen_packet(candidates, first, second)
            monthly.validate_full_text_screen_packet(second, third)
            for disease in NEW_DISEASES:
                rows = [r for r in final['results'] if r['cancer'] == disease]
                self.assertEqual({r['full_text_status'] for r in rows}, {'INCLUDE_META', 'EXCLUDE', 'ELIGIBLE_NOT_POOLABLE'})
                missing = next(r for r in rows if cases[r['context_id']] == 'no_pmc_nonpoolable')
                self.assertFalse(monthly.is_poolable(missing['extraction'], missing['jbi']))
                self.assertNotIn(missing['context_id'], calls['full_text'])

            # Feed the same native R1 queue through the independent reviewers'
            # real normalization contracts without changing primary decisions.
            runner.prepare_validation(run, monthly, comparison, monthly, True)
            comparison_candidates = monthly.load_json(run / 'validation/r1_pass_candidates.json', {})
            expected = comparison._expected_contexts(comparison_candidates)
            comparison_r2 = comparison._normalise_r2_payload({'results': list(r2_raw.values())}, expected)
            comparison_r2_by_id = {r['context_id']: r for r in comparison_r2}
            for cid, raw in r3_raw.items():
                raw['r2_estimate_identity_digest'] = contract.estimate_identity_digest(comparison_r2_by_id[cid]['extraction'])
                raw['extraction'] = comparison_r2_by_id[cid]['extraction']
            comparison_r3 = []
            for cid, raw in r3_raw.items():
                source = comparison_r2_by_id[cid]
                receipt = monthly.load_json(run / 'full_text' / (source['pmcid'] + '.receipt.json'), {})
                comparison_r3.extend(comparison._normalise_r3_payload({'results': [raw]}, {cid: source},
                    pmcid=source['pmcid'], source_sha256=receipt['text_sha256'],
                    full_text_characters=receipt['characters']))
            comparison_r3_by_id = {r['context_id']: r for r in comparison_r3}
            for disease in NEW_DISEASES:
                statuses = set()
                for row in comparison_r2:
                    if row['cancer'] != disease:
                        continue
                    if row['context_id'] in comparison_r3_by_id:
                        status = comparison_r3_by_id[row['context_id']]['full_text_status']
                    else:
                        status = 'EXCLUDE' if row['eligibility'] == 'EXCLUDE' else 'ELIGIBLE_NOT_POOLABLE'
                    statuses.add(status)
                self.assertEqual(statuses, {'INCLUDE_META', 'EXCLUDE', 'ELIGIBLE_NOT_POOLABLE'})


if __name__ == '__main__':
    unittest.main()
