"""Offline coordinator source checks; retrieval and model calls are mocked."""
import copy
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts import run_ibd_streaming as coordinator


class StreamingCoordinatorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run = Path(temporary.name) / 'campaign'
        self.root = self.run / 'streaming_r1'
        self.root.mkdir(parents=True)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.diseases = list(coordinator.ibd.PROFILE.diseases)
        self.manifest = {'campaign': coordinator.ibd.PROFILE.name,
                         'publication_date_end': coordinator.ibd.PROFILE.end_date}
        coordinator.runner.write(self.run / 'campaign_manifest.json', self.manifest)
        self.progress = {'updated_at': '2026-10-24T12:00:00-04:00', 'completed_queries': {
            exposure + '|' + disease: {'exposure': exposure, 'cancer': disease,
                                      'pmids': ['123'], 'reported_count': 1}
            for exposure in ('Fiber', 'Child', 'Other') for disease in self.diseases}}
        coordinator.runner.write(self.run / 'discovery_progress.json', self.progress)
        self.record = {'pmid': '123', 'title': 'Official prospective study',
                       'abstract': 'Original source abstract', 'mesh': ['Humans'],
                       'publication_types': ['Journal Article'], 'authors': ['Author A'],
                       'journal': 'Journal', 'doi': '10.example/123', 'pmcid': 'PMC123',
                       'published_date': '2026-01-01', 'journal_publication_date': '2026-01-01',
                       'electronic_publication_date': '2025-12-30',
                       'pubmed_url': 'https://pubmed.ncbi.nlm.nih.gov/123/'}
        self.receipts = {'123': {'record_sha256': coordinator.runner.digest(self.record),
                                'source_chunk': 'chunk.json', 'source_chunk_sha256': 'source-hash'}}
        self.metadata = SimpleNamespace(records={'123': copy.deepcopy(self.record)},
                                        receipts_for=Mock(side_effect=lambda values: {
                                            key: copy.deepcopy(self.receipts[key]) for key in values}))
        self.monthly = SimpleNamespace(
            prompt_contract_digest=Mock(return_value='r1-prompt-contract'),
            candidate_context_map=lambda packet: {
                article['pmid'] + '|' + context['exposure'] + '|' + context['cancer']: context
                for article in packet['articles'] for context in article['candidate_contexts']},
            exposure_catalog=Mock(return_value={name: {} for name in ('Fiber', 'Child', 'Other')}),
            exposure_hierarchy=Mock(return_value={'Child': ('Fiber',)}),
            hierarchy_ancestors=lambda child, hierarchy: ['Fiber'] if child == 'Child' else [],
            saved_contexts=Mock(return_value=set()),
            configured_screening_model=Mock(return_value='gpt-6-luna'),
            first_screen=Mock(side_effect=AssertionError('No paid calls permitted in source tests')))
        self.validation = self.stack.enter_context(patch.object(
            coordinator.staging, 'validate_progress_snapshot', return_value={}))
        self.stack.enter_context(patch.object(coordinator.staging, 'build_exposure_candidates',
                                            side_effect=self.build_candidates))

    def build_candidates(self, progress, exposure, records, monthly, end_date):
        article = copy.deepcopy(records['123'])
        article['candidate_contexts'] = [
            {'exposure': exposure, 'cancer': disease, 'outcome': 'Incidence',
             'catalog_source': 'current', 'direct_search_context': True,
             'included_source_context': False} for disease in self.diseases]
        return {'articles': [article], 'exposures': [exposure], 'selected_exposures': [exposure],
                'candidate_pmids': 1, 'candidate_contexts': 3,
                'publication_date_end': end_date, 'cancer_types': self.diseases,
                'streaming_snapshot_digest': coordinator.runner.digest(progress)}

    def freeze_early(self, exposure='Fiber'):
        packet = self.build_candidates(self.progress, exposure, self.metadata.records,
                                       self.monthly, coordinator.ibd.PROFILE.end_date)
        return coordinator.freeze_shard(self.run, self.root, exposure, packet, self.monthly,
                                        metadata_receipts=self.receipts, progress=self.progress)

    def verify(self, shard, exposure='Fiber'):
        return coordinator.verify_shard_source(
            shard, exposure, coordinator.runner.file_hash(self.run / 'campaign_manifest.json'),
            self.monthly, self.metadata)

    def assert_stream_stops_before_paid_call(self, expected_message):
        with (patch.object(coordinator, 'final_discovery', return_value=None),
              patch.object(coordinator.staging, 'MetadataCache', return_value=self.metadata),
              patch.object(coordinator.staging, 'ready_exposures', return_value=['Fiber'])):
            with self.assertRaisesRegex(RuntimeError, expected_message):
                coordinator.stream(self.run, self.monthly, poll_seconds=1)
        self.monthly.first_screen.assert_not_called()

    def test_final_projection_retains_full_evidence_and_only_requested_contexts(self):
        fiber = self.build_candidates(self.progress, 'Fiber', self.metadata.records, self.monthly, '2026-10-24')
        source = copy.deepcopy(fiber)
        other = copy.deepcopy(fiber['articles'][0])
        for context in other['candidate_contexts']:
            context['exposure'] = 'Other'
        source['articles'][0]['candidate_contexts'] += other['candidate_contexts']
        unrelated = copy.deepcopy(other)
        unrelated['pmid'] = '456'
        source['articles'].append(unrelated)
        source.update(exposures=['Fiber', 'Other'], selected_exposures=['Fiber', 'Other'],
                      candidate_pmids=2, candidate_contexts=9)
        before = copy.deepcopy(source)
        result = coordinator.final_exposure_candidates(source, 'Fiber')
        self.assertEqual(result['articles'], fiber['articles'])
        self.assertEqual(result['candidate_pmids'], 1)
        self.assertEqual(result['candidate_contexts'], 3)
        self.assertEqual(result['selected_exposures'], ['Fiber'])
        result['articles'][0]['mesh'].append('Caller mutation')
        self.assertEqual(source, before)

    def test_frozen_shards_share_one_verified_immutable_query_snapshot(self):
        first, second = self.freeze_early(), self.freeze_early('Other')
        source = self.verify(first)
        self.verify(second, 'Other')
        self.assertEqual(len(list((self.root / 'snapshots').glob('*.json'))), 1)
        self.assertEqual(source['metadata_source_receipts'], self.receipts)
        self.validation.assert_called()
        self.metadata.receipts_for.assert_called()

    def test_changed_shared_snapshot_stops_before_inference(self):
        shard = self.freeze_early()
        source = coordinator.runner.read(shard / 'stream_source.json')
        path = self.root / source['discovery_snapshot_path']
        changed = coordinator.runner.read(path)
        changed['updated_at'] = 'changed'
        coordinator.runner.write(path, changed)
        self.assert_stream_stops_before_paid_call('Immutable streaming query snapshot changed')

    def test_changed_metadata_receipt_stops_before_inference(self):
        self.freeze_early()
        self.receipts['123']['source_chunk_sha256'] = 'changed'
        self.assert_stream_stops_before_paid_call('metadata source receipt changed')

    def test_changed_metadata_content_stops_before_inference(self):
        self.freeze_early()
        self.metadata.records['123']['publication_types'] = ['Review']
        self.assert_stream_stops_before_paid_call('candidate evidence differs')

    def test_changed_parent_or_descendant_query_stops_before_inference(self):
        self.freeze_early()
        for exposure in ('Fiber', 'Child'):
            changed = copy.deepcopy(self.progress)
            changed['completed_queries'][exposure + '|' + self.diseases[0]]['pmids'] = ['456']
            coordinator.runner.write(self.run / 'discovery_progress.json', changed)
            with self.subTest(exposure=exposure):
                self.assert_stream_stops_before_paid_call('completed query used by a streaming shard changed')

    def test_unrelated_query_progress_can_change_without_invalidating_a_closed_exposure(self):
        shard = self.freeze_early()
        changed = copy.deepcopy(self.progress)
        changed['completed_queries']['Other|' + self.diseases[0]]['pmids'] = ['456']
        coordinator.runner.write(self.run / 'discovery_progress.json', changed)
        self.verify(shard)

    def test_final_source_uses_exact_canonical_candidate_bytes(self):
        canonical = self.build_candidates(self.progress, 'Fiber', self.metadata.records,
                                          self.monthly, coordinator.ibd.PROFILE.end_date)
        coordinator.runner.write(self.run / 'candidates.json', canonical)
        packet = coordinator.final_exposure_candidates(canonical, 'Fiber')
        shard = coordinator.freeze_shard(self.run, self.root, 'Fiber', packet, self.monthly,
            final_candidates_sha=coordinator.runner.file_hash(self.run / 'candidates.json'))
        self.verify(shard)
        canonical['articles'][0]['abstract'] = 'Changed final source'
        coordinator.runner.write(self.run / 'candidates.json', canonical)
        with self.assertRaisesRegex(RuntimeError, 'Final streaming candidate source changed'):
            self.verify(shard)

    def test_final_shard_must_equal_the_canonical_exposure_projection(self):
        canonical = self.build_candidates(self.progress, 'Fiber', self.metadata.records,
                                          self.monthly, coordinator.ibd.PROFILE.end_date)
        coordinator.runner.write(self.run / 'candidates.json', canonical)
        packet = coordinator.final_exposure_candidates(canonical, 'Fiber')
        packet['articles'][0]['abstract'] = 'Different shard evidence'
        shard = coordinator.freeze_shard(self.run, self.root, 'Fiber', packet, self.monthly,
            final_candidates_sha=coordinator.runner.file_hash(self.run / 'candidates.json'))
        with self.assertRaisesRegex(RuntimeError, 'Final exposure shard differs from canonical evidence'):
            self.verify(shard)

    def test_after_discovery_current_query_checks_use_the_sealed_audit(self):
        shard = self.freeze_early()
        (self.run / 'discovery_progress.json').unlink()
        audit = {'queries': {key: {field: value for field, value in query.items() if field != 'pmids'}
                             for key, query in self.progress['completed_queries'].items()}}
        coordinator.runner.write(self.run / 'esearch_audit.json', audit)
        self.verify(shard)
        audit['queries']['Child|' + self.diseases[0]]['reported_count'] = 2
        coordinator.runner.write(self.run / 'esearch_audit.json', audit)
        with self.assertRaisesRegex(RuntimeError, 'completed query used by a streaming shard changed'):
            self.verify(shard)


if __name__ == '__main__':
    unittest.main()
