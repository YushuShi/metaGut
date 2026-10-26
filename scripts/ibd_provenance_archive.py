#!/usr/bin/env python3
"""Lossless, explicitly hydrated provenance for the completed 2026-10-24 IBD run.

This never runs screening, edits canonical input files, or hydrates on app startup.
Archives are content addressed and deterministic; identical logical inputs share
one gzip stream. The immutable source and chunk hashes are checked independently.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile

CAMPAIGN = 'ibd_extension_2026-10-24'
RUN = f'data/monthly_updates/{CAMPAIGN}'
FINANCIAL_LOG = f'tmp/ibd_streaming_r1_2026-10-24.log'
ARCHIVE = f'data/cohort_registry_audit/{CAMPAIGN}/provenance'
MANIFEST = ARCHIVE + '/manifest.json'
CHUNK_SIZE = 50 * 1024 * 1024
ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def confined(root, relative):
    path = Path(relative)
    if path.is_absolute() or '..' in path.parts or '\\' in str(relative):
        raise ValueError('Provenance paths must be repository relative')
    target = (Path(root) / path).resolve()
    if not target.is_relative_to(Path(root).resolve()):
        raise ValueError('Provenance path escapes the repository')
    return target


def allowed_source(relative):
    return relative == FINANCIAL_LOG or any(relative.startswith(prefix + '/') for prefix in (
        RUN, f'outputs/{CAMPAIGN}', f'manualReview/data/monthly_updates/{CAMPAIGN}',
        f'manualReview/combined/{CAMPAIGN}'))


def classify(relative):
    """Keep scientific decisions and receipts; list raw retrieval/scratch separately."""
    path = Path(relative)
    if relative == FINANCIAL_LOG:
        return 'durable_provenance'
    if path.name == '.DS_Store' or path.suffix in {'.lock', '.pid', '.log', '.pyc'} or '__pycache__' in path.parts:
        return 'scratch'
    if path.suffix.lower() in {'.env', '.pem', '.key', '.p12', '.pfx'} or path.name.startswith('.env'):
        return 'credential_material'
    if path.name == 'ncbi_credential_refresh.json':
        return 'credential_operation'
    if (relative.startswith(RUN + '/') and path.suffix.lower() in {'.xml', '.html', '.pdf'}):
        return 'raw_retrieval_cache'
    if (relative.startswith(RUN + '/') and path.suffix.lower() == '.txt'
            and any(part in path.parts for part in ('full_text', 'verified_pmc_sources', 'source'))):
        return 'raw_retrieval_cache'
    return 'durable_provenance'


def plan(root=ROOT):
    root = Path(root)
    sources, excluded = {}, []
    for prefix in (RUN, f'outputs/{CAMPAIGN}', f'manualReview/data/monthly_updates/{CAMPAIGN}',
                   f'manualReview/combined/{CAMPAIGN}'):
        folder = root / prefix
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob('*')):
            if not path.is_file():
                continue
            relative = str(path.relative_to(root))
            kind = classify(relative)
            if kind != 'durable_provenance':
                excluded.append({'path': relative, 'role': kind, 'size': path.stat().st_size})
                continue
            source = confined(root, relative)
            sources[relative] = {'sha256': sha(source), 'size': source.stat().st_size,
                                 'role': kind}
    financial = root / FINANCIAL_LOG
    if financial.is_file():
        sources[FINANCIAL_LOG] = {'sha256': sha(financial), 'size': financial.stat().st_size,
                                  'role': 'native_unknown_billing_source'}
    return {'schema_version': 1, 'campaign': CAMPAIGN, 'sources': sources,
            'excluded_local_files': excluded, 'canonical_files_modified': False,
            'note': 'Raw retrieval bodies remain local; canonical title/abstract decisions, scientific packets, source receipts and cost records are retained.'}


def write_json(path, data):
    raw = (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()
    path = Path(path)
    if path.exists() and path.read_bytes() == raw:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.pending')
    temporary.write_bytes(raw)
    temporary.replace(path)


def load_manifest(root=ROOT, manifest=MANIFEST):
    data = json.loads(confined(root, manifest).read_text())
    if data.get('schema_version') != 1 or data.get('campaign') != CAMPAIGN:
        raise ValueError('Invalid IBD provenance manifest')
    for relative, source in data.get('sources', {}).items():
        if not allowed_source(relative):
            raise ValueError('Non-IBD source in provenance manifest')
        confined(root, relative)
        if source['archive'] != source['sha256']:
            raise ValueError('Source archive identity differs')
        archive = data.get('archives', {}).get(source['archive'])
        if archive is None or source.get('size') != archive.get('size'):
            raise ValueError('Source archive size/identity is missing or differs')
    for identity, archive in data.get('archives', {}).items():
        if len(identity) != 64 or any(c not in '0123456789abcdef' for c in identity):
            raise ValueError('Invalid source checksum')
        if not isinstance(archive.get('size'), int) or archive['size'] < 0 or not archive.get('chunks'):
            raise ValueError('Invalid source size/chunks')
        for index, chunk in enumerate(archive['chunks']):
            expected = f'{ARCHIVE}/sources/{identity}.gz.part{index:05d}'
            if chunk['path'] != expected or not 0 < chunk['size'] <= CHUNK_SIZE:
                raise ValueError('Invalid archive chunk')
            confined(root, expected)
    return data


def pack(root=ROOT, source_plan=None, manifest=MANIFEST):
    root = Path(root)
    source_plan = source_plan or plan(root)
    previous = load_manifest(root, manifest) if confined(root, manifest).exists() else None
    if previous:
        for relative, old in previous['sources'].items():
            new = source_plan.get('sources', {}).get(relative)
            if new is None or any(new.get(key) != old[key] for key in ('sha256', 'size')):
                raise ValueError('An archived canonical source changed or disappeared: ' + relative)
    if source_plan.get('campaign') != CAMPAIGN:
        raise ValueError('Unexpected provenance campaign')
    result = {'schema_version': 1, 'campaign': CAMPAIGN, 'compression': 'deterministic_gzip',
              'chunk_size': CHUNK_SIZE, 'sources': {}, 'archives': {},
              'producing_script': {'path': 'scripts/ibd_provenance_archive.py', 'sha256': sha(Path(__file__))},
              'excluded_local_files': source_plan.get('excluded_local_files', []),
              'hydration': 'Explicit CLI only; application startup never expands archives.'}
    for relative, source in sorted(source_plan['sources'].items()):
        if not allowed_source(relative):
            raise ValueError('Non-IBD source')
        path = confined(root, relative)
        if path.stat().st_size != source['size'] or sha(path) != source['sha256']:
            raise ValueError('A planned canonical source changed: ' + relative)
        identity = source['sha256']
        result['sources'][relative] = {**source, 'archive': identity}
        if identity in result['archives']:
            continue
        if previous and identity in previous['archives']:
            archived = previous['archives'][identity]
            for chunk in archived['chunks']:
                target = confined(root, chunk['path'])
                if target.stat().st_size != chunk['size'] or sha(target) != chunk['sha256']:
                    raise ValueError('An immutable provenance chunk changed')
            result['archives'][identity] = archived
            continue
        with tempfile.TemporaryDirectory() as directory:
            compressed = Path(directory) / 'source.gz'
            with path.open('rb') as input_file, compressed.open('wb') as output:
                with gzip.GzipFile(fileobj=output, filename='', mode='wb', mtime=0) as stream:
                    shutil.copyfileobj(input_file, stream, 1024 * 1024)
            chunks = []
            with compressed.open('rb') as stream:
                index = 0
                while block := stream.read(CHUNK_SIZE):
                    name = f'{ARCHIVE}/sources/{identity}.gz.part{index:05d}'
                    target = confined(root, name)
                    checksum = hashlib.sha256(block).hexdigest()
                    if target.exists():
                        if target.stat().st_size != len(block) or sha(target) != checksum:
                            raise ValueError('Immutable provenance chunk changed')
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(block)
                    chunks.append({'path': name, 'sha256': checksum, 'size': len(block)})
                    index += 1
            if sha(path) != identity:
                raise ValueError('Canonical source changed during packing')
            result['archives'][identity] = {'sha256': identity, 'size': source['size'],
                'gzip_sha256': sha(compressed), 'compressed_size': compressed.stat().st_size, 'chunks': chunks}
    write_json(confined(root, manifest), result)
    return result


class ChunkReader(io.RawIOBase):
    def __init__(self, root, archive):
        self.root, self.chunks, self.index, self.handle = root, archive['chunks'], 0, None
        self.expected = archive
        self.digest = hashlib.sha256(); self.size = 0
    def readable(self):
        return True
    def readinto(self, buffer):
        while True:
            if self.handle is None:
                if self.index == len(self.chunks):
                    if self.digest.hexdigest() != self.expected['gzip_sha256'] or self.size != self.expected['compressed_size']:
                        raise ValueError('Combined gzip checksum/size differs')
                    return 0
                chunk = self.chunks[self.index]
                path = confined(self.root, chunk['path'])
                if path.stat().st_size != chunk['size'] or sha(path) != chunk['sha256']:
                    raise ValueError('Provenance chunk checksum differs')
                self.handle = path.open('rb')
            size = self.handle.readinto(buffer)
            if size:
                self.digest.update(memoryview(buffer)[:size]); self.size += size
                return size
            self.handle.close(); self.handle = None; self.index += 1
    def close(self):
        if self.handle:
            self.handle.close()
        super().close()


def restore_or_verify(root, identity, archive, destination=None):
    size = 0; digest = hashlib.sha256()
    with ChunkReader(root, archive) as raw, io.BufferedReader(raw) as buffered, gzip.GzipFile(fileobj=buffered) as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            size += len(block)
            if size > archive['size']:
                raise ValueError('Expanded source exceeds its sealed size')
            digest.update(block)
            if destination:
                destination.write(block)
    if size != archive['size'] or digest.hexdigest() != identity:
        raise ValueError('Expanded source checksum/size differs')


def verify(root=ROOT, manifest=MANIFEST):
    data = load_manifest(root, manifest)
    for identity, archive in data['archives'].items():
        restore_or_verify(root, identity, archive)
    return {'valid': True, 'sources': len(data['sources']), 'unique_archives': len(data['archives']),
            'canonical_files_modified': False}


def hydrate(root=ROOT, manifest=MANIFEST, paths=(), all_sources=False):
    data = load_manifest(root, manifest)
    selected = sorted(data['sources']) if all_sources else list(paths)
    if not selected:
        raise ValueError('Choose --all or explicit --path; hydration is never automatic')
    restored = 0
    for relative in selected:
        if relative not in data['sources']:
            raise ValueError('Source is absent from the sealed archive')
        entry = data['sources'][relative];target = confined(root, relative)
        if target.exists():
            if target.stat().st_size != entry['size'] or sha(target) != entry['sha256']:
                raise ValueError('Refusing to overwrite differing canonical source: ' + relative)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + '.ibd-hydrating')
        try:
            with temporary.open('xb') as destination:
                restore_or_verify(root, entry['archive'], data['archives'][entry['archive']], destination)
            # Atomic no-overwrite publication, including a concurrent creator.
            os.link(temporary, target);restored += 1
        finally:
            temporary.unlink(missing_ok=True)
    return {'restored': restored, 'selected': len(selected)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('plan','pack','verify','hydrate'))
    parser.add_argument('--repo-root', type=Path, default=ROOT)
    parser.add_argument('--manifest', default=MANIFEST)
    parser.add_argument('--plan', type=Path)
    parser.add_argument('--path', action='append', default=[])
    parser.add_argument('--all', action='store_true')
    args = parser.parse_args()
    if args.action == 'plan':result = plan(args.repo_root)
    elif args.action == 'pack':
        result = pack(args.repo_root, json.loads(args.plan.read_text()) if args.plan else None, args.manifest)
        result = {'sources':len(result['sources']), 'unique_archives':len(result['archives']),
                  'source_bytes':sum(x['size'] for x in result['sources'].values()),
                  'compressed_bytes':sum(x['compressed_size'] for x in result['archives'].values())}
    elif args.action == 'verify':result = verify(args.repo_root,args.manifest)
    else:result = hydrate(args.repo_root,args.manifest,args.path,args.all)
    print(json.dumps(result,indent=2,ensure_ascii=False))


if __name__ == '__main__':main()
