"""Add native Summary assets under the completed campaign with an additive receipt."""
from pathlib import Path
import fcntl
import json
import os
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
from scripts import run_nonmalignant_extension as campaign
from scripts import build_summary_plots as summary

RUN = ROOT / 'data/monthly_updates' / campaign.RUN_NAME
PUBLISHED = ROOT / 'combined' / campaign.RUN_NAME
SUPPLEMENT = RUN / 'stage_receipts' / 'summary_supplement.json'


def verify_supplement(packet):
    if packet.get('receipt_digest') != campaign.digest({k: v for k, v in packet.items() if k != 'receipt_digest'}):
        raise RuntimeError('Summary supplement digest changed.')
    if packet['publish_receipt_sha256'] != campaign.file_hash(RUN / 'stage_receipts/publish.json'):
        raise RuntimeError('Summary supplement is detached from its original publication.')
    for name, digest in packet['outputs'].items():
        target = (PUBLISHED / name).resolve()
        if not target.is_relative_to(PUBLISHED.resolve()) or campaign.file_hash(target) != digest:
            raise RuntimeError('A declared Summary output changed or is missing.')


def main():
    with (RUN / '.extension.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        coverage = campaign.read(RUN / 'coverage_manifest.json', {})
        if coverage.get('publication_allowed') is False:
            raise RuntimeError('This incomplete projection is not an authorized complete publication.')
        if not campaign.verify_stage_receipt(RUN, 'publish'):
            raise RuntimeError('Native publication must complete and validate first.')
        original_receipt_hash = campaign.file_hash(RUN / 'stage_receipts/publish.json')
        if SUPPLEMENT.exists():
            packet = campaign.read(SUPPLEMENT)
            verify_supplement(packet)
            print(json.dumps({'summary_supplement': 'reused', 'views': packet['views']}))
        else:
            packet = {'schema_version': 1, 'campaign': campaign.RUN_NAME, 'stage': 'summary_supplement',
                      'publish_receipt_sha256': original_receipt_hash, 'views': {}, 'outputs': {}}
            for view in ('yes', 'no'):
                view_root = PUBLISHED / 'subexposure_views' / view
                cache_root = view_root / 'Cached_results'
                if not cache_root.is_dir():
                    raise RuntimeError('The published subexposure cache is missing: ' + view)
                # Fail before rendering if a source cache is invalid; the general
                # builder normally logs and skips failed cache summarization.
                for disease, caches in summary.inventory(cache_root).items():
                    for path, exposure in caches:
                        for dietary in (False, True):
                            summary.summarize_cache(path, disease, exposure, dietary)
                with tempfile.TemporaryDirectory(prefix='metagut-summary-') as temporary:
                    staging = Path(temporary)
                    manifest = summary.build(cache_root, staging)
                    target_root = view_root / 'Plot'
                    for source in staging.rglob('*'):
                        if not source.is_file():
                            continue
                        target = target_root / source.relative_to(staging)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source, target)
                        packet['outputs'][str(target.relative_to(PUBLISHED))] = campaign.file_hash(target)
                    packet['views'][view] = {'scopes': len(manifest['scopes']), 'languages': manifest['languages'],
                        'available_plots': sum(plot['available'] for scope in manifest['scopes'].values() for plot in scope['plots'].values()),
                        'workbooks': sum(len(scope['workbooks']) for scope in manifest['scopes'].values())}
            if campaign.file_hash(RUN / 'stage_receipts/publish.json') != original_receipt_hash:
                raise RuntimeError('The original publication receipt changed during Summary generation.')
            packet['receipt_digest'] = campaign.digest(packet)
            campaign.write(SUPPLEMENT, packet, immutable=True)
            verify_supplement(packet)
            print(json.dumps({'summary_supplement': 'complete', 'views': packet['views']}))
        campaign.preservation_check(ROOT / 'outputs' / campaign.RUN_NAME / 'preservation_baseline.json', RUN / 'preservation_check.json')


if __name__ == "__main__":
    main()
