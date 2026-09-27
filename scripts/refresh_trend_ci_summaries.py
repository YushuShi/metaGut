"""Patch affected summary exposure rows and their figures from corrected caches.

Workbook values are exported as a payload for the artifact-tool authoring adapter.
All other exposure rows, workbook styles and unrelated scope outputs are retained.
"""
from __future__ import annotations
import argparse,copy,gzip,hashlib,json,re,sys
from collections import defaultdict
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from scripts.refresh_trend_ci_results import AUDIT,write,digest,compatible
from scripts import build_summary_plots as plots
from openpyxl import load_workbook

def snapshot(path):
 raw=path.read_bytes();relative=str(path.relative_to(ROOT));target=AUDIT/'summary_preimages'/(digest(relative.encode())+path.suffix+'.gz')
 target.parent.mkdir(parents=True,exist_ok=True)
 if not target.exists():target.write_bytes(gzip.compress(raw,mtime=0))
 return {'path':relative,'sha256':digest(raw),'preimage':str(target.relative_to(ROOT))}

def plot_root(cache):
 rel=cache.relative_to(ROOT)
 if str(rel)=='Cached_results':return ROOT/'Plot'
 if rel.parts[0]=='Subexposure_results':return ROOT/'Plot/subexposures'/rel.parts[1]
 if rel.name=='Cached_results':return cache.parent/'Plot'
 return cache/'Plot'

def read_rows(path):
 book=load_workbook(path,read_only=True,data_only=True);sheet=book.active
 data=list(sheet.iter_rows(values_only=True));headers=list(data[0]);book.close()
 if headers!=plots.COLUMNS:raise RuntimeError('Unexpected summary layout: '+str(path))
 return [{**dict(zip(headers,r)), 'category':plots.exposure_category(r[0])} for r in data[1:] if r[0] is not None]

def prepare():
 refresh=json.loads((AUDIT/'refresh.json').read_text());groups=defaultdict(dict)
 for c in refresh['changes']:
  if not c['removed_from_current_pool_indices'] or not c['path'].endswith('_all.json'):continue
  path=ROOT/c['path'];groups[(path.parent.parent,c['disease'])][path.parent.name]=path
 payload=[];scopes=[];skipped=[]
 for (cache,disease),changed in sorted(groups.items(),key=lambda x:str(x[0])):
  target=plot_root(cache);manifest_path=target/'summary_manifest.json'
  if not manifest_path.exists():skipped.append({'cache_root':str(cache.relative_to(ROOT)),'reason':'No saved summary manifest/workbooks exist for this comparison-only cache root.'});continue
  manifest=json.loads(manifest_path.read_text());scope_key=plots.safe_component(disease)
  scope=manifest['scopes'][scope_key];datasets={};changed_datasets=[]
  mode=next((x for x in cache.parts if x in ('yes','no')),None)
  for dataset,dietary in [('combined',False),('dietary',True)]:
   filename=scope['workbooks'][dataset]['filename'];path=target/filename;old=read_rows(path)
   data={str(r['Exposure']):copy.deepcopy(r) for r in old}
   changed_rows=[]
   for exposure,source in sorted(changed.items()):
    row=plots.summarize_cache(source,disease,exposure,dietary)
    if row is None:data.pop(exposure,None)
    else:data[exposure]=row
    if next((r for r in old if r['Exposure']==exposure),None)!=row:changed_rows.append(exposure)
   updated=sorted(data.values(),key=lambda r:r['Pooled RR']) if changed_rows else old
   datasets[dataset]=updated
   if not changed_rows:continue
   changed_datasets.append(dataset)
   evidence=snapshot(path)
   old_positions=[i+2 for i,r in enumerate(old) if r['Exposure'] in changed_rows]
   new_positions=[i+2 for i,r in enumerate(updated) if r['Exposure'] in changed_rows]
   payload.append({'outputPath':str(path),'filename':filename,'id':digest(str(path.relative_to(ROOT)).encode())[:12],
     'mode':mode,'columns':plots.COLUMNS,'rows':updated,'previousRows':len(old),'source_before':evidence,
     'changed_exposures':changed_rows,'changed_rows_before':old_positions,'changed_rows_after':new_positions,
     'disease':disease,'dataset':dataset,'cache_root':str(cache.relative_to(ROOT))})
  if changed_datasets:
   scopes.append({'plot_root':str(target.relative_to(ROOT)),'scope_key':scope_key,'disease':disease,'mode':mode,
    'changed_datasets':changed_datasets,'datasets':datasets,'manifest_before':snapshot(manifest_path)})
 result={'workbooks':payload,'scopes':scopes,'skipped_summary_roots':skipped}
 write(AUDIT/'summary_payload.json',compatible(result))
 print({'workbooks':len(payload),'scopes':len(scopes),'skipped':skipped},flush=True)
 return result

