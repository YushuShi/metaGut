#!/usr/bin/env python3
"""Read-only native pooling and existing cohort/date audit of the active IBD view."""
from pathlib import Path
from collections import Counter,defaultdict
from contextlib import redirect_stdout
import datetime
import hashlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import warnings

WORK=Path(__file__).resolve().parent
ROOT=Path(os.environ.get('COHORT_WORKSPACE_ROOT',WORK.parent)).resolve()
REPO=ROOT/'metaGut'
OLD_WORK=ROOT/'cohort_latest_2026-10-25'
def read(path):return json.loads(Path(path).read_text())
def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def write(path,value):Path(path).write_text(json.dumps(value,ensure_ascii=False,indent=2,default=str)+'\n')
def no_network(*args,**kwargs):raise RuntimeError('Network disabled in read-only IBD cohort audit')

def main():
    campaign=REPO/'combined/ibd_extension_2026-10-24'
    pointer=read(campaign/'active_policy_view.json');view=campaign/pointer['view_path'];policy=read(view/'policy_manifest.json')
    assert sha(view/'policy_manifest.json')==pointer['manifest_sha256'] and policy['publication_status']=='complete'
    protected={p:sha(REPO/p) for p in ['cohort_identity.py','analysis_settings_backend.py','meta_analysis.py','scripts/build_summary_plots.py','data/cohort_registry.json','data/cohort_record_metadata.json']}
    registry=read(REPO/'data/cohort_registry.json')['records'];sidecar=read(REPO/'data/cohort_record_metadata.json')['records']
    globalsaved=read(OLD_WORK/'pooled_publications.json') if (OLD_WORK/'pooled_publications.json').exists() else {}
    prior_code=OLD_WORK/'cohort_backfill.py'
    if not prior_code.exists():prior_code=REPO/'data/cohort_registry_audit/cohort_backfill.py'
    spec=importlib.util.spec_from_file_location('previous_cohort_backfill',prior_code)
    backfill=importlib.util.module_from_spec(spec);spec.loader.exec_module(backfill)
    sys.path.insert(0,str(REPO));import cohort_identity as helper
    source_sha={};rows_by_id={};source_refs=defaultdict(list);row_occurrences=Counter();papers=defaultdict(list)
    candidates=[]
    for mode in ['yes','no']:
        cache=view/'subexposure_views'/mode/'Cached_results'
        for path in sorted(cache.glob('*/*.json')):
            relative=str(path.relative_to(REPO));expected=policy['files'].get(str(path.relative_to(view)))
            assert expected and sha(path)==expected,relative
            source_sha[relative]=expected;payload=read(path)
            for index,row in enumerate(payload.get('studies',[])):
                key=helper.record_metadata_key(row);pmid=helper._pmid(row);rows_by_id.setdefault(key,row);papers[pmid].append(key)
                source_refs[key].append({'cache_path':relative,'row_index':index,'mode':mode})
                row_occurrences[mode]+=1
            if path.name.endswith(('_true_all.json','_true_core.json')):
                disease=payload.get('cancer') or payload.get('disease');exposure=payload.get('exposure') or path.parent.name
                candidates.append((mode,path,disease,exposure))
    pubmed={str(a['pmid']):a for a in read(REPO/'data/monthly_updates/ibd_extension_2026-10-24/candidates.json')['articles'] if str(a['pmid']) in papers}
    metadata={};rowmetadata={};name_origins=Counter();paper_names=defaultdict(dict);status=Counter()
    for key,row in rows_by_id.items():
        pmid=helper._pmid(row);source=source_refs[key][0]['cache_path'];existing=registry.get(pmid,{})
        saved=backfill.names_from(row,source)+backfill.saved_text_names(row,source)
        paid_path=OLD_WORK/'answers'/f'{pmid}.json';paid=read(paid_path) if paid_path.exists() else {}
        if saved:names=[backfill.canonical_cohort(n) for n in saved];origin='saved_row_name_or_extraction_evidence';assessment='identified'
        elif key in sidecar:
            names=sidecar[key].get('cohort_names',[]);origin='existing_record_metadata';assessment=sidecar[key].get('status')
        elif existing:
            values,origin=helper._cohort_values(row,existing);names=values if isinstance(values,list) else [];origin='existing_publication_registry';assessment=existing.get('status')
        elif paid:
            names=[backfill.canonical_cohort(n) for n in paid.get('cohort_names',[])];origin='previous_valid_paid_answer';assessment=paid.get('status')
        else:names=[];origin='not_screened_not_pooled';assessment='not_screened_not_pooled'
        previous=globalsaved.get(pmid,{})
        verified=existing if existing.get('publication_date_raw') else previous if previous.get('publication_date_raw') else {}
        date=verified.get('publication_date') or str(row.get('Year') or '').strip() or None
        precision=verified.get('publication_date_precision') or ('year' if date and len(date)==4 else 'unverified_saved_date' if date else 'unknown')
        rowmetadata[key]={'pmid':pmid,'cohort_names':names,'status':assessment,'provenance':origin,'publication_date':date,'publication_date_precision':precision,'date_verified_from_original_pubmed':bool(verified),'source_records':source_refs[key]}
        name_origins[origin]+=1;status[assessment]+=1
        for name in names:paper_names[pmid][name.get('canonical_name') or name.get('name')]=name
    for pmid,ids in papers.items():
        article=pubmed.get(pmid,{});paid_path=OLD_WORK/'answers'/f'{pmid}.json';paid=read(paid_path) if paid_path.exists() else {}
        metadata[pmid]={'title':article.get('title') or rows_by_id[ids[0]].get('Title'),'abstract_available':bool(article.get('abstract')),
                        'existing_metaGut_registry':pmid in registry,'previous_valid_luna_answer':bool(paid),
                        'previous_answer_model':paid.get('model'),'previous_answer_reasoning':paid.get('reasoning_effort'),
                        'cohort_names':list(paper_names[pmid].values()),'record_keys':sorted(set(ids)),
                        'saved_pubdate':article.get('published_date'),'saved_pubdate_precision_verified':False}
    # Native scientific calls only: title/abstract services and all network are disabled.
    socket.socket.connect=no_network;socket.create_connection=no_network
    import analysis_settings_backend as backend
    import meta_analysis
    from scripts import build_summary_plots as summary
    backend._forest_plots=lambda *a,**k:{};backend._diagnostic_plots=lambda *a,**k:{}
    original=meta_analysis.capture_pooling_rows;capture=[]
    def captured(frame):capture.append(frame.to_dict(orient='records'));return original(frame)
    meta_analysis.capture_pooling_rows=captured;contexts=[];errors=[];witnesses=defaultdict(list);eligible=set();strict=set();attempts=0
    warnings.filterwarnings('ignore')
    for mode,path,disease,exposure in candidates:
        for dietary in [False,True]:
            attempts+=1;capture.clear()
            try:
                with redirect_stdout(io.StringIO()):result=summary.summarize_cache(path,disease,exposure,dietary,keep_latest_cohort=False)
                if not result:continue
                rows=capture[-1] if capture else [];pmids=sorted({helper._pmid(row) for row in rows}-{''})
                assert len(rows)==result['number studies']
                item={'cache_path':str(path.relative_to(REPO)),'mode':mode,'disease':disease,'exposure':exposure,
                      'measurement':'dietary' if dietary else 'combined','keep_latest_cohort':False,'pooled_n':len(rows),
                      'pmids':pmids,'record_ids':[helper.record_metadata_key(row) for row in rows],'summary':result,'pooling_rows':rows}
                contexts.append(item);eligible.update(pmids)
                if len(rows)>=2:strict.update(pmids)
                for pmid in pmids:witnesses[pmid].append({k:v for k,v in item.items() if k not in ['pooling_rows','summary']})
            except Exception as error:errors.append({'cache_path':str(path.relative_to(REPO)),'dietary':dietary,'type':type(error).__name__,'error':str(error)})
    loaded={}
    for module in list(sys.modules.values()):
        file=getattr(module,'__file__',None)
        if file and Path(file).is_file() and Path(file).is_relative_to(REPO):loaded[str(Path(file).relative_to(REPO))]=sha(file)
    assert all(sha(REPO/path)==expected for path,expected in protected.items())
    assert all(sha(REPO/path)==expected for path,expected in source_sha.items())
    missing=[pmid for pmid in sorted(strict) if not metadata[pmid]['cohort_names'] and not metadata[pmid]['existing_metaGut_registry'] and not metadata[pmid]['previous_valid_luna_answer']]
    scope={'schema_version':1,'repository':'metaGut','campaign':'ibd_extension_2026-10-24','view_path':str(view.relative_to(REPO)),
           'policy':'actual_native_final_pooling_with_latest_off; n>=2 required for paid screening','minimum_pooled_estimates':2,
           'pmids':sorted(eligible),'pmids_with_multirow_estimate_witness':sorted(strict),'singleton_only_pmids':sorted(eligible-strict),
           'witnesses':dict(witnesses),'contexts':contexts,'attempted_query_contexts':attempts,'errors':errors,
           'source_files':source_sha,'eligibility_policy_sha256':loaded,'active_pointer_sha256':sha(campaign/'active_policy_view.json'),
           'policy_manifest_sha256':pointer['manifest_sha256'],'source_and_existing_metadata_hashes_unchanged':True,'new_model_calls':0}
    write(WORK/'ibd_actual_pooling_scope.json',scope);write(WORK/'ibd_existing_record_metadata_proposal.json',rowmetadata)
    write(WORK/'ibd_publication_inventory.json',metadata)
    report={'at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'status':'passed' if not errors else 'native_errors',
            'active_view':str(view.relative_to(REPO)),'helper_and_registry_unchanged_from_existing_release':True,
            'existing_file_sha256':protected,'saved_source_files':len(source_sha),'source_row_occurrences_by_mode':dict(row_occurrences),
            'unique_record_keys':len(rows_by_id),'unique_publications':len(papers),'record_name_provenance':dict(name_origins),
            'record_status_counts':dict(status),'records_with_names':sum(bool(x['cohort_names']) for x in rowmetadata.values()),
            'papers_with_names':sum(bool(x['cohort_names']) for x in metadata.values()),
            'papers_reusing_existing_registry':sum(x['existing_metaGut_registry'] for x in metadata.values()),
            'papers_with_previous_paid_answer':sum(x['previous_valid_luna_answer'] for x in metadata.values()),
            'papers_with_abstract':sum(x['abstract_available'] for x in metadata.values()),
            'records_with_original_pubmed_verified_date':sum(x['date_verified_from_original_pubmed'] for x in rowmetadata.values()),
            'record_date_precision':dict(Counter(x['publication_date_precision'] for x in rowmetadata.values())),
            'native_attempted_contexts':attempts,'native_successful_contexts':len(contexts),'native_multirow_contexts':sum(x['pooled_n']>=2 for x in contexts),
            'native_eligible_publications_including_singletons':len(eligible),'strict_actual_pooled_publications':len(strict),
            'strict_pooled_missing_name_assessment_pmids':missing,'native_errors':errors,
            'additional_model_calls':0,'additional_model_cost_usd':'0','registry_or_helper_or_record_metadata_written':False}
    write(WORK/'ibd_initial_assessment.json',report);print(json.dumps(report,ensure_ascii=False,indent=2))

if __name__=='__main__':main()
