#!/usr/bin/env python3
"""Overlap completed IBD exposure searches, abstract retrieval, and native R1.

Run discovery separately with --stage discover. This coordinator owns only its
R1 shards until discovery releases the campaign lock and seals candidates.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import ibd_streaming_candidates as staging
from scripts import run_ibd_extension as ibd
from scripts import run_nonmalignant_extension as runner


def now():
    return datetime.now().astimezone().isoformat()


def final_exposure_candidates(candidates, exposure):
    """Keep exactly one exposure's already-final official candidate records."""
    packet = {key: copy.deepcopy(value) for key, value in candidates.items()
              if key != 'articles'}
    articles = []
    for original in candidates['articles']:
        contexts = [copy.deepcopy(context) for context in original['candidate_contexts']
                    if context['exposure'] == exposure]
        if contexts:
            article = copy.deepcopy(original)
            article['candidate_contexts'] = contexts
            articles.append(article)
    packet.update(articles=articles, exposures=[exposure], selected_exposures=[exposure],
                  listed_exposures=1, candidate_pmids=len(articles),
                  candidate_contexts=sum(len(article['candidate_contexts']) for article in articles))
    return packet


def campaign_lock_is_free(run):
    with (run / '.extension.lock').open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def final_discovery(run):
    if not (run / 'candidates.json').is_file() or not (run / 'stage_receipts/discover.json').is_file():
        return None
    if not campaign_lock_is_free(run):
        return None
    if not runner.verify_stage_receipt(run, 'discover'):
        return None
    return runner.read(run / 'candidates.json')


def shard_path(root, exposure):
    return root / 'shards' / runner.digest(exposure)[:20]


def verify_shard_source(shard, exposure, campaign_sha, monthly, metadata=None):
    source = runner.read(shard / 'stream_source.json')
    if not isinstance(source, dict):
        raise RuntimeError('Streaming shard lacks its immutable source receipt')
    if (source.get('exposure') != exposure or source.get('campaign_manifest_sha256') != campaign_sha
            or source.get('source_digest') != runner.digest({key: value for key, value in source.items()
                                                            if key != 'source_digest'})
            or source.get('candidates_sha256') != runner.file_hash(shard / 'candidates.json')
            or source.get('r1_prompt_contract_digest') != monthly.prompt_contract_digest('first')):
        raise RuntimeError('Streaming shard source/model/prompt lineage changed')
    packet = runner.read(shard / 'candidates.json')
    if packet.get('selected_exposures') != [exposure]:
        raise RuntimeError('Streaming shard contains another exposure')
    if any(row.get('exposure') != exposure for row in monthly.candidate_context_map(packet).values()):
        raise RuntimeError('Streaming shard has mixed exposure contexts')
    stream_root = shard.parent.parent
    run = stream_root.parent
    if source.get('final_candidates_sha256'):
        if source['final_candidates_sha256'] != runner.file_hash(run / 'candidates.json'):
            raise RuntimeError('Final streaming candidate source changed')
        if packet != final_exposure_candidates(runner.read(run / 'candidates.json'), exposure):
            raise RuntimeError('Final exposure shard differs from canonical evidence')
    else:
        relative = source.get('discovery_snapshot_path')
        snapshot_path = (stream_root / str(relative)).resolve()
        if not relative or not snapshot_path.is_relative_to(stream_root.resolve()):
            raise RuntimeError('Streaming query snapshot path is unsafe')
        snapshot = runner.read(snapshot_path)
        if runner.digest(snapshot) != source.get('discovery_snapshot_sha256'):
            raise RuntimeError('Immutable streaming query snapshot changed')
        manifest = runner.read(run / 'campaign_manifest.json')
        exposures = list(monthly.exposure_catalog('combined'))
        staging.validate_progress_snapshot(snapshot, monthly, exposures, ibd.PROFILE.diseases, manifest)
        hierarchy = monthly.exposure_hierarchy()
        dependencies = {child for child in exposures if child == exposure or exposure.casefold() in {
            parent.casefold() for parent in monthly.hierarchy_ancestors(child, hierarchy)}}
        current = runner.read(run / 'discovery_progress.json')
        audit = runner.read(run / 'esearch_audit.json', {})
        for key, query in snapshot['completed_queries'].items():
            if query['exposure'] not in dependencies:
                continue
            if current:
                equal = current.get('completed_queries', {}).get(key) == query
            else:
                equal = audit.get('queries', {}).get(key) == {
                    field: value for field, value in query.items() if field != 'pmids'}
            if not equal:
                raise RuntimeError('A completed query used by a streaming shard changed')
        metadata = metadata or staging.MetadataCache(stream_root / 'metadata', monthly)
        receipts = source.get('metadata_source_receipts', {})
        if metadata.receipts_for(receipts) != receipts:
            raise RuntimeError('Streaming PubMed metadata source receipt changed')
        records = {pmid: copy.deepcopy(metadata.records[pmid]) for pmid in receipts}
        rebuilt = staging.build_exposure_candidates(snapshot, exposure, records, monthly, ibd.PROFILE.end_date)
        if packet != rebuilt:
            raise RuntimeError('Streaming candidate evidence differs from its official source')
    return source


