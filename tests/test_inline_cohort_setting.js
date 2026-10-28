/* Real settings events synchronize the extracted-evidence and Settings controls. */
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const sourcePath=path.resolve(process.argv[2] || path.join(__dirname,'../static/settings.js'));
const source=fs.readFileSync(sourcePath,'utf8');
const repository=path.basename(path.dirname(path.dirname(sourcePath)));
const catalog={repository,defaults:{sex:'both',race:'all_races_ethnicities'},ages:[60],years:[10],
    sexes:[{id:'both'}],races:[{id:'all_races_ethnicities'}],diseases:[],records:[],source:{}};
async function runtime(savedValue,inline=true){
    function control(){let value='';return {listeners:{},get value(){return value;},set value(next){value=String(next);},
        addEventListener(type,fn){this.listeners[type]=fn;},change(next){this.value=next;this.listeners.change({target:this});}};}
    const nodes={'analysis-settings-dialog':{dataset:{repository},addEventListener(){}},'settings-keep-latest-cohort':control()};
    if(inline)nodes['evidence-keep-latest-cohort']=control();
    const storage=new Map(),events=[],timers=new Map();let serial=0;
    if(savedValue!==undefined)storage.set('analysis-settings-v1:'+repository,JSON.stringify({keep_latest_cohort:savedValue}));
    const window={dispatchEvent(event){events.push(event);},addEventListener(){}};
    const context={window,document:{readyState:'complete',getElementById:id=>nodes[id] || null,addEventListener(){},querySelectorAll:()=>[]},
        location:{pathname:'/',href:'http://localhost/',origin:'http://localhost'},URL,
        localStorage:{getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value)},
        fetch:async url=>({ok:true,json:async()=>url.includes('seer-baseline')?catalog:{}}),
        Event:class {constructor(type){this.type=type;}},CustomEvent:class {constructor(type,options){this.type=type;this.detail=options.detail;}},
        setTimeout(fn){const id=++serial;timers.set(id,fn);return id;},clearTimeout(id){timers.delete(id);}};
    vm.createContext(context);vm.runInContext(source,context);await window.AnalysisSettings.ready;
    return {settings:window.AnalysisSettings,nodes,events,storage,flush(){for(const fn of timers.values())fn();timers.clear();}};
}
(async()=>{
    const fresh=await runtime();
    assert.equal(fresh.settings.get().keep_latest_cohort,true);
    assert.equal(fresh.nodes['settings-keep-latest-cohort'].value,'true');
    assert.equal(fresh.nodes['evidence-keep-latest-cohort'].value,'true');
    assert.equal(fresh.events.filter(e=>e.type==='analysissettingschange').length,0);
    fresh.nodes['evidence-keep-latest-cohort'].change('true');fresh.flush();
    assert.equal(fresh.settings.get().keep_latest_cohort,true);
    assert.equal(fresh.nodes['settings-keep-latest-cohort'].value,'true');
    let changes=fresh.events.filter(e=>e.type==='analysissettingschange');
    assert.equal(changes.length,1);assert.equal(changes[0].detail.keep_latest_cohort,true);
    fresh.nodes['settings-keep-latest-cohort'].change('false');fresh.flush();
    assert.equal(fresh.settings.get().keep_latest_cohort,false);
    assert.equal(fresh.nodes['evidence-keep-latest-cohort'].value,'false');
    changes=fresh.events.filter(e=>e.type==='analysissettingschange');
    assert.equal(changes.length,2);assert.equal(changes[1].detail.keep_latest_cohort,false);
    fresh.settings.set('keep_latest_cohort',true);fresh.flush();
    assert.equal(fresh.nodes['evidence-keep-latest-cohort'].value,'true');
    assert.equal(fresh.nodes['settings-keep-latest-cohort'].value,'true');
    assert.equal(JSON.parse(fresh.storage.get('analysis-settings-v1:'+repository)).keep_latest_cohort,true);
    const allRecords=await runtime(false);
    assert.equal(allRecords.settings.get().keep_latest_cohort,false);
    const restored=await runtime(true);
    assert.equal(restored.nodes['evidence-keep-latest-cohort'].value,'true');
    assert.equal(restored.nodes['settings-keep-latest-cohort'].value,'true');
    const settingsOnly=await runtime(true,false);settingsOnly.nodes['settings-keep-latest-cohort'].change('false');settingsOnly.flush();
    assert.equal(settingsOnly.settings.get().keep_latest_cohort,false);
    console.log(repository+': inline, Settings, programmatic update, persisted initialization and absent-inline events passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
