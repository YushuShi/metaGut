#!/usr/bin/env python3
"""Run the isolated IBD, Crohn's disease and ulcerative colitis campaign.

Use --stage snapshot once to seal existing release artifacts, then --stage
prepare for an offline configuration check. Other stages reuse the established
three-round, two-track screening and Astra/human reconciliation workflow.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nonmalignant_disease_config import IBD_DISEASES
from scripts import run_nonmalignant_extension as runner

PROFILE = runner.CampaignProfile(
    name='ibd_extension_2026-10-24',
    end_date='2026-10-24',
    diseases=IBD_DISEASES,
    models={
        'r1': 'gpt-6-luna',
        'r2': 'gpt-6.1-sol',
        'r3': 'gpt-6-luna',
        'validation-r2': 'claude-opus-5-5',
        'validation-r3': 'gemini-3.8-flash',
        'adjudication': 'gpt-6-astra',
    },
    reasoning_efforts={
        'r1': 'high', 'r2': 'high', 'r3': 'high',
        'validation-r2': 'high', 'validation-r3': 'high',
        'adjudication': 'xhigh',
    },
)

RELEASE_ROOTS = (
    'manualReview',
    'Cached_results', 'claude_gemini/Cached_results', 'combined',
    'Subexposure_results', 'Subexposure_views', 'data/subexposure_views',
    'Plot', 'static', 'incidenceRate', 'data/monthly_updates',
    'data/monthly_reports', 'data/monthly_automation',
)


def snapshot_baseline(root=ROOT, baseline=None):
    """Hash authoritative existing releases without loading credentials."""
    root = Path(root)
    baseline = Path(baseline) if baseline else root/'outputs'/PROFILE.name/'preservation_baseline.json'
    if baseline.exists():
        saved = runner.read(baseline)
        if (saved.get('campaign') != PROFILE.name or saved.get('baseline_digest') !=
                runner.digest({key: value for key, value in saved.items() if key != 'baseline_digest'})):
            raise RuntimeError('Preservation baseline digest or campaign changed')
        with runner.campaign_profile(PROFILE):
            runner.preservation_check(baseline, root/'data/monthly_updates'/PROFILE.name/'preservation_check.json')
        return saved
    files = {}
    for relative_root in RELEASE_ROOTS:
        source = root/relative_root
        if not source.is_dir():
            continue
        for directory, directories, names in os.walk(source, followlinks=False):
            directories[:] = [name for name in directories
                              if name not in {PROFILE.name, '__pycache__', '.pytest_cache',
                                              '.monthly-checkpoint', 'tmp', 'scratch',
                                              'retrieval_cache', 'retrieval_caches'}]
            for name in sorted(names):
                path = Path(directory)/name
                if (path.is_symlink() or not path.is_file() or name.startswith('.')
                        or name.endswith(('.tmp', '.log', '.pyc', '.lock'))
                        or name.endswith('_progress.json')):
                    continue
                files[str(path.relative_to(root))] = {'sha256': runner.file_hash(path),
                                                     'size': path.stat().st_size}
    if not files:
        raise RuntimeError('No existing authoritative releases found for preservation')
    value = {'schema_version': 1, 'campaign': PROFILE.name,
             'purpose': 'Preserve existing published results and durable release evidence',
             'files': dict(sorted(files.items()))}
    value['baseline_digest'] = runner.digest(value)
    runner.write(baseline, value, immutable=True)
    if baseline == root/'outputs'/PROFILE.name/'preservation_baseline.json':
        (baseline.parent/'README.md').write_text(
            '# IBD preservation audit\n\n'
            'This tracked audit seals existing published results and durable release evidence '
            'before the isolated `ibd_extension_2026-10-24` campaign.\n\n'
            '`preservation_baseline.json` is produced by '
            '`python scripts/run_ibd_extension.py --stage snapshot`; repeat invocations '
            'verify its hashes and never replace it. New campaign artifacts and scratch '
            'files are excluded. See `docs/IBD_EXTENSION.md` for the workflow.\n',
            encoding='utf-8')
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--stage')
    parser.add_argument('--baseline', type=Path)
    args, extra = parser.parse_known_args(argv)
    if args.stage == 'snapshot':
        if extra:
            parser.error('snapshot accepts only --stage and --baseline')
        run = ROOT/'data/monthly_updates'/PROFILE.name
        run.mkdir(parents=True, exist_ok=True)
        with (run/'.extension.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            value = snapshot_baseline(baseline=args.baseline)
        print(f"Preserved {len(value['files'])} existing release files for {PROFILE.name}")
        return 0
    return runner.main(argv, profile=PROFILE)


if __name__ == '__main__':
    raise SystemExit(main())
