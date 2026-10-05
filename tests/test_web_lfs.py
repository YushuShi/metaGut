import gzip
import hashlib
import json
import subprocess

import pytest

from scripts import web_lfs


def make_release(root):
    originals = {}
    for index, relative in enumerate(web_lfs.SOURCES):
        content = json.dumps({'studies': [{'id': index, 'effect': 1.25}]}).encode() + b'\n'
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        originals[relative] = content
    web_lfs.package(root)
    return originals


def replace_with_pointers(root, originals):
    for relative, content in originals.items():
        (root / relative).write_text('version https://git-lfs.github.com/spec/v1\n'
                                    f'oid sha256:{hashlib.sha256(content).hexdigest()}\n'
                                    f'size {len(content)}\n')


def test_pointer_only_checkout_restores_both_exact_json_files(tmp_path):
    originals = make_release(tmp_path)
    manifest = (tmp_path / web_lfs.MANIFEST).read_bytes()
    bundles = {relative: (tmp_path / web_lfs.bundle_path(relative)).read_bytes() for relative in originals}
    web_lfs.package(tmp_path)
    assert (tmp_path / web_lfs.MANIFEST).read_bytes() == manifest
    assert all((tmp_path / web_lfs.bundle_path(relative)).read_bytes() == content for relative, content in bundles.items())
    replace_with_pointers(tmp_path, originals)
    for relative in originals:
        (tmp_path / relative).chmod(0o644)
    assert set(web_lfs.hydrate(tmp_path)) == set(originals)
    assert all((tmp_path / relative).read_bytes() == content for relative, content in originals.items())
    assert all((tmp_path / relative).stat().st_mode & 0o777 == 0o644 for relative in originals)
    assert web_lfs.hydrate(tmp_path) == []


@pytest.mark.parametrize('damage', ['pointer', 'compressed', 'content', 'oversize'])
def test_corrupt_or_stale_evidence_never_replaces_the_target(tmp_path, damage):
    originals = make_release(tmp_path)
    replace_with_pointers(tmp_path, originals)
    relative = web_lfs.SOURCES[0]
    target = tmp_path / relative
    archive = tmp_path / web_lfs.bundle_path(relative)
    if damage == 'pointer':
        current = hashlib.sha256(originals[relative]).hexdigest().encode()
        target.write_bytes(target.read_bytes().replace(current, b'0' * 64))
    elif damage == 'compressed':
        archive.write_bytes(archive.read_bytes() + b'corruption')
    else:
        content = originals[relative].replace(b'1.25', b'9.99') if damage == 'content' else originals[relative] + b'overflow'
        archive.write_bytes(gzip.compress(content, mtime=0))
        manifest_path = tmp_path / web_lfs.MANIFEST
        manifest = json.loads(manifest_path.read_text())
        manifest['files'][relative]['bundle_sha256'] = hashlib.sha256(archive.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
    before = target.read_bytes()
    with pytest.raises(ValueError):
        web_lfs.hydrate(tmp_path)
    assert target.read_bytes() == before
    assert not list(target.parent.glob('tmp*'))


def test_rejects_bundle_path_escape(tmp_path):
    originals = make_release(tmp_path)
    replace_with_pointers(tmp_path, originals)
    path = tmp_path / web_lfs.MANIFEST
    manifest = json.loads(path.read_text())
    manifest['files'][web_lfs.SOURCES[0]]['bundle'] = '../outside.gz'
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='identity'):
        web_lfs.hydrate(tmp_path)


def test_staged_lfs_pointer_must_match_same_release_bundle(tmp_path):
    originals = make_release(tmp_path)
    replace_with_pointers(tmp_path, originals)
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True)
    web_lfs.verify_index(tmp_path)
    source = tmp_path / web_lfs.SOURCES[0]
    source.write_bytes(source.read_bytes().replace(b'size ', b'size 9', 1))
    subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True)
    with pytest.raises(ValueError, match='evidence differs'):
        web_lfs.verify_index(tmp_path)


def test_staged_bundle_corruption_is_rejected_before_publication(tmp_path):
    originals = make_release(tmp_path)
    replace_with_pointers(tmp_path, originals)
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    archive = tmp_path / web_lfs.bundle_path(web_lfs.SOURCES[0])
    archive.write_bytes(archive.read_bytes() + b'corrupt')
    subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True)
    with pytest.raises(ValueError, match='bundle differs from manifest'):
        web_lfs.verify_index(tmp_path)


def test_hydrated_source_can_be_rebuilt_before_deployment_packaging(tmp_path):
    make_release(tmp_path)
    relative = web_lfs.SOURCES[0]
    source = tmp_path / relative
    source.write_text('{"studies": [{"new": true}]}\n')
    changed = source.read_bytes()
    # Importing the web application during an offline rebuild must not replace
    # current scientific JSON with, or reject it against, the old fallback.
    assert web_lfs.hydrate(tmp_path) == []
    assert source.read_bytes() == changed
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True)
    with pytest.raises(ValueError, match='Current evidence differs'):
        web_lfs.verify_index(tmp_path)
    web_lfs.package(tmp_path)
    subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True)
    web_lfs.verify_index(tmp_path)


def test_post_staging_source_edit_is_not_publishable(tmp_path):
    make_release(tmp_path)
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True)
    (tmp_path / web_lfs.SOURCES[0]).write_text('{"changed_after_staging": true}\n')
    with pytest.raises(ValueError, match='Current evidence differs'):
        web_lfs.verify_index(tmp_path)
