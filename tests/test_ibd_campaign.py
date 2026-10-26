"""Offline checks of IBD campaign isolation and effort-bound resume contracts."""
import copy
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nonmalignant_disease_config import IBD_DISEASES, NEW_DISEASES
from scripts import run_ibd_extension as ibd
from scripts import run_nonmalignant_extension as runner


class IBDCampaignTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name)

    def test_ibd_context_rejects_old_diseases_and_restores_legacy_scope(self):
        previous = runner.RUN_NAME, runner.DEFAULT_END
        with runner.campaign_profile(ibd.PROFILE):
            self.assertEqual(runner.campaign_diseases(), IBD_DISEASES)
            for disease in IBD_DISEASES:
                runner.assert_new_contexts({'articles': [{'candidate_contexts': [{'cancer': disease}]}]})
            with self.assertRaisesRegex(RuntimeError, 'Historical disease'):
                runner.assert_new_contexts({'articles': [{'candidate_contexts': [{'cancer': NEW_DISEASES[0]}]}]})
        self.assertEqual(runner.campaign_diseases(), NEW_DISEASES)
        self.assertEqual((runner.RUN_NAME, runner.DEFAULT_END), previous)
        self.assertIsNone(runner.screening_contract())

    def test_effort_change_invalidates_completed_stage_before_reuse(self):
        with runner.campaign_profile(ibd.PROFILE):
            contract = runner.screening_contract()
            runner.write(self.run/'campaign_manifest.json', contract)
            runner.write(self.run/'candidates.json', {'articles': []})
            runner.write(self.run/'first_screen.json', {'results': []})
            runner.seal_stage_receipt(self.run, 'r1')
            self.assertTrue(runner.verify_stage_receipt(self.run, 'r1'))
            changed = copy.deepcopy(contract)
            changed['reasoning_efforts']['r1'] = 'medium'
            runner.write(self.run/'campaign_manifest.json', changed)
            with self.assertRaisesRegex(RuntimeError, 'stage inputs changed'):
                runner.verify_stage_receipt(self.run, 'r1')

    def test_opted_in_manifest_binds_models_efforts_and_queries_without_api(self):
        from scripts import monthly_evidence_update as monthly
        from scripts import run_bacterial_alias_delta as isolation
        from scripts import run_claude_gemini_parallel_review as comparison
        names = ('CANCER_QUERIES', 'CANCER_SCOPE_SUMMARY', 'FIRST_SCREEN_SYSTEM',
                 'FIRST_SCREEN_INSTRUCTIONS', 'SECOND_SCREEN_SYSTEM',
                 'SECOND_SCREEN_INSTRUCTIONS', 'FULL_TEXT_SYSTEM', 'FULL_TEXT_INSTRUCTIONS',
                 'is_benign_digestive_adenoma_title')
        with ExitStack() as stack:
            for name in names:
                stack.enter_context(patch.object(monthly, name, getattr(monthly, name)))
            for module, name in ((isolation, 'OUTPUT_DIR'), (isolation, 'REPORT_DIR'),
                                 (comparison, 'COST_PATH'), (comparison, 'PUBLICATION_DATE_END')):
                stack.enter_context(patch.object(module, name, getattr(module, name)))
            stack.enter_context(patch.object(isolation, '_install_local_cost_isolation'))
            gateway = stack.enter_context(patch.object(comparison, '_configure_client'))
            before_queries = monthly.CANCER_QUERIES
            before_prompt = monthly.SECOND_SCREEN_INSTRUCTIONS
            before_comparison_date = comparison.PUBLICATION_DATE_END
            with runner.campaign_profile(ibd.PROFILE):
                runner.configure_campaign(self.run, ibd.PROFILE.end_date)
                manifest = runner.read(self.run/'campaign_manifest.json')
                self.assertEqual(manifest['schema_version'], 2)
                self.assertEqual(manifest['models'], ibd.PROFILE.models)
                self.assertEqual(manifest['models']['validation-r2'], 'claude-opus-5-5')
                self.assertEqual(manifest['models']['validation-r3'], 'gemini-3.8-flash')
                self.assertEqual(manifest['reasoning_efforts'], ibd.PROFILE.reasoning_efforts)
                self.assertEqual(set(manifest['queries']), set(IBD_DISEASES))
                self.assertEqual(manifest['screening_contract_digest'], runner.screening_contract()['contract_digest'])
                self.assertEqual(monthly.configured_screening_model('second'), 'gpt-6.1-sol')
                before = (self.run/'campaign_manifest.json').read_bytes()
                runner.configure_campaign(self.run, ibd.PROFILE.end_date)
                self.assertEqual(before, (self.run/'campaign_manifest.json').read_bytes())
                with self.assertRaisesRegex(ValueError, 'cutoff is fixed'):
                    runner.configure_campaign(self.run, '2026-10-23')
            self.assertIs(monthly.CANCER_QUERIES, before_queries)
            self.assertEqual(monthly.SECOND_SCREEN_INSTRUCTIONS, before_prompt)
            self.assertEqual(comparison.PUBLICATION_DATE_END, before_comparison_date)
            gateway.assert_not_called()
            legacy_run = self.run/'legacy'
            runner.configure_campaign(legacy_run, runner.DEFAULT_END)
            legacy_manifest = runner.read(legacy_run/'campaign_manifest.json')
            self.assertEqual(legacy_manifest['schema_version'], 1)
            self.assertEqual(legacy_manifest['diseases'], list(NEW_DISEASES))
            self.assertEqual(legacy_manifest['models']['r2'], 'gpt-5.6-sol')
            self.assertNotIn('reasoning_efforts', legacy_manifest)
            self.assertNotIn('screening_contract_digest', legacy_manifest)
        self.assertEqual(monthly.configured_screening_model('second'), 'gpt-5.6-sol')

    def test_namespace_prevents_published_receipts_using_legacy_tree(self):
        with runner.campaign_profile(ibd.PROFILE):
            self.assertEqual(runner._artifact_path(self.run, 'published:scope.json'),
                             runner.ROOT/'combined'/ibd.PROFILE.name/'scope.json')
            with self.assertRaisesRegex(RuntimeError, 'unsafe artifact'):
                runner._artifact_path(self.run, 'published:../old.json')

    def test_snapshot_preserves_old_releases_and_excludes_own_run_and_scratch(self):
        artifacts = {
            'Cached_results/old.json': '{"evidence":true}',
            'data/monthly_updates/previous/campaign_manifest.json': '{}',
            f'data/monthly_updates/{ibd.PROFILE.name}/new.json': '{}',
            'combined/old/tmp/ad_hoc.json': '{}',
            'data/monthly_updates/previous/second_screen_progress.json': '{}',
        }
        for relative, content in artifacts.items():
            path = self.run/relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        baseline = self.run/'audit/baseline.json'
        result = ibd.snapshot_baseline(self.run, baseline)
        self.assertEqual(set(result['files']), {
            'Cached_results/old.json', 'data/monthly_updates/previous/campaign_manifest.json'})
        before = baseline.read_bytes()
        with patch.object(runner, 'ROOT', self.run):
            ibd.snapshot_baseline(self.run, baseline)
        self.assertEqual(before, baseline.read_bytes())
        (self.run/'Cached_results/old.json').write_text('{"evidence":false}')
        with patch.object(runner, 'ROOT', self.run), self.assertRaisesRegex(RuntimeError, 'protected scientific'):
            ibd.snapshot_baseline(self.run, baseline)

    def test_astra_xhigh_is_transmitted_and_recorded(self):
        response = SimpleNamespace(model='gpt-6-astra', id='mock-response', usage=None,
                                   choices=[SimpleNamespace(message=SimpleNamespace(content='{"decision":"include"}'))])
        create = Mock(return_value=response)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        comparison = SimpleNamespace(_configure_client=Mock(return_value=SimpleNamespace(
            with_options=Mock(return_value=client))))
        with runner.campaign_profile(ibd.PROFILE):
            call = runner.astra_transport(comparison)
            receipt = call({'response_schema': {'type': 'object'}, 'article': 'Evidence'})
            self.assertEqual(receipt['screening_contract_digest'], runner.screening_contract()['contract_digest'])
        self.assertEqual(create.call_args.kwargs['reasoning_effort'], 'xhigh')
        self.assertEqual(create.call_args.kwargs['extra_body'], {'drop_params': False})
        self.assertEqual(create.call_args.kwargs['model'], 'gpt-6-astra')
        self.assertEqual(receipt['reasoning_effort_requested'], 'xhigh')
        self.assertIsNone(receipt['reasoning_effort_reported'])
        self.assertFalse(receipt['reasoning_effort_verified'])
        response.reasoning_effort = 'xhigh'
        checked = call({'response_schema': {'type': 'object'}})
        self.assertTrue(checked['reasoning_effort_verified'])
        response.reasoning_effort = 'medium'
        with self.assertRaisesRegex(RuntimeError, 'different adjudication effort'):
            call({'response_schema': {'type': 'object'}})
        response.model = 'another-model'
        with self.assertRaisesRegex(RuntimeError, 'different adjudication model'):
            call({'response_schema': {'type': 'object'}})

    def test_preservation_allows_ui_javascript_but_protects_saved_results_and_generated_assets(self):
        names = ('static/script.js', 'static/settings.js', 'static/style.css', 'static/plots/generated.js',
                 'Cached_results/saved.json')
        for name in names:
            path = self.run/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('original')
        baseline = self.run/'baseline.json'
        runner.write(baseline, {'files': {name: {'sha256': runner.file_hash(self.run/name)} for name in names}})
        before = baseline.read_bytes()
        for name in names[:3]:
            (self.run/name).write_text('independent UI source change')
        with patch.object(runner, 'ROOT', self.run):
            result = runner.preservation_check(baseline, self.run/'check.json')
            self.assertTrue(result['unchanged'])
            self.assertEqual(result['checked_files'], 2)
            self.assertEqual({row['path'] for row in result['allowed_ui_source_changes']}, set(names[:3]))
            for name in names[3:]:
                (self.run/name).write_text('changed release evidence')
                with self.assertRaisesRegex(RuntimeError, 'protected scientific'):
                    runner.preservation_check(baseline, self.run/'check.json')
                (self.run/name).write_text('original')
        self.assertEqual(before, baseline.read_bytes())

    def test_profile_cannot_reuse_the_sealed_old_campaign(self):
        unsafe = replace(ibd.PROFILE, name='nonmalignant_extension_2026-09-10')
        with self.assertRaisesRegex(ValueError, 'separate safe namespace'):
            with runner.campaign_profile(unsafe):
                self.fail('Old campaign accepted')

    def test_unsealed_reconciliation_remains_resumable_without_being_adopted(self):
        for name in runner.STAGE_OUTPUTS['reconcile']:
            runner.write(self.run/name, {})
        packet = {'sealed':False,'results':[],'operational_errors':[{'context_id':'pending'}]}
        packet['packet_digest'] = runner.digest(packet)
        runner.write(self.run/'reconciliation/combined_final_screening.json',packet)
        with patch.object(runner,'normalized_packets') as normalize:
            self.assertFalse(runner.reuse_completed_stage(self.run,'reconcile',None,None,None,True))
            normalize.assert_not_called()
        packet['results'] = [{'tampered':True}]
        runner.write(self.run/'reconciliation/combined_final_screening.json',packet)
        with self.assertRaisesRegex(RuntimeError,'Unsealed reconciliation packet changed'):
            runner.reuse_completed_stage(self.run,'reconcile',None,None,None,True)


if __name__ == '__main__':
    unittest.main()
