"""Repair only evidenced stale links to unchanged, previously released sources."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import re
import subprocess

ROOT=Path(__file__).resolve().parents[1]
AUDIT=ROOT/'data/summary_pi_audit/2026-09-27'
TARGET='combined/provisional_ui/manifest.json'


def sha(data): return hashlib.sha256(data).hexdigest()


def git_content_sha(path):
    data=subprocess.check_output(['git','show','HEAD:'+path],cwd=ROOT)
    if data.startswith(b'version https://git-lfs.github.com/spec/v1\n'):
        match=re.search(rb'^oid sha256:([0-9a-f]{64})$',data,re.M)
        if not match: raise ValueError('Invalid Git LFS pointer')
        return match.group(1).decode()
    return sha(data)


def repair():
    path=ROOT/TARGET;before=path.read_bytes();manifest=json.loads(before)
    evidence_path='data/trend_ci_audit/2026-09-27/release_artifacts.json'
    evidence_bytes=(ROOT/evidence_path).read_bytes()
    if sha(evidence_bytes)!=git_content_sha(evidence_path):
        raise ValueError('Prior release audit differs from committed evidence')
    released={entry['path']:entry['sha256'] for entry in json.loads(evidence_bytes)['artifacts']}
    links=[]
    for source,expected in manifest['protected_source_hashes'].items():
        current=sha((ROOT/source).read_bytes())
        if current==expected: continue
        if released.get(source)!=current or git_content_sha(source)!=current:
            raise ValueError(f'Source is not the unchanged intended release: {source}')
        links.append({'path':source,'old_manifest_sha256':expected,'current_sha256':current,
                      'prior_release_sha256':released[source],'git_release_content_sha256':current})
    audit_path=AUDIT/'integrity_link_repair.json'
    if not links:
        if audit_path.exists():
            audit=json.loads(audit_path.read_text())
            if sha(before)!=audit['artifact']['after_sha256']:
                raise ValueError('Previously repaired manifest differs')
        print('Integrity source links already current',flush=True)
        return
    if audit_path.exists(): raise ValueError('A different integrity repair already exists')
    # Change only checksum values after every affected source passes both proofs.
    for entry in links: manifest['protected_source_hashes'][entry['path']]=entry['current_sha256']
    after=(json.dumps(manifest,indent=2,ensure_ascii=False)+'\n').encode()
    audit={'reason':'Preexisting stale protected_source_hashes blocked summary routes with HTTP 503',
           'scientific_files_changed':False,'prior_release_audit':evidence_path,
           'prior_release_audit_sha256':sha(evidence_bytes),
           'git_release_commit':subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
           'verified_source_links':links,
           'artifact':{'path':TARGET,'before_sha256':sha(before),'after_sha256':sha(after)}}
    AUDIT.mkdir(parents=True,exist_ok=True)
    audit_path.write_text(json.dumps(audit,indent=2)+'\n')
    path.write_bytes(after)
    print(f'Repaired {len(links)} stale links; scientific files unchanged',flush=True)


if __name__=='__main__': repair()
