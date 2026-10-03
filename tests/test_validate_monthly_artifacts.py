"""Validate genuine native packet seals and reject broken monthly receipts offline."""
import copy
from datetime import date
import json
import importlib.util
import shutil
from types import SimpleNamespace
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from automation import monthly_adjudication as adjudication
from automation import monthly_parallel as parallel
from automation import monthly_pipeline as pipeline
from scripts import monthly_evidence_update as native
from scripts import validate_monthly_artifacts as validator


class MonthlyArtifactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='.test-monthly-artifacts-', dir=validator.REPO_ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.start, self.end = '2026-08-17', '2026-10-02'
        self.run = self.root / 'data/monthly_updates' / f'{self.start}_{self.end}'
        self.reports = self.root / 'data/monthly_reports' / self.run.name
        self.run.mkdir(parents=True); self.reports.mkdir(parents=True)
        self.enterContext(patch.object(native, 'load_runtime_environment'))
        self.enterContext(patch.object(native, 'write_run_cost_report'))
        self.enterContext(patch.object(native, 'CACHE_DIR', self.root / 'Cached_results'))
        self.enterContext(patch.object(native, 'cornell_json_call', side_effect=AssertionError('No paid calls in fixture')))
        self.write_discovery()
        native.first_screen(self.run)
        native.second_screen(self.run)
        native.full_text_review(self.run)
        native.finalize_evidence(self.run, self.reports)
        self.write_review_application()

    def write(self, name, packet):
        path = self.run / name; path.parent.mkdir(parents=True, exist_ok=True)
        native.save_json(path, packet)

    def write_discovery(self):
        catalog = native.exposure_catalog('combined')
        terms = native.exposure_terms_from_catalog(catalog)
        jobs = native.build_search_jobs(terms, native.CANCER_QUERIES, native.exposure_excluded_terms_from_catalog(catalog))
        periods = native.pubmed_search_period_manifest(native.fixed_pubmed_search_periods(date.fromisoformat(self.start), date.fromisoformat(self.end)))
        self.periods = periods
        shared = {'publication_date_start':self.start, 'publication_date_end':self.end,
            'selected_exposures':list(terms), 'catalog':'combined', 'catalog_sources':{name:str(catalog[name].get('catalog_source') or 'current') for name in terms},
            'revision_aware':False, 'rollup_vitamin_k':False, 'esearch_protocol_version':native.ESEARCH_PROTOCOL_VERSION,
            'fixed_search_periods':periods, 'fixed_period_executions_expected':len(jobs)*len(periods)}
        totals={'total_period_reported_matches':0,'total_period_retrieved_matches':0,'sum_query_unique_pmids':0}
        duplicates={'queries_with_duplicates':0,'duplicate_occurrences':0,'duplicate_pmids':[]}
        queries = {native.discovery_job_key(exposure,cancer):{'exposure':exposure,'cancer':cancer,'reported_count':0,'retrieved_count':0,'unique_pmid_count':0,
            'cross_period_duplicate_occurrences':0,'cross_period_duplicate_pmids':[],'cross_period_duplicate_counts':{},'esearch_requests':len(periods),'pmid_sha256':native.pmid_list_sha256([]),
            'search_periods':[{**period,'reported_count':0,'retrieved_count':0,'esearch_requests':1,'recursive_split_required':False} for period in periods]} for exposure,cancer,_ in jobs}
        request_count=len(jobs)*len(periods)
        self.write('esearch_audit.json',{**shared,'schema_version':1,'logical_exposure_scope_queries':len(jobs),'actual_esearch_requests':request_count,'match_totals':totals,'cross_period_duplicates':duplicates,'queries':queries})
        self.candidates={**shared,'schema_version':1,'listed_exposures':len(terms),'exposures':list(terms),'cancer_types':list(native.CANCER_QUERIES),
            'esearch_match_totals':totals,'cross_period_duplicates':duplicates,'ncbi_requests':{'esearch':request_count,'efetch':0,'total':request_count},'efetch_missing_pmids':0,
            'candidate_pmids':0,'candidate_contexts':0,'articles':[]}
        self.write('candidates.json',self.candidates)
        native.write_protocol_artifacts(self.run)
        self.write('pubmed_search_periods.json',{'requested_start_date':self.start,'requested_end_date':self.end,'periods':periods,'period_count':len(periods),'esearch_protocol_version':native.ESEARCH_PROTOCOL_VERSION})

    def write_review_application(self, *, driver=None, transport=None):
        independent=parallel.run_parallel(validator.REPO_ROOT,self.run,driver=driver,client=object() if driver else None)
        review=adjudication.adjudicate_run(self.run,self.reports,transport=transport or (lambda request: (_ for _ in ()).throw(AssertionError('No paid calls'))))
        gate={'schema_version':1,'policy':'human_review_before_disputed_application','source_final_screening_sha256':pipeline.sha256(self.run/'final_screening.json'),
              'blocked_context_ids':review['blocked_context_ids'],'review_csv':review['csv_path'],'review_csv_sha256':pipeline.sha256(Path(review['csv_path'])),
              'adjudication_path':review['adjudication_path'],'adjudication_sha256':pipeline.sha256(Path(review['adjudication_path']))}
        self.write(pipeline.GATE_FILENAME,gate)
        self.write(pipeline.MANIFEST_FILENAME,{'repository':'metaGut','run_id':self.run.name,'raw_packet_sha256':pipeline.packet_hashes(self.run),'independent_review':independent,'review':review})
        native.apply_to_saved_results(self.run)
        (self.reports/'cost.txt').write_text('No model calls in the empty fixture.\n')

    def validate(self):
        return validator.validate_run(self.run.parent,self.reports.parent,self.start,self.end,root=validator.REPO_ROOT)

    def test_native_empty_run_is_valid_and_read_only(self):
        before={str(path):path.read_bytes() for path in self.root.rglob('*') if path.is_file()}
        self.assertTrue(self.validate()['valid'])
        self.assertEqual(before,{str(path):path.read_bytes() for path in self.root.rglob('*') if path.is_file()})

    def test_missing_or_incomplete_query_is_rejected(self):
        audit=native.load_json(self.run/'esearch_audit.json',{})
        key=next(iter(audit['queries']))
        for change in ('missing','retrieved'):
            with self.subTest(change=change):
                invalid=copy.deepcopy(audit)
                if change=='missing':del invalid['queries'][key]
                else:invalid['queries'][key]['search_periods'][0]['retrieved_count']=1
                self.write('esearch_audit.json',invalid)
                with self.assertRaisesRegex(validator.ArtifactValidationError,'query inventory|retrieval is incomplete'):
                    self.validate()
        self.write('esearch_audit.json',audit)

    def test_changed_scientific_final_rejected_even_with_new_digest(self):
        final=native.load_json(self.run/'final_screening.json',{})
        final['poolability_policy']['hierarchy_projections_pooled']=True
        native.seal_final_packet(final)
        self.write('final_screening.json',final)
        with self.assertRaisesRegex(RuntimeError,'poolability_policy'):
            self.validate()

    def test_tampered_independent_receipt_is_rejected(self):
        path=self.run/'monthly_parallel/monthly_status.json'
        path.write_text('{}')
        with self.assertRaisesRegex(validator.ArtifactValidationError,'hash mismatch'):
            self.validate()

    def test_application_filter_tamper_is_rejected(self):
        packet=native.load_json(self.run/'monthly_application_filter.json',{})
        packet['accepted_application_records']=1
        self.write('monthly_application_filter.json',packet)
        with self.assertRaisesRegex(validator.ArtifactValidationError,'filter'):
            self.validate()

    def test_resealed_unauthorized_application_is_rejected(self):
        applied=native.load_json(self.run/'applied_changes.json',{})
        applied['changes']=[{'exposure':'Tea','cancer':'Stomach cancer','added_pmids':['123'],'refreshed_pmids':[]}]
        applied['changes_digest']=native.digest_json(applied['changes'])
        applied['packet_digest']=native.digest_json({key:value for key,value in applied.items() if key!='packet_digest'})
        self.write('applied_changes.json',applied)
        with self.assertRaisesRegex(validator.ArtifactValidationError,'unauthorized'):
            self.validate()

    def test_genuine_poolable_native_context_remains_held_and_unapplied(self):
        spec=importlib.util.spec_from_file_location('gut_native_fixture',Path(__file__).with_name('test_downstream_hardening.py'))
        fixture=importlib.util.module_from_spec(spec); spec.loader.exec_module(fixture)
        candidates=copy.deepcopy(self.candidates)
        article=fixture.candidate_packet(exposure='Vitamin K1')['articles'][0]
        article['published_date']='2026-09-01'
        candidates.update(articles=[article],candidate_pmids=1,candidate_contexts=1)
        candidates['ncbi_requests']['efetch']=1
        candidates['ncbi_requests']['total']+=1
        totals={'total_period_reported_matches':1,'total_period_retrieved_matches':1,'sum_query_unique_pmids':1}
        candidates['esearch_match_totals']=totals
        audit=native.load_json(self.run/'esearch_audit.json',{})
        audit['match_totals']=totals
        query=audit['queries'][native.discovery_job_key('Vitamin K1','Stomach cancer')]
        query.update(reported_count=1,retrieved_count=1,unique_pmid_count=1,pmid_sha256=native.pmid_list_sha256(['123']))
        query['search_periods'][0].update(reported_count=1,retrieved_count=1)
        self.write('esearch_audit.json',audit)
        with patch.object(fixture,'candidate_packet',return_value=candidates):
            fixture.write_sealed_abstract_pipeline(self.run,exposure='Vitamin K1')
        final=native.finalize_evidence(self.run,self.reports)
        self.assertEqual(final['results'][0]['full_text_status'],'INCLUDE_META')
        cid=final['results'][0]['context_id']
        shutil.rmtree(self.run/'monthly_parallel')
        shutil.rmtree(self.run/'monthly_adjudication')
        independent=copy.deepcopy(native.load_json(self.run/'second_screen.json',{})['results'][0])
        independent['extraction']['total_n']=2000
        independent['full_text_eligible']=False
        driver=SimpleNamespace(CLAUDE_R2_MODEL=parallel.MODELS['r2'],GEMINI_R3_MODEL=parallel.MODELS['r3'],
            run_r2=lambda output,client: native.save_json(output/'claude_r2_results.json',{'results':[independent]}),
            run_r3=lambda output,client: native.save_json(output/'gemini_r3_results.json',{'results':[]}),
            write_outputs_and_state=lambda output,stopped_reason: None)
        def unresolved(request):
            source=request['input']
            return {'model':adjudication.MODEL,'result':{**{key:source[key] for key in ('context_id','pmid','exposure','disease')},
                'recommendation':'UNRESOLVED','confidence':'low','rationale':'The discrepant population counts require original-source review.',
                'evidence_source':'none','evidence_quote':'','requires_full_text':True}}
        self.write_review_application(driver=driver,transport=unresolved)
        self.assertEqual(self.validate()['held_contexts'],1)
        filtered=native.load_json(self.run/'monthly_application_filter.json',{})
        self.assertEqual(filtered['deferred_context_ids'],[cid])
        self.assertEqual(filtered['accepted_application_records'],0)
        self.assertEqual(native.load_json(self.run/'applied_changes.json',{})['changes'],[])
        self.assertEqual(native.validate_final_screening(self.run)['results'][0]['full_text_status'],'INCLUDE_META')
        # Application-only holds cannot be removed by editing the filter receipt.
        filtered.update(accepted_application_records=1,deferred_context_ids=[],held_context_ids=[])
        self.write('monthly_application_filter.json',filtered)
        with self.assertRaisesRegex(validator.ArtifactValidationError,'filter'):
            self.validate()

    def test_cli_executes_success_and_failure_without_network(self):
        command=[sys.executable,str(validator.REPO_ROOT/'scripts/validate_monthly_artifacts.py'),'--start-date',self.start,'--end-date',self.end,'--updates-root',str(self.run.parent),'--reports-root',str(self.reports.parent)]
        good=subprocess.run(command,cwd=validator.REPO_ROOT,text=True,capture_output=True)
        self.assertEqual(good.returncode,0,good.stderr)
        self.assertTrue(json.loads(good.stdout)['valid'])
        (self.run/'esearch_audit.json').unlink()
        bad=subprocess.run(command,cwd=validator.REPO_ROOT,text=True,capture_output=True)
        self.assertEqual(bad.returncode,1)
        self.assertIn('Missing',bad.stderr)


if __name__=='__main__':
    unittest.main()
