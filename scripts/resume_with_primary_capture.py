"""Activate primary raw capture only at a proved saved, drained article checkpoint."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import run_nonmalignant_extension as campaign
from scripts import project_completed_screening as projection


def terminal_gateway_log(text):
    events = [line for line in text.splitlines() if line.startswith('Gateway full_text ')]
    starts = sum(line.startswith('Gateway full_text start:') for line in events)
    ends = sum(line.startswith(('Gateway full_text complete:', 'Gateway full_text error:')) for line in events)
    return bool(events) and starts == ends and events[-1].startswith(('Gateway full_text complete:', 'Gateway full_text error:'))


def checkpoint_state(state):
    stages = state.get('stages', {})
    return (stages.get('validation-r2', {}).get('status') == 'complete'
        and stages.get('r3', {}).get('status') == 'running'
        and 'validation-r3' not in stages and 'reconcile' not in stages)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--log', type=Path, required=True)
    args = parser.parse_args(argv)
    original = campaign.ROOT / 'data/monthly_updates' / campaign.RUN_NAME
    initial = original / 'operational_continuations/r2_completed_subset_2026-09-14'
    run = initial / 'operational_continuations/source_ready_r3_2026-09-14'
    progress_path = run / 'full_text_review_progress.json'
    state_path = run / 'continuation_status.json'
    ledger_path = initial / 'local_request_attempts_2026-09-14.json'
    audit_dir = run / 'primary_capture_boundary_2026-09-14'
    last_mtime = progress_path.stat().st_mtime_ns
    print('Waiting for a saved article checkpoint; a gateway race leaves the original process running.', flush=True)
    while True:
        state = campaign.read(state_path, {})
        if not checkpoint_state(state):
            print('The primary article pass advanced; capture will apply to later runners without interrupting this one.', flush=True)
            return 0
        stamp = progress_path.stat().st_mtime_ns
        if stamp == last_mtime:
            time.sleep(.02)
            continue
        last_mtime = stamp
        if not terminal_gateway_log(args.log.read_text()):
            continue
        os.kill(args.pid, signal.SIGSTOP)
        time.sleep(.03)
        if not terminal_gateway_log(args.log.read_text()) or not checkpoint_state(campaign.read(state_path, {})):
            os.kill(args.pid, signal.SIGCONT)
            continue
        try:
            before = {path: campaign.file_hash(path) for path in (
                progress_path, state_path, ledger_path, run / 'full_text_review_errors.json', args.log)}
            state = campaign.read(state_path)
            progress = campaign.read(progress_path)
            second = campaign.read(run / 'second_screen.json')
            monthly, comparison, engine, is_gut = campaign.configure_campaign(run, campaign.DEFAULT_END)
            projection.verify_projection(run)
            engine.validate_full_text_screen_packet(second, progress, progress=True)
            if progress.get('source_second_screen_sha256') != campaign.file_hash(run / 'second_screen.json'):
                raise RuntimeError('Primary progress lost its exact R2 source binding.')
            if not progress.get('results_by_context'):
                raise RuntimeError('The article checkpoint has no accepted rows.')
            ledger = campaign.read(ledger_path)
            expected = engine.expected_full_text_contexts(second)
            attempted = sum(row['attempts'] for row in ledger.get('units', {}).values()
                if row.get('identity', {}).get('kind') == 'primary_model')
            if any(row['attempts'] > 2 for row in ledger.get('units', {}).values()):
                raise RuntimeError('The durable attempt cap was violated.')
            if any(campaign.file_hash(path) != digest for path, digest in before.items()):
                raise RuntimeError('Checkpoint bytes changed while the process was paused.')
            audit_dir.mkdir(parents=True, exist_ok=False)
            snapshots = {}
            for path in before:
                if path == state_path:
                    name = 'continuation_status_snapshot.json'
                elif path == args.log:
                    name = 'gateway_log_snapshot.txt'
                else:
                    name = path.name
                target = audit_dir / name
                target.write_bytes(path.read_bytes())
                snapshots[name] = campaign.file_hash(target)
            report = {'schema_version': 1, 'status': 'proved_saved_drained_article_checkpoint',
                'recorded_at': datetime.now(timezone.utc).isoformat(), 'original_pid': args.pid,
                'resumed_pid': os.getpid(), 'active_gateway_calls': 0,
                'accepted_contexts': len(progress['results_by_context']),
                'accepted_rows_sha256': campaign.digest(progress['results_by_context']),
                'expected_contexts': len(expected), 'prior_primary_dispatches': attempted,
                'request_attempts_retained': True, 'raw_capture_unavailable_for_prior_responses': True,
                'new_capture_code_sha256': campaign.file_hash(campaign.ROOT / 'scripts/primary_response_journal.py'),
                'new_retry_adapter_sha256': campaign.file_hash(campaign.ROOT / 'scripts/local_retry_policy.py'),
                'snapshots': snapshots, 'new_model_calls_during_audit': 0}
            campaign.write(audit_dir / 'activation_receipt.json', report, immutable=True)
        except BaseException:
            os.kill(args.pid, signal.SIGCONT)
            raise
        os.kill(args.pid, signal.SIGTERM)
        os.kill(args.pid, signal.SIGCONT)
        for _ in range(30):
            status = subprocess.run(['ps', '-o', 'stat=', '-p', str(args.pid)], capture_output=True, text=True).stdout.strip()
            if not status or status.startswith('Z'):
                break
            time.sleep(1)
        else:
            raise RuntimeError('Original process has not exited; no replacement dispatched.')
        with (original / '.extension.lock').open('a') as source_lock, (initial / '.extension.lock').open('a') as run_lock:
            fcntl.flock(source_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if any(campaign.file_hash(path) != digest for path, digest in before.items()):
                raise RuntimeError('Checkpoint changed after the proved pause; no automatic replay permitted.')
            stages = dict(state['stages'])
            del stages['r3']
            state.update(stages=stages, primary_capture_activation_receipt='primary_capture_boundary_2026-09-14/activation_receipt.json')
            campaign.write(state_path, state)
        print(json.dumps(report), flush=True)
        os.execv(sys.executable, [sys.executable, '-u', str(campaign.ROOT / 'scripts/run_incomplete_continuation.py'), '--execute'])


if __name__ == '__main__':
    raise SystemExit(main())
