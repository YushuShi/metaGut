#!/usr/bin/env python3
"""Read-only saved-cache comparison of index release code and dirty work code."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

WORK=Path(__file__).resolve().parent
ROOT=WORK.parent
REPO=ROOT/'metaGut'

WORKER=r'''
import sys,json,io,hashlib,warnings,socket
from pathlib import Path
from contextlib import redirect_stdout
def no_network(*args,**kwargs):raise RuntimeError('Network disabled during release reproducibility audit')
socket.socket.connect=no_network
socket.create_connection=no_network
repo=Path.cwd();real=Path(sys.argv[1]);plans=json.loads(sys.argv[2]);target=Path(sys.argv[3]);dirty=json.loads(sys.argv[4])
from scripts import web_lfs
web_lfs.hydrate=lambda *args,**kwargs:[] # Inputs are already fully hydrated, read-only mounts.
import app
app.app.testing=True
def flatten(scopes):
 return [item for scope in scopes for item in [scope,*flatten(scope.get('children',[]))]]
scope_api_adapter=not hasattr(app,'flat_ui_scope_records')
all_scopes=app.flat_ui_scope_records() if not scope_api_adapter else flatten(app.ui_scope_records())
def relative(path):
 return str(path.relative_to(repo)) if path.is_relative_to(repo) else str(path.relative_to(real))
resolved=[]
for mode in ['yes','no']:
 with app.app.test_request_context('/summary?include_subexposures='+mode+'&latest_cohort=no'):
  candidates=[(Path(app.current_ui_cache_root()),Path(app.current_ui_plot_root()))]
  for scope in all_scopes:
   plot=Path(app.summary_plot_root(app.summary_scope_key(scope['value'])))
   candidates.append((plot.parent/'Cached_results',plot))
  for cache,plot in candidates:
   if cache.is_dir() and 'ibd_extension' not in str(cache):
    item={'cache_root':relative(cache),'plot_root':relative(plot),'mode':mode}
    if item not in resolved:resolved.append(item)
import analysis_settings_backend as backend
import meta_analysis
from scripts import build_summary_plots as summary
backend._forest_plots=lambda *args,**kwargs:{}
backend._diagnostic_plots=lambda *args,**kwargs:{}
captured=[];original=meta_analysis.capture_pooling_rows
def capture(frame):
 captured.append(frame.to_dict(orient='records'));return original(frame)
meta_analysis.capture_pooling_rows=capture
def stable(value):
 return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,default=str,separators=(',',':')).encode()).hexdigest()
contexts={};errors=[];source_hashes={};pmids=set();multi=set()
warnings.filterwarnings('ignore')
for item in plans:
 source=real/item['cache_root'];inventory=summary.inventory(source)
 candidates={(path,disease,exposure) for disease,entries in inventory.items() for path,exposure in entries}
 for path,disease,exposure in list(candidates):
  sibling=path.with_name(path.name.replace('_true_all.json','_true_core.json'))
  if sibling.is_file():candidates.add((sibling,disease,exposure))
 known={row[0] for row in candidates}
 for path in source.glob('*/*_incidence_true_core.json'):
  if path not in known:
   payload=json.loads(path.read_text());disease=payload.get('cancer') or payload.get('disease')
   if disease:candidates.add((path,disease,path.parent.name))
 for path,disease,exposure in sorted(candidates,key=lambda row:tuple(str(x) for x in row)):
  relative=str(path.relative_to(real));source_hashes.setdefault(relative,hashlib.sha256(path.read_bytes()).hexdigest())
  for dietary in [False,True]:
   for latest in [False,True]:
    captured.clear();key=json.dumps([relative,disease,exposure,dietary,latest],separators=(',',':'))
    try:
     with redirect_stdout(io.StringIO()):entry=summary.summarize_cache(path,disease,exposure,dietary,keep_latest_cohort=latest)
     rows=captured[-1] if captured else []
     contexts[key]={'summary':entry,'summary_sha256':stable(entry),'pooling_rows_sha256':stable(rows),'pooling_rows':len(rows)}
     if entry and not latest:
      ids={str(row.get('PMID') or row.get('pmid') or '').strip().removesuffix('.0') for row in rows}-{''}
      pmids.update(ids)
      if len(rows)>=2:multi.update(ids)
    except Exception as error:
     errors.append({'context':key,'type':type(error).__name__,'error':str(error)})
 loaded={}
 for_name=sorted(sys.modules)
 for name in for_name:
  file=getattr(sys.modules[name],'__file__',None)
  if file:
   path=Path(file)
   if path.is_file() and path.is_relative_to(repo):loaded[str(path.relative_to(repo))]=hashlib.sha256(path.read_bytes()).hexdigest()
 changed=[path for path in loaded if path in dirty]
 result={'resolved_active_plans':resolved,'scope_api_adapter_used':scope_api_adapter,'contexts':contexts,'errors':errors,'source_sha256':source_hashes,'source_hashes_unchanged':all(hashlib.sha256((real/relative).read_bytes()).hexdigest()==sha for relative,sha in source_hashes.items()),'pmids':sorted(pmids),'strict_multirow_pmids':sorted(multi),'imported_repository_modules':loaded,'imported_preexisting_dirty_python_files':changed,'network_disabled':True,'new_model_calls':0}
 target.write_text(json.dumps(result,ensure_ascii=False,indent=2,default=str)+'\n')
 print(json.dumps({'contexts':len(contexts),'errors':len(errors),'eligible_pmids':len(pmids),'strict_pmids':len(multi),'imported_dirty':changed}),flush=True)
'''

def main():
    base=Path(tempfile.mkdtemp(prefix='metagut-release-repro-',dir='/private/tmp'))
    tracked=subprocess.check_output(['git','ls-files','-z'],cwd=REPO).decode().split('\0')
    code=[p for p in tracked if p.endswith('.py') or '/' not in p and p.endswith('.csv')]
    dirty=subprocess.check_output(['git','diff','--name-only','-z'],cwd=REPO).decode().split('\0')
    dirty_py=[p for p in dirty if p.endswith('.py')]
    plans=next(json.loads(line)['plan'] for line in (WORK/'latest_summary_plan.log').read_text().splitlines() if line.startswith('{') and json.loads(line).get('repository')=='metaGut')
    plans=[{**item,'cache_root':str(Path(item['cache_root']).relative_to(REPO)),'plot_root':str(Path(item['plot_root']).parent.relative_to(REPO))} for item in plans]
    variants={}
    for name in ['index','working']:
        target=base/name/'metaGut';target.mkdir(parents=True)
        subprocess.run(['git','checkout-index','--prefix='+str(target)+'/', '-z','--stdin'],input='\0'.join(code).encode()+b'\0',cwd=REPO,check=True)
        if name=='working':
            for relative in dirty_py:
                source=REPO/relative
                if source.is_file():shutil.copyfile(source,target/relative)
        for relative in ['data','combined','static','templates','Cached_results','Plot']:
            source=REPO/relative;destination=target/relative
            if source.exists() and not destination.exists():destination.symlink_to(source,target_is_directory=True)
        variants[name]=target
    def execute(item):
        name,target=item;output=base/(name+'_results.json')
        env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1','MPLCONFIGDIR':str(base/'mplcache'),'XDG_CACHE_HOME':str(base/'cache'),'PYTHONUNBUFFERED':'1'}
        process=subprocess.run([sys.executable,'-u','-c',WORKER,str(REPO),json.dumps(plans),str(output),json.dumps(dirty_py)],cwd=target,env=env,capture_output=True,text=True)
        (base/(name+'.log')).write_text(process.stdout+process.stderr)
        if process.returncode:raise RuntimeError(name+' audit failed: '+process.stderr[-4000:])
        print(name,process.stdout.strip(),flush=True)
        return name,json.loads(output.read_text())
    with ThreadPoolExecutor(max_workers=2) as pool:results=dict(pool.map(execute,variants.items()))
    a,b=results['index'],results['working'];keys=set(a['contexts'])|set(b['contexts']);differences=[]
    for key in sorted(keys):
        if a['contexts'].get(key)!=b['contexts'].get(key):differences.append({'context':key,'index':a['contexts'].get(key),'working':b['contexts'].get(key)})
    report={'at':datetime.now(timezone.utc).isoformat(),'status':'passed' if not differences and not a['errors'] and not b['errors'] else 'failed','method':'Independent Python processes run HEAD/index release code versus the same code plus unstaged tracked Python changes. Both read identical immutable current saved caches and final cohort metadata. Both latest=false and latest=true, combined/dietary, hierarchy yes/no, all/core variants are evaluated. Network disabled, plots suppressed, no source/output writes.','planner_compatibility_adapter':{'index_used_recursive_ui_scope_records_fallback':a['scope_api_adapter_used'],'working_used_recursive_ui_scope_records_fallback':b['scope_api_adapter_used'],'reason':'flat_ui_scope_records is absent from staged app.py and belongs to the preexisting IBD changes; recursive flattening of the original ui_scope_records API selects the same existing active views.'},'temporary_evidence_directory':str(base),'contexts_compared':len(keys),'context_differences':differences,'errors':{'index':a['errors'],'working':b['errors']},'resolved_active_plans_equal':a['resolved_active_plans']==b['resolved_active_plans'],'resolved_active_plans':a['resolved_active_plans'],'eligible_pmids_equal':a['pmids']==b['pmids'],'eligible_pmid_count':len(a['pmids']),'strict_pooled_pmids_equal':a['strict_multirow_pmids']==b['strict_multirow_pmids'],'strict_pooled_pmid_count':len(a['strict_multirow_pmids']),'source_files':len(a['source_sha256']),'source_hashes_equal_and_unchanged':a['source_sha256']==b['source_sha256'] and a['source_hashes_unchanged'] and b['source_hashes_unchanged'],'imported_preexisting_dirty_python_files':a['imported_preexisting_dirty_python_files'],'index_imports':a['imported_repository_modules'],'working_imports':b['imported_repository_modules'],'new_model_calls':0}
    (WORK/'metagut_release_reproducibility_audit.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({k:v for k,v in report.items() if k not in ['index_imports','working_imports','context_differences']},indent=2),flush=True)

if __name__=='__main__':main()
