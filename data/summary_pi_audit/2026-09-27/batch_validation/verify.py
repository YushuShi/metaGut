"""Replay the real-figure PDF equivalence check after the release is published."""
from pathlib import Path
import sys,json,time,hashlib
ROOT=Path(__file__).resolve().parents[4];sys.path.insert(0,str(ROOT))
from scripts import build_summary_plots as plots
from scripts.rebuild_summary_translations import read_rows,render
from scripts.shared_pdf_batch import SharedPdfBatch
from matplotlib.figure import Figure
from unittest.mock import patch
import fitz

def no_math(*a,**k):raise AssertionError('No recalculation allowed')
plots.summarize_cache=no_math;plots.meta_analysis.perform_meta_analysis=no_math
plan=json.loads((ROOT/'data/summary_pi_audit/2026-09-27/plan.json').read_text())
specs=[(plan['jobs'][1],ROOT/plan['jobs'][1]['target']),(plan['jobs'][2],ROOT/plan['jobs'][2]['target'])]
sparse=next(j for j in plan['jobs'] if j['scope_key']=='gallstone_disease_cholelithiasis' and j['locale']=='fr' and j['mode']=='yes' and j['name']=='forest-protective')
specs.append((sparse,ROOT/'data/summary_pi_audit/2026-09-27/previews/gallstones-fr.pdf'))
folder=ROOT/'data/summary_pi_audit/2026-09-27/batch_validation';folder.mkdir(parents=True,exist_ok=True)
original=Figure.savefig;batch=SharedPdfBatch(original);target=None

def capture(fig,filename,*args,**kwargs):
 if kwargs.get('format')=='pdf':return batch.add_page(fig,target,*args,**kwargs)
 return original(fig,filename,*args,**kwargs)

start=time.perf_counter();jobs=[]
with patch.object(Figure,'savefig',capture):
 for i,(public,before) in enumerate(specs):
  manifest_path=ROOT/public['manifest_path'];manifest=json.loads(manifest_path.read_text());scope=manifest['scopes'][public['scope_key']]
  rows=read_rows(manifest_path.parent/scope['workbooks']['combined']['filename'])
  job={**public,'manifest':manifest,'scope':scope,'datasets':{'combined':rows}}
  target=folder/f'{i}.pdf'
  assert render(job,target)==public['expected']
  jobs.append((public,before,target))
completed=batch.flush();results=[]
for job,before,after in jobs:
 with fitz.open(before) as a,fitz.open(after) as b:
  pa=a[0].get_pixmap(matrix=fitz.Matrix(1,1));pb=b[0].get_pixmap(matrix=fitz.Matrix(1,1))
  item={'target':job['target'],'locale':job['locale'],'same_page_count':a.page_count==b.page_count==1,'same_page_size':a[0].rect==b[0].rect,'pixel_identical':pa.samples==pb.samples,'same_text':a[0].get_text()==b[0].get_text(),'before_sha256':hashlib.sha256(before.read_bytes()).hexdigest(),'batch_sha256':hashlib.sha256(after.read_bytes()).hexdigest()}
  item.update(before_font_types=sorted({f[2] for f in a.get_page_fonts(0)}),batch_font_types=sorted({f[2] for f in b.get_page_fonts(0)}))
  item['same_font_types']=item['before_font_types']==item['batch_font_types']
  assert all(item[k] for k in ['same_page_count','same_page_size','pixel_identical','same_text','same_font_types']),item
  results.append(item)
report={'wall_seconds':time.perf_counter()-start,'font_type_preserved':'Type3','comparison':results,'helper_sha256':hashlib.sha256((ROOT/'scripts/shared_pdf_batch.py').read_bytes()).hexdigest()}
(folder/'result.json').write_text(json.dumps(report,indent=2)+'\n');print(json.dumps(report,indent=2),flush=True)
