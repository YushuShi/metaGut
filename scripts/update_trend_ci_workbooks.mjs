import fs from 'node:fs/promises';
import path from 'node:path';
import {FileBlob, SpreadsheetFile} from '@oai/artifact-tool';
const [input] = process.argv.slice(2);
const verifyOnly = process.argv.includes('--verify-saved');
const previewOnly = process.argv.includes('--preview-only') || verifyOnly;
const payload = JSON.parse(await fs.readFile(input, 'utf8'));
const evidence = path.dirname(input);
const previews = path.join(evidence, verifyOnly ? 'workbooks_final' : previewOnly ? 'workbooks_before' : 'workbooks_after');
await fs.mkdir(previews, {recursive:true});
const checks=[];
for (const item of payload.workbooks) {
  const workbook = await SpreadsheetFile.importXlsx(await FileBlob.load(item.outputPath));
  const sheet = workbook.worksheets.getItemAt(0);
  const values = [item.columns,...item.rows.map(row=>item.columns.map(column=>row[column] ?? null))];
  const positions = previewOnly && !verifyOnly ? item.changed_rows_before : item.changed_rows_after;
  const ranges = [];
  for(const row of positions) {
    const start=Math.max(1,row-1), end=Math.min((previewOnly ? item.previousRows : item.rows.length)+1,row+1);
    if(!ranges.some(r=>row>=r.start && row<=r.end)) ranges.push({start,end});
  }
  if(!ranges.length) ranges.push({start:1,end:Math.min(8,values.length)});
  if(!previewOnly) {
    if(item.previousRows>item.rows.length) sheet.getRangeByIndexes(values.length,0,item.previousRows-item.rows.length,item.columns.length).clear({applyTo:'contents'});
    sheet.getRangeByIndexes(0,0,values.length,item.columns.length).values=values;
    workbook.recalculate();
    const actual=sheet.getRangeByIndexes(0,0,values.length,item.columns.length).values;
    for(let r=0;r<values.length;r++) for(let c=0;c<item.columns.length;c++) {
      const found=actual[r]?.[c] ?? null;
      if(found!==values[r][c]) throw new Error(`Value mismatch ${item.outputPath} row ${r+1} column ${c+1}`);
    }
    const errors=await workbook.inspect({kind:'match',searchTerm:'#REF!|#DIV/0!|#VALUE!|#NAME\\?|#N/A|#NUM!|#NULL!|#SPILL!|#CALC!',options:{useRegex:true,maxResults:50},maxChars:1500});
    const inspect=await workbook.inspect({kind:'table',range:`'${sheet.name}'!A${ranges[0].start}:K${ranges[0].end}`,include:'values,formulas',tableMaxRows:5,tableMaxCols:11,maxChars:3000});
    checks.push({path:item.outputPath,exact_payload_cells:values.length*item.columns.length,rows:item.rows.length,changed_exposures:item.changed_exposures,error_scan:errors.ndjson,inspect:inspect.ndjson});
  }
  for(const {start,end} of ranges) {
    const range=`A${start}:K${end}`;
    const blob=await workbook.render({sheetName:sheet.name,range,scale:1.5,format:'png'});
    await fs.writeFile(path.join(previews,`${item.id}_${range.replace(':','-')}.png`),new Uint8Array(await blob.arrayBuffer()));
  }
  if(!previewOnly) {
    const output=await SpreadsheetFile.exportXlsx(workbook);
    await output.save(item.outputPath);
  }
  console.log(`${previewOnly ? 'Rendered' : 'Updated'} ${item.outputPath}`);
}
await fs.writeFile(path.join(evidence,verifyOnly?'workbook_final_preview_inventory.json':previewOnly?'workbook_preview_inventory.json':'workbook_verification.json'),JSON.stringify(previewOnly?payload.workbooks.map(w=>({path:w.outputPath,id:w.id})):checks,null,2)+'\n');
