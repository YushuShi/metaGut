"""Audit a drained validation boundary and resume with the tested source policy."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import run_nonmalignant_extension as campaign
from scripts import comparison_checkpoint_proof as proof
from scripts import continue_incomplete_screening as partial


def verify_boundary(receipt, state, ledger):
    if (receipt.get('status') != 'paused_at_drained_validation_boundary' or
            receipt.get('active_comparison_requests') != 0 or receipt.get('primary_r3_requests') != 0):
        raise RuntimeError('The source adapter may change only at a proved drained paid-request boundary.')
    stages = state.get('stages', {})
    if stages.get('validation-r2', {}).get('status') != 'complete':
        raise RuntimeError('Validation R2 has not completed.')
    if set(stages) - {'validation-r2', 'r3'} or stages.get('r3', {}).get('status') not in (None, 'running'):
        raise RuntimeError('The native continuation already advanced beyond the safe boundary.')
    if any(item['attempts'] for item in ledger.get('units', {}).values()
           if item.get('identity', {}).get('kind') == 'primary_model'):
        raise RuntimeError('A primary R3 request already began; its live adapter must be preserved.')
    return {key: value for key, value in stages.items() if key != 'r3'}


def audit(receipt_path, *, execute=False):
    original = campaign.ROOT / 'data/monthly_updates' / campaign.RUN_NAME
    run = original / 'operational_continuations/r2_completed_subset_2026-09-14'
    receipt = campaign.read(receipt_path)
    state_path = run / 'continuation_status.json'
    ledger_path = run / 'local_request_attempts_2026-09-14.json'
    with (original / '.extension.lock').open('a') as original_lock, (run / '.extension.lock').open('a') as lock:
        fcntl.flock(original_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # A terminated child can briefly remain as a zombie until its PTY polls.
        status = subprocess.run(['ps', '-o', 'stat=', '-p', str(receipt['pid'])], capture_output=True, text=True).stdout.strip()
        if status and not status.startswith('Z'):
            raise RuntimeError('The original continuation process has not exited.')
        state, ledger = campaign.read(state_path), campaign.read(ledger_path)
        stages = verify_boundary(receipt, state, ledger)
        if campaign.file_hash(ledger_path) != receipt['request_ledger_sha256']:
            raise RuntimeError('The bounded request journal changed after the pause.')
        active = campaign.read(run / 'validation/active_dispatch.json', {})
        if active.get('active_count', 0):
            raise RuntimeError('Comparison requests remain active.')
        monthly, comparison, engine, is_gut = campaign.configure_campaign(run, campaign.DEFAULT_END)
        partial.verify_partial_r2(run)
        if not campaign.reuse_completed_stage(run, 'validation-r2', monthly, comparison, engine, is_gut):
            raise RuntimeError('Completed validation R2 lost its native receipt.')
        packet = campaign.read(run / 'validation/claude_r2_results.json')
        accepted = {row['context_id']: row for row in packet['results']}
        read_only_proof = proof.audit_r2(run / 'validation')
        if (read_only_proof['accepted_rows'] != accepted or read_only_proof['competing_context_ids'] or
                read_only_proof['unproved_context_ids']):
            raise RuntimeError('Native R2 rows do not all have unique unchanged raw-response proofs; no restart permitted.')
        for name in ('full_text_review_progress.json', 'full_text_review.json'):
            third = campaign.read(run / name, {})
            if third.get('results') or third.get('results_by_context'):
                raise RuntimeError('R3 already accepted rows; inspect its current adapter before restarting.')
        report = {'schema_version': 1, 'audited_at': datetime.now().astimezone().isoformat(),
            'original_pid': receipt['pid'], 'resumed_pid': os.getpid() if execute else None,
            'validation_contexts': len(accepted), 'raw_responses_uniquely_reproduced': True,
            'new_validation_model_calls': 0, 'primary_r3_requests_before_resume': 0,
            'accepted_validation_rows_digest': campaign.digest(accepted),
            'request_ledger_sha256': campaign.file_hash(ledger_path),
            'source_policy_sha256': campaign.file_hash(campaign.ROOT / 'scripts/local_retry_policy.py'),
            'source_attempts_retained': receipt.get('source_attempts_retained', []),
            'prior_http_attempt_migration': 'Legacy URL-only attempts conservatively seed each refined matching request cap.',
            'maximum_attempts_per_request': 2, 'execute': execute}
        if execute:
            campaign.write(run / 'source_policy_activation_audit_2026-09-14.json', report, immutable=True)
            state.update(stages=stages, status='ready_after_drained_validation_audit',
                         source_policy_activation_audit='source_policy_activation_audit_2026-09-14.json')
            campaign.write(state_path, state)
        print(json.dumps(report), flush=True)
    if execute:
        os.execv(sys.executable, [sys.executable, '-u', str(campaign.ROOT / 'scripts/run_incomplete_continuation.py'), '--execute'])
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args(argv)
    audit(args.receipt, execute=args.execute)


if __name__ == '__main__':
    main()
