#!/usr/bin/env python3
"""Rebuild a verified interim UI snapshot offline, preserving its screening scope.

No screening, model requests, article downloads, or PDF processing occur here.
Only summary figures/workbooks are regenerated; scientific source rows are fixed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import build_summary_plots as summary

CAMPAIGN = 'nonmalignant_extension_2026-09-10'
BASE = Path('combined') / CAMPAIGN
RECIPE_FILES = ('scripts/rebuild_nonmalignant_summary.py', 'scripts/build_summary_plots.py',
                'scripts/plot_localization.py', 'meta_analysis.py')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    temporary.replace(path)


def verify_snapshot(root, pointer):
    root = Path(root).resolve()
    relative = pointer.get('view_path', '')
    if (pointer.get('schema_version') != 1 or pointer.get('campaign') != CAMPAIGN
            or not re.fullmatch(r'interim_views/[A-Za-z0-9][A-Za-z0-9._-]*', relative)):
        raise ValueError('Invalid interim pointer')
    manifest_path = root / BASE / relative / 'interim_manifest.json'
    if not manifest_path.resolve().is_relative_to(root) or sha(manifest_path) != pointer['manifest_sha256']:
        raise ValueError('Interim manifest hash mismatch')
    manifest = read(manifest_path)
    coverage = pointer['screening_coverage']
    if (manifest.get('schema_version') != 1 or manifest.get('campaign') != CAMPAIGN
            or manifest.get('view_path') != relative
            or manifest.get('publication_status') != 'interim_screening_incomplete'
            or manifest.get('screening_coverage') != coverage or coverage.get('incomplete') is not True):
        raise ValueError('Interim coverage identity mismatch')
    counts = [coverage.get(k) for k in ('original_contexts', 'retained_contexts', 'deferred_contexts')]
    if any(type(n) is not int or n < 0 for n in counts) or counts[2] == 0 or counts[0] != counts[1] + counts[2]:
        raise ValueError('Invalid screening denominator')
    assets = manifest.get('asset_sha256', {})
    if not assets:
        raise ValueError('Missing asset inventory')
    for name, digest in assets.items():
        path = Path(name)
        target = root / path
        prefixes = (BASE / relative, Path('static') / CAMPAIGN / relative)
        if (path.is_absolute() or '..' in path.parts
                or not any(path.is_relative_to(p) for p in prefixes)
                or not target.resolve().is_relative_to(root) or sha(target) != digest):
            raise ValueError(f'Unverified interim asset: {name}')
    return manifest


def rebuild(source_root=ROOT):
    source_root = Path(source_root).resolve()
    pointer = read(source_root / BASE / 'active_interim_view.json')
    original = verify_snapshot(source_root, pointer)
    recipe = {name: sha(ROOT / name) for name in RECIPE_FILES}
    if original.get('summary_build', {}).get('recipe_sha256') == recipe:
        return pointer
    fingerprint = hashlib.sha256(json.dumps({'source': pointer['manifest_sha256'],
        'recipe': recipe}, sort_keys=True).encode()).hexdigest()[:16]
    relative = 'interim_views/summary_' + fingerprint
    old_namespace = CAMPAIGN + '/' + pointer['view_path']
    namespace = CAMPAIGN + '/' + relative
    destination = ROOT / 'combined' / namespace
    if destination.exists():
        raise ValueError('Destination already exists; verify or remove the failed build before retrying')
    coverage = pointer['screening_coverage']
    # Copy only bound scientific caches and analysis images. Summary assets are
    # rebuilt, and references to analysis images follow the new snapshot.
    for name in original['asset_sha256']:
        path = Path(name)
        if 'Cached_results' not in path.parts and path.parts[0] != 'static':
            continue
        target = ROOT / name.replace(old_namespace, namespace, 1)
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == '.json':
            target.write_text((source_root / path).read_text(encoding='utf-8').replace(
                old_namespace, namespace), encoding='utf-8')
        else:
            shutil.copyfile(source_root / path, target)
    summaries = {}
    for mode in ('yes', 'no'):
        base = destination / 'subexposure_views' / mode
        result = summary.build(base / 'Cached_results', base / 'Plot', strict=True,
                               screening_coverage=coverage)
        summaries[mode] = {'languages': result['languages'], 'scopes': len(result['scopes']),
            'available_plots': sum(p['available'] for s in result['scopes'].values() for p in s['plots'].values()),
            'workbooks': sum(len(s['workbooks']) for s in result['scopes'].values())}
    assets = {}
    for base in (destination, ROOT / 'static' / namespace):
        for path in sorted(base.rglob('*')):
            if path.is_file():
                assets[str(path.relative_to(ROOT))] = sha(path)
    manifest = {**original, 'view_path': relative, 'asset_sha256': assets, 'summary': summaries,
        'summary_build': {'source_manifest_sha256': pointer['manifest_sha256'],
            'source_view_path': pointer['view_path'], 'recipe_sha256': recipe,
            'scientific_rows_changed': False, 'new_model_requests': 0}}
    run_path = manifest.get('source', {}).get('run_path')
    if run_path and Path(run_path).is_relative_to(source_root):
        manifest['source']['run_path'] = str(Path(run_path).relative_to(source_root))
    manifest_path = destination / 'interim_manifest.json'
    write(manifest_path, manifest)
    updated = {**pointer, 'view_path': relative, 'manifest_sha256': sha(manifest_path)}
    verify_snapshot(ROOT, updated)
    write(ROOT / BASE / 'active_interim_view.json', updated)
    return updated


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, default=ROOT)
    parser.add_argument('--verify-only', action='store_true')
    args = parser.parse_args()
    if args.verify_only:
        value = verify_snapshot(args.source_root, read(args.source_root / BASE / 'active_interim_view.json'))
        print(json.dumps({'verified_assets': len(value['asset_sha256']), 'summary': value['summary']}))
    else:
        print(json.dumps(rebuild(args.source_root), indent=2))
