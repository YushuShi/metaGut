"""Replay and artifact checks for the 2026-09-30 metaGut trend-CI correction."""
from __future__ import annotations
import gzip, json, math, sys, zipfile
from pathlib import Path
from openpyxl import load_workbook
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts.refresh_metagut_trend_2026_09_30 import AUDIT, cache_paths, plan, pooled_indices, sha, encode
from scripts import p_value_guard as guard
from scripts import build_summary_plots as plots

def equal(a,b):
 if isinstance(a,(int,float)) and isinstance(b,(int,float)) and not isinstance(a,bool) and not isinstance(b,bool):
  return math.isclose(a,b,rel_tol=1e-10,abs_tol=1e-12)
 return a==b

def main():
 report=json.loads((AUDIT/'refresh.json').read_text())
 remaining=plan()
 if remaining:raise RuntimeError(f'{len(remaining)} served result files still have guard-proven intervals')
 copies=0;source_receipts=0
 for rec in report['changes']:
  path=ROOT/rec['path'];after_raw=path.read_bytes()
  assert sha(after_raw)==rec['after_sha256'],rec['path']
  before=json.loads(gzip.decompress((ROOT/rec['preimage']).read_bytes()))
  after=json.loads(after_raw)
  assert len(before['studies'])==len(after['studies'])
  ids=set(rec['changed_study_indices'])
  for i,(old,new) in enumerate(zip(before['studies'],after['studies'])):
   if i not in ids:
    assert old==new,(rec['path'],i,'unaffected row changed')
    continue
   copies+=1
   assert old.get('PMID')==new.get('PMID') and equal(old.get('Effect Size'),new.get('Effect Size'))
   assert old.get('Lower CI') is not None and old.get('Upper CI') is not None
   assert new.get('Lower CI') is None and new.get('Upper CI') is None
   receipt=new['p_value_ci_retraction']
   assert receipt['version']==guard.VERSION and receipt['source_evidence']
   assert receipt['removed']['Lower CI']==old['Lower CI']
   assert receipt['removed']['Upper CI']==old['Upper CI']
   for name in ('combined_source_extraction','nonpoolable_source_extraction','extraction_supporting_text','extraction_evidence'):
    if name in old:
     assert old[name]==new[name],(rec['path'],i,name)
     source_receipts+=1
  assert len(pooled_indices(before['studies']))==rec['pool_rows_before']
  assert len(pooled_indices(after['studies']))==rec['pool_rows_after']
  for key in ('plot_url','funnel_plot_url','baujat_plot_url'):
   url=after.get(key)
   if url:
    assert (ROOT/url.split('?',1)[0]).exists(),(rec['path'],key,url)
 assert copies==report['changed_row_copies']
 protected=0
 for path in cache_paths():
  data=json.loads(path.read_text())
  for row in data.get('studies') or []:
   if str(row.get('PMID'))=='8423627' and equal(row.get('Effect Size'),.4):
    assert equal(row.get('Lower CI'),.17) and equal(row.get('Upper CI'),.96),path
    assert not row.get('p_value_ci_retraction'),path
    protected+=1
 assert protected>=16,protected
 payload=json.loads((AUDIT/'summary_payload.json').read_text())
 workbook_count=0
 for item in payload['workbooks']:
  path=Path(item['outputPath'])
  wb=load_workbook(path,read_only=True,data_only=True);sheet=wb.active
  rows=list(sheet.iter_rows(values_only=True));wb.close()
  assert list(rows[0])==item['columns'],path
  nonempty=[r for r in rows[1:] if r[0] is not None]
  assert len(nonempty)==len(item['rows']),(path,len(nonempty),len(item['rows']))
  for row,expected in zip(nonempty,item['rows']):
   for value,col in zip(row,item['columns']):
    assert equal(value,expected.get(col)),(path,col,value,expected.get(col))
  workbook_count+=1
 package=json.loads((AUDIT/'workbook_package_preservation.json').read_text())
 for record in package:
  before=gzip.decompress((ROOT/next(x['source_before']['preimage'] for x in payload['workbooks'] if str(Path(x['outputPath']).relative_to(ROOT))==record['path'])).read_bytes())
  with zipfile.ZipFile(__import__('io').BytesIO(before)) as old,zipfile.ZipFile(ROOT/record['path']) as final:
   assert old.namelist()==final.namelist(),record['path']
   for name in old.namelist():
    if name!='xl/worksheets/sheet1.xml':assert old.read(name)==final.read(name),(record['path'],name)
 assert len(package)==workbook_count
 figure_audit=json.loads((AUDIT/'summary_figure_audit.json').read_text())
 for record in figure_audit:
  for relative,digest in record['after'].items():
   assert sha((ROOT/relative).read_bytes())==digest,relative
 for scope in payload['scopes']:
  root=ROOT/scope['plot_root'];manifest=json.loads((root/'summary_manifest.json').read_text())
  entry=manifest['scopes'][scope['scope_key']]
  for dataset in scope['changed_datasets']:
   workbook=entry['workbooks'][dataset]
   assert workbook['exposure_count']==len(scope['datasets'][dataset])
   assert (root/workbook['filename']).exists()
  for item in entry['plots'].values():
   if item.get('available'):
    assert item['locales'],(root,item)
    for locale,filename in item['locales'].items():assert (root/filename).exists(),(root,filename)
 metadata=json.loads((AUDIT/'manifest_review_refresh.json').read_text())
 assert set(metadata['review_ids'])=={'metaGut-1338','metaGut-2319'}
 for record in metadata['files']:assert sha((ROOT/record['path']).read_bytes())==record['after_sha256']
 verification={'version':guard.VERSION,'replay_remaining_files':0,'changed_result_files':len(report['changes']),
    'retracted_row_copies':copies,'preserved_source_fields':source_receipts,
    'directly_reported_pmid8423627_stomach_ci_copies_preserved':protected,
    'plot_urls_verified':True,'workbooks_verified':workbook_count,
    'original_workbook_package_parts_preserved':True,
    'summary_figure_jobs_verified':len(figure_audit),'review_manifest_files_verified':len(metadata['files'])}
 (AUDIT/'validation.json').write_bytes(encode(verification))
 print(verification)
if __name__=='__main__':main()
