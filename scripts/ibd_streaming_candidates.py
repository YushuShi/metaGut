"""Freeze native-equivalent IBD R1 candidates while retrieval continues.

This module never starts discovery or model inference. Its metadata loader uses
the caller's configured native NCBI client and a separate checkpoint directory.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
from collections import defaultdict
from datetime import date
from pathlib import Path


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _contract(monthly, all_exposures, diseases):
    catalog = monthly.exposure_catalog('combined')
    exposures = list(all_exposures)
    if exposures != list(catalog) or list(diseases) != list(monthly.CANCER_QUERIES):
        raise RuntimeError('Streaming ontology differs from the configured campaign')
    terms = monthly.exposure_terms_from_catalog(catalog)
    exclusions = monthly.exposure_excluded_terms_from_catalog(catalog)
    jobs = monthly.build_search_jobs(terms, monthly.CANCER_QUERIES, exclusions)
    return catalog, jobs


def validate_progress_snapshot(progress, monthly, all_exposures, diseases, manifest=None):
    """Require the current native query contract and every saved query audit."""
    if not isinstance(progress, dict):
        raise RuntimeError('Streaming requires a frozen discovery object')
    catalog, jobs = _contract(monthly, all_exposures, diseases)
    end_date = str(progress.get('publication_date_end') or '')
    try:
        periods = monthly.pubmed_search_period_manifest(monthly.fixed_pubmed_search_periods(
            date.fromisoformat('0001-01-01'), date.fromisoformat(end_date)))
    except ValueError as exc:
        raise RuntimeError('Streaming discovery has no valid fixed cutoff') from exc
    fingerprint = monthly.discovery_query_fingerprint(jobs)
    if (not monthly.discovery_progress_is_reusable(
            progress, start_date=None, end_date=end_date, exposures=list(all_exposures),
            cancer_types=list(diseases), fixed_search_periods=periods,
            query_fingerprint=fingerprint)
            or progress.get('catalog') != 'combined' or progress.get('revision_aware') is not False
            or progress.get('rollup_vitamin_k') is not False):
        raise RuntimeError('Streaming discovery fingerprint, date, or catalog differs')
    if manifest is not None:
        if (manifest.get('publication_date_start') is not None
                or manifest.get('publication_date_end') != end_date
                or manifest.get('diseases') != list(diseases)
                or manifest.get('queries') != monthly.CANCER_QUERIES):
            raise RuntimeError('Streaming discovery differs from its campaign manifest')
    verified = monthly.reusable_discovery_queries(progress['completed_queries'], jobs, periods)
    if set(verified) != set(progress['completed_queries']):
        raise RuntimeError('Streaming snapshot contains incomplete or malformed query receipts')
    return verified


def ready_exposures(progress, monthly, all_exposures, diseases):
    """Return complete exposures whose catalog descendants are also complete."""
    exposures, diseases = list(all_exposures), tuple(diseases)
    verified = validate_progress_snapshot(progress, monthly, exposures, diseases)
    complete = {exposure for exposure in exposures if all(
        monthly.discovery_job_key(exposure, disease) in verified for disease in diseases)}
    hierarchy = monthly.exposure_hierarchy()
    ancestors = {child: {parent.casefold() for parent in monthly.hierarchy_ancestors(child, hierarchy)}
                 for child in exposures}
    return [exposure for exposure in exposures if exposure in complete and all(
        child in complete for child in exposures
        if exposure.casefold() in ancestors[child])]


def _exposure_contexts(progress, exposure, monthly, end_date):
    exposures, diseases = progress.get('exposures', []), progress.get('cancer_types', [])
    if progress.get('publication_date_end') != end_date:
        raise RuntimeError('Streaming candidate cutoff differs from the snapshot')
    if exposure not in ready_exposures(progress, monthly, exposures, diseases):
        raise RuntimeError('Exposure or its descendants still have unfinished disease searches')
    verified = validate_progress_snapshot(progress, monthly, exposures, diseases)
    known = monthly.saved_contexts()
    contexts = defaultdict(set)
    for query in verified.values():
        for pmid in query['pmids']:
            monthly.add_candidate_context(contexts, known, pmid, query['exposure'],
                                          query['cancer'], rollup_vitamin_k=False)
    omitted = monthly.dedupe_parent_search_contexts(contexts)
    selected = {pmid: {(name, disease) for name, disease in values if name == exposure}
                for pmid, values in contexts.items() if any(name == exposure for name, _ in values)}
    return selected, known, [row for row in omitted if row['omitted_parent_exposure'] == exposure]


def exposure_pmids(progress, exposure, monthly, end_date):
    return sorted(_exposure_contexts(progress, exposure, monthly, end_date)[0], key=int)


def build_exposure_candidates(progress, exposure, metadata_records, monthly, end_date):
    """Apply native context suppression, exposure deduplication and date rules."""
    contexts, known, omitted = _exposure_contexts(progress, exposure, monthly, end_date)
    catalog = monthly.exposure_catalog('combined')
    sources = {name: entry.get('catalog_source') or 'current' for name, entry in catalog.items()}
    records, out_of_window = [], []
    for pmid in sorted(contexts, key=int):
        original = metadata_records.get(pmid)
        if not isinstance(original, dict) or str(original.get('pmid') or '') != pmid:
            raise RuntimeError('Verified exact-PMID metadata is missing for ' + pmid)
        record = copy.deepcopy(original)
        if 'candidate_contexts' in record:
            raise RuntimeError('Metadata cache must contain unmodified native PubMed records')
        record['candidate_contexts'] = [
            {'exposure': name, 'cancer': disease, 'outcome': 'Incidence',
             'catalog_source': sources[name], 'direct_search_context': True,
             'included_source_context': False}
            for name, disease in sorted(contexts[pmid])]
        selected_date = monthly.select_in_window_publication_date(record, None, end_date)
        if selected_date is None:
            out_of_window.append(record)
            continue
        record['published_date'] = selected_date
        records.append(record)
    return {
        'schema_version': 1, 'created_at': progress.get('updated_at'),
        'publication_date_start': None, 'publication_date_end': end_date,
        'listed_exposures': 1, 'exposures': [exposure], 'selected_exposures': [exposure],
        'catalog': 'combined', 'catalog_sources': {exposure: sources[exposure]},
        'revision_aware': False, 'rollup_vitamin_k': False,
        'cancer_types': list(progress['cancer_types']),
        'esearch_protocol_version': monthly.ESEARCH_PROTOCOL_VERSION,
        'fixed_search_periods': copy.deepcopy(progress['fixed_search_periods']),
        'saved_contexts_omitted': len(known), 'included_direct_contexts_seeded': 0,
        'redundant_parent_contexts_omitted': len(omitted),
        'redundant_parent_context_omissions': omitted,
        'candidate_pmids': len(records),
        'candidate_contexts': sum(len(record['candidate_contexts']) for record in records),
        'postfetch_out_of_window_omitted': len(out_of_window),
        'streaming_snapshot_digest': _digest(progress),
        'out_of_window_records': out_of_window, 'articles': records,
    }


class MetadataCache:
    """Immutable per-PMID records backed by validated native EFetch chunks."""
    def __init__(self, root, monthly):
        self.root, self.monthly = Path(root), monthly
        self.root.mkdir(parents=True, exist_ok=True)
        self.records, self.receipts = {}, {}
        self._chunk_receipts = {}
        self._seen_chunks = set()
        with self._lock():
            self._scan()

    def _lock(self):
        class Lock:
            def __enter__(inner):
                inner.handle = (self.root/'.metadata.lock').open('a')
                fcntl.flock(inner.handle, fcntl.LOCK_EX)
            def __exit__(inner, *_):
                inner.handle.close()
        return Lock()

    def _scan(self):
        ledger_path = self.root/'source_receipts.json'
        ledger = _load(ledger_path) if ledger_path.exists() else {'schema_version': 1, 'chunks': {}}
        if ledger_path.exists() and ledger.get('receipt_digest') != _digest(
                {key: value for key, value in ledger.items() if key != 'receipt_digest'}):
            raise RuntimeError('Metadata source receipt ledger changed')
        self._chunk_receipts = dict(ledger['chunks'])
        for relative, checksum in self._chunk_receipts.items():
            if relative not in self._seen_chunks:
                path = self.root/relative
                if not path.is_file() or _file_hash(path) != checksum:
                    raise RuntimeError('Immutable metadata source chunk changed or disappeared')
        changed = False
        recognized_chunks = set()
        for manifest_path in sorted((self.root/'requests').glob('*/request_manifest.json')):
            request = _load(manifest_path)
            if (type(request.get('batch_size')) is not int or request['batch_size'] < 1
                    or request.get('requested_pmids') != self.monthly.normalized_efetch_pmids(
                        request.get('requested_pmids', []))):
                raise RuntimeError('Metadata request manifest has invalid batching or PMID order')
            fingerprint = self.monthly.efetch_pmid_fingerprint(
                request['requested_pmids'], batch_size=request['batch_size'])
            if (request.get('request_digest') != _digest({key: value for key, value in request.items()
                                                       if key != 'request_digest'})
                    or request.get('pmid_fingerprint') != fingerprint
                    or manifest_path.parent.name != fingerprint):
                raise RuntimeError('Metadata request-set manifest changed')
            pmids, size = request['requested_pmids'], request['batch_size']
            for index, offset in enumerate(range(0, len(pmids), size)):
                path = self.monthly._efetch_chunk_path(manifest_path.parent, fingerprint, index)
                if not path.exists():
                    continue
                relative = str(path.relative_to(self.root))
                recognized_chunks.add(relative)
                if relative in self._seen_chunks:
                    continue
                chunk = self.monthly._validated_efetch_chunk(
                    path, pmid_fingerprint=fingerprint, batch_index=index,
                    requested_pmids=pmids[offset:offset+size])
                if chunk is None:
                    raise RuntimeError('Native metadata chunk failed exact-PMID validation')
                checksum = _file_hash(path)
                if relative in self._chunk_receipts and self._chunk_receipts[relative] != checksum:
                    raise RuntimeError('Immutable metadata source chunk changed')
                if relative not in self._chunk_receipts:
                    self._chunk_receipts[relative] = checksum
                    changed = True
                for pmid, record in chunk['records'].items():
                    if pmid in self.records and self.records[pmid] != record:
                        raise RuntimeError('Conflicting immutable PubMed metadata for PMID ' + pmid)
                    self.records[pmid] = copy.deepcopy(record)
                    self.receipts.setdefault(pmid, {
                        'pmid': pmid, 'record_sha256': _digest(record),
                        'source_chunk': relative, 'source_chunk_sha256': checksum,
                        'request_manifest': str(manifest_path.relative_to(self.root)),
                        'request_manifest_sha256': _file_hash(manifest_path),
                    })
                self._seen_chunks.add(relative)
        actual_chunks = {str(path.relative_to(self.root)) for path in
                         (self.root/'requests').glob('*/discovery_efetch_batches/*/batch_*.json')}
        if (set(self._chunk_receipts) - recognized_chunks
                or actual_chunks - recognized_chunks):
            raise RuntimeError('Orphan metadata chunk lacks its canonical request-set manifest or batch identity')
        if changed:
            ledger = {'schema_version': 1, 'chunks': self._chunk_receipts}
            ledger['receipt_digest'] = _digest(ledger)
            self.monthly.save_json(ledger_path, ledger)

    def ensure(self, pmids):
        requested = self.monthly.normalized_efetch_pmids(pmids)
        with self._lock():
            self._scan()
            missing = [pmid for pmid in requested if pmid not in self.records]
            if missing:
                size = self.monthly.PUBMED_EFETCH_BATCH_SIZE
                fingerprint = self.monthly.efetch_pmid_fingerprint(missing, batch_size=size)
                output = self.root/'requests'/fingerprint
                manifest = {'schema_version': 1, 'requested_pmids': missing,
                            'batch_size': size, 'pmid_fingerprint': fingerprint}
                manifest['request_digest'] = _digest(manifest)
                path = output/'request_manifest.json'
                if path.exists() and _load(path) != manifest:
                    raise RuntimeError('Immutable metadata request manifest changed')
                if not path.exists():
                    self.monthly.save_json(path, manifest)
                progress_path = output/'metadata_progress.json'
                progress = (_load(progress_path) if progress_path.exists() else
                            {'schema_version': self.monthly.DISCOVERY_PROGRESS_SCHEMA_VERSION})
                try:
                    self.monthly.checkpointed_entrez_fetch(
                        missing, output, progress, progress_path, batch_size=size)
                finally:
                    self._scan()
            absent = [pmid for pmid in requested if pmid not in self.records]
            if absent:
                raise RuntimeError('NCBI EFetch omitted exact requested PMID(s): ' + ', '.join(absent))
            self.receipts_for(requested)
            return {pmid: copy.deepcopy(self.records[pmid]) for pmid in requested}

    def receipts_for(self, pmids):
        requested = self.monthly.normalized_efetch_pmids(pmids)
        result = {}
        checked_sources = set()
        for pmid in requested:
            receipt = self.receipts.get(pmid)
            if receipt is None or _digest(self.records[pmid]) != receipt['record_sha256']:
                raise RuntimeError('Metadata record lacks an intact source receipt')
            for path_key, hash_key in (('source_chunk', 'source_chunk_sha256'),
                                       ('request_manifest', 'request_manifest_sha256')):
                identity = receipt[path_key], receipt[hash_key]
                if identity not in checked_sources:
                    if _file_hash(self.root/receipt[path_key]) != receipt[hash_key]:
                        raise RuntimeError('Immutable metadata source receipt changed')
                    checked_sources.add(identity)
            result[pmid] = copy.deepcopy(receipt)
        return result


def ensure_metadata(pmids, metadata_root, monthly):
    return MetadataCache(metadata_root, monthly).ensure(pmids)
