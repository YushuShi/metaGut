"""Refresh affected aggregate pooling counts after saved trend-CI corrections."""
import json,hashlib,gzip,copy
from pathlib import Path
from collections import defaultdict
ROOT=Path(__file__).resolve().parents[1]
repo=ROOT.name
def sha(raw):return hashlib.sha256(raw).hexdigest()
previous=ROOT/'data/trend_ci_audit/2026-09-27/manifest_refresh.json'
if previous.exists():
 report=json.loads(previous.read_text())
 if all(sha((ROOT/r['path']).read_bytes())==r['after_sha256'] for r in report['files']):
  print('Existing manifest refresh verified; no changes.')
  raise SystemExit(0)
 raise RuntimeError('Manifest changed after the recorded refresh; review before repeating.')
root=ROOT;audit=root/'data/trend_ci_audit/2026-09-27';refresh=json.loads((audit/'refresh.json').read_text());deltas=defaultdict(int);changed={r['path']:r for r in refresh['changes']}
for r in refresh['changes']:
 if r['path'].endswith('_all.json'):deltas[str(Path(r['path']).parent.parent)]+=len(r['removed_from_current_pool_indices'])
plan={}
for folder,delta in deltas.items():
 p=root/folder/'_subexposure_manifest.json'
 if not p.exists():continue
 data=json.loads(p.read_text());updated=copy.deepcopy(data)
 if delta:updated['counts']['pooling_rows']-=delta
 for name,oldhash in updated.get('source_cache_sha256',{}).items():
  if name in changed and oldhash==changed[name]['before_sha256']:updated['source_cache_sha256'][name]=changed[name]['after_sha256']
 if updated!=data:plan[p]=updated
p=root/'combined/provisional_ui/manifest.json';data=json.loads(p.read_text());updated=copy.deepcopy(data)
updated['materialization']['pooling_rows']-=deltas['combined/provisional_ui']
for mode in ('yes','no'):updated['subexposure_modes'][mode]['pooling_rows']-=deltas[f'combined/provisional_ui/subexposure_views/{mode}/Cached_results']
if updated!=data:plan[p]=updated
result=[]
for path,data in plan.items():
 relative=str(path.relative_to(root));raw=path.read_bytes();data['trend_ci_guard_version']='trend-p-ci-2026-09-27-v1';data['trend_ci_audit']='data/trend_ci_audit/2026-09-27/refresh.json'
 target=audit/'manifest_preimages'/(sha(relative.encode())+'.json.gz');target.parent.mkdir(exist_ok=True)
 if not target.exists():target.write_bytes(gzip.compress(raw,mtime=0))
 path.write_text(json.dumps(data,indent=2,ensure_ascii=False)+'\n')
 result.append({'path':relative,'before_sha256':sha(raw),'after_sha256':sha(path.read_bytes()),'preimage':str(target.relative_to(root))})
(audit/'manifest_refresh.json').write_text(json.dumps({'files':result,'pooling_row_deltas':dict(deltas)},indent=2)+'\n')
print(repo,len(result),'manifests')
