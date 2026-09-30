#!/usr/bin/env python3
"""Install the reviewed multi-cancer checkpoint into saved results and summaries.

Only revised contexts and exposure ancestors are materialized. Historical model
ledgers and unrelated result caches remain byte-for-byte unchanged.
"""
from __future__ import annotations
import argparse,copy,hashlib,json,math,sys
from collections import Counter,defaultdict
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts import multicancer_revision as revision
from scripts import subexposure_policy as policy
from scripts import reconcile_screening_tracks as reconcile

READ_HASHES={}

def read(path):
 path=Path(path);raw=path.read_bytes();READ_HASHES[str(path)]=hashlib.sha256(raw).hexdigest()
 return json.loads(raw)
def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def write(path,value):
 def clean(x):
  if isinstance(x,dict):return {k:clean(v) for k,v in x.items()}
  if isinstance(x,(list,tuple)):return [clean(v) for v in x]
  if hasattr(x,'item'):return clean(x.item())
  if isinstance(x,float) and not math.isfinite(x):return None
  return x
 path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
 content=json.dumps(clean(value),ensure_ascii=False,indent=2,allow_nan=False)+'\n'
 if not path.exists() or path.read_text()!=content:path.write_text(content)

def calculate(packet,rows):
 import pandas as pd
 import meta_analysis
 pool=policy.pooling_rows(rows); frame=pd.DataFrame(pool)
 if not frame.empty and hasattr(meta_analysis,'filter_curated_meta_analysis_exclusions'):
  frame=meta_analysis.filter_curated_meta_analysis_exclusions(frame,packet['cancer'],packet['exposure'],'Incidence')
 if not frame.empty and hasattr(meta_analysis,'human_pooling_rows'):frame=meta_analysis.human_pooling_rows(frame)
 result={}
 if not frame.empty:
  result=meta_analysis.perform_meta_analysis(frame,packet['cancer'],packet['exposure'],outcome='Incidence',exclude_meta=True,df_all=pd.DataFrame(rows),generate_plots=False)
  if result.get('error') or result.get('success') is False:raise ValueError(result)
 else:result={'headline':None,'screening_stats':None,'summary_html':'<p>No independent estimates currently meet the pooling criteria.</p>'}
 packet={**packet,**{k:result.get(k) for k in ['headline','screening_stats','summary_html']},'studies':rows,'plot_url':None,'funnel_plot_url':None,'baujat_plot_url':None,'multicancer_revision_version':revision.VERSION}
 return packet

def packet_for(root,exposure,disease):
 p=root/policy.key(exposure)/(policy.key(disease)+'_incidence_true_all.json')
 old=read(p) if p.exists() else dict(exposure=exposure,disease=disease,cancer=disease,endpoint='Incidence',outcome='Incidence',canonical_track='combined',studies=[])
 return p,old

