"""Prepare metaGut's recovered-track discrepancies for title/abstract-only Astra."""
from pathlib import Path
from collections import defaultdict
import csv, hashlib, json

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT.parent/'screening_status_reports/astra_adjudication_2026-09-07'
def save(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n')
def main():
    source=ROOT/'data/claude_gemini_screening/all_history_through_2026-08-29/r2_input_candidates.json'
    evidence={str(a['pmid']):{k:str(a.get(k) or '') for k in ['pmid','title','abstract']} for a in json.loads(source.read_text())['articles']}
    discrepancies=json.loads((ROOT/'combined/current_discrepancies.json').read_text())
    rows=[];records=[];mapping={}
    for i,d in enumerate(discrepancies,1):
        row={'PMID':d['pmid'],'Exposure':d['exposure'],'Disease':d['disease'],'Estimate pair':d['estimate_pair'],
             'Discrepancy':'; '.join(d['key_differences']),'Title':d['title'],'Context ID':d['context_id'],
             'PubMed URL':d['pubmed_url'],'Endpoint':d['endpoint'],'Manual review results':''}
        for prefix,key in [('ChatGPT','chatgpt'),('Claude+Gemini','claude_gemini')]:
            values=d.get(key) or {}
            for label,field in [('sample size','total_n'),('effect size','effect_size'),('CI lower','ci_lower'),('CI upper','ci_upper'),
                                ('effect type','effect_type'),('p value','p_value'),('comparison','comparison_type'),('stratum','stratum')]:
                row[prefix+' '+label]=values.get(field) if values.get(field) is not None else ''
            row[prefix+' status']=d.get(key+'_status') or ''
            row[prefix+' estimate index']=d.get(key+'_estimate_index')
        rows.append(row)
        rid=f'metaGut-{i:04d}';assignment=['ChatGPT','Claude+Gemini']
        if hashlib.sha256(rid.encode()).digest()[0]%2:assignment.reverse()
        candidates={}
        for key,prefix in zip(('A','B'),assignment):
            candidates[key]={field:row.get(prefix+' '+label,'') for field,label in {'sample_size':'sample size','effect_size':'effect size',
                'ci_lower':'CI lower','ci_upper':'CI upper','effect_type':'effect type','p_value':'p value','status':'status','comparison':'comparison','stratum':'stratum'}.items()}
        mapping[rid]={'source_csv':'metaGut_ChatGPT_ClaudeGemini_discrepancies_2026-09-07.csv','source_row_number':i+1,
                      'row':row,'candidate_assignment':dict(zip(('A','B'),assignment))}
        records.append({'id':rid,'source_evidence':evidence.get(d['pmid'],{'pmid':d['pmid'],'title':d['title'],'abstract':''}),
                        'exposure':d['exposure'],'disease':d['disease'],'endpoint':d['endpoint'],
                        'requested_differences':row['Discrepancy'],'candidates':candidates})
    csv_path=ROOT/'combined/metaGut_ChatGPT_ClaudeGemini_discrepancies_2026-09-07.csv'
    with csv_path.open('w',encoding='utf-8-sig',newline='') as handle:
        writer=csv.DictWriter(handle,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    groups=defaultdict(list)
    for record in records:groups[record['source_evidence']['pmid']].append(record)
    batches=[];batch=[]
    for group in groups.values():
        if batch and len(batch)+len(group)>25:batches.append(batch);batch=[]
        batch.extend(group)
    if batch:batches.append(batch)
    for i,batch in enumerate(batches,1):save(OUT/'inputs/metaGut'/f'batch_{i:03d}.json',{'source_scope':'TITLE_ABSTRACT_ONLY','records':batch})
    save(OUT/'source_maps/metaGut.json',mapping)
    manifest=json.loads((OUT/'input_manifest.json').read_text())
    report={'rows':len(rows),'studies':len(groups),'batches':len(batches),
            'missing_abstract_studies':sorted(p for p in groups if not evidence.get(p,{}).get('abstract'))}
    manifest['repositories']['metaGut']=report
    manifest['sources']['metaGut']={'path':str(source.relative_to(ROOT.parent)),'sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
                                  'comparison_csv':str(csv_path.relative_to(ROOT.parent)),'comparison_sha256':hashlib.sha256(csv_path.read_bytes()).hexdigest()}
    save(OUT/'input_manifest.json',manifest)
    print(json.dumps(report,indent=2))
if __name__=='__main__':main()
