import hashlib
import json
from pathlib import Path

import pytest

from scripts import ibd_provenance_archive as archive


def sources(root):
    run = root / archive.RUN
    run.mkdir(parents=True)
    (run / 'final_screening.json').write_bytes(b'{"source":true}' * 200)
    (run / 'same_bytes.json').write_bytes((run / 'final_screening.json').read_bytes())
    (run / 'source.xml').write_bytes(b'<retrieval/>')
    (run / '.extension.lock').write_bytes(b'')
    return run


def test_exact_deduplicated_roundtrip_is_explicit_and_non_overwriting(tmp_path):
    run = sources(tmp_path)
    expected = (run / 'final_screening.json').read_bytes()
    plan = archive.plan(tmp_path)
    assert len(plan['sources']) == 2
    manifest = archive.pack(tmp_path, plan)
    assert len(manifest['sources']) == 2 and len(manifest['archives']) == 1
    assert archive.verify(tmp_path)['valid'] is True
    first = (tmp_path / archive.MANIFEST).read_bytes()
    assert archive.pack(tmp_path, plan) == manifest
    assert (tmp_path / archive.MANIFEST).read_bytes() == first
    assert (run / 'source.xml').read_bytes() == b'<retrieval/>'
    with pytest.raises(ValueError, match='never automatic'):
        archive.hydrate(tmp_path)
    (run / 'final_screening.json').unlink()
    assert archive.verify(tmp_path)['valid'] is True  # No hydration during verify.
    assert not (run / 'final_screening.json').exists()
    assert archive.hydrate(tmp_path, paths=[archive.RUN + '/final_screening.json'])['restored'] == 1
    assert (run / 'final_screening.json').read_bytes() == expected
    (run / 'final_screening.json').write_bytes(b'new manual contents')
    with pytest.raises(ValueError, match='overwrite'):
        archive.hydrate(tmp_path, all_sources=True)
    with pytest.raises(ValueError, match='changed'):
        archive.pack(tmp_path, archive.plan(tmp_path))
    assert (run / 'final_screening.json').read_bytes() == b'new manual contents'


def test_corrupted_chunks_and_outside_paths_are_rejected(tmp_path):
    sources(tmp_path)
    manifest = archive.pack(tmp_path)
    record = next(iter(manifest['archives'].values()))
    chunk = tmp_path / record['chunks'][0]['path']
    chunk.write_bytes(chunk.read_bytes()[:-1] + b'!')
    with pytest.raises(ValueError, match='checksum'):
        archive.verify(tmp_path)
    with pytest.raises(ValueError, match='relative'):
        archive.confined(tmp_path, '../escape')
    manifest['sources']['outside/data.json'] = next(iter(manifest['sources'].values()))
    (tmp_path / archive.MANIFEST).write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='Non-IBD'):
        archive.load_manifest(tmp_path)


def test_review_alias_hydrates_target_without_replacing_link(tmp_path):
    run = tmp_path / archive.RUN / 'reconciliation'
    target = tmp_path / 'manualReview' / archive.RUN / 'reconciliation/human_review.csv'
    run.mkdir(parents=True);target.parent.mkdir(parents=True)
    target.write_bytes(b'original review\n')
    link = run / 'human_review.csv'
    link.symlink_to(target)
    archive.pack(tmp_path)
    target.unlink()
    archive.hydrate(tmp_path, paths=[str(link.relative_to(tmp_path))])
    assert link.is_symlink() and target.read_bytes() == b'original review\n'


def test_multi_chunk_stream_and_expansion_limit(tmp_path, monkeypatch):
    import random
    monkeypatch.setattr(archive, 'CHUNK_SIZE', 128)
    run = tmp_path / archive.RUN
    run.mkdir(parents=True)
    payload = random.Random(17).randbytes(4096)
    source = run / 'response.json'
    source.write_bytes(payload)
    manifest = archive.pack(tmp_path)
    record = next(iter(manifest['archives'].values()))
    assert len(record['chunks']) > 1
    assert max(c['size'] for c in record['chunks']) <= 128
    source.unlink()
    archive.hydrate(tmp_path, paths=[str(source.relative_to(tmp_path))])
    assert source.read_bytes() == payload
    identity = next(iter(manifest['archives']))
    record['size'] -= 1
    for item in manifest['sources'].values():item['size'] -= 1
    (tmp_path / archive.MANIFEST).write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='sealed size'):
        archive.verify(tmp_path)


def test_credentials_and_retrieval_bodies_stay_out_of_public_archive(tmp_path):
    run = sources(tmp_path)
    (run / '.env').write_text('API_KEY=private-test-placeholder\n')
    (run / 'ncbi_credential_refresh.json').write_text('{"private":"test"}')
    planned = archive.plan(tmp_path)
    excluded = {Path(row['path']).name: row['role'] for row in planned['excluded_local_files']}
    assert excluded['.env'] == 'credential_material'
    assert excluded['ncbi_credential_refresh.json'] == 'credential_operation'
    assert excluded['source.xml'] == 'raw_retrieval_cache'
    assert len(planned['sources']) == 2


def test_only_named_financial_log_is_an_explicit_tmp_exception(tmp_path):
    run = sources(tmp_path)
    log = tmp_path / archive.FINANCIAL_LOG
    log.parent.mkdir(parents=True)
    log.write_bytes(b'original native unknown-billing source\n')
    (log.parent / 'other.log').write_bytes(b'not a source')
    planned = archive.plan(tmp_path)
    assert archive.FINANCIAL_LOG in planned['sources']
    assert 'tmp/other.log' not in planned['sources']
    assert archive.allowed_source(archive.FINANCIAL_LOG)
    assert not archive.allowed_source('tmp/other.log')
    archive.pack(tmp_path, planned)
    log.unlink()
    archive.hydrate(tmp_path, paths=[archive.FINANCIAL_LOG])
    assert log.read_bytes() == b'original native unknown-billing source\n'
