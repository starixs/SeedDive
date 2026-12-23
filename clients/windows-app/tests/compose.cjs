// Local island event loop only. No native requests, accounts or desktop access.
const {readFileSync}=require("node:fs");
const vm=require("node:vm");
const assert=require("node:assert/strict");
const src=readFileSync(require.resolve("../ui/app.js"),"utf8");
function island(prefs,defaultAsk=false,reply,official=true){
  const events={}, ids={}, tasks=[], focusCalls=[];
  const getElementById=id=>id==="settings"?null:(ids[id]??={
    value:"",firstElementChild:{},lastElementChild:{},focus(){},closest(){return {dataset:{}};}
  });
  const tauri={
    core:{invoke(name,payload){
      if(name==="official_build")return {then(fn){fn(official);}};
      if(name==="journal_ui")return Promise.resolve(true);
      if(name==="island_focus"){focusCalls.push(payload.focusable);return Promise.resolve();}
      if(name==="confirmation_default")return {catch(){return this;},then(fn){fn(defaultAsk);}};
      if(name==="request"){
        tasks.push(payload.req);
        return reply ? reply() : new Promise(()=>{});
      }
    }},
    event:{listen(name,fn){events[name]=fn;}}
  };
  vm.runInNewContext(src,{
    crypto:require("node:crypto"),requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
    window:{__TAURI__:tauri},document:{getElementById},addEventListener(){},
    localStorage:{getItem:key=>key===(official?"prefs":"prefs-oss")?JSON.stringify(prefs):null,setItem(){}}
  });
  return {events,ids,tasks,focusCalls};
}
const p={drive:true,mode:"drive",scope:"app",label:"Sample",target:"123,456",provider:"raixis"};
const enter={key:"Enter",isTrusted:true};
for(const provider of ["ollama","deepseek","ark","unavailable"]){
  const {ids,tasks}=island({...p,provider});
  ids.keyboard.onclick();
  ids.prompt.value="仅测试";
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,1);
  assert.equal(tasks[0].provider,"raixis");
  assert.equal(tasks[0].text,"仅测试");
}
for(const provider of ["ollama","ark","deepseek","raixis","unavailable"]){
  const {ids,tasks}=island({...p,provider,speech:"raixis-live"},true,null,false);
  ids.keyboard.onclick();
  ids.prompt.value="仅测试";
  ids.prompt.onkeydown(enter);
  if(provider==="unavailable"){assert.equal(tasks.length,0);continue;}
  assert.equal(tasks.length,1);
  assert.equal(tasks[0].provider,provider);
  assert.equal(tasks[0].speech,provider==="raixis"?"raixis-live":"local");
  assert.match(ids.destination.textContent,{ollama:/本机 Ollama/,ark:/火山方舟/,deepseek:/DeepSeek/,raixis:/锐识/}[provider]);
}
for(const path of ["keyboard","caption","shortcut"]){
  const {events,ids,tasks,focusCalls}=island(p);
  assert.equal(tasks.length,0);
  assert.deepEqual(focusCalls,[false]);
  if(path==="shortcut")events.input({});else ids[path].onclick();
  events.input({});
  assert.equal(tasks.length,0,"opening the editor must not launch a task or a permission dialog");
  assert.equal(ids.prompt.hidden,false);
  assert.equal(focusCalls.at(-1),true,"opening the editor must allow island focus");
  assert.match(ids.destination.textContent,/锐识网关.*Sample/);
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,0);
  assert.equal(focusCalls.at(-1),true,"blank Enter keeps editor open");
  ids.prompt.value="查看样例";
  ids.prompt.onkeydown({...enter,isComposing:true});
  ids.prompt.onkeydown({...enter,repeat:true});
  ids.prompt.onkeydown({...enter,isTrusted:false});
  assert.equal(tasks.length,0);
  ids.prompt.onkeydown(enter);
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,1);
  assert.equal(focusCalls.at(-1),false,"submitting a task restores non-activating island state");
  assert.equal(tasks[0].compose,undefined);
  assert.equal(tasks[0].text,"查看样例");
  assert.equal(tasks[0].target,p.target);
  assert.equal(tasks[0].provider,p.provider);
  assert.equal(tasks[0].confirmRisky,false);
}
for(const [config,defaultAsk,expected] of [[p,true,true],[{...p,confirmRisky:true},false,true],[{...p,confirmRisky:false},true,false]]){
  const sample=island(config,defaultAsk);
  sample.ids.keyboard.onclick();
  sample.ids.prompt.value="Sample";
  sample.ids.prompt.onkeydown(enter);
  assert.equal(sample.tasks[0].confirmRisky,expected);
}
console.log("PASS local and standard build defaults plus persisted confirmation preference");
for(const patch of [{drive:false},{mode:"background"},{mode:"dry-run"},{mode:"guide"},{target:""}]){
  const {ids,tasks}=island({...p,...patch});
  ids.keyboard.onclick();
  assert.equal(tasks.length,0);
  assert.equal(ids.prompt.hidden,false);
}
const {ids,tasks}=island(p);
ids.prompt.value="retained";
ids.keyboard.onclick();
ids.prompt.onkeydown({key:"Enter",isComposing:true});
assert.equal(tasks.length,0);
ids.keyboard.onclick({isTrusted:true});
assert.equal(tasks[0].compose,undefined);
assert.equal(tasks[0].text,"retained");
for(const mode of ["drive","background","guide","dry-run"]){
  const run=island({...p,mode});
  run.ids.keyboard.onclick();
  run.ids.prompt.value="test";
  run.ids.prompt.onkeydown({key:"Escape"});
  run.ids.prompt.onkeydown(enter);
  assert.equal(run.tasks.length,0);
  run.ids.keyboard.onclick();
  run.ids.prompt.onkeydown(enter);
  assert.equal(run.tasks.length,1);
  assert.equal(run.tasks[0].mode,mode);
}
console.log("PASS keyboard, caption, shortcut, duplicate prevention, provider and target, other modes, retained draft and IME");
(async()=>{
  for(const [title,reply] of [
    ["回复",()=>Promise.resolve({text:"任务结束"})],
    ["待核对",()=>Promise.reject("已尝试提交，未核实新增消息。")]
  ]){
    const {ids,tasks}=island({...p,scope:"screen",label:"显示器 1"},false,reply);
    ids.keyboard.onclick();
    ids.prompt.value="按要求完成样例";
    ids.prompt.onkeydown(enter);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(ids.caption.firstElementChild.textContent,title);
    assert.equal(ids.prompt.value,"");
    ids.keyboard.onclick();
    ids.prompt.onkeydown(enter);
    assert.equal(tasks.length,1);
  }
  console.log("PASS screen send receipt and uncertainty, both clear submitted task, no replay");
})().catch(error=>{console.error(error);process.exitCode=1});