def install(summaries=True):
 combined=ROOT/'combined';checkpoint=revision.load(combined)
 if not checkpoint['entries']:raise ValueError('No reviewed revision checkpoint')
 protected={str(p.relative_to(ROOT)):sha(p) for p in sorted(reconcile.SOURCE_DIR.glob('*_effective_results.json'))}
 historical_path=reconcile.AUDIT/'source_sha256_before.json'
 historical=read(historical_path) if historical_path.exists() else {}
 preexisting_mismatches={name:{'historical_sha256':value,'current_before_sha256':protected[name]} for name,value in historical.items() if name in protected and value!=protected[name]}
 records={e['context_id']:e['record'] for e in checkpoint['entries']};ids=set(records)
 scopes={(r['exposure'],r['cancer']) for r in records.values()}
 hierarchy=read(ROOT/'data/exposure_hierarchy.json')
 affected=defaultdict(set)
 for exposure,disease in scopes:
  affected[disease].add(exposure)
  for parent in {p for ps in hierarchy.values() for p in ps}:
   if exposure in policy.descendants(parent,hierarchy):affected[disease].add(parent)
 changed=[];saved_hashes={}
 def save(path,data):
  before=sha(path) if path.exists() else None
  if str(path) in READ_HASHES and READ_HASHES[str(path)]!=before:
   raise RuntimeError('Concurrent modification after read: '+str(path))
  write(path,data);saved_hashes[str(path)]=sha(path);READ_HASHES[str(path)]=sha(path)
  if before!=sha(path):changed.append(str(path.relative_to(ROOT)))
 fresh=defaultdict(list)
 for record in records.values():
  fresh[(record['exposure'],record['cancer'])].extend(reconcile.app_row(c) for c in revision.candidates_for_record(record))
 for base in [combined,combined/'provisional_ui']:
  for exposure,disease in sorted(scopes):
   path,packet=packet_for(base,exposure,disease)
   rows=[r for r in packet.get('studies',[]) if r.get('context_id') not in ids]
   rows.extend(copy.deepcopy(fresh[(exposure,disease)]))
   rows=policy.project_rows({exposure:rows},exposure,hierarchy,False)
   packet=calculate(packet,rows)
   for suffix in ['all','core']:save(path.with_name(path.name.replace('_all.json','_'+suffix+'.json')),packet)
  for disease,targets in affected.items():
   sources={}
   for source in base.glob('*/'+policy.key(disease)+'_incidence_true_all.json'):
    value=read(source);sources[value['exposure']]=value.get('studies',[])
   for mode in ['yes','no']:
    for exposure in sorted(targets):
     path,packet=packet_for(base/'subexposure_views'/mode/'Cached_results',exposure,disease)
     rows=policy.project_rows(sources,exposure,hierarchy,mode=='yes')
     packet=calculate(packet,rows);packet['include_subexposures']=mode
     for suffix in ['all','core']:save(path.with_name(path.name.replace('_all.json','_'+suffix+'.json')),packet)
  effective=base/'effective_results.json';value=read(effective)
  mapped,audit=revision.apply_records({r['context_id']:r for r in value['results']},combined)
  save(effective,{**value,'results':list(mapped.values()),'multicancer_revision_version':revision.VERSION})
  save(base/'multicancer_revision_application.json',audit)
  for mode in ['yes','no']:
   view=base/'subexposure_views'/mode;cache=view/'Cached_results'
   counts=dict(contexts=0,visible_rows=0,pooling_rows=0)
   for path in cache.glob('*/*_incidence_true_all.json'):
    rows=read(path).get('studies',[]);counts['contexts']+=1;counts['visible_rows']+=len(rows);counts['pooling_rows']+=len(policy.pooling_rows(rows))
   value=read(view/'manifest.json');value.update(counts=counts,multicancer_revision_version=revision.VERSION)
   save(view/'manifest.json',value)
   if (cache/'_subexposure_manifest.json').exists():save(cache/'_subexposure_manifest.json',value)
   if summaries:
    from scripts import build_summary_plots as summaries_builder
    old_manifest=read(view/'Plot/summary_manifest.json')
    original_inventory=summaries_builder.inventory
    summaries_builder.inventory=lambda root:{d:[(path,exposure) for path,exposure in values if any(policy.eligible_for_selection(row) for row in read(path).get('studies',[]))] for d,values in original_inventory(root).items() if d in affected}
    try:updated=summaries_builder.build(cache,view/'Plot')
    finally:summaries_builder.inventory=original_inventory
    READ_HASHES[str(view/'Plot/summary_manifest.json')]=sha(view/'Plot/summary_manifest.json')
    old_manifest['scopes'].update(updated['scopes']);old_manifest.update(generated_at=updated['generated_at'],multicancer_revision_version=revision.VERSION)
    save(view/'Plot/summary_manifest.json',old_manifest)
    print('Summary rebuilt:',base.name,mode,len(updated['scopes']),flush=True)
 provisional=combined/'provisional_ui';pending=read(provisional/'pending_manifest.json')
 pending['rows']=[r for r in pending['rows'] if (r.get('source_row') or {}).get('Context ID') not in ids];save(provisional/'pending_manifest.json',pending)
 review=read(provisional/'review_audit.json');review=[r for r in review if r.get('context_id') not in ids];save(provisional/'review_audit.json',review)
 manifest=read(provisional/'manifest.json');manifest.update(multicancer_revision_version=revision.VERSION,multicancer_reviewed_contexts=len(ids),pending_rows=len(pending['rows']),frozen_pending_rows=len(pending['rows']),supplemental_pending_rows=0,pending_manifest_sha256=sha(provisional/'pending_manifest.json'),reason_counts=dict(Counter(r.get('reason') for r in review)))
 manifest['subexposure_modes']={mode:read(provisional/'subexposure_views'/mode/'manifest.json')['counts'] for mode in ['yes','no']}
 files=list(provisional.glob('*/*_incidence_true_all.json'));rows=[r for path in files for r in read(path).get('studies',[])]
 manifest['materialization']={**manifest.get('materialization',{}),'cache_files':len(files)*2,'displayed_rows':len(rows),'pooling_rows':len(policy.pooling_rows(rows)),'errors':[]}
 manifest['protected_source_hashes']['combined/effective_results.json']=sha(combined/'effective_results.json')
 manifest['protected_source_hashes']['combined/'+revision.CHECKPOINT]=sha(combined/revision.CHECKPOINT)
 manifest['protected_source_hashes'].update({r['path']:r['sha256'] for r in checkpoint['source_documents']})
 save(provisional/'manifest.json',manifest)
 assert all(sha(ROOT/p)==value for p,value in protected.items()),'Historical model sources changed'
 assert all(sha(Path(p))==value for p,value in saved_hashes.items()),'Concurrent write to a generated release artifact'
 report={'version':revision.VERSION,'repository':ROOT.name,'reviewed_contexts':len(ids),'candidate_effect_rows':sum(len(v) for v in fresh.values()),'poolable_effect_rows':sum(len(policy.pooling_rows(v)) for v in fresh.values()),'scopes':sorted([list(s) for s in scopes]),'changed_result_files':changed,'source_packets_verified_unchanged':protected,'preexisting_historical_digest_mismatches':preexisting_mismatches,'digest_verification_scope':'Compare current task-start source hashes before/after; preserve and disclose historical mismatches without overwriting prior work.','model_calls':0,'summaries_rebuilt':summaries}
 write(combined/'multicancer_review/application_report.json',report)
 print(json.dumps({k:v for k,v in report.items() if k not in ['changed_result_files','source_packets_verified_unchanged']},indent=2),flush=True)
 return report
if __name__=='__main__':
 parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--skip-summaries',action='store_true');args=parser.parse_args();install(not args.skip_summaries)
