"""Synchronize current provisional review and pooling counts after trend-CI retractions."""
from __future__ import annotations
import copy, gzip, hashlib, json, sys
from collections import Counter, defaultdict
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts import p_value_guard as guard
from scripts.trend_ci_review import synchronize_decision
from scripts.refresh_trend_ci_review import current_outcome
AUDIT=ROOT/'data/trend_ci_audit/2026-09-30'
VERSION='trend-ci-review-2026-09-30-v2'
def sha(raw):return hashlib.sha256(raw).hexdigest()
def encode(x):return (json.dumps(x,indent=2,ensure_ascii=False,allow_nan=False)+'\n').encode()
def main():
 existing=AUDIT/'manifest_review_refresh.json'
 if existing.exists():
  recorded=json.loads(existing.read_text())
  if all(sha((ROOT/r['path']).read_bytes())==r['after_sha256'] for r in recorded['files']):
   print('verified existing metadata refresh',len(recorded['files']),'files')
   return recorded
  raise RuntimeError('Recorded metadata refresh differs from current files')
 refresh=json.loads((AUDIT/'refresh.json').read_text())
 deltas=defaultdict(int)
 for c in refresh['changes']:
  if c['path'].endswith('_all.json'):
   deltas[str(Path(c['path']).parent.parent)]+=len(c['removed_from_current_pool_indices'])
 targets={'metaGut-1338','metaGut-2319'}
 outcomes=defaultdict(list)
 for mode in ('no','yes'):
  for path in sorted((ROOT/f'combined/provisional_ui/subexposure_views/{mode}/Cached_results').glob('*/*_true_all.json')):
   data=json.loads(path.read_text())
   for row in data.get('studies',[]):
    ids=(row.get('provisional_ui_selection') or {}).get('review_ids') or []
    for rid in ids:
     if rid in targets:
      if (row.get('p_value_ci_retraction') or {}).get('version')!=guard.VERSION:
       raise RuntimeError('Selected row lacks new trend-CI proof: '+rid)
      outcomes[rid].append(current_outcome(data,row,mode))
 if set(outcomes)!=targets or any(len(v)!=2 for v in outcomes.values()):
  raise RuntimeError('Review outcome identity mismatch: '+str({k:len(v) for k,v in outcomes.items()}))
 plan={}
 path=ROOT/'combined/provisional_ui/review_audit.json';raw=path.read_bytes();reviews=json.loads(raw);changed=[]
 for event in reviews:
  rid=event.get('id')
  if rid not in targets:continue
  before=copy.deepcopy(event)
  if not synchronize_decision(event.get('decision')):
   raise RuntimeError('Unable to retract saved review decision: '+rid)
  event['decision']['trend_ci_review_correction']['version']=VERSION
  event['ui_outcomes']=outcomes[rid]
  event['reason']=guard.REASON
  event['pooling_candidates']=0
  event['trend_ci_review_correction']={'version':VERSION,'reason':guard.REASON,
    'previous':{k:before[k] for k in ('reason','pooling_candidates','ui_outcomes') if k in before}}
  changed.append(rid)
 if set(changed)!=targets:raise RuntimeError('Expected exactly two review changes')
 plan[path]=(raw,encode(reviews))
 for mode in ('no','yes'):
  base=f'combined/provisional_ui/subexposure_views/{mode}/Cached_results'
  path=ROOT/base/'_subexposure_manifest.json';raw=path.read_bytes();value=json.loads(raw)
  delta=deltas[base]
  if delta!=2:raise RuntimeError('Unexpected pooling delta: '+base+' '+str(delta))
  value['counts']['pooling_rows']-=delta
  value['trend_ci_guard_version']=guard.VERSION
  value['trend_ci_audit']=str((AUDIT/'refresh.json').relative_to(ROOT))
  plan[path]=(raw,encode(value))
 path=ROOT/'combined/provisional_ui/manifest.json';raw=path.read_bytes();value=json.loads(raw)
 if deltas['combined/provisional_ui']!=2:raise RuntimeError('Unexpected main pooling delta')
 value['materialization']['pooling_rows']-=2
 for mode in ('no','yes'):
  value['subexposure_modes'][mode]['pooling_rows']-=2
 value['reason_counts']=dict(Counter(event['reason'] for event in reviews))
 value['trend_ci_guard_version']=guard.VERSION
 value['trend_ci_audit']=str((AUDIT/'refresh.json').relative_to(ROOT))
 value['trend_ci_review_correction']={'version':VERSION,
   'audit':str((AUDIT/'manifest_review_refresh.json').relative_to(ROOT)),
   'pooling_changed':True,'affected_review_ids':sorted(targets)}
 plan[path]=(raw,encode(value))
 records=[]
 for path,(before,after) in plan.items():
  if path.read_bytes()!=before:raise RuntimeError('Concurrent manifest change: '+str(path))
  relative=str(path.relative_to(ROOT));preimage=AUDIT/'manifest_preimages'/(sha(relative.encode())+'.json.gz')
  preimage.parent.mkdir(parents=True,exist_ok=True)
  if not preimage.exists():preimage.write_bytes(gzip.compress(before,mtime=0))
  path.write_bytes(after)
  records.append({'path':relative,'before_sha256':sha(before),'after_sha256':sha(after),
                  'preimage':str(preimage.relative_to(ROOT))})
 report={'version':VERSION,'review_ids':sorted(targets),'pooling_row_deltas':dict(deltas),
         'review_outcomes_per_id':{k:len(v) for k,v in outcomes.items()},'files':records}
 (AUDIT/'manifest_review_refresh.json').write_bytes(encode(report))
 print({'files':len(records),'reviews':sorted(targets),'provisional_pool_delta':2})
if __name__=='__main__':main()
