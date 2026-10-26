/* Exercise real Settings change events, persistence, URL override and defaults. */
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const sourcePath=path.resolve(process.argv[2] || path.join(__dirname,'../static/settings.js'));
const source=fs.readFileSync(sourcePath,'utf8'),repository=path.basename(path.dirname(path.dirname(sourcePath)));
const catalog={repository,defaults:{sex:'both',race:'all_races_ethnicities'},ages:[60],years:[10],sexes:[{id:'both'}],races:[{id:'all_races_ethnicities'}],diseases:[],records:[],source:{}};
async function runtime(savedValue,search='',summary=false){
    const control={value:'',listeners:{},addEventListener(type,fn){this.listeners[type]=fn;},change(next){this.value=next;this.listeners.change({target:this});}};
    const nodes={'analysis-settings-dialog':{dataset:{repository},addEventListener(){}},'settings-include-preprints':control};
    if(summary)nodes['summary-scope']={value:'Disease',dataset:{},selectedOptions:[],addEventListener(){}};
    const storage=new Map(),events=[],timers=new Map(),redirects=[];let serial=0;
    if(savedValue!==undefined)storage.set('analysis-settings-v1:'+repository,JSON.stringify({include_preprints:savedValue}));
    const window={dispatchEvent(event){events.push(event);},addEventListener(){}};
    const context={window,document:{readyState:'complete',getElementById:id=>nodes[id] || null,addEventListener(){},querySelectorAll:()=>[]},
        location:{pathname:summary?'/summary':'/',href:'http://localhost/'+(summary?'summary':'')+search,search,origin:'http://localhost',replace(url){redirects.push(url);},assign(url){redirects.push(url);}},URL,
        localStorage:{getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value)},
        fetch:async url=>({ok:true,json:async()=>url.includes('seer-baseline')?catalog:{}}),
        Event:class{constructor(type){this.type=type;}},CustomEvent:class{constructor(type,options){this.type=type;this.detail=options.detail;}},
        setTimeout(fn){const id=++serial;timers.set(id,fn);return id;},clearTimeout(id){timers.delete(id);}};
    vm.createContext(context);vm.runInContext(source,context);await window.AnalysisSettings.ready;
    return {settings:window.AnalysisSettings,control,events,storage,redirects,flush(){for(const fn of timers.values())fn();timers.clear();}};
}
(async()=>{
    const fresh=await runtime();assert.equal(fresh.settings.get().include_preprints,false);assert.equal(String(fresh.control.value),'false');
    assert.equal(fresh.events.filter(e=>e.type==='analysissettingschange').length,0);
    fresh.control.change('true');fresh.flush();assert.equal(fresh.settings.get().include_preprints,true);
    assert.equal(fresh.events.filter(e=>e.type==='analysissettingschange').at(-1).detail.include_preprints,true);
    assert.equal(JSON.parse(fresh.storage.get('analysis-settings-v1:'+repository)).include_preprints,true);
    fresh.control.change('false');fresh.flush();assert.equal(fresh.settings.get().include_preprints,false);
    const restored=await runtime(true);assert.equal(restored.settings.get().include_preprints,true);
    const invalidSaved=await runtime('true');assert.equal(invalidSaved.settings.get().include_preprints,false);
    const url=await runtime(false,'?include_preprints=yes');assert.equal(url.settings.get().include_preprints,true);
    url.settings.set('include_preprints',false);url.flush();assert.equal(url.settings.get().include_preprints,false);
    const summary=await runtime(true,'?scope=thyroid&lang=en&latest_cohort=yes',true);
    assert.equal(summary.redirects.length,1);const target=new URL(summary.redirects[0]);
    assert.equal(target.searchParams.get('include_preprints'),'yes');assert.equal(target.searchParams.get('scope'),'thyroid');assert.equal(target.searchParams.get('latest_cohort'),'yes');
    const explicitOff=await runtime(true,'?include_preprints=no',true);assert.equal(explicitOff.settings.get().include_preprints,false);assert.equal(explicitOff.redirects.length,0);
    explicitOff.control.change('true');assert.equal(new URL(explicitOff.redirects.at(-1)).searchParams.get('include_preprints'),'yes');
    console.log(repository+': preprint Settings defaults, events, persistence, URL override and Boolean sanitization passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
