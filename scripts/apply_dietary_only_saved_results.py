#!/usr/bin/env python3
"""Apply dietary-only labels to effective copies, never to raw screening packets."""
from __future__ import annotations
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tarfile
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import dietary_only_policy as dietary
OUT = ROOT / 'data/dietary_only_policy/2026-09-05'

def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.dietary.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n')
    temporary.replace(path)

def scientific(value):
    ignored=set(dietary.ALIASES) | set(dietary.AUDIT_FIELDS) | {'result_digest', 'final_result_digest', 'policy_effective_result_digest', 'results_digest', 'dietary_only_policy', 'source_effective_results_digest'}
    if isinstance(value,dict):return {k:scientific(v) for k,v in value.items() if k not in ignored}
    if isinstance(value,list):return [scientific(v) for v in value]
    return value

def migration():
    OUT.mkdir(parents=True,exist_ok=True)
    paths=set()
    for folder in ['Cached_results','claude_gemini/Cached_results','chatgpt/Cached_results','combined/Cached_results','subcategory_results','chatgpt/subcategory_results','combined/subcategory_results']:
        paths.update((ROOT/folder).rglob('*.json'))
    for folder in ['data/poolability_policy/2026-09-05','data/manual_review/2026-09-05']:
        paths.update((ROOT/folder).glob('*_effective_results.json'))
    paths.update(p for p in (ROOT/'combined/final_screening.json',ROOT/'chatgpt/final_screening.json') if p.exists())
    paths=sorted(p for p in paths if p.is_file())
    changes=[];digests={};updated={};counts=Counter()
    for path in paths:
        old=json.loads(path.read_text());new=deepcopy(old);rows_changed=0
        if isinstance(new.get('results'),list):
            for i,row in enumerate(new['results']):
                effective=dietary.apply_record(row, row.get('exposure'), ROOT)
                if effective!=row:
                    rows_changed+=1
                    if ROOT.name=='metaFemina':
                        effective.pop('result_digest',None);effective.pop('final_result_digest',None)
                        effective['result_digest']=digest(effective)
                        effective['final_result_digest']=digest(effective)
                    elif 'policy_effective_result_digest' in effective:
                        effective.pop('policy_effective_result_digest',None)
                        effective['policy_effective_result_digest']=digest(effective)
                    new['results'][i]=effective
            if rows_changed:
                new['results_digest']=digest(new['results'])
                if old.get('results_digest'):digests[old['results_digest']]=new['results_digest']
        if isinstance(new.get('studies'),list):
            target=new.get('exposure') or path.parent.name
            for i,row in enumerate(new['studies']):
                effective=dietary.apply_row(row, target, ROOT)
                if effective!=row:rows_changed+=1;new['studies'][i]=effective
        if new!=old:
            assert scientific(new)==scientific(old),f'Non-measurement scientific change: {path}'
            new['dietary_only_policy']={'id':dietary.config(ROOT)['policy_id'],'version':dietary.config(ROOT)['version'],'source_records_preserved':True}
            updated[path]=new
            changes.append({'path':str(path.relative_to(ROOT)),'records_labeled':rows_changed,'sha256_before':hashlib.sha256(path.read_bytes()).hexdigest()})
            counts[str(path.relative_to(ROOT)).split('/')[0]]+=rows_changed
    # Match effective cache references to the newly labeled packets.
    for path in paths:
        current=updated.get(path) or json.loads(path.read_text())
        previous=current.get('source_effective_results_digest')
        if previous in digests:
            current['source_effective_results_digest']=digests[previous];updated[path]=current
    backup=OUT/'effective_results_before_dietary_labels.tar.gz'
    if not backup.exists():
        with tarfile.open(backup,'w:gz') as archive:
            for path in sorted(updated):archive.add(path,arcname=str(path.relative_to(ROOT)))
    for path,data in updated.items():write(path,data)
    for change in changes:change['sha256_after']=hashlib.sha256((ROOT/change['path']).read_bytes()).hexdigest()
    before_path=Path('/tmp/'+ROOT.name+'_dietary_raw_before.json')
    raw=json.loads(before_path.read_text()) if before_path.exists() else {}
    for relative,expected in raw.items():assert hashlib.sha256((ROOT/relative).read_bytes()).hexdigest()==expected,relative
    report={'policy':dietary.config(ROOT),'effective_files_changed':len(updated),'measurement_records_labeled':sum(x['records_labeled'] for x in changes),'record_counts_by_root':dict(counts),'scientific_values_and_statuses_unchanged':True,'raw_source_sha256':raw,'raw_source_files_verified_unchanged':len(raw),'changes':changes,'effective_results_digest_map':digests}
    write(OUT/'application_summary.json',report)
    print(json.dumps({k:v for k,v in report.items() if k not in {'policy','changes','raw_source_sha256','effective_results_digest_map'}},indent=2))
    return report

if __name__=='__main__':migration()