def freeze_shard(run, stream_root, exposure, candidates, monthly, *, metadata_receipts=None,
                 progress=None, final_candidates_sha=None):
    shard = shard_path(stream_root, exposure)
    campaign_sha = runner.file_hash(run / 'campaign_manifest.json')
    if (shard / 'stream_source.json').exists():
        return shard
    if (shard / 'candidates.json').exists():
        # No paid dispatch occurs before source sealing; identical bytes may be
        # completed after a filesystem interruption, never silently replaced.
        if runner.read(shard / 'candidates.json') != runner.clean(candidates):
            raise RuntimeError('Unsealed streaming candidates differ from reconstruction')
    else:
        runner.write(shard / 'candidates.json', candidates, immutable=True)
    source = {'schema_version': 1, 'campaign': ibd.PROFILE.name, 'exposure': exposure,
              'campaign_manifest_sha256': campaign_sha,
              'r1_prompt_contract_digest': monthly.prompt_contract_digest('first'),
              'candidates_sha256': runner.file_hash(shard / 'candidates.json'),
              'metadata_source_receipts': metadata_receipts or {},
              'final_candidates_sha256': final_candidates_sha}
    if progress is not None:
        snapshot_digest = runner.digest(progress)
        relative = Path('snapshots') / (snapshot_digest + '.json')
        source['discovery_snapshot_sha256'] = snapshot_digest
        source['discovery_snapshot_path'] = str(relative)
        runner.write(stream_root / relative, progress, immutable=True)
    source['source_digest'] = runner.digest(source)
    runner.write(shard / 'stream_source.json', source, immutable=True)
    return shard


def status_path(run):
    return run / 'streaming_r1' / 'status.json'


