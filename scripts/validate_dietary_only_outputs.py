#!/usr/bin/env python3
"""Verify both saved dietary-policy summary modes and immutable source hashes."""
from pathlib import Path
from datetime import datetime
import hashlib,json,sys
from pypdf import PdfReader
from openpyxl import load_workbook
root=Path(sys.argv[1]).resolve() if len(sys.argv)>1 else Path(__file__).resolve().parents[1];report={}
config=json.loads((root/'data/dietary_only_exposures.json').read_text())
sys.path.insert(0,str(root))
from scripts import dietary_only_policy as policy
for mode in ('yes','no'):
 output=root/'data/subexposure_views'/mode
 manifest=json.loads((output/'manifest.json').read_text())
 for rel,digest in manifest['source_sha256'].items():assert hashlib.sha256((root/rel).read_bytes()).hexdigest()==digest,rel
 pdfs=list((output/'Plot').rglob('*.pdf'))
 for path in pdfs:
  reader=PdfReader(path)
  assert len(reader.pages)>0,path
  text='\n'.join(p.extract_text() or '' for p in reader.pages)
  assert 'Include subexposures: '+mode.title() in text,path
 books=list((output/'Plot').glob('*.xlsx'))
 for path in books:
  book=load_workbook(path,read_only=True,data_only=False)
  assert book['Analysis mode']['B2'].value==mode.title(),path
  for sheet in book:
   for row in sheet:
    assert all(cell.data_type!='e' for cell in row),(path,sheet.title)
  book.close()
 total=labeled=0
 for folder in ('Cached_results','subcategory_results'):
  for path in (output/folder).rglob('*.json'):
   packet=json.loads(path.read_text());dietary=policy.is_dietary_only(packet.get('exposure'),root)
   for row in packet.get('studies',[]):
    total+=1
    if dietary:
     assert row.get('exposure_measurement_type')=='dietary_intake',(path,row.get('PMID'))
     assert row.get('exposure_measurement_overridden') is True
     assert isinstance(row.get('exposure_measurement_original_fields'),dict)
     labeled+=1
    if row.get('Quality Score')=='Fair':assert row.get('subexposure_pooling_selected') is not True
 report[mode]={'pdf_mode_labels_verified':len(pdfs),'readable_error_free_workbooks':len(books),'workbook_mode_labels_verified':len(books),'source_files_sha256_verified':len(manifest['source_sha256']),'projected_groups':len(manifest['groups']),'changed_pooling_groups':sum(x['pooling_changed'] for x in manifest['groups']),'parent_child_superset_checks':manifest['parent_child_superset_checks'],'table_record_copies':total,'dietary_only_table_record_copies':labeled}
baseline=json.loads((root/'data/dietary_only_policy/2026-09-05/application_summary.json').read_text())['raw_source_sha256']
for rel,digest in baseline.items():assert hashlib.sha256((root/rel).read_bytes()).hexdigest()==digest,rel
report['raw_source_files_verified_unchanged']=len(baseline)
(root/'data/subexposure_views/output_validation.json').write_text(json.dumps(report,indent=2)+'\n')
(root/'data/dietary_only_policy/2026-09-05/output_validation.json').write_text(json.dumps(report,indent=2)+'\n')
print(json.dumps(report,indent=2))
