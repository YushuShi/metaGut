#!/usr/bin/env python3
"""Audit actual default engine-retained PMID unions without models or saved-output writes."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import argparse
import hashlib
from datetime import datetime, timezone
import json
import os
import subprocess
import sys

ROOT=Path(os.environ.get('COHORT_WORKSPACE_ROOT',Path(__file__).resolve().parents[1])).resolve()
TASK=Path(os.environ.get('COHORT_WORK_DIR',Path(__file__).resolve().parent)).resolve()
WORKER=r'''
import json,sys,math,hashlib,warnings
from pathlib import Path
from contextlib import redirect_stdout
import io
import analysis_settings_backend as backend
import meta_analysis
repo=Path.cwd();plans=json.loads(sys.argv[1]);target=Path(sys.argv[2]);contexts=[];errors=[];captures=[];witnesses={};pooled=set();multi=set();status_by_pmid={};missing=0
backend._forest_plots=lambda *a,**k:{}
backend._diagnostic_plots=lambda *a,**k:{}
original_capture=meta_analysis.capture_pooling_rows
def capture(frame):
    captures.append(frame.to_dict(orient='records'))
    return original_capture(frame)
meta_analysis.capture_pooling_rows=capture

def ident(row):
    return str(row.get('PMID') or row.get('pmid') or '').strip().removesuffix('.0')
def record(path,disease,exposure,measurement,mode,entry,native=False):
    global missing
    if not entry:return
    effect=(entry.get('headline') or {}).get('pooled_es') if native else entry.get('Pooled RR')
    try:valid=effect is not None and math.isfinite(float(effect)) and float(effect)>0
    except (ValueError,TypeError):valid=False
    if not valid:return
    rows=captures[-1] if captures else []
    if native and len(rows)!=len(entry.get('studies',[])):
        raise ValueError('Captured rows disagree with native saved summary rows: '+str(path))
    if not rows:return
    pmids=sorted({ident(row) for row in rows if ident(row)})
    missing+=sum(not ident(row) for row in rows)
    context={'path':str(path.relative_to(repo)),'disease':disease,'exposure':exposure,'measurement':measurement,'include_subexposures':mode,'keep_latest_cohort':False,'final_rows':len(rows),'pmids':pmids,'meta_analysis_status_counts':{}}
    for row in rows:
        status=str(row.get('meta_analysis_status') or 'not_recorded')
        context['meta_analysis_status_counts'][status]=context['meta_analysis_status_counts'].get(status,0)+1
        pmid=ident(row)
        if pmid:status_by_pmid.setdefault(pmid,set()).add(status)
    index=len(contexts);contexts.append(context)
    for pmid in pmids:
        pooled.add(pmid);witnesses.setdefault(pmid,[]).append(index)
        if len(rows)>=2:multi.add(pmid)

warnings.filterwarnings('ignore')
for item in plans:
    source=Path(item['cache_root']);mode=item['mode']
    if item['native']:
        from scripts import summary_analysis as summary
        from scripts import build_combined_results as combined
        with summary.latest_cohort_summary(False):
            for key,cancer in combined.PARENT_SUMMARY_SCOPES.items():
                paths=sorted(set(source.glob('*/'+key+'_cancer_incidence_true_core.json')) | set(source.glob('*/'+key+'_cancer_incidence_true_all.json')))
                for path in paths:
                    payload=json.loads(path.read_text());exposure=payload.get('exposure') or path.parent.name
                    payload['exposure']=exposure
                    for measurement in [None,'dietary_intake']:
                        captures.clear()
                        try:
                            with redirect_stdout(io.StringIO()):entry=combined.parent_summary_entry(payload,cancer,measurement)
                            record(path,cancer,exposure,measurement or 'combined',mode,entry,True)
                        except Exception as error:errors.append({'path':str(path.relative_to(repo)),'measurement':measurement,'error':str(error)})
            diseases={'breast':'Breast cancer','ovary':'Ovarian cancer','ovarian':'Ovarian cancer','uterus':'Uterine cancer','uterine':'Uterine cancer'}
            for path in sorted((source.parent/'subcategory_results').glob('*/*/*.json')):
                payload=json.loads(path.read_text());scope=payload['scope'];cancer=diseases[scope['major_site_id']];exposure=payload['exposure']
                captures.clear()
                try:
                    with redirect_stdout(io.StringIO()):entry=summary.analyze_saved(payload.get('studies') or [],cancer,exposure,subcategory=scope['subcategory_slug'])
                    record(path,cancer+'::'+scope['subcategory_slug'],exposure,'combined',mode,entry,True)
                except Exception as error:errors.append({'path':str(path.relative_to(repo)),'error':str(error)})
    else:
        from scripts import build_summary_plots as summary
        inventory=summary.inventory(source)
        candidates={(path,disease,exposure) for disease,entries in inventory.items() for path,exposure in entries}
        for path,disease,exposure in list(candidates):
            sibling=path.with_name(path.name.replace('_true_all.json','_true_core.json'))
            if sibling.is_file():candidates.add((sibling,disease,exposure))
        known_paths={item[0] for item in candidates}
        for path in source.glob('*/*_incidence_true_core.json'):
            if path in known_paths:continue
            payload=json.loads(path.read_text());disease=payload.get('cancer') or payload.get('disease')
            if disease:candidates.add((path,disease,path.parent.name))
        for path,disease,exposure in sorted(candidates,key=lambda item:tuple(str(x) for x in item)):
            for dietary in [False,True]:
                captures.clear()
                try:
                    with redirect_stdout(io.StringIO()):entry=summary.summarize_cache(path,disease,exposure,dietary,keep_latest_cohort=False)
                    record(path,disease,exposure,'dietary_intake' if dietary else 'combined',mode,entry)
                except Exception as error:errors.append({'path':str(path.relative_to(repo)),'dietary':dietary,'error':str(error)})
result={'repository':repo.name,'status':'complete' if not errors else 'partial','definition':'PMIDs actually retained by capture_pooling_rows in successful default saved-evidence analysis; latest-cohort filter disabled; singleton and multistudy unions distinguished','active_source_views':len(plans),'pmids':sorted(pooled),'pmid_count':len(pooled),'multistudy_pmids':sorted(multi),'multistudy_pmid_count':len(multi),'contexts':contexts,'witness_contexts_by_pmid':witnesses,'source_statuses_by_pmid':{pmid:sorted(values) for pmid,values in status_by_pmid.items()},'missing_pmid_rows':missing,'errors':errors}
target.write_text(json.dumps(result,indent=2)+'\n')
print(json.dumps({'repository':repo.name,'status':result['status'],'pmids':len(pooled),'multistudy_pmids':len(multi),'contexts':len(contexts),'errors':errors}),flush=True)
'''

def finalize_receipt(path):
    result=json.loads(path.read_text())
    repo=ROOT/result['repository']
    witnesses={}
    for pmid,indices in result['witness_contexts_by_pmid'].items():
        entries=[]
        for index in indices:
            context=result['contexts'][index]
            source=context['path']
            entries.append({'cache_path':source,'record_id':'PMID:'+pmid,'record_id_scope':'publication',
                'disease':context['disease'],'exposure':context['exposure'],'outcome':'Incidence',
                'include_subexposures':context['include_subexposures'],'measurement':context['measurement'],
                'source_variant':('chatgpt' if source.startswith('chatgpt/') else 'combined')+'/'+('core' if source.endswith('_core.json') else 'all' if source.endswith('_all.json') else 'subtype'),
                'pooled_n':context['final_rows'],'context_index':index})
        witnesses[pmid]=entries
    paths=sorted({context['path'] for context in result['contexts']})
    result.update(schema_version=1,generated_at=datetime.now(timezone.utc).isoformat(),
        witnesses=witnesses,source_files={relative:hashlib.sha256((repo/relative).read_bytes()).hexdigest() for relative in paths},
        policy='engine_final_pooling_gate_without_latest_selection',keep_latest_cohort=False,
        multistudy_definition='At least two engine-retained rows; independent strata of one PMID can contribute multiple rows.',
        multipublication_pmids=sorted({pmid for context in result['contexts'] if len(context['pmids'])>=2 for pmid in context['pmids']}))
    maximum={pmid:max(result['contexts'][index]['final_rows'] for index in indices)
             for pmid,indices in result['witness_contexts_by_pmid'].items()}
    strict=sorted(pmid for pmid,n in maximum.items() if n>=2)
    singletons=sorted(pmid for pmid,n in maximum.items() if n==1)
    result.update(pmids_with_multirow_estimate_witness=strict,
        pmids_with_singleton_only_witnesses=singletons,
        max_pooled_n_by_pmid=maximum,
        paid_screening_pmid_key='pmids_with_multirow_estimate_witness',
        strict_paid_screening_policy='at_least_two_engine_retained_estimates_in_a_successful_default_analysis_without_latest_selection')
    path.write_text(json.dumps(result,indent=2)+'\n')
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--repos',nargs='+');parser.add_argument('--jobs',type=int,default=2);parser.add_argument('--finalize-only',action='store_true');args=parser.parse_args()
    groups=[json.loads(line) for line in (TASK/'latest_summary_plan.log').read_text().splitlines() if line.startswith('{')]
    env={**os.environ,'MPLCONFIGDIR':'/private/tmp/cohort-mplcache','XDG_CACHE_HOME':'/private/tmp/cohort-cache','PYTHONUNBUFFERED':'1'}
    def execute(group):
        repo=group['repository'];label=''.join(c if c.isalnum() else '_' for c in repo);target=TASK/('actual_pooled_'+label+'.json')
        if args.finalize_only:
            finalize_receipt(target);return
        process=subprocess.run([sys.executable,'-u','-c',WORKER,json.dumps(group['plan']),str(target)],cwd=ROOT/repo,env=env,capture_output=True,text=True)
        log=TASK/('actual_pooled_'+label+'.log');log.write_text(process.stdout+process.stderr)
        print(process.stdout[-3000:],flush=True)
        if process.returncode:raise RuntimeError(repo+' eligibility pass failed; '+str(log))
        finalize_receipt(target)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:list(pool.map(execute,[group for group in groups if not args.repos or group['repository'] in args.repos]))

if __name__=='__main__':main()
