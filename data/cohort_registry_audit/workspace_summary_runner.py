#!/usr/bin/env python3
"""Generate independent latest-cohort summaries from active saved UI views.

Only cohort_latest directories are written. IBD is excluded while its extraction
is running; rerun with --include-ibd once the campaign has finished.
"""
from pathlib import Path
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys

ROOT=Path(os.environ.get('COHORT_WORKSPACE_ROOT',Path(__file__).resolve().parents[1])).resolve()
TASK=Path(os.environ.get('COHORT_WORK_DIR',Path(__file__).resolve().parent)).resolve()
REPOS=['MetaVir','metaThyroid','metaGut','metaFemina','metaBreath','metaPee','MetaCutis_et_ Capillus']
WORKER=r'''
import json,sys,hashlib,shutil,subprocess,tempfile
from datetime import datetime, timezone
from pathlib import Path
import app
app.app.testing=True
repo=Path.cwd();name=repo.name
def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
def identity_inputs():
    return {str(path.relative_to(repo)):digest(path) for path in [repo/'data/cohort_registry.json',repo/'data/cohort_record_metadata.json',repo/'cohort_identity.py']}
modes=json.loads(sys.argv[1]);languages=json.loads(sys.argv[2]);include_ibd=sys.argv[3]=='yes';plan_only=sys.argv[4]=='yes';fresh=sys.argv[5]=='yes'
plans=[]
def gut_summary_scopes():
    flattened=getattr(app,'flat_ui_scope_records',None)
    if flattened is not None:
        return flattened()
    def walk(records):
        for record in records:
            yield record
            yield from walk(record.get('children') or [])
    return list(walk(app.ui_scope_records()))
def add(cache,plot,mode,native=False):
    cache,plot=Path(cache),Path(plot)
    if cache.is_dir() and (include_ibd or 'ibd_extension' not in str(cache)):
        item={'cache_root':str(cache),'plot_root':str(plot/'cohort_latest'),'mode':mode,'native':native}
        if item not in plans:plans.append(item)
for mode in modes:
    with app.app.test_request_context('/summary?include_subexposures='+mode+'&latest_cohort=no'):
        if name=='metaThyroid':
            from scripts.subexposure_views import view_root
            add(view_root(app.CACHE_DIR,mode=='yes'),app.current_summary_root(),mode)
        elif name=='metaGut':
            add(app.current_ui_cache_root(),app.current_ui_plot_root(),mode)
            for scope in gut_summary_scopes():
                plot=Path(app.summary_plot_root(app.summary_scope_key(scope['value'])))
                add(plot.parent/'Cached_results',plot,mode)
        elif name=='metaFemina':
            for source in ['combined','chatgpt']:
                root=Path(app.subexposure_view_root(source))
                add(root/'Cached_results',root/'Plot',mode,True)
        else:
            add(app.active_cache_dir(),app.active_plot_dir(),mode)
            if name=='metaBreath':
                root=Path(app.active_nonmalignant_dir())/'subexposure_views'/mode
                add(root/'Cached_results',root/'Plot',mode)
print(json.dumps({'repository':name,'plan':plans}),flush=True)
if not plan_only:
    for item in plans:
        output=Path(item['plot_root'])
        if fresh and output.exists():
            if output.name!='cohort_latest' or not output.resolve().is_relative_to(repo.resolve()):
                raise ValueError('Fresh replacement is restricted to this repository cohort_latest directories.')
            tracked=subprocess.run(['git','ls-tree','-r','--name-only','HEAD','--',str(output.relative_to(repo))],capture_output=True,text=True,check=True).stdout.strip()
            if tracked:
                raise ValueError('Refusing to move previously committed result artifacts: '+str(output))
            backup=Path(tempfile.mkdtemp(prefix='cohort-latest-preliminary-'+name.replace(' ','_')+'-',dir='/private/tmp'))/'cohort_latest'
            shutil.move(str(output),str(backup))
            print(json.dumps({'repository':name,'preserved_preliminary_outputs':str(backup),'replacement':str(output)}),flush=True)
        identity_before=identity_inputs()
        cache_root=Path(item['cache_root'])
        inputs=list(cache_root.glob('*/*.json'))+list(cache_root.glob('*.json'))
        if item['native']:
            inputs+=list((cache_root.parent/'subcategory_results').rglob('*.json'))
        source_before={str(path.relative_to(repo)):digest(path) for path in sorted(set(inputs))}
        if item['native']:
            from scripts.build_subexposure_outputs import build_summaries
            import subcategory_analysis
            subcategory_analysis.plot_i18n.LANGUAGES=tuple(languages)
            manifest=build_summaries(Path(item['cache_root']).parent,item['mode'],keep_latest_cohort=True)
        else:
            from scripts.build_summary_plots import build
            manifest=build(Path(item['cache_root']),Path(item['plot_root']),tuple(languages),keep_latest_cohort=True)
        if identity_inputs()!=identity_before or any(digest(repo/path)!=value for path,value in source_before.items()):
            raise RuntimeError('Saved inputs changed while building '+item['plot_root']+'; rerun after the metadata writer is finished.')
        output=Path(item['plot_root'])
        artifacts={str(path.relative_to(output)):digest(path) for path in sorted(output.rglob('*')) if path.is_file() and path.name!='cohort_latest_build_receipt.json'}
        receipt={'generated_at':datetime.now(timezone.utc).isoformat(),'repository':name,'mode':item['mode'],'languages':languages,'identity_sha256':identity_before,'source_sha256':source_before,'artifact_sha256':artifacts,'input_files_unchanged':True}
        (output/'cohort_latest_build_receipt.json').write_text(json.dumps(receipt,indent=2)+'\n')
        print(json.dumps({'repository':name,'completed':item,'scopes':len(manifest.get('scopes',{})),'report':manifest if item['native'] else None}),flush=True)
'''

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repos',nargs='+',choices=REPOS,default=REPOS)
    parser.add_argument('--modes',nargs='+',choices=['yes','no'],default=['yes','no'])
    parser.add_argument('--languages',nargs='+',default=['en'])
    parser.add_argument('--include-ibd',action='store_true')
    parser.add_argument('--plan-only',action='store_true')
    parser.add_argument('--fresh',action='store_true',help='Move uncommitted preliminary latest outputs to local scratch before rebuilding; reject any target already tracked in HEAD.')
    parser.add_argument('--jobs',type=int,default=1,help='Independent repository build workers (default1).')
    args=parser.parse_args()
    env={**os.environ,'MPLCONFIGDIR':'/private/tmp/cohort-mplcache','XDG_CACHE_HOME':'/private/tmp/cohort-cache','PYTHONUNBUFFERED':'1'}
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    def execute(repo):
        command=[sys.executable,'-u','-c',WORKER,json.dumps(args.modes),json.dumps(args.languages),
                 'yes' if args.include_ibd else 'no','yes' if args.plan_only else 'no','yes' if args.fresh else 'no']
        if args.plan_only:
            subprocess.run(command,cwd=ROOT/repo,env=env,check=True)
        else:
            label=''.join(char if char.isalnum() else '_' for char in repo)
            log=TASK/('summary_build_'+label+'_'+'_'.join(args.languages)+'.log')
            with log.open('a') as stream:
                stream.write('\nStarting latest-cohort generation\n');stream.flush()
                process=subprocess.run(command,cwd=ROOT/repo,env=env,stdout=stream,stderr=subprocess.STDOUT)
            print(json.dumps({'repository':repo,'status':'complete' if process.returncode==0 else 'failed','log':str(log)}),flush=True)
            if process.returncode:
                raise RuntimeError('Latest-cohort summary generation failed: '+repo+'; see '+str(log))
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        list(pool.map(execute,args.repos))

if __name__=='__main__':main()
