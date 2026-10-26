#!/usr/bin/env python3
"""Publish and activate the isolated, verified IBD source-skip policy generation.

Prepare with ibd_policy_release.prepare_source_skip_release and author the two
review CSVs before running --stage publish, then --stage activate. Neither stage
dispatches model calls or rewrites the original completed screening release.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import ibd_policy_release as policy
from scripts.screening_contract import digest_json

CAMPAIGN = 'ibd_extension_2026-10-24'
RUN = ROOT/'data/monthly_updates'/CAMPAIGN
GENERATION = RUN/'policy_generations'/policy.POLICY_GENERATION
VIEW_PATH = 'policy_views/' + policy.POLICY_GENERATION
NAMESPACE = CAMPAIGN + '/' + VIEW_PATH
DESTINATION = ROOT/'combined'/NAMESPACE
POINTER = ROOT/'combined'/CAMPAIGN/'active_policy_view.json'


def sha(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value, *, immutable=False):
    raw = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                      allow_nan=False) + '\n').encode('utf-8')
    path = Path(path)
    if immutable and path.exists():
        if path.read_bytes() != raw:
            raise RuntimeError('Refusing to replace an immutable policy release: ' + str(path))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_bytes(raw)
    temporary.replace(path)


def verified_projection():
    manifest = read(GENERATION/'generation_manifest.json')
    if manifest['receipt_digest'] != digest_json({k:v for k,v in manifest.items() if k != 'receipt_digest'}):
        raise RuntimeError('Policy-generation receipt changed')
    for name, checksum in manifest['artifacts'].items():
        if sha(GENERATION/name) != checksum:
            raise RuntimeError('Policy-generation artifact changed: ' + name)
    source = manifest['source_reconciliation']
    if sha(RUN/source['path']) != source['sha256']:
        raise RuntimeError('Sealed original screening release changed')
    projection = read(GENERATION/'publication_projection.json')
    if (projection.get('kind') != 'compact_publication_projection'
            or projection.get('native_full_reconciliation') is not False
            or projection['projection_digest'] != digest_json({k:v for k,v in projection.items() if k != 'projection_digest'})):
        raise RuntimeError('Compact policy projection is invalid')
    bindings = policy.validate_source_context_bindings(RUN, iter(projection['results']))
    write(GENERATION/'source_context_binding_validation.json', bindings, immutable=True)
    return manifest, projection


def validate_csvs():
    """Round-trip every exported field against its source-bound intermediate."""
    authoring = read(DESTINATION/'review/csv_authoring_receipt.json')
    if set(authoring.get('files', {})) != {'discrepancies.csv', 'skipped_articles.csv'}:
        raise RuntimeError('CSV inventory is incomplete')
    counts = {}
    for source_name, filename in (('discrepancy_rows.json', 'discrepancies.csv'),
                                  ('skipped_article_rows.json', 'skipped_articles.csv')):
        table = read(GENERATION/source_name)
        path = DESTINATION/'review'/filename
        if (sha(path) != authoring['files'][filename]
                or sha(GENERATION/source_name) != authoring['source_files'][source_name]):
            raise RuntimeError('CSV or its authoring source changed')
        if b'\r\n' in path.read_bytes():
            raise RuntimeError('CSV release bytes must use LF line endings')
        with path.open(newline='', encoding='utf-8') as handle:
            reader = csv.DictReader(handle)
            columns, rows = reader.fieldnames, list(reader)
        provenance = {'source_reconciliation_sha256', 'source_policy_id', 'article_url'}
        if len(rows) != table['row_count'] or set(columns) != set(table['columns']) | provenance:
            raise RuntimeError('CSV schema or row count changed')
        for actual, expected in zip(rows, table['rows']):
            for key, value in expected.items():
                cell = actual[key]
                if isinstance(value, bool):
                    equal = cell == str(value).lower()
                elif isinstance(value, (int, float)):
                    equal = cell != '' and float(cell) == value
                else:
                    equal = cell == ('' if value is None else str(value))
                if not equal:
                    raise RuntimeError('CSV source field changed: ' + filename + ':' + key)
            if (actual['source_reconciliation_sha256'] != table['source_binding']['sha256']
                    or actual['source_policy_id'] != table['source_binding']['policy_version']
                    or actual['article_url'] != 'https://pubmed.ncbi.nlm.nih.gov/' + expected['pmid'] + '/'):
                raise RuntimeError('CSV provenance changed')
        counts[filename] = len(rows)
    return counts


def publish():
    if POINTER.exists() and read(POINTER).get('view_path') == VIEW_PATH:
        raise RuntimeError('An active policy generation cannot be republished')
    if (DESTINATION/'policy_manifest.json').exists():
        raise RuntimeError('A sealed policy generation cannot be republished')
    manifest, projection = verified_projection()
    for name in ('discrepancies.csv', 'skipped_articles.csv'):
        if not (DESTINATION/'review'/name).is_file():
            raise RuntimeError('Author and verify the review CSVs before publishing: ' + name)
    validate_csvs()
    from scripts import run_ibd_extension as ibd
    from scripts import run_nonmalignant_extension as runner
    from scripts import monthly_evidence_update as engine
    from scripts import build_summary_plots as summary
    metadata = {'policy_id': policy.POLICY_VERSION,
                'source_packet_sha256': manifest['source_reconciliation']['sha256'],
                'policy_receipt_sha256': sha(GENERATION/'generation_manifest.json')}
    with runner.campaign_profile(ibd.PROFILE):
        result = runner.publish_records(RUN, engine, iter(projection['results']),
            artifact_namespace=NAMESPACE, source_digest=projection['projection_digest'],
            report_path=GENERATION/'publication_report.json', publication_metadata=metadata)
    if (result.get('displayed_rows'), result.get('pooling_rows')) != (302, 5):
        raise RuntimeError('Unexpected policy publication totals')
    for mode in ('yes', 'no'):
        base = DESTINATION/'subexposure_views'/mode
        write(base/'Cached_results/_subexposure_manifest.json', {
            'canonical_track':'combined', 'include_subexposures':mode,
            'policy_id':policy.POLICY_VERSION, 'source_digest':projection['projection_digest'],
        })
        summary.build(base/'Cached_results', base/'Plot', strict=True,
                      screening_coverage=None, keep_latest_cohort=False)
    write(DESTINATION/'publication_report.json', result)
    return result


def activate():
    manifest, projection = verified_projection()
    from scripts.verify_ibd_source_skip_publication import verify_publication
    excluded = sorted({str(row['pmid']) for row in projection['results'] if row.get('policy_skip')}, key=int)
    validation = verify_publication(ROOT/'combined'/CAMPAIGN, DESTINATION, excluded_pmids=excluded)
    if not validation.get('valid'):
        raise RuntimeError('Policy publication verification failed: ' + str(validation))
    write(DESTINATION/'publication_verification.json', validation, immutable=True)
    validate_csvs()
    for mode in ('yes', 'no'):
        summary = read(DESTINATION/'subexposure_views'/mode/'Plot/summary_manifest.json')
        if not summary.get('scopes'):
            raise RuntimeError('Policy summary manifest is empty: ' + mode)
    # The review directory can be a compatibility link to manualReview/.
    inventory = set(DESTINATION.rglob('*')) | set((DESTINATION/'review').rglob('*'))
    files = {str(path.relative_to(DESTINATION)): sha(path)
             for path in sorted(inventory)
             if path.is_file() and path.name != 'policy_manifest.json'}
    static_root = ROOT/'static'/NAMESPACE
    static_files = {str(path.relative_to(ROOT)): sha(path)
                    for path in sorted(static_root.rglob('*')) if path.is_file()}
    policy_manifest = {
        'schema_version': 1, 'campaign': CAMPAIGN, 'view_path': VIEW_PATH,
        'publication_status': 'complete', 'policy_id': policy.POLICY_VERSION,
        'source_packet_sha256': manifest['source_reconciliation']['sha256'],
        'excluded_pmids': excluded, 'files': files, 'static_files': static_files,
        'summary': projection['summary'], 'additional_model_calls': 0,
        'count_units': {'source_contexts': 'article-exposure-disease combinations',
                        'projection_poolable_contexts': 'native reconciliation pool flags before publication harmonization',
                        'published_pooling_rows': 'effective pooled rows after all scientific and harmonization rules'},
        'publication_totals': read(GENERATION/'publication_report.json'),
        'generation_receipt': {'path': str((GENERATION/'generation_manifest.json').relative_to(ROOT)),
                               'sha256': sha(GENERATION/'generation_manifest.json')},
        'source_context_bindings': {'path': str((GENERATION/'source_context_binding_validation.json').relative_to(ROOT)),
                                    'sha256': sha(GENERATION/'source_context_binding_validation.json')},
        'producing_code': {name:sha(ROOT/name) for name in (
            'scripts/ibd_policy_release.py', 'scripts/publish_ibd_source_skip_release.py',
            'scripts/run_nonmalignant_extension.py', 'scripts/build_summary_plots.py',
            'scripts/verify_ibd_source_skip_publication.py', 'scripts/plot_localization.py',
            'meta_analysis.py', 'app.py', 'templates/summary.html')},
        'generated_at': datetime.now(timezone.utc).isoformat(),
    }
    existing = DESTINATION/'policy_manifest.json'
    if existing.exists():
        policy_manifest['generated_at'] = read(existing)['generated_at']
    write(existing, policy_manifest, immutable=True)
    pointer = {'schema_version':1, 'campaign':CAMPAIGN, 'view_path':VIEW_PATH,
               'manifest_sha256':sha(existing)}
    write(POINTER, pointer)
    return {'active_policy_view': VIEW_PATH, 'files':len(files), 'static_files':len(static_files)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage', required=True, choices=('publish', 'activate'))
    args = parser.parse_args()
    result = publish() if args.stage == 'publish' else activate()
    if args.stage == 'publish':
        result = {key:value for key,value in result.items() if key != 'scopes'} | {'scopes':len(result['scopes'])}
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
