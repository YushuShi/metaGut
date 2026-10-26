#!/usr/bin/env python3
"""Build sealed latest-cohort IBD summaries without changing default results.

Use --all-active after additive cohort metadata updates to refresh the four
existing cancer/nonmalignant latest views alongside both completed IBD views.
Generation occurs in staging; files are promoted atomically, manifests last.
"""
from pathlib import Path
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import shutil
import tempfile
import uuid

from openpyxl import load_workbook

REPO=Path(__file__).resolve().parents[1]


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def plans(all_active=False):
    import app as web
    result=[];seen=set()
    for mode in ('yes','no'):
        with web.app.test_request_context('/summary?latest_cohort=no&include_subexposures='+mode):
            def add(cache,plot,view=None,campaign='cancer'):
                cache,plot=Path(cache),Path(plot)
                if str(cache) in seen:return
                seen.add(str(cache));result.append({'mode':mode,'campaign':campaign,'cache':cache,
                    'output':plot/'cohort_latest','view':view})
            if all_active:add(web.current_ui_cache_root(),web.current_ui_plot_root())
            campaigns={}
            for scope in web.flat_ui_scope_records():
                campaign,_=web.nonmalignant_campaign(scope['value']);campaigns.setdefault(campaign,scope['value'])
            for campaign,disease in campaigns.items():
                if not all_active and campaign!='ibd_extension_2026-10-24':continue
                view=web.active_nonmalignant_view(disease)
                if campaign=='ibd_extension_2026-10-24' and (not view or view.get('kind')!='policy'):
                    raise ValueError('The completed IBD policy view is not active.')
                plot=Path(web.summary_plot_root(web.summary_scope_key(disease)))
                add(plot.parent/'Cached_results',plot,view,campaign)
    return result


def workbook_science(root):
    result={}
    for path in sorted(Path(root).glob('*.xlsx')):
        book=load_workbook(path,read_only=True,data_only=True)
        rows=list(book.worksheets[0].iter_rows(values_only=True));book.close()
        result[path.name]=hashlib.sha256(json.dumps(rows,default=str,separators=(',',':')).encode()).hexdigest()
    return result


def annotate_ibd_status(output,manifest,mode,policy_id):
    for scope in manifest['scopes'].values():
        counts={}
        for dataset,metadata in scope['workbooks'].items():
            path=output/metadata['filename'];book=load_workbook(path)
            rows=list(book.worksheets[0].iter_rows(values_only=True));column=rows[0].index('number studies')
            sizes=[int(row[column]) for row in rows[1:] if row and row[0] is not None]
            counts[dataset]={'exposure_estimates':len(sizes),'standalone_exposure_estimates':sum(n==1 for n in sizes),
                             'pooled_exposure_estimates':sum(n>=2 for n in sizes)}
            info=book['Cohort selection'];info.append(['Include subexposures',mode]);info.append(['Source policy',policy_id]);book.save(path);book.close()
        scope['latest_cohort_pooling_status']=counts
        if counts['combined']['pooled_exposure_estimates']==0:
            scope['latest_cohort_notice']=(
                'No exposure has at least two eligible estimates in this view. Available single-study exposure estimates are retained in the workbooks; forest and heterogeneity plots are unavailable.'
                if counts['combined']['exposure_estimates'] else
                'No eligible exposure estimates are available in this view. All source records remain saved.')
    (output/'summary_manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')


def promote(staging,target):
    """Preserve a backup; replace derived files individually, committing seals last."""
    target=Path(target)
    if target.name!='cohort_latest' or not target.resolve().is_relative_to(REPO.resolve()) or target.is_symlink():
        raise ValueError('Promotion is restricted to this repository latest-summary directories.')
    backup=None
    if target.exists():
        backup=Path(tempfile.mkdtemp(prefix='metagut-latest-preserved-',dir='/private/tmp'))/'cohort_latest'
        shutil.copytree(target,backup)
    target.mkdir(parents=True,exist_ok=True)
    sources={str(p.relative_to(staging)):p for p in staging.rglob('*') if p.is_file()}
    last=['summary_manifest.json','cohort_latest_build_receipt.json','cohort_latest_release.json']
    order=sorted(set(sources)-set(last))+[name for name in last if name in sources]
    for name in order:
        destination=target/name;destination.parent.mkdir(parents=True,exist_ok=True)
        temporary=destination.with_name(destination.name+'.new-'+uuid.uuid4().hex)
        shutil.copy2(sources[name],temporary);os.replace(temporary,destination)
    removed=[]
    for path in list(target.rglob('*')):
        if path.is_file() and str(path.relative_to(target)) not in sources:
            removed.append(str(path.relative_to(target)));path.unlink()
    for path in sorted(target.rglob('*'),key=lambda p:len(p.parts),reverse=True):
        if path.is_dir() and not any(path.iterdir()):path.rmdir()
    return {'preserved_previous_latest':str(backup) if backup else None,'obsolete_latest_files_removed':removed}


