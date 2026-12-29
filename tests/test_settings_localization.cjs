const fs=require('node:fs');
const vm=require('node:vm');
const assert=require('node:assert/strict');
const path=require('node:path');
const root=process.cwd();
const translations=JSON.parse(fs.readFileSync(path.join(root,'static/i18n-translations.json'),'utf8'));
const baseline=JSON.parse(fs.readFileSync(path.join(root,'static/seer-baseline.json'),'utf8'));
class Element {
  constructor(tag='div'){this.tagName=tag;this.nodeType=1;this.value='';this.dataset={};this.children=[];this.options=[];this.textContent='';this.attributes={};this.classList={toggle(){},add(){},remove(){}};}
  setAttribute(key,value){this.attributes[key]=value;}
  getAttribute(key){return this.attributes[key]??null;}
  addEventListener(){}
  append(...children){this.children.push(...children);}
  replaceChildren(...children){this.children=children;this.options=children;}
  querySelector(selector){return selector==='option[value="seer"]'?this.options.find(x=>x.value==='seer'):null;}
  querySelectorAll(){return [];}
}
const elements=new Map();
const ids=['analysis-settings-dialog','settings-baseline-source','settings-age','settings-years','settings-sex','settings-race','settings-manual-risk','settings-effect-measure','settings-forest-scale','settings-study-design','settings-exposure-rate','settings-manual-field','settings-exposure-rate-field','settings-published-reference-note','settings-summary-note','settings-disease-name','settings-disease-definition','settings-risk-value','settings-risk-context','settings-baseline-note','analysis-baseline-notice','analysis-baseline-citation','settings-source-citation','settings-exposure-hierarchy','settings-hierarchy-search','estimated-rr-baseline','baseline-incidence-used','pooled-incidence-label','pooled-incidence'];
ids.forEach(id=>elements.set(id,new Element()));
elements.get('analysis-settings-dialog').dataset.repository='metaGut';
const seer=new Element('option');seer.value='seer';elements.get('settings-baseline-source').options=[seer];
const diseaseName='Metabolic dysfunction-associated steatotic liver disease (MASLD / NAFLD)';
const disease=new Element('select');disease.value='metabolic_dysfunction_associated_steatotic_liver_disease_masld_nafld';disease.selectedOptions=[{value:disease.value,textContent:diseaseName,dataset:{nonmalignant:'true',disease:diseaseName}}];elements.set('disease',disease);
const callbacks=[],listeners=new Map();
const document={readyState:'loading',documentElement:{nodeType:9},body:{nodeType:9},
  getElementById:id=>elements.get(id)||null,createElement:tag=>new Element(tag),querySelectorAll:()=>[],
  createTreeWalker:()=>({nextNode:()=>null}),addEventListener:(name,callback)=>{if(name==='DOMContentLoaded')callbacks.push(callback);}};
const window={localStorage:{getItem:()=>null,setItem(){}},navigator:{language:'en'},
  addEventListener:(name,callback)=>{if(!listeners.has(name))listeners.set(name,[]);listeners.get(name).push(callback);},
  dispatchEvent:event=>{for(const fn of listeners.get(event.type)||[])fn(event);}};
const context=vm.createContext({window,document,URL,localStorage:window.localStorage,location:new URL('https://example.org/'),fixtureCatalog:translations,
  Node:{ELEMENT_NODE:1,TEXT_NODE:3,DOCUMENT_NODE:9},NodeFilter:{SHOW_ELEMENT:1,SHOW_TEXT:4,FILTER_ACCEPT:1,FILTER_REJECT:2},
  CustomEvent:class{constructor(type,options={}){this.type=type;this.detail=options.detail;}},Event:class{constructor(type){this.type=type;}},
  fetch:async url=>({ok:true,json:async()=>url.includes('seer-baseline')?baseline:{}}),console,setTimeout:()=>1,clearTimeout(){}});
let i18n=fs.readFileSync(path.join(root,'static/i18n.js'),'utf8');
i18n=i18n.replace('let translations = {};','let translations = fixtureCatalog;').replace('window.MetaGutI18n = {','prepareTranslationTemplates();\n    window.MetaGutI18n = {');
vm.runInContext(i18n,context);
vm.runInContext(fs.readFileSync(path.join(root,'static/settings.js'),'utf8'),context);
(async()=>{
  await callbacks[1]();
  const initial=JSON.stringify(window.AnalysisSettings.get());
  const unknown='A previously unseen reference risk for an unsupported disease remains unavailable.';
  for(const locale of ['zh-CN','es','fr','en']){
    window.MetaGutI18n.setLanguage(locale,{persist:false});
    assert.equal(window.MetaGutI18n.tExact(unknown),unknown);
    assert.equal(JSON.stringify(window.AnalysisSettings.get()),initial);
    const output=elements.get('settings-risk-context');
    const age=window.MetaGutI18n.tExact('Age {age}, observed for {years} years, through age {end_age}.',{age:60,years:10,end_age:70});
    const reason=window.MetaGutI18n.tExact('No published reference risk is configured for the selected nonmalignant disease. SEER cancer estimates do not apply to this endpoint.');
    assert.equal(output.textContent,age+' '+reason);
    assert.equal(output.getAttribute('translate'),'no');
    assert(!output.textContent.includes('{'));
    if(locale!=='en')assert(!output.textContent.includes('No published reference risk'));
    assert.equal(elements.get('settings-age').options.find(x=>x.value==='60').textContent,window.MetaGutI18n.tExact('Age {age}',{age:60}));
    assert.equal(window.AnalysisSettings.convert(2,'HR','RR'),2);
  }
  elements.delete('disease');elements.set('summary-disease',disease);
  window.MetaGutI18n.setLanguage('zh-CN',{persist:false});
  assert.equal(elements.get('settings-summary-note').hidden,false);
  assert.equal(elements.get('settings-disease-name').textContent,translations[diseaseName]['zh-CN']);
  window.AnalysisSettings.set('baseline_source','manual');window.AnalysisSettings.set('manual_risk_percent',3.5);
  assert.equal(window.AnalysisSettings.p0(),0.035);
  assert(Math.abs(window.AnalysisSettings.convert(2,'HR','RR')-(1-Math.pow(1-0.035,2))/0.035)<1e-12);
  assert(elements.get('settings-risk-context').textContent.endsWith(translations['Manual reference risk.']['zh-CN']));
  console.log(JSON.stringify({locales:4,scopes:['main','summary'],exact_unknown_fallback:true,age_interval_controls_preserved:true,baseline_math_unchanged:true}));
})().catch(error=>{console.error(error);process.exitCode=1;});
