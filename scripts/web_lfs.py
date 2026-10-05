"""Ship exact saved LFS evidence to hosts that receive Git pointer files."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

SOURCES = ('combined/effective_results.json',
           'combined/provisional_ui/effective_results.json')
BUNDLE_ROOT = 'data/web_deployment'
MANIFEST = BUNDLE_ROOT + '/lfs_manifest.json'
POINTER = re.compile(rb'version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize ([0-9]+)\n?')


def identity(path):
    digest = hashlib.sha256()
    size = 0
    with Path(path).open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
            size += len(chunk)
    return {'sha256': digest.hexdigest(), 'size': size}


def pointer_identity(data):
    match = POINTER.fullmatch(data)
    return {'sha256': match[1].decode(), 'size': int(match[2])} if match else None


def bundle_path(relative):
    return BUNDLE_ROOT + '/' + relative.replace('/', '__') + '.gz'


def safe_path(root, relative):
    root = Path(root).resolve()
    path = root / relative
    if not path.resolve().is_relative_to(root) or any(p.is_symlink() for p in (path, *path.parents) if p != root):
        raise ValueError(f'Unsafe saved-evidence path: {relative}')
    return path


def package(root):
    """Refresh deployable copies after a validated saved-result update."""
    root = Path(root)
    manifest = {'schema_version': 1, 'files': {}}
    for relative in SOURCES:
        source = safe_path(root, relative)
        with source.open('rb') as stream:
            if pointer_identity(stream.read(1024)):
                raise ValueError(f'Hydrate Git LFS before packaging {relative}')
        expected = identity(source)
        destination = safe_path(root, bundle_path(relative))
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                packed_digest = hashlib.sha256()
                packed_size = 0
                with gzip.GzipFile(fileobj=output, filename='', mode='wb', mtime=0) as compressed, source.open('rb') as input_file:
                    for chunk in iter(lambda: input_file.read(1024 * 1024), b''):
                        packed_digest.update(chunk)
                        packed_size += len(chunk)
                        compressed.write(chunk)
                if {'sha256': packed_digest.hexdigest(), 'size': packed_size} != expected:
                    raise ValueError(f'Saved evidence changed during packaging: {relative}')
                output.flush()
                os.fchmod(output.fileno(), destination.stat().st_mode & 0o777 if destination.exists() else 0o644)
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
        manifest['files'][relative] = {**expected, 'bundle': bundle_path(relative),
                                       'bundle_sha256': identity(destination)['sha256']}
    safe_path(root, MANIFEST).write_text(json.dumps(manifest, indent=2) + '\n')
    return [MANIFEST, *(bundle_path(relative) for relative in SOURCES)]


def load_manifest(root):
    manifest = json.loads(safe_path(root, MANIFEST).read_text())
    if manifest.get('schema_version') != 1 or set(manifest.get('files', {})) != set(SOURCES):
        raise ValueError('Incomplete saved-evidence deployment manifest')
    for relative, entry in manifest['files'].items():
        if (entry.get('bundle') != bundle_path(relative)
                or not re.fullmatch('[0-9a-f]{64}', str(entry.get('sha256')))
                or not re.fullmatch('[0-9a-f]{64}', str(entry.get('bundle_sha256')))
                or type(entry.get('size')) is not int or entry['size'] <= 0):
            raise ValueError(f'Invalid saved-evidence deployment identity: {relative}')
    return manifest


def hydrate(root):
    """Restore pointer stubs; current full JSON stays under saved-view validation."""
    manifest = load_manifest(root)
    restored = []
    for relative, entry in manifest['files'].items():
        target = safe_path(root, relative)
        expected = {key: entry[key] for key in ('sha256', 'size')}
        with target.open('rb') as source:
            header = source.read(1024)
            pointer = pointer_identity(header)
        if pointer is None:
            if header.startswith(b'version https://git-lfs.github.com/spec/'):
                raise ValueError(f'Malformed Git LFS pointer: {relative}')
            # Offline generators can import the app between producing new JSON
            # and packaging its release. Never overwrite or reject that JSON
            # against the previous release's fallback; existing scientific
            # readiness checks validate it and verify_index binds publication.
            continue
        if pointer != expected:
            raise ValueError(f'Stale deployment bundle for Git LFS object: {relative}')
        archive = safe_path(root, entry['bundle'])
        if identity(archive)['sha256'] != entry['bundle_sha256']:
            raise ValueError(f'Corrupt saved-evidence deployment bundle: {relative}')
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                size = 0
                digest = hashlib.sha256()
                with gzip.open(archive, 'rb') as source:
                    for chunk in iter(lambda: source.read(1024 * 1024), b''):
                        size += len(chunk)
                        if size > expected['size']:
                            raise ValueError(f'Deployment bundle exceeds saved-evidence size: {relative}')
                        digest.update(chunk)
                        output.write(chunk)
                if {'sha256': digest.hexdigest(), 'size': size} != expected:
                    raise ValueError(f'Deployment bundle does not match saved evidence: {relative}')
                output.flush()
                os.fchmod(output.fileno(), target.stat().st_mode & 0o777)
                os.replace(temporary, target)
                restored.append(relative)
            finally:
                temporary.unlink(missing_ok=True)
    return restored


def verify_index(root):
    """Bind both staged LFS pointers and their staged fallback to the same bytes."""
    root = Path(root)
    manifest = load_manifest(root)
    for relative, entry in manifest['files'].items():
        if identity(safe_path(root, entry['bundle']))['sha256'] != entry['bundle_sha256']:
            raise ValueError(f'Deployment bundle differs from manifest: {relative}')
        staged = subprocess.check_output(['git', 'cat-file', 'blob', ':' + relative], cwd=root)
        expected = {key: entry[key] for key in ('sha256', 'size')}
        source = safe_path(root, relative)
        with source.open('rb') as stream:
            current_pointer = pointer_identity(stream.read(1024))
        if (current_pointer or identity(source)) != expected:
            raise ValueError(f'Current evidence differs from deployment bundle: {relative}')
        if (pointer_identity(staged) or {'sha256': hashlib.sha256(staged).hexdigest(), 'size': len(staged)}) != expected:
            raise ValueError(f'Staged evidence differs from deployment bundle: {relative}')
    for relative in [MANIFEST, *(entry['bundle'] for entry in manifest['files'].values())]:
        staged = subprocess.check_output(['git', 'cat-file', 'blob', ':' + relative], cwd=root)
        if hashlib.sha256(staged).hexdigest() != identity(safe_path(root, relative))['sha256']:
            raise ValueError(f'Staged deployment artifact differs: {relative}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('hydrate', 'package', 'verify-index'))
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.action == 'hydrate':
        print('Restored saved evidence:', ', '.join(hydrate(root)) or 'already hydrated')
    elif args.action == 'package':
        print('Packaged saved evidence:', ', '.join(package(root)))
    else:
        verify_index(root)