def build_release(all_active=False,languages=('en',),require_existing_numerics=False,report_path=None):
    from ibd_cohort_summary import cohort_binding, source_binding, seal_latest_summary
    from scripts.build_summary_plots import build
    selected=plans(all_active);identity=cohort_binding(REPO);prepared=[];reports=[]
    for plan in selected:
        cache=plan['cache'];target=plan['output'];view=plan['view'];ibd=plan['campaign']=='ibd_extension_2026-10-24'
        source=source_binding(view,plan['mode'],verify_files=True) if ibd else None
        hashes={str(p.relative_to(REPO)):digest(p) for p in sorted(cache.rglob('*.json'))}
        if not hashes:raise ValueError('Missing active saved cache: '+str(cache))
        temporary=Path(tempfile.mkdtemp(prefix='metagut-latest-build-',dir='/private/tmp'));stage=temporary/'cohort_latest'
        before=workbook_science(target)
        manifest=build(cache,stage,tuple(languages),strict=True,keep_latest_cohort=True)
        if ibd:annotate_ibd_status(stage,manifest,plan['mode'],view['manifest']['policy_id'])
        after=workbook_science(stage)
        if require_existing_numerics and not ibd and before and before!=after:
            raise ValueError('Existing non-IBD scientific workbook values changed: '+str(target))
        if ibd:seal_latest_summary(view,plan['mode'],REPO,stage,source,identity)
        if cohort_binding(REPO)!=identity or any(digest(REPO/p)!=value for p,value in hashes.items()):
            raise ValueError('Source caches or cohort metadata changed during generation.')
        artifacts={str(p.relative_to(stage)):digest(p) for p in stage.rglob('*') if p.is_file() and p.name!='cohort_latest_release.json'}
        receipt={'generated_at':datetime.now(timezone.utc).isoformat(),'repository':'metaGut','mode':plan['mode'],
                 'campaign':plan['campaign'],'languages':list(languages),'source_sha256':hashes,
                 'identity_sha256':{name:digest(REPO/name) for name in ['data/cohort_registry.json','data/cohort_record_metadata.json','cohort_identity.py']},
                 'artifact_sha256':artifacts,'input_files_unchanged':True}
        (stage/'cohort_latest_build_receipt.json').write_text(json.dumps(receipt,indent=2)+'\n')
        if ibd:seal_latest_summary(view,plan['mode'],REPO,stage,source,identity)
        prepared.append((stage,target))
        reports.append({'campaign':plan['campaign'],'mode':plan['mode'],'output':str(target.relative_to(REPO)),
                        'scopes':list(manifest['scopes']),'input_files':len(hashes),
                        'existing_scientific_workbooks_identical':before==after if before else None,
                        'scientific_workbook_sha256':after,'staging':str(stage)})
    if cohort_binding(REPO)!=identity:raise ValueError('Cohort metadata changed before promotion.')
    for (stage,target),report in zip(prepared,reports):report.update(promote(stage,target))
    result={'generated_at':datetime.now(timezone.utc).isoformat(),'status':'complete','identity':identity,'views':reports,'model_calls':0,'default_results_changed':False}
    if report_path:Path(report_path).write_text(json.dumps(result,indent=2)+'\n')
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--all-active',action='store_true',help='Also refresh existing cancer/nonmalignant latest summaries after the global metadata update.')
    parser.add_argument('--plan-only',action='store_true')
    parser.add_argument('--require-existing-numerics',action='store_true')
    parser.add_argument('--languages',nargs='+',default=['en'])
    parser.add_argument('--report',type=Path)
    args=parser.parse_args()
    if args.plan_only:
        print(json.dumps([{k:str(v) for k,v in plan.items() if k!='view'} for plan in plans(args.all_active)],indent=2));return
    print(json.dumps(build_release(args.all_active,tuple(args.languages),args.require_existing_numerics,args.report),indent=2))


if __name__=='__main__':main()
