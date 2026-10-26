#!/usr/bin/env python3
"""Add IBD record metadata using saved names; never invoke a language model."""
from pathlib import Path
from collections import Counter,defaultdict
import argparse
import calendar
import datetime
import hashlib
import gzip
import importlib.util
import json
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET

WORK=Path(__file__).resolve().parent
ROOT=Path(os.environ.get('COHORT_WORKSPACE_ROOT',WORK.parent)).resolve()
REPO=ROOT/'metaGut'
RELEASE=REPO/'data/cohort_registry_audit/ibd_latest_cohort_2026-10-25'
def read(path):return json.loads(Path(path).read_text())
def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def write(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix(path.suffix+'.ibd-tmp');temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n');temporary.replace(path)
def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()

def original_dates(fetch=False):
    papers=read(WORK/'ibd_publication_inventory.json');dates={};receipts=[]
    for offset in range(0,len(papers),100):
        pmids=sorted(papers)[offset:offset+100];cache=WORK/'ibd_pubmed_dates'/f'batch_{offset:04}.xml'
        if not cache.exists() and fetch:
            import requests
            response=requests.get('https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi',params={'db':'pubmed','id':','.join(pmids),'retmode':'xml','tool':'IBDCohortDateAudit'},timeout=90)
            response.raise_for_status();ET.fromstring(response.content);cache.parent.mkdir(exist_ok=True);cache.write_bytes(response.content)
        if not cache.exists():continue
        durable=RELEASE/'ibd_pubmed_dates'/cache.name;durable.parent.mkdir(parents=True,exist_ok=True)
        if cache.resolve()!=durable.resolve():shutil.copyfile(cache,durable)
        xml=ET.fromstring(cache.read_bytes());resolved=[]
        for article in xml.findall('PubmedArticle'):
            pmid=article.findtext('./MedlineCitation/PMID')
            if pmid not in papers:continue
            node=article.find('./MedlineCitation/Article/Journal/JournalIssue/PubDate')
            if node is None:continue
            raw={key:node.findtext(key) for key in ['Year','Month','Day','MedlineDate']}
            year=raw['Year'] or (re.search(r'\b(?:19|20)\d{2}\b',raw['MedlineDate'] or '') or [None])[0]
            month=raw['Month'];day=raw['Day']
            if month and not month.isdigit():month=str(next((n for n in range(1,13) if month[:3].casefold()==calendar.month_abbr[n].casefold()),''))
            if not year:continue
            date=year+(f'-{int(month):02}' if month else '')+(f'-{int(day):02}' if day and month else '')
            dates[pmid]={'publication_date':date,'publication_date_precision':{4:'year',7:'month',10:'day'}[len(date)],'publication_date_raw':raw,'publication_date_source':str(durable.relative_to(REPO))}
            resolved.append(pmid)
        receipts.append({'work_cache':str(cache.relative_to(ROOT)),'release_file':str(durable.relative_to(REPO)),'sha256':sha(cache),'requested_pmids':pmids,'resolved_pmids':resolved})
    write(WORK/'ibd_pubmed_date_receipts.json',{'at':now(),'receipts':receipts,'resolved':len(dates),'unresolved_pmids':sorted(set(papers)-set(dates)),'model_calls':0})
    return dates

def publish(fetch=False):
    scope=read(WORK/'ibd_actual_pooling_scope.json');assessment=read(WORK/'ibd_initial_assessment.json')
    assert scope['minimum_pooled_estimates']==2 and not scope['pmids_with_multirow_estimate_witness'] and not scope['errors']
    for relative,expected in scope['source_files'].items():assert sha(REPO/relative)==expected,relative
    for relative,expected in scope['eligibility_policy_sha256'].items():assert sha(REPO/relative)==expected,relative
    dates=original_dates(fetch);proposal=read(WORK/'ibd_existing_record_metadata_proposal.json');papers=read(WORK/'ibd_publication_inventory.json')
    sys.path.insert(0,str(REPO));import cohort_identity as helper
    registry_path=REPO/'data/cohort_registry.json';sidecar_path=REPO/'data/cohort_record_metadata.json'
    for path,name in [(registry_path,'ibd_baseline_registry.json'),(sidecar_path,'ibd_baseline_record_metadata.json')]:
        if not (WORK/name).exists():
            compressed=RELEASE/'baselines'/(name+'.gz')
            if compressed.exists():(WORK/name).write_bytes(gzip.decompress(compressed.read_bytes()))
            else:shutil.copyfile(path,WORK/name)
    baseline_registry=read(WORK/'ibd_baseline_registry.json');baseline_sidecar=read(WORK/'ibd_baseline_record_metadata.json')
    registry=read(registry_path);sidecar=read(sidecar_path)
    assert not (set(papers)&set(baseline_registry['records'])) and not (set(proposal)&set(baseline_sidecar['records']))
    alias_owners=defaultdict(set);rowmaps=defaultdict(dict);paper_names=defaultdict(dict);supplements=[]
    for key,entry in proposal.items():
        pmid=entry['pmid'];reference=entry['source_records'][0];payload=read(REPO/reference['cache_path']);row=payload['studies'][reference['row_index']]
        assert helper.record_metadata_key(row)==key
        # NHS is explicitly saved beside NHSII/HPFS, which disambiguates it
        # from the unrelated UK National Health Service abbreviation.
        text=' '.join(str(row.get(field) or '') for field in ['Population','Design'])
        if re.search(r'\bNHS\b',text) and re.search(r'\b(?:NHSII|HPFS)\b',text) and not any(n['canonical_name']=="Nurses' Health Study" for n in entry['cohort_names']):
            name={'name':'NHS','canonical_name':"Nurses' Health Study",'cohort_id':'nurses_health_study','round':None,
                  'evidence':'NHS','source':reference['cache_path'],'field':'Design','evidence_context':text}
            entry['cohort_names'].append(name);supplements.append({'record_id':key,'pmid':pmid,'name':name})
        for name in entry['cohort_names']:paper_names[pmid][name['canonical_name']]=name
        for field in ['Effect ID','effect_record_id','Screening Record ID','record_id','context_id']:
            value=row.get(field)
            if value:
                identity=str(value);alias=identity if identity.startswith('id:') else 'id:'+identity
                alias_owners[alias].add(key)
                if field in ['Effect ID','effect_record_id']:rowmaps[pmid][identity]=entry['cohort_names']
        date=dates.get(pmid,{'publication_date':entry['publication_date'],'publication_date_precision':entry['publication_date_precision'],
                              'publication_date_raw':{'saved_Year':row.get('Year')},'publication_date_source':reference['cache_path']+'#Year'})
        status='identified' if entry['cohort_names'] else 'not_screened_not_pooled'
        entry.update(date);entry.update(record_id=key,study_names=[name['canonical_name'] for name in entry['cohort_names']],status=status,
            date_verified_from_original_pubmed=pmid in dates,
            provenance='saved_population_or_extraction_evidence' if entry['cohort_names'] else 'not_screened_not_pooled',
            cohort_identity_status=status,cohort_evidence=[{'text':n.get('evidence'),'source':n.get('source'),'field':n.get('field')} for n in entry['cohort_names']],
            actual_pooled_publication_anywhere=False,strict_actual_pooled_record=False,
            actual_eligible_publication_including_standalone=pmid in scope['pmids'],standalone_only_publication=pmid in scope['pmids'],
            actual_engine_eligible_record=any(key in context['record_ids'] for context in scope['contexts']),
            original_saved_publication_date=papers[pmid].get('saved_pubdate'),paper_screening_call_id=None,model=None,reasoning_effort=None)
        if key in sidecar['records']:
            previous=sidecar['records'][key];history=list(previous.get('metadata_history',[]))
            old={name:value for name,value in previous.items() if name!='metadata_history'}
            if old!=entry:history.append(old)
            if history:entry['metadata_history']=history
        sidecar['records'][key]=entry
    for pmid,paper in papers.items():
        names=list(paper_names[pmid].values());record={'status':'identified' if names else 'not_screened_not_pooled','cohort_names':names,
            'provenance':'saved_population_or_extraction_evidence' if names else 'not_screened_not_pooled',
            'row_cohort_names':rowmaps[pmid],'title':paper['title'],'abstract_available':paper['abstract_available'],
            'original_saved_publication_date':paper.get('saved_pubdate'),'metadata_campaign':'ibd_extension_2026-10-24',
            'actual_pooled_anywhere':False,'actual_pooled_repositories':[],'actual_eligible_including_standalone':pmid in scope['pmids'],
            'standalone_only_anywhere':pmid in scope['pmids'],'model':None,'additional_model_cost_usd':'0'}
        fallback=proposal[paper['record_keys'][0]]
        for field in ['publication_date','publication_date_precision','publication_date_raw','publication_date_source']:record[field]=dates.get(pmid,fallback).get(field)
        if pmid in registry['records']:
            previous=registry['records'][pmid];history=list(previous.get('metadata_history',[]))
            old={name:value for name,value in previous.items() if name!='metadata_history'}
            if old!=record:history.append(old)
            if history:record['metadata_history']=history
        registry['records'][pmid]=record
    for alias,owners in alias_owners.items():
        if len(owners)==1:
            owner=next(iter(owners));old=sidecar.setdefault('record_aliases',{}).get(alias)
            assert old is None or old==owner,('Existing alias collision',alias)
            sidecar['record_aliases'][alias]=owner
        else:
            assert alias not in baseline_sidecar.get('record_aliases',{}),('Existing ambiguous alias',alias)
            sidecar.get('record_aliases',{}).pop(alias,None)
    sidecar['ambiguous_record_aliases']=sorted(set(sidecar.get('ambiguous_record_aliases',[]))|{alias for alias,owners in alias_owners.items() if len(owners)>1})
    for relative,expected in scope['source_files'].items():
        path=REPO/relative;rows=read(path).get('studies',[])
        sidecar['source_files'][relative]={'sha256':expected,'bytes':path.stat().st_size,'study_rows':len(rows)}
    stamp=now();update={'campaign':'ibd_extension_2026-10-24','at':stamp,'active_view':scope['view_path'],'publications_added':120,'records_added':302,'additional_model_calls':0,'additional_model_cost_usd':'0','strict_actual_pooled_publications':0}
    if not registry.get('ibd_metadata_update'):
        registry['prior_deferred_campaigns']=registry.get('deferred_campaigns',[])
        registry['deferred_campaigns']=[item for item in registry.get('deferred_campaigns',[]) if item.get('campaign')!='ibd_extension_2026-10-24']
    registry.update(generated_at=stamp,ibd_metadata_update=update)
    sidecar.update(generated_at=stamp,ibd_metadata_update=update)
    sidecar['coverage']={'active_source_row_occurrences':sum(x['study_rows'] for x in sidecar['source_files'].values()),
        'active_record_keys':len(sidecar['records']),'saved_records_including_history':len(sidecar['records']),
        'status_counts':dict(Counter(x['status'] for x in sidecar['records'].values()))}
    assert all(registry['records'][key]==value for key,value in baseline_registry['records'].items())
    assert all(sidecar['records'][key]==value for key,value in baseline_sidecar['records'].items())
    assert all(sha(REPO/path)==value['sha256'] for path,value in baseline_sidecar['source_files'].items())
    write(registry_path,registry);sidecar['registry_sha256']=sha(registry_path)
    errors=[];checked=0
    for key,entry in proposal.items():
        for reference in entry['source_records']:
            row=read(REPO/reference['cache_path'])['studies'][reference['row_index']];checked+=1
            assert helper.record_metadata_key(row)==key and helper._pmid(row)==entry['pmid']
            values,_=helper._cohort_values(row,registry['records'][entry['pmid']])
            if helper._cohorts(values)!=helper._cohorts(entry['cohort_names']):errors.append(key)
    assert not errors,errors
    assert all(sha(REPO/path)==expected for path,expected in scope['source_files'].items())
    sidecar.setdefault('prior_metadata_verification',baseline_sidecar.get('verification'))
    sidecar['verification']={'at':now(),'source_row_occurrences_checked':baseline_sidecar.get('verification',{}).get('source_row_occurrences_checked',0)+checked,
        'source_cache_hashes_unchanged':True,'missing_or_mismatched_records':0,'errors':[],
        'IBD_record_keys_checked':len(proposal),'IBD_source_row_occurrences_checked':checked,
        'strict_actual_IBD_pooled_publications':0,'validation_note':'Original records and source hashes are preserved exactly; every new IBD row reference, stable ID, PMID and exact-record cohort mapping was checked.'}
    write(sidecar_path,sidecar)
    report={'at':now(),'status':'passed','existing_publications_preserved_exactly':len(baseline_registry['records']),
        'existing_records_preserved_exactly':len(baseline_sidecar['records']),'publications_added':len(papers),'records_added':len(proposal),
        'publication_records_total':len(registry['records']),'record_metadata_total':len(sidecar['records']),
        'IBD_source_row_occurrences_verified':checked,'IBD_source_files_unchanged':len(scope['source_files']),
        'saved_name_records':sum(bool(x['cohort_names']) for x in proposal.values()),'saved_name_publications':sum(bool(names) for names in paper_names.values()),
        'explicit_NHS_supplements':supplements,'date_precision':dict(Counter(x['publication_date_precision'] for x in proposal.values())),
        'original_pubmed_dates_resolved':len(dates),'strict_actual_pooled_publications':0,'model_calls':0,'model_cost_usd':'0',
        'registry_sha256':sha(registry_path),'record_metadata_sha256':sha(sidecar_path),'helper_sha256':sha(REPO/'cohort_identity.py'),
        'new_record_alias_collisions':0,'new_ambiguous_aliases_omitted':sum(len(owners)>1 for owners in alias_owners.values()),'record_mapping_errors':errors,
        'date_verified_from_original_pubmed_records':sum(x['date_verified_from_original_pubmed'] for x in proposal.values())}
    write(WORK/'ibd_metadata_publication_verification.json',report);write(WORK/'ibd_final_record_metadata.json',proposal)
    print(json.dumps({key:value for key,value in report.items() if key!='explicit_NHS_supplements'},indent=2))

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--fetch-dates',action='store_true');parser.add_argument('--dates-only',action='store_true');args=parser.parse_args()
    if args.dates_only:original_dates(args.fetch_dates)
    else:publish(args.fetch_dates)