def figures():
 payload=json.loads((AUDIT/'summary_payload.json').read_text());audit=[];reused={}
 for scope in payload['scopes']:
  root=ROOT/scope['plot_root'];mp=root/'summary_manifest.json';manifest=json.loads(mp.read_text())
  entry=manifest['scopes'][scope['scope_key']];plots.SUBEXPOSURE_MODE=scope['mode']
  for dataset in scope['changed_datasets']:
   entry['workbooks'][dataset].update(available=bool(scope['datasets'][dataset]),exposure_count=len(scope['datasets'][dataset]))
  specs=[('forest-protective','combined','protective',False),('forest-harmful','combined','harmful',False),('forest-protective-dietary','dietary','protective',True),('forest-harmful-dietary','dietary','harmful',True),('effect-heterogeneity','combined','effect',None),('egger-heterogeneity','combined','egger',None)]
  for name,dataset,kind,dietary in specs:
   if dataset not in scope['changed_datasets']:continue
   old=entry['plots'][name];localized=old.get('locales') or {'en':old['filename']};counts={};newlocales={}
   # Retain the configured language inventory, including plots previously empty.
   languages=manifest.get('languages') or list(localized)
   for locale in languages:
    filename=localized.get(locale) or str(plots._localized_plot_path(root,old['filename'],locale).relative_to(root))
    target=root/filename;before=[]
    for p in (target,target.with_suffix('.png')):
     if p.exists():before.append(snapshot(p))
    identity=json.dumps([scope['datasets'][dataset],scope['disease'],kind,dietary,locale,scope['mode']],sort_keys=True)
    if identity in reused:
     source,count=reused[identity]
     if count:
      import shutil
      target.parent.mkdir(parents=True,exist_ok=True)
      shutil.copy2(source,target);shutil.copy2(source.with_suffix('.png'),target.with_suffix('.png'))
    elif dietary is None:
     count=plots.heterogeneity_plot(target,scope['datasets'][dataset],scope['disease'],kind,locale)
     reused[identity]=(target,count)
    else:
     count=plots.forest_plot(target,scope['datasets'][dataset],scope['disease'],kind,dietary,locale)
     reused[identity]=(target,count)
    counts[locale]=count
    if count:newlocales[locale]=filename
    after={str(p.relative_to(ROOT)):digest(p.read_bytes()) for p in (target,target.with_suffix('.png')) if p.exists()}
    audit.append({'scope':scope['scope_key'],'kind':name,'locale':locale,'exposure_count':count,'before':before,'after':after})
   old.update(available=counts.get('en',0)>0,exposure_count=counts.get('en',0),locales=newlocales)
  manifest['trend_ci_guard_version']='trend-p-ci-2026-09-27-v1'
  write(mp,manifest)
  print('Updated summary figures:',scope['plot_root'],scope['scope_key'],flush=True)
 write(AUDIT/'summary_figure_audit.json',audit)
 print({'figure_jobs':len(audit),'unique_figure_jobs':len(reused)},flush=True)
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--figures',action='store_true');a=p.parse_args()
 figures() if a.figures else prepare()
