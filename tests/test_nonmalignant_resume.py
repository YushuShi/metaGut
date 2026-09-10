"""No-network regression checks for new-campaign resume and source lineage."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nonmalignant_disease_config import NEW_DISEASES
from scripts import run_nonmalignant_extension as runner


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name)
        self.disease = NEW_DISEASES[0]
        self.cid = '123|Fiber|' + self.disease
        self.context = {'exposure': 'Fiber', 'cancer': self.disease, 'outcome': 'Incidence'}
        self.article = {'pmid': '123', 'title': 'Diet and disease', 'abstract': 'Cohort evidence',
                        'candidate_contexts': [self.context]}
        self.candidates = {'articles': [self.article], 'candidate_pmids': 1, 'candidate_contexts': 1,
            'publication_date_start': None, 'publication_date_end': runner.DEFAULT_END,
            'cancer_types': list(NEW_DISEASES), 'catalog': 'combined', 'exposure_scope': 'all',
            'saved_contexts_omitted': 0}
        def expected(packet):
            return {str(a['pmid'])+'|'+c['exposure']+'|'+c['cancer']: {**a, **c}
                    for a in packet['articles'] for c in a['candidate_contexts']}
        self.monthly = SimpleNamespace(candidate_context_map=expected, exposure_catalog=Mock(return_value={'Fiber':['Fiber']}),
            exposure_terms=Mock(return_value={'Fiber':['Fiber']}), CANCER_QUERIES={name:name for name in NEW_DISEASES},
            discover=Mock(), validate_final_screening=Mock(), _runtime_stub=Mock(return_value='runtime'))
        self.engine = SimpleNamespace(expected_contexts=expected,
            validate_first_stage_packet=lambda candidates, first, runtime: {r['context_id']:r for r in first['results']})
        self.comparison = SimpleNamespace(_validated_r1_rows=lambda candidates, first: first['results'],
            CLAUDE_R2_MODEL='existing-claude', GEMINI_R3_MODEL='existing-gemini', PROTOCOL_VERSION='existing-protocol',
            stable_digest=runner.digest, _validate_r3_source_proofs=Mock(), _revalidate_completed_r3_sources=Mock(),
            _r3_lineage=lambda r2,routed: {'source_claude_r2_results_digest':runner.digest(r2)})
        runner.write(self.run/'campaign_manifest.json', {'campaign':runner.RUN_NAME,'models':{'r1':'existing'}})

    def discovery_audit(self, gut=True):
        queries = [{'exposure':'Fiber','cancer':name,'reported_count':int(index==0),
                    'retrieved_count':int(index==0),'unique_pmid_count':int(index==0)}
                   for index,name in enumerate(NEW_DISEASES)]
        return {'queries':{str(i):q for i,q in enumerate(queries)}} if gut else {'records':queries}

    def save_discovery(self, gut=True):
        runner.write(self.run/'candidates.json', self.candidates)
        runner.write(self.run/'esearch_audit.json', self.discovery_audit(gut))
        runner.write(self.run/'out_of_window_records.json', {'records':[]})

    def saved_validation(self, gated=False):
        self.save_discovery()
        first = {'results':[{'context_id':self.cid,'decision':'PASS','reason':'Original R1'}]}
        runner.write(self.run/'first_screen.json', first)
        prepared_candidates = {'articles':[self.article]}
        prepared = {'results':[{'context_id':self.cid,'decision':'PASS'}], 'pass':1,
                    'input_digest':runner.digest([first,prepared_candidates])}
        directory = self.run/'validation'
        runner.write(directory/'r1_pass_candidates.json',prepared_candidates)
        runner.write(directory/'r1_pass_packet.json',prepared)
        runner.write(directory/'r1_precedence_manifest.json',{'source':'native'})
        row = {'context_id':self.cid,'pmid':'123','pmcid':'PMC123','exposure':'Fiber','cancer':self.disease,
               'outcome':'Incidence','eligibility':'INCLUDE','full_text_eligible':gated}
        r2 = {'status':'complete','model':self.comparison.CLAUDE_R2_MODEL,'protocol_version':self.comparison.PROTOCOL_VERSION,
              'source_first_input_digest':prepared['input_digest'],'expected_contexts':1,'completed_contexts':1,'results':[row]}
        full = {**row,'full_text_status':'INCLUDE_META','source_claude_r2_context_digest':runner.digest(row)}
        r3 = {'status':'complete','model':self.comparison.GEMINI_R3_MODEL,'protocol_version':self.comparison.PROTOCOL_VERSION,
              'known_gated_contexts':int(gated),'completed_contexts':int(gated),'source_manifest_digest':runner.digest({}),
              'source_claude_r2_results_digest':runner.digest(r2),'results':[full] if gated else []}
        runner.write(directory/'claude_r2_results.json',r2)
        runner.write(directory/'gemini_r3_results.json',r3)
        runner.write(directory/'r3_source_manifest.json',{})
        self.comparison._sealed_complete_r2_for_r3 = Mock(side_effect=lambda path:(runner.read(path/'claude_r2_results.json'),[row]))
        return r2,r3

    def test_saved_discovery_adopted_without_search_or_candidate_mutation(self):
        self.save_discovery()
        before = (self.run/'candidates.json').read_bytes()
        first = runner.discover_once(self.run,self.monthly,self.engine,True,runner.DEFAULT_END)
        second = runner.discover_once(self.run,self.monthly,self.engine,True,runner.DEFAULT_END)
        self.assertEqual(first,second)
        self.assertEqual((self.run/'candidates.json').read_bytes(),before)
        self.monthly.discover.assert_not_called()
        self.assertTrue(runner.verify_stage_receipt(self.run,'discover'))

    def test_fresh_discovery_runs_once_then_reuses_exact_seal(self):
        def discover(*args,**kwargs):
            self.save_discovery()
            return self.candidates
        self.monthly.discover.side_effect=discover
        runner.discover_once(self.run,self.monthly,self.engine,True,runner.DEFAULT_END)
        runner.discover_once(self.run,self.monthly,self.engine,True,runner.DEFAULT_END)
        self.monthly.discover.assert_called_once_with(None,runner.DEFAULT_END,self.run,catalog='combined')

    def test_discovery_tampering_blocks_without_reissuing_ncbi(self):
        self.save_discovery()
        runner.discover_once(self.run,self.monthly,self.engine,True,runner.DEFAULT_END)
        packet=runner.read(self.run/'candidates.json');packet['articles'][0]['title']='Changed'
        runner.write(self.run/'candidates.json',packet)
        with self.assertRaisesRegex(RuntimeError,'artifact changed'):
            runner.discover_once(self.run,self.monthly,self.engine,True,runner.DEFAULT_END)
        self.monthly.discover.assert_not_called()

    def test_changed_exposure_ontology_blocks_saved_discovery(self):
        self.save_discovery()
        runner.discover_once(self.run,self.monthly,self.engine,True,runner.DEFAULT_END)
        self.monthly.exposure_catalog.return_value={'Fiber':['Different alias']}
        with self.assertRaisesRegex(RuntimeError,'Immutable campaign'):
            runner.discover_once(self.run,self.monthly,self.engine,True,runner.DEFAULT_END)
        self.monthly.discover.assert_not_called()

    def test_partial_or_wrong_scope_candidates_cannot_be_adopted(self):
        for field,value in [('candidate_contexts',999),('publication_date_end','2025-01-01'),('cancer_types',['Historical cancer'])]:
            with self.subTest(field=field):
                self.save_discovery()
                packet=copy.deepcopy(self.candidates);packet[field]=value
                runner.write(self.run/'candidates.json',packet)
                with self.assertRaises(RuntimeError):
                    runner.discover_once(self.run,self.monthly,self.engine,True,runner.DEFAULT_END)
        self.monthly.discover.assert_not_called()

    def test_complete_native_audit_required_for_adoption(self):
        self.save_discovery()
        (self.run/'esearch_audit.json').unlink()
        with self.assertRaisesRegex(RuntimeError,'ESearch audit'):
            runner.discover_once(self.run,self.monthly,self.engine,True,runner.DEFAULT_END)

    def test_both_native_query_audit_formats_preserve_retrieved_counts(self):
        for gut in [True,False]:
            with self.subTest(gut=gut):
                path=self.run/str(gut);path.mkdir()
                runner.write(path/'candidates.json',self.candidates)
                runner.write(path/'esearch_audit.json',self.discovery_audit(gut))
                stats=runner.capture_discovery_counts(path,self.candidates,gut)['diseases'][self.disease]
                self.assertEqual(stats['pubmed_retrieved_matches'],1)
                self.assertEqual(stats['deduplicated_eligible_date_pmids'],1)

    def test_stage_receipt_rejects_changed_upstream_input(self):
        self.saved_validation()
        runner.seal_stage_receipt(self.run,'validation-r2')
        self.assertTrue(runner.verify_stage_receipt(self.run,'validation-r2'))
        runner.write(self.run/'first_screen.json',{'results':[]})
        with self.assertRaisesRegex(RuntimeError,'stage inputs changed'):
            runner.verify_stage_receipt(self.run,'validation-r2')

    def test_incomplete_stage_cannot_be_sealed(self):
        self.save_discovery()
        with self.assertRaises(FileNotFoundError):
            runner.seal_stage_receipt(self.run,'r1')
        self.assertFalse((self.run/'stage_receipts/r1.json').exists())

    def test_completed_native_r3_adopted_without_refinalizing_or_rewriting(self):
        self.save_discovery()
        for name in ('first_screen.json','second_screen.json',*runner.STAGE_OUTPUTS['r3']):
            runner.write(self.run/name,{'native':'immutable '+name})
        before={name:(self.run/name).read_bytes() for name in runner.STAGE_OUTPUTS['r3']}
        self.monthly.finalize_evidence=Mock(side_effect=AssertionError('Must not re-finalize'))
        self.assertTrue(runner.reuse_completed_stage(self.run,'r3',self.monthly,self.comparison,self.engine,True))
        self.monthly.validate_final_screening.assert_called_once_with(self.run)
        self.monthly.finalize_evidence.assert_not_called()
        self.assertEqual(before,{name:(self.run/name).read_bytes() for name in runner.STAGE_OUTPUTS['r3']})

    def test_native_validation_rejection_prevents_completed_stage_adoption(self):
        self.save_discovery()
        for name in ('first_screen.json','second_screen.json',*runner.STAGE_OUTPUTS['r3']):
            runner.write(self.run/name,{'native':'invalid'})
        self.monthly.validate_final_screening.side_effect=RuntimeError('Stale native lineage')
        with self.assertRaisesRegex(RuntimeError,'Stale native lineage'):
            runner.reuse_completed_stage(self.run,'r3',self.monthly,self.comparison,self.engine,True)
        self.assertFalse((self.run/'stage_receipts/r3.json').exists())

    def test_native_primary_validation_precedes_any_normalized_write(self):
        self.monthly.validate_final_screening.side_effect=RuntimeError('Native final seal invalid')
        with self.assertRaisesRegex(RuntimeError,'Native final seal invalid'):
            runner.normalized_packets(self.run,self.monthly,self.comparison,self.engine,True)
        self.assertFalse((self.run/'chatgpt_final_packet.json').exists())

    def test_valid_comparison_sources_are_read_only(self):
        self.saved_validation()
        before={str(p):p.read_bytes() for p in self.run.rglob('*.json')}
        runner.validate_validation_packets(self.run,self.monthly,self.comparison,self.engine,True)
        self.assertEqual(before,{str(p):p.read_bytes() for p in self.run.rglob('*.json')})
        self.comparison._sealed_complete_r2_for_r3.assert_called_once()
        self.comparison._validate_r3_source_proofs.assert_called_once()

    def test_validation_rejects_stale_r1_lineage_model_duplicates_and_coverage(self):
        for change in ['source','model','duplicates','missing']:
            with self.subTest(change=change):
                r2,r3=self.saved_validation()
                if change=='source':r2['source_first_input_digest']='stale'
                if change=='model':r2['model']='unexpected-model'
                if change=='duplicates':r2['results']*=2
                if change=='missing':r2['results']=[]
                runner.write(self.run/'validation/claude_r2_results.json',r2)
                with self.assertRaises(RuntimeError):
                    runner.validate_validation_packets(self.run,self.monthly,self.comparison,self.engine,True)

    def test_r3_detached_from_exact_r2_or_missing_gate_is_rejected(self):
        for change in ['source','missing','manifest']:
            with self.subTest(change=change):
                r2,r3=self.saved_validation(gated=True)
                if change=='source':r3['results'][0]['source_claude_r2_context_digest']='stale'
                if change=='missing':r3['results']=[]
                if change=='manifest':r3['source_manifest_digest']='stale'
                runner.write(self.run/'validation/gemini_r3_results.json',r3)
                with self.assertRaises(RuntimeError):
                    runner.validate_validation_packets(self.run,self.monthly,self.comparison,self.engine,True)

    def test_r3_raw_source_revalidation_failure_blocks_normalization(self):
        self.saved_validation(gated=True)
        self.comparison._revalidate_completed_r3_sources.side_effect=RuntimeError('Raw source modified')
        with self.assertRaisesRegex(RuntimeError,'Raw source modified'):
            runner.validate_validation_packets(self.run,self.monthly,self.comparison,self.engine,True)

    def test_receipt_cannot_address_historical_output_tree(self):
        with self.assertRaisesRegex(RuntimeError,'unsafe artifact'):
            runner._artifact_path(self.run,'published:../legacy.json')


if __name__=='__main__':
    unittest.main()
