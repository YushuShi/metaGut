"""Build minimal initial-screen release indexes; default to an in-memory audit.

Use --write to refresh the two published gzip artifacts. Update the pinned
checksums in study_selection.py and verify all flow counts before publishing.
Full local audit inputs remain ignored and are never copied into these indexes.
"""
import gzip,hashlib,json,re,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
SOURCES=[('cancer_initial_screen.json.gz','data/claude_gemini_screening/all_history_through_2026-08-29/r1_selected_decisions.json'),('nonmalignant_initial_screen.json.gz','data/monthly_updates/nonmalignant_extension_2026-09-10/first_screen.json')]
FIELDS=('pmid','context_id','decision','disease','cancer','exposure','outcome','endpoint')
WRITE='--write' in sys.argv
for filename,relative in SOURCES:
 raw=(ROOT/relative).read_bytes();packet=json.loads(raw);rows=[];values={field:set() for field in FIELDS}
 for row in packet['results']:
  projected={key:row[key] for key in FIELDS if key in row}
  assert str(projected.get('pmid') or projected.get('context_id', '').split('|')[0]).isdigit()
  assert projected['decision'] in ('PASS','FAIL')
  for key,value in projected.items():
   assert isinstance(value,(str,int)) or value is None,(key,type(value))
   if value is not None:
    assert not re.search(r'http[s]?://|@|\n|\r|api[_-]?key|password|credential',str(value),re.I),(key,'disallowed value pattern')
   values[key].add(value)
  rows.append(projected)
 source_sha=hashlib.sha256(raw).hexdigest()
 payload={'schema_version':1,'source_path':relative,'source_sha256':source_sha,'source_row_count':len(rows),'fields':list(FIELDS),'results':rows}
 data=gzip.compress(json.dumps(payload,ensure_ascii=False,separators=(',',':'),sort_keys=True).encode(),mtime=0)
 report={'filename':filename,'rows':len(rows),'fields':FIELDS,'compressed_bytes':len(data),'sha256':hashlib.sha256(data).hexdigest(),'source_sha256':source_sha,'distinct_values':{k:len(v) for k,v in values.items()},'max_field_lengths':{k:max(map(lambda x:len(str(x)),v),default=0) for k,v in values.items()}}
 print(json.dumps(report),flush=True)
 if WRITE:
  destination=ROOT/'data/study_selection'/filename;destination.parent.mkdir(exist_ok=True,parents=True);destination.write_bytes(data)
