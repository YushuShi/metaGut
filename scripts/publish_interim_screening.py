"""Publish a verified partial campaign view; atomically activate only proved assets."""
from __future__ import annotations

import argparse
import fcntl
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import run_nonmalignant_extension as campaign
from scripts import project_completed_screening as projection
from scripts import build_summary_plots as summary


def verified_manifest(path):
    manifest = campaign.read(path)
    if manifest.get('schema_version') != 1 or manifest.get('campaign') != campaign.RUN_NAME:
        raise RuntimeError('Interim manifest identity is invalid.')
    if manifest.get('publication_status') != 'interim_screening_incomplete' or not manifest['screening_coverage']['incomplete']:
        raise RuntimeError('Interim view lost its incomplete-screening label.')
    counts = manifest['screening_coverage']
    if (any(type(counts.get(key)) is not int or counts[key] < 0 for key in
            ('original_contexts', 'retained_contexts', 'deferred_contexts')) or
            counts['deferred_contexts'] <= 0 or counts['original_contexts'] != counts['retained_contexts'] + counts['deferred_contexts']):
        raise RuntimeError('Interim coverage counts do not preserve the original denominator.')
    combined_prefix = Path('combined') / campaign.RUN_NAME / manifest['view_path']
    static_prefix = Path('static') / campaign.RUN_NAME / manifest['view_path']
    for name, sha in manifest['asset_sha256'].items():
        relative = Path(name)
        target = (campaign.ROOT / relative).resolve()
        if (relative.is_absolute() or '..' in relative.parts or
                not (relative.is_relative_to(combined_prefix) or relative.is_relative_to(static_prefix)) or
                not target.is_relative_to(campaign.ROOT.resolve()) or campaign.file_hash(target) != sha):
            raise RuntimeError('Interim asset is missing, changed, or outside its versioned namespace.')
    return manifest


def publish_interim(run):
    run = Path(run).resolve()
    original = campaign.ROOT / 'data/monthly_updates' / campaign.RUN_NAME
    if not run.is_relative_to(original / 'operational_continuations'):
        raise RuntimeError('Interim publication requires an isolated campaign subset.')
    with (original / '.extension.lock').open('a') as original_lock, (run / '.extension.lock').open('a') as lock:
        fcntl.flock(original_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monthly, comparison, engine, is_gut = campaign.configure_campaign(run, campaign.DEFAULT_END)
        coverage = projection.verify_projection(run)
        if coverage.get('projection_mode') != 'common_terminal':
            raise RuntimeError('Interim export requires the proved common terminal subset, not an R3 work queue.')
        if coverage['publication_allowed'] is not False:
            raise RuntimeError('An interim export must preserve the original incomplete-publication guard.')
        primary, validation = campaign.normalized_packets(run, monthly, comparison, engine, is_gut)
        packet_path = run / 'reconciliation/combined_final_screening.json'
        packet = campaign.read(packet_path)
        from scripts.nonmalignant_reconciliation import digest
        if (not packet.get('sealed') or packet.get('packet_digest') != digest({key: value for key, value in packet.items() if key != 'packet_digest'}) or
                packet.get('source_digest') != digest({'primary': primary, 'validation': validation, 'candidates': campaign.read(run / 'candidates.json')})):
            raise RuntimeError('Interim reconciliation is not sealed against the exact verified source subset.')
        coverage_sha = campaign.file_hash(run / 'coverage_manifest.json')
        identifier = 'reviewed_' + packet['packet_digest'][:16] + '_' + coverage_sha[:8]
        view_path = 'interim_views/' + identifier
        namespace = campaign.RUN_NAME + '/' + view_path
        destination = campaign.ROOT / 'combined' / namespace
        manifest_path = destination / 'interim_manifest.json'
        screening_coverage = {'incomplete': True, 'original_contexts': coverage['original_contexts'],
            'retained_contexts': coverage['retained_contexts'], 'deferred_contexts': coverage['deferred_contexts']}
        if manifest_path.exists():
            manifest = verified_manifest(manifest_path)
            if manifest['screening_coverage'] != screening_coverage:
                raise RuntimeError('Existing interim coverage does not match its scientific subset.')
        else:
            campaign.publish(run, engine, artifact_namespace=namespace, interim=True)
            # Every response cache carries the same user-facing coverage notice.
            for path in destination.rglob('*.json'):
                if 'Cached_results' in path.parts:
                    cache = campaign.read(path)
                    cache['screening_coverage'] = screening_coverage
                    stats = cache.get('screening_stats') or {}
                    stats.update(coverage_status='incomplete_operational_deferrals',
                        count_unit='article-exposure-disease contexts',
                        original_candidate_contexts=coverage['original_contexts'],
                        fully_reviewed_subset_contexts=coverage['retained_contexts'],
                        operationally_deferred_contexts=coverage['deferred_contexts'],
                        displayed_results_scope='fully reviewed subset',
                        operational_deferrals_are_scientific_exclusions=False)
                    cache['screening_stats'] = stats
                    campaign.write(path, cache)
            summary_views = {}
            for view in ('yes', 'no'):
                base = destination / 'subexposure_views' / view
                cache_root = base / 'Cached_results'
                cache_root.mkdir(parents=True, exist_ok=True)
                for disease, caches in summary.inventory(cache_root).items():
                    for cache, exposure in caches:
                        for dietary in (False, True):
                            summary.summarize_cache(cache, disease, exposure, dietary)
                value = summary.build(cache_root, base / 'Plot')
                summary_views[view] = {'languages': value['languages'], 'scopes': len(value['scopes']),
                    'available_plots': sum(plot['available'] for scope in value['scopes'].values() for plot in scope['plots'].values()),
                    'workbooks': sum(len(scope['workbooks']) for scope in value['scopes'].values())}
            assets = {}
            for base in (destination, campaign.ROOT / 'static' / namespace):
                for path in sorted(base.rglob('*')) if base.exists() else []:
                    if path.is_file():
                        assets[str(path.relative_to(campaign.ROOT))] = campaign.file_hash(path)
            manifest = {'schema_version': 1, 'campaign': campaign.RUN_NAME,
                'publication_status': 'interim_screening_incomplete', 'view_path': view_path,
                'screening_coverage': screening_coverage,
                'source': {'run_path': str(run), 'coverage_sha256': coverage_sha,
                    'projection_receipt_sha256': campaign.file_hash(run / 'projection_receipt.json'),
                    'reconciliation_sha256': campaign.file_hash(packet_path), 'reconciliation_packet_digest': packet['packet_digest']},
                'deferred_context_ids': coverage['deferred_context_ids'], 'asset_sha256': assets, 'summary': summary_views}
            campaign.write(manifest_path, manifest, immutable=True)
            verified_manifest(manifest_path)
        campaign.preservation_check(campaign.ROOT / 'outputs' / campaign.RUN_NAME / 'preservation_baseline.json',
                                    original / 'preservation_check.json')
        pointer = {'schema_version': 1, 'campaign': campaign.RUN_NAME, 'view_path': view_path,
            'manifest_sha256': campaign.file_hash(manifest_path), 'screening_coverage': screening_coverage}
        # campaign.write fsync-independent temp/replace preserves atomic view selection.
        campaign.write(campaign.ROOT / 'combined' / campaign.RUN_NAME / 'active_interim_view.json', pointer)
        print(json.dumps({'interim_view': view_path, 'screening_coverage': screening_coverage,
                          'assets_verified': len(manifest['asset_sha256']), 'summary': manifest['summary']}), flush=True)
        return pointer


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    return publish_interim(parser.parse_args(argv).run)


if __name__ == '__main__':
    main()
