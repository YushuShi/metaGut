"""Offline streaming retrieval tests; every network operation is mocked."""
import copy
import json
import shutil
import tempfile
import unittest
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import ibd_streaming_candidates as streaming
from scripts import monthly_evidence_update as monthly


class StreamingCandidateTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.catalog = {name: {'catalog_source': 'current'}
                        for name in ('Parent', 'Child', 'Grandchild', 'Leaf')}
        self.catalog['Leaf']['catalog_source'] = 'additional'
        self.diseases = ('IBD', 'CD', 'UC')
        self.queries = {name: f'"{name}"[Title/Abstract]' for name in self.diseases}
        self.hierarchy = {'Child': ('Parent',), 'Grandchild': ('Child',)}
        for name, value in (
                ('CANCER_QUERIES', self.queries),
                ('exposure_catalog', Mock(return_value=self.catalog)),
                ('exposure_hierarchy', Mock(return_value=self.hierarchy)),
                ('saved_contexts', Mock(return_value=set()))):
            self.stack.enter_context(patch.object(monthly, name, value))
        self.periods = monthly.pubmed_search_period_manifest(monthly.fixed_pubmed_search_periods(
            date(1, 1, 1), date(2026, 10, 24)))
        jobs = monthly.build_search_jobs(monthly.exposure_terms_from_catalog(self.catalog),
                                        self.queries, monthly.exposure_excluded_terms_from_catalog(self.catalog))
        self.progress = {
            'schema_version': monthly.DISCOVERY_PROGRESS_SCHEMA_VERSION,
            'esearch_protocol_version': monthly.ESEARCH_PROTOCOL_VERSION,
            'publication_date_start': None, 'publication_date_end': '2026-10-24',
            'exposures': list(self.catalog), 'selected_exposures': list(self.catalog),
            'cancer_types': list(self.diseases), 'catalog': 'combined',
            'revision_aware': False, 'rollup_vitamin_k': False,
            'query_fingerprint': monthly.discovery_query_fingerprint(jobs),
            'fixed_search_periods': self.periods, 'completed_queries': {},
            'updated_at': '2026-10-24T12:00:00-04:00',
        }

    def add_exposure(self, exposure, pmids=('1',), diseases=None):
        pmids = sorted(pmids, key=int)
        for disease in diseases or self.diseases:
            audits = [{**period, 'reported_count': len(pmids) if index == 0 else 0,
                       'retrieved_count': len(pmids) if index == 0 else 0,
                       'esearch_requests': 1, 'recursive_split_required': False}
                      for index, period in enumerate(self.periods)]
            entry = {'exposure': exposure, 'cancer': disease, 'pmids': list(pmids),
                     'reported_count': len(pmids), 'retrieved_count': len(pmids),
                     'unique_pmid_count': len(pmids), 'cross_period_duplicate_occurrences': 0,
                     'cross_period_duplicate_pmids': [], 'cross_period_duplicate_counts': {},
                     'esearch_requests': len(self.periods),
                     'pmid_sha256': monthly.pmid_list_sha256(pmids), 'search_periods': audits}
            self.progress['completed_queries'][monthly.discovery_job_key(exposure, disease)] = entry

    def test_leaf_ready_but_parent_requires_all_catalog_descendants(self):
        self.add_exposure('Parent')
        self.add_exposure('Child')
        self.add_exposure('Leaf')
        self.assertEqual(streaming.ready_exposures(self.progress, monthly, list(self.catalog), self.diseases), ['Leaf'])
        self.add_exposure('Grandchild', diseases=('IBD', 'CD'))
        self.assertEqual(streaming.ready_exposures(self.progress, monthly, list(self.catalog), self.diseases), ['Leaf'])
        self.add_exposure('Grandchild')
        self.assertEqual(streaming.ready_exposures(self.progress, monthly, list(self.catalog), self.diseases), list(self.catalog))

    def test_malformed_receipt_fingerprint_and_manifest_fail_before_classification(self):
        self.add_exposure('Leaf')
        manifest = {'publication_date_start': None, 'publication_date_end': '2026-10-24',
                    'diseases': list(self.diseases), 'queries': self.queries}
        streaming.validate_progress_snapshot(self.progress, monthly, list(self.catalog), self.diseases, manifest)
        for kind in ('fingerprint', 'receipt', 'manifest'):
            progress, candidate_manifest = copy.deepcopy(self.progress), copy.deepcopy(manifest)
            if kind == 'fingerprint':
                progress['query_fingerprint'] = 'stale'
            elif kind == 'receipt':
                next(iter(progress['completed_queries'].values()))['retrieved_count'] = 0
            else:
                candidate_manifest['publication_date_end'] = '2026-10-23'
            with self.subTest(kind=kind), self.assertRaises(RuntimeError):
                streaming.validate_progress_snapshot(progress, monthly, list(self.catalog), self.diseases, candidate_manifest)

    def test_parent_dedupe_is_stable_and_ibd_subtypes_remain_separate(self):
        for exposure, pmids in (('Parent', ('1', '2')), ('Child', ('1',)),
                                ('Grandchild', ()), ('Leaf', ())):
            self.add_exposure(exposure, pmids)
        metadata = {'1': {'pmid': '1', 'title': 'Shared', 'abstract': 'Evidence', 'published_date': '2020'},
                    '2': {'pmid': '2', 'title': 'Parent only', 'abstract': 'Evidence', 'published_date': '2020'}}
        self.assertEqual(streaming.exposure_pmids(self.progress, 'Parent', monthly, '2026-10-24'), ['2'])
        packet = streaming.build_exposure_candidates(self.progress, 'Parent', metadata, monthly, '2026-10-24')
        self.assertEqual(packet['candidate_pmids'], 1)
        self.assertEqual(packet['candidate_contexts'], 3)
        self.assertEqual({c['cancer'] for c in packet['articles'][0]['candidate_contexts']}, set(self.diseases))
        self.assertEqual(packet['redundant_parent_contexts_omitted'], 3)
        self.assertNotIn('candidate_contexts', metadata['2'])

    def test_native_saved_context_filter_date_selection_and_candidate_flags(self):
        self.add_exposure('Leaf', ('1', '2', '3', '4'))
        saved = {('1', monthly.safe_context_part('Leaf'), monthly.safe_context_part('CD'))}
        monthly.saved_contexts.return_value = saved
        metadata = {
            '1': {'pmid': '1', 'title': 'Electronic date', 'abstract': 'Evidence',
                  'published_date': '2027', 'journal_publication_date': '2027',
                  'electronic_publication_date': '2026-09-01', 'mesh': ['Diet']},
            '2': {'pmid': '2', 'title': 'Future', 'published_date': '2027-01-01'},
            '3': {'pmid': '3', 'title': 'Unknown date', 'published_date': 'Unknown'},
            '4': {'pmid': '4', 'title': 'Partial year', 'published_date': '2026'},
        }
        packet = streaming.build_exposure_candidates(self.progress, 'Leaf', metadata, monthly, '2026-10-24')
        self.assertEqual([a['pmid'] for a in packet['articles']], ['1', '3', '4'])
        self.assertEqual(packet['articles'][0]['published_date'], '2026-09-01')
        self.assertEqual(packet['articles'][1]['published_date'], 'Unknown')
        self.assertEqual(packet['articles'][2]['published_date'], '2026')
        self.assertEqual(packet['postfetch_out_of_window_omitted'], 1)
        self.assertEqual({c['cancer'] for c in packet['articles'][0]['candidate_contexts']}, {'IBD', 'UC'})
        for article in packet['articles']:
            for context in article['candidate_contexts']:
                self.assertEqual(context['catalog_source'], 'additional')
                self.assertIs(context['included_source_context'], False)
                self.assertIs(context['direct_search_context'], True)
                self.assertEqual(context['outcome'], 'Incidence')

    def test_incomplete_descendant_missing_metadata_or_wrong_cutoff_cannot_build(self):
        self.add_exposure('Parent')
        with self.assertRaisesRegex(RuntimeError, 'unfinished'):
            streaming.build_exposure_candidates(self.progress, 'Parent', {}, monthly, '2026-10-24')
        self.add_exposure('Leaf')
        with self.assertRaisesRegex(RuntimeError, 'exact-PMID metadata'):
            streaming.build_exposure_candidates(self.progress, 'Leaf', {}, monthly, '2026-10-24')
        with self.assertRaisesRegex(RuntimeError, 'cutoff'):
            streaming.build_exposure_candidates(self.progress, 'Leaf', {}, monthly, '2026-10-23')


class MetadataCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fetch = patch.object(monthly, '_entrez_fetch_batch', side_effect=self.records)
        self.mock_fetch = self.fetch.start()
        self.addCleanup(self.fetch.stop)

    @staticmethod
    def records(pmids):
        return {pmid: {'pmid': pmid, 'title': 'Official ' + pmid,
                       'abstract': 'Original source abstract', 'mesh': ['Diet'],
                       'published_date': '2020'} for pmid in pmids}, 1

    def test_native_chunks_reused_across_exposures_and_restart_with_source_hashes(self):
        cache = streaming.MetadataCache(self.root, monthly)
        first = cache.ensure(['1', '2'])
        first['1']['title'] = 'Caller mutation'
        second = cache.ensure(['2', '3'])
        self.assertEqual(second['2']['title'], 'Official 2')
        self.assertEqual(self.mock_fetch.call_args_list[0].args, (['1', '2'],))
        self.assertEqual(self.mock_fetch.call_args_list[1].args, (['3'],))
        receipts = cache.receipts_for(['1', '2', '3'])
        self.assertEqual(receipts['1']['record_sha256'], streaming._digest(cache.records['1']))
        self.assertEqual(receipts['1']['source_chunk_sha256'], streaming._file_hash(self.root/receipts['1']['source_chunk']))
        reloaded = streaming.MetadataCache(self.root, monthly)
        self.assertEqual(reloaded.ensure(['1', '2', '3']), {**cache.records})
        self.assertEqual(self.mock_fetch.call_count, 2)

    def test_missing_pmids_stop_before_classification_but_successes_stay_cached(self):
        self.mock_fetch.side_effect = lambda pmids: ({'1': {'pmid': '1', 'title': 'Official'}}, 1)
        cache = streaming.MetadataCache(self.root, monthly)
        with self.assertRaisesRegex(RuntimeError, 'omitted exact requested'):
            cache.ensure(['1', '2'])
        self.assertEqual(cache.ensure(['1']), {'1': {'pmid': '1', 'title': 'Official'}})
        self.assertEqual(self.mock_fetch.call_count, 1)

    def test_exact_pmid_guard_rejects_a_misidentified_native_record(self):
        self.mock_fetch.side_effect = lambda pmids: ({'1': {'pmid': '999', 'title': 'Wrong'}}, 1)
        cache = streaming.MetadataCache(self.root, monthly)
        with self.assertRaisesRegex(RuntimeError, 'invalid record'):
            cache.ensure(['1'])
        self.assertEqual(cache.records, {})

    def test_tampered_native_source_chunk_cannot_be_reused_or_refetched_silently(self):
        cache = streaming.MetadataCache(self.root, monthly)
        cache.ensure(['1'])
        receipt = cache.receipts_for(['1'])['1']
        source = self.root/receipt['source_chunk']
        chunk = json.loads(source.read_text())
        chunk['records']['1']['abstract'] = 'Changed'
        source.write_text(json.dumps(chunk))
        with self.assertRaisesRegex(RuntimeError, 'receipt changed'):
            cache.ensure(['1'])
        with self.assertRaisesRegex(RuntimeError, 'chunk changed'):
            streaming.MetadataCache(self.root, monthly)
        self.assertEqual(self.mock_fetch.call_count, 1)

    def test_receipted_chunk_cannot_outlive_its_request_manifest(self):
        cache = streaming.MetadataCache(self.root, monthly)
        cache.ensure(['1'])
        receipt = cache.receipts_for(['1'])['1']
        (self.root/receipt['request_manifest']).unlink()
        with self.assertRaisesRegex(RuntimeError, 'Orphan metadata chunk'):
            streaming.MetadataCache(self.root, monthly)
        with self.assertRaisesRegex(RuntimeError, 'Orphan metadata chunk'):
            cache.ensure(['1'])
        self.assertEqual(self.mock_fetch.call_count, 1)

    def test_unreceipted_orphan_raw_chunk_is_not_silently_ignored(self):
        cache = streaming.MetadataCache(self.root, monthly)
        cache.ensure(['1'])
        receipt = cache.receipts_for(['1'])['1']
        other_root = self.root/'other_cache'
        source = self.root/receipt['source_chunk']
        orphan = other_root/receipt['source_chunk']
        orphan.parent.mkdir(parents=True)
        shutil.copyfile(source, orphan)
        with self.assertRaisesRegex(RuntimeError, 'Orphan metadata chunk'):
            streaming.MetadataCache(other_root, monthly)
        self.assertEqual(self.mock_fetch.call_count, 1)

    def test_unexpected_batch_index_cannot_escape_request_manifest(self):
        cache = streaming.MetadataCache(self.root, monthly)
        cache.ensure(['1'])
        receipt = cache.receipts_for(['1'])['1']
        source = self.root/receipt['source_chunk']
        shutil.copyfile(source, source.with_name('batch_99999999.json'))
        with self.assertRaisesRegex(RuntimeError, 'Orphan metadata chunk'):
            streaming.MetadataCache(self.root, monthly)
        self.assertEqual(self.mock_fetch.call_count, 1)

    def test_interruption_after_native_chunk_before_receipt_can_recover_with_manifest(self):
        cache = streaming.MetadataCache(self.root, monthly)
        cache.ensure(['1'])
        (self.root/'source_receipts.json').unlink()
        recovered = streaming.MetadataCache(self.root, monthly)
        self.assertEqual(recovered.ensure(['1'])['1']['pmid'], '1')
        self.assertTrue((self.root/'source_receipts.json').is_file())
        self.assertEqual(self.mock_fetch.call_count, 1)


if __name__ == '__main__':
    unittest.main()
