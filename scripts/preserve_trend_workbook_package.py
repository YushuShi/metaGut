"""Preserve original workbook styling/native features around artifact-authored values.

The artifact-tool import/export may normalize unrelated styles and omit an
existing worksheet auto-filter. Only its verified main-sheet typed values are
transferred into the original OOXML package; all other original parts are kept.
"""
import copy,gzip,io,json,re,sys,zipfile
from pathlib import Path
from xml.etree import ElementTree as ET
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from scripts.refresh_trend_ci_results import AUDIT,write,digest
NS='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
TAG='{'+NS+'}'
ET.register_namespace('',NS)

def main():
 data=json.loads((AUDIT/'summary_payload.json').read_text());audit=[]
 for item in data['workbooks']:
  target=Path(item['outputPath']);authored=target.read_bytes();original=gzip.decompress((ROOT/item['source_before']['preimage']).read_bytes())
  with zipfile.ZipFile(io.BytesIO(original)) as old,zipfile.ZipFile(io.BytesIO(authored)) as generated:
   source=ET.fromstring(old.read('xl/worksheets/sheet1.xml'))
   fresh=ET.fromstring(generated.read('xl/worksheets/sheet1.xml'))
   strings=[]
   if 'xl/sharedStrings.xml' in generated.namelist():
    strings=[''.join(node.itertext()) for node in ET.fromstring(generated.read('xl/sharedStrings.xml')).findall(TAG+'si')]
   olddata=source.find(TAG+'sheetData');freshdata=fresh.find(TAG+'sheetData')
   oldrows={int(row.get('r')):row for row in olddata}
   freshcells={cell.get('r'):cell for row in freshdata for cell in row}
   changed=0
   for row_number in range(1,max(item['previousRows']+1,len(item['rows'])+1)+1):
    row=oldrows.get(row_number)
    if row is None:raise RuntimeError('Unexpected new sheet row; targeted replacement must not alter workbook layout')
    cells={cell.get('r'):cell for cell in row}
    for column in range(len(item['columns'])):
     address=chr(65+column)+str(row_number);cell=cells.get(address);new=freshcells.get(address)
     # Main table uses static computed statistics; preserve any unrelated formulas.
     if cell is not None and cell.find(TAG+'f') is not None:raise RuntimeError('Unexpected formula in summary output '+address)
     if cell is None:
      if new is None:continue
      cell=ET.SubElement(row,TAG+'c',{'r':address})
     previous=ET.tostring(cell)
     for child in list(cell):
      if child.tag in {TAG+'v',TAG+'is',TAG+'f'}:cell.remove(child)
     cell.attrib.pop('t',None)
     if new is not None:
      typ=new.get('t')
      if typ=='s':
       value=new.find(TAG+'v');string=strings[int(value.text)] if value is not None else ''
       cell.set('t','inlineStr');inline=ET.SubElement(cell,TAG+'is');text=ET.SubElement(inline,TAG+'t');text.text=string
      else:
       if typ:cell.set('t',typ)
       for child in new:
        if child.tag in {TAG+'v',TAG+'is',TAG+'f'}:cell.append(copy.deepcopy(child))
     if ET.tostring(cell)!=previous:changed+=1
   buf=io.BytesIO()
   with zipfile.ZipFile(buf,'w') as out:
    for info in old.infolist():out.writestr(info,ET.tostring(source,encoding='utf-8',xml_declaration=True) if info.filename=='xl/worksheets/sheet1.xml' else old.read(info.filename))
   target.write_bytes(buf.getvalue())
   audit.append({'path':str(target.relative_to(ROOT)),'artifact_authored_sha256':digest(authored),'preserved_export_sha256':digest(buf.getvalue()),'original_sha256':digest(original),'changed_cell_xml':changed,'unchanged_original_package_parts':len(old.infolist())-1})
 write(AUDIT/'workbook_package_preservation.json',audit)
 print('Preserved original workbook styles and filters:',len(audit))
if __name__=='__main__':main()
