"""Campaign integration checks run only on temporary synthetic artifacts."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nonmalignant_disease_config import NEW_DISEASES, disease_queries
from scripts import run_nonmalignant_extension as runner
from scripts import monthly_evidence_update as monthly


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name)

    def test_new_queries_use_existing_exposure_builder(self):
        for disease, query in disease_queries().items():
            built = monthly.build_query(['Tomato', 'tomatoes'], query)
            self.assertIn('Tomato', built)
            self.assertIn('AND', built)
            self.assertIn(query, built)

    def test_old_disease_is_rejected_before_screening(self):
        with self.assertRaises(RuntimeError):
            runner.assert_new_contexts({'articles':[{'candidate_contexts':[{'cancer':'Lung and bronchus cancer'}]}]})

    def test_manifest_refuses_changed_scopes(self):
        file = self.run/'manifest.json'
        runner.write(file, {'diseases':list(NEW_DISEASES)}, immutable=True)
        before = file.read_bytes()
        with self.assertRaises(RuntimeError):
            runner.write(file, {'diseases':['old disease']}, immutable=True)
        self.assertEqual(file.read_bytes(), before)

    def test_scoped_prompts_keep_general_exclusion_and_pooling_rules(self):
        engine = monthly if hasattr(monthly,'candidate_context_map') else monthly.dual_screening
        attr = 'SECOND_SCREEN_INSTRUCTIONS' if hasattr(monthly,'candidate_context_map') else 'SECOND_INSTRUCTIONS'
        text = getattr(engine, attr)
        scoped = runner.scoped_prompt(text, 'Requested new disease incidence only.')
        for code in ['S2-REVIEW','S2-NONPRIMARY','S2-ANIMAL','S2-EXPOSURE-MISMATCH','S2-COMPOUND',
                     'S2-WRONG-OUTCOME','S2-POSTDIAGNOSIS','S2-GENETIC-FOCUS','S2-DUPLICATE']:
            self.assertIn(code, scoped)
        self.assertNotIn('only benign or nonmalignant disease', scoped)
        self.assertNotIn('pancreatitis\nwithout pancreatic cancer', scoped)
        self.assertIn('the requested nonmalignant disease itself is eligible', scoped)
        self.assertEqual(getattr(engine, attr), text)

    def test_all_new_diseases_have_valid_existing_context_identities(self):
        is_gut = hasattr(monthly, 'candidate_context_map')
        engine = monthly if is_gut else monthly.dual_screening
        for disease in NEW_DISEASES:
            packet = {'articles':[{'pmid':'123', 'title':'Diet and incident disease', 'abstract':'Original human incidence study.',
                'candidate_contexts':[{'exposure':'Tomato', 'cancer':disease, 'outcome':'Incidence'}]}]}
            runner.assert_new_contexts(packet)
            contexts = runner.expected_contexts(monthly, engine, is_gut, packet)
            self.assertEqual(len(contexts), 1)
            self.assertIn('123|Tomato|'+disease, contexts)

    def test_preservation_detects_mutation(self):
        original = self.run/'old.json'; original.write_text('{"old":true}')
        baseline = self.run/'baseline.json'
        runner.write(baseline, {'files':{'old.json':{'sha256':runner.file_hash(original)}}})
        with patch.object(runner, 'ROOT', self.run):
            self.assertTrue(runner.preservation_check(baseline,self.run/'check.json')['unchanged'])
            original.write_text('{"old":false}')
            with self.assertRaises(RuntimeError):
                runner.preservation_check(baseline,self.run/'check.json')

    def test_full_text_is_not_fabricated_from_absent_metadata(self):
        from scripts import run_claude_gemini_parallel_review as comparison
        article={'pmid':'123','pmcid':'PMC123'}
        with patch.object(comparison,'_verified_pmc_text', return_value=('', {})):
            with self.assertRaises(RuntimeError):
                runner.full_text_loader(self.run,monthly,comparison)(article)

    def test_existing_verified_fulltext_loader_is_used(self):
        from scripts import run_claude_gemini_parallel_review as comparison
        article={'pmid':'123','pmcid':'PMC123'}
        receipt={'pmid':'123','pmcid':'PMC123','sha256':'source'}
        with patch.object(comparison,'_verified_pmc_text',return_value=('Verified source text',receipt)) as loader:
            result=runner.full_text_loader(self.run,monthly,comparison)(article)
        loader.assert_called_once_with(self.run/'astra_sources','PMC123','123')
        self.assertEqual(result['status'],'full_text')
        self.assertEqual(result['receipts'],receipt)


if __name__ == '__main__':
    unittest.main()
