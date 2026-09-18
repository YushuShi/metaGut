"""Cache-only terminal projection after bounded Astra operational failures.

No transport is configured. Missing or changed paid/source receipts remain
operational errors and cannot activate an interim view.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import project_completed_screening as projection
from scripts import run_nonmalignant_extension as campaign
from scripts import nonmalignant_reconciliation as reconciliation


def scientific_record(row):
    """Ignore only a copied receipt's location and whether this replay reused it."""
    row = copy.deepcopy(row)
    for receipt in row.get('reconciliation', {}).get('receipts', []):
        receipt.pop('path', None)
        receipt.pop('cached', None)
    return row


def replay_cached(primary, validation, candidates, source, destination, *, criteria, poolability_check):
    """Native reconciliation, using exact copied successful operation receipts."""
    original = campaign.read(source / 'combined_final_screening.json')
    source_sha = campaign.file_hash(source / 'combined_final_screening.json')
    originals = projection.rows(original)
    left, right = projection.rows(primary), projection.rows(validation)
    if set(left) != set(right) or any(cid not in originals or originals[cid].get('operational_pending') for cid in left):
        raise RuntimeError('Cache replay accepts only completed original adjudication contexts.')
    for cid in left:
        if originals[cid]['pipeline_records'] != {'chatgpt': left[cid], 'validation': right[cid]}:
            raise RuntimeError('Projected per-context scientific inputs changed; no new request is permitted.')
    source_digest = reconciliation.digest({'primary': primary, 'validation': validation, 'candidates': candidates})
    marker = {'version': reconciliation.VERSION, 'source_digest': source_digest,
              'criteria_digest': reconciliation.digest(criteria)}
    campaign.write(destination / 'reconciliation_inputs.json', marker, immutable=True)
    copied = {}
    for cid in left:
        folder = source / 'astra' / reconciliation.digest(cid)
        for path in sorted(folder.rglob('*')) if folder.exists() else []:
            if path.is_file():
                projection.copy_source(path, destination / path.relative_to(source), copied)
    native_operation = reconciliation._cached_operation
    def forbidden(_):
        raise AssertionError('A completed-adjudication projection cannot make model or source requests.')
    def cached_only(folder, request, operation, validator, retry_failed):
        receipt_dir = folder / reconciliation.digest(request)
        attempts = sorted(receipt_dir.glob('attempt-*.json'))
        if not attempts or campaign.read(attempts[-1]).get('status') != 'complete':
            raise reconciliation.OperationalError('An exact completed request receipt is missing; no request was made.')
        return native_operation(folder, request, forbidden, validator, False)
    reconciliation._cached_operation = cached_only
    try:
        packet = reconciliation.reconcile(primary, validation, candidates, destination,
            call_model=forbidden, full_text_loader=forbidden, retry_failed=False,
            criteria=criteria, poolability_check=poolability_check)
    finally:
        reconciliation._cached_operation = native_operation
    if not packet['sealed']:
        raise RuntimeError('Completed adjudication replay did not reproduce every required receipt.')
    if any(scientific_record(row) != scientific_record(originals[row['context_id']]) for row in packet['results']):
        raise RuntimeError('A projected adjudication changed an accepted scientific result.')
    if campaign.file_hash(source / 'combined_final_screening.json') != source_sha:
        raise RuntimeError('Original reconciliation changed during cache replay.')
    for path, sha in copied.items():
        if campaign.file_hash(Path(path)) != sha:
            raise RuntimeError('An inherited paid/source receipt changed during replay.')
    receipt = {'schema_version': 1, 'model_calls': 0, 'source_requests': 0,
        'source_reconciliation_sha256': source_sha, 'source_reconciliation_path': str(source),
        'retained_context_ids': sorted(left), 'copied_receipt_sha256': copied,
        'accepted_scientific_rows_digest': campaign.digest({row['context_id']: scientific_record(row) for row in packet['results']}),
        'reconciliation_sha256': campaign.file_hash(destination / 'combined_final_screening.json')}
    receipt['receipt_digest'] = campaign.digest(receipt)
    campaign.write(destination / 'cached_projection_receipt.json', receipt, immutable=True)
    return packet


def complete(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    monthly, comparison, engine, is_gut = campaign.configure_campaign(source, campaign.DEFAULT_END)
    coverage = projection.prepare_subset(source, destination, terminal=True, reconciliation_errors=True)
    monthly, comparison, engine, is_gut = campaign.configure_campaign(destination, campaign.DEFAULT_END)
    monthly.finalize_evidence(destination, destination / 'reports')
    for stage in ('r3', 'validation-r2', 'validation-r3'):
        campaign.validate_completed_stage(destination, stage, monthly, comparison, engine, is_gut)
        campaign.seal_stage_receipt(destination, stage)
    primary, validation = campaign.normalized_packets(destination, monthly, comparison, engine, is_gut)
    replay_cached(primary, validation, campaign.read(destination / 'candidates.json'),
        source / 'reconciliation', destination / 'reconciliation',
        criteria={'eligibility': engine.SECOND_SCREEN_INSTRUCTIONS, 'poolability': engine.FULL_TEXT_INSTRUCTIONS},
        poolability_check=lambda row: campaign.poolable(engine, row))
    campaign.validate_completed_stage(destination, 'reconcile', monthly, comparison, engine, is_gut)
    campaign.seal_stage_receipt(destination, 'reconcile')
    projection.verify_projection(destination)
    return coverage


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    args = parser.parse_args(argv)
    source = args.run.resolve()
    original = campaign.ROOT / 'data/monthly_updates' / campaign.RUN_NAME
    if not source.is_relative_to(original / 'operational_continuations'):
        raise RuntimeError('This fallback requires an isolated active-campaign continuation.')
    destination = source / 'operational_continuations/adjudication_completed_2026-09-14'
    with (original / '.extension.lock').open('a') as root_lock, (source / '.extension.lock').open('a') as lock:
        fcntl.flock(root_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        coverage = complete(source, destination)
        print({'run': str(destination), 'retained_contexts': coverage['retained_contexts'],
               'deferred_contexts': coverage['deferred_contexts'], 'model_calls': 0, 'source_requests': 0})


if __name__ == '__main__':
    main()