def stream(run, monthly, *, poll_seconds=20.0):
    stream_root = run / 'streaming_r1'
    stream_root.mkdir(parents=True, exist_ok=True)
    manifest = runner.read(run / 'campaign_manifest.json')
    exposures = list(monthly.exposure_catalog('combined'))
    diseases = list(ibd.PROFILE.diseases)
    metadata = staging.MetadataCache(stream_root / 'metadata', monthly)
    # Existing release files are frozen by the campaign baseline. Avoid
    # rescanning every old cache for every individual exposure shard.
    known_contexts = monthly.saved_contexts()
    runner._campaign_attribute(monthly, 'saved_contexts', lambda: known_contexts)
    done = set()
    stats = {'schema_version': 1, 'campaign': ibd.PROFILE.name,
             'total_exposures': len(exposures), 'started_at': now(),
             'model': monthly.configured_screening_model('first'),
             'reasoning_effort': 'high', 'retrieval_interval_seconds': 1.0,
             'screened_contexts': 0, 'pass': 0, 'fail': 0, 'paid_calls': 0,
             'completed_exposures': 0}
    while len(done) < len(exposures):
        final = final_discovery(run)
        progress = None if final else runner.read(run / 'discovery_progress.json')
        if final:
            ready = exposures
        elif progress:
            staging.validate_progress_snapshot(progress, monthly, exposures, diseases, manifest)
            ready = staging.ready_exposures(progress, monthly, exposures, diseases)
        else:
            ready = []
        pending = [exposure for exposure in ready if exposure not in done]
        # Start with small nonempty groups so the first real model response is
        # checked before large exposure queues, while retaining the same rules.
        if progress:
            sizes = {exposure: set() for exposure in pending}
            for query in progress['completed_queries'].values():
                if query['exposure'] in sizes:
                    sizes[query['exposure']].update(query['pmids'])
            pending.sort(key=lambda exposure: (not sizes[exposure], len(sizes[exposure])))
        if not pending:
            stats.update(status='waiting_for_retrieval', updated_at=now())
            runner.write(status_path(run), stats)
            if campaign_lock_is_free(run) and final is None:
                raise RuntimeError('Discovery stopped before sealing candidates; resume discovery first')
            time.sleep(poll_seconds)
            continue
        for exposure in pending:
            shard = shard_path(stream_root, exposure)
            if not (shard / 'stream_source.json').exists():
                stats.update(status='fetching_abstracts', current_exposure=exposure, updated_at=now())
                runner.write(status_path(run), stats)
                if final is not None:
                    packet = final_exposure_candidates(final, exposure)
                    shard = freeze_shard(run, stream_root, exposure, packet, monthly,
                                         final_candidates_sha=runner.file_hash(run / 'candidates.json'))
                else:
                    pmids = staging.exposure_pmids(progress, exposure, monthly, ibd.PROFILE.end_date)
                    records = metadata.ensure(pmids)
                    packet = staging.build_exposure_candidates(progress, exposure, records, monthly,
                                                               ibd.PROFILE.end_date)
                    shard = freeze_shard(run, stream_root, exposure, packet, monthly,
                                         metadata_receipts=metadata.receipts_for(pmids), progress=progress)
            verify_shard_source(shard, exposure, runner.file_hash(run / 'campaign_manifest.json'), monthly, metadata)
            stats.update(status='screening', current_exposure=exposure, updated_at=now())
            runner.write(status_path(run), stats)
            packet = monthly.first_screen(shard)
            monthly.validate_first_screen_packet(runner.read(shard / 'candidates.json'), packet)
            done.add(exposure)
            stats['completed_exposures'] = len(done)
            stats['screened_contexts'] += len(packet['results'])
            stats['pass'] += packet['pass']
            stats['fail'] += packet['fail']
            stats['paid_calls'] += int(packet.get('usage', {}).get('calls') or 0)
            stats['paid_calls_basis'] = 'Completed exposure shards; active native shard progress retains its own live ledger.'
            stats.update(status='screening', updated_at=now())
            runner.write(status_path(run), stats)
            print(json.dumps({key: stats[key] for key in ('completed_exposures', 'total_exposures',
                             'screened_contexts', 'pass', 'fail', 'paid_calls', 'current_exposure')}), flush=True)
    while final_discovery(run) is None:
        if campaign_lock_is_free(run):
            raise RuntimeError('Discovery stopped before its final receipt was sealed')
        stats.update(status='waiting_for_final_candidates', updated_at=now())
        runner.write(status_path(run), stats)
        time.sleep(poll_seconds)
    from scripts.ibd_r1_adoption import adopt_shards
    with (run / '.extension.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stats.update(status='adopting', updated_at=now())
        runner.write(status_path(run), stats)
        adoption = adopt_shards(run, [shard_path(stream_root, exposure) for exposure in exposures], monthly)
    stats.update(status='adopted', updated_at=now(), adoption_receipt='r1_shard_adoption.json')
    runner.write(status_path(run), stats)
    return adoption


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--poll-seconds', type=float, default=20.0)
    parser.add_argument('--no-continue', action='store_true', help='Stop after adoption, before R2/R3')
    args = parser.parse_args(argv)
    if not 1 <= args.poll_seconds <= 60:
        parser.error('--poll-seconds must be between 1 and 60')
    run = ROOT / 'data/monthly_updates' / ibd.PROFILE.name
    root = run / 'streaming_r1'
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.coordinator.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with runner.campaign_profile(ibd.PROFILE):
                monthly, _, _, _ = runner.configure_campaign(run, ibd.PROFILE.end_date)
                monthly.NCBI_KEYED_MIN_INTERVAL_SECONDS = 1.0
                monthly.NCBI_PUBLIC_MIN_INTERVAL_SECONDS = 1.0
                key_status = monthly.configure_entrez()
                print(json.dumps({'streaming_r1': 'starting', 'ncbi_key_status': key_status,
                                  'request_interval_seconds': 1.0}), flush=True)
                stream(run, monthly, poll_seconds=args.poll_seconds)
        except Exception as exc:
            from scripts.run_claude_gemini_parallel_review import safe_error
            runner.write(root / 'operational_error.json', {'recorded_at': now(),
                         'error_type': type(exc).__name__, 'reason': safe_error(exc)})
            state = runner.read(status_path(run), {})
            state.update(status='operational_error', updated_at=now(), error_type=type(exc).__name__)
            runner.write(status_path(run), state)
            raise
    if not args.no_continue:
        # The campaign's original all-stage command validates and reuses the
        # sealed discovery and adopted R1 before advancing to both R2 tracks.
        from scripts import monthly_evidence_update as monthly
        monthly.NCBI_KEYED_MIN_INTERVAL_SECONDS = 1.0
        monthly.NCBI_PUBLIC_MIN_INTERVAL_SECONDS = 1.0
        return ibd.main(['--stage', 'all'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
