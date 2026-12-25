// Local island event loop only. No native requests, accounts or desktop access.
const {readFileSync}=require("node:fs");
const vm=require("node:vm");
const assert=require("node:assert/strict");
const src=readFileSync(require.resolve("../ui/app.js"),"utf8");
function island(prefs,defaultAsk=false,reply,official=true,media={}){
  const events={}, ids={}, tasks=[], focusCalls=[];
  const getElementById=id=>id==="settings"?null:(ids[id]??={
    value:"",firstElementChild:{},lastElementChild:{},focus(){},closest(){return {dataset:{}};},
    dataset:{},setAttribute(){},classList:{add(){},remove(){}}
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
    window:{__TAURI__:tauri},document:{getElementById},addEventListener(name,fn){events[name]=fn;},...media,
    localStorage:{getItem:key=>key===(official?"prefs":"prefs-oss")?JSON.stringify(prefs):null,setItem(){}}
  });
  return {events,ids,tasks,focusCalls};
}
const p={drive:true,mode:"drive",scope:"app",label:"Sample",target:"123,456",provider:"raixis"};
const enter={key:"Enter",isTrusted:true};
for(const provider of ["ollama","openai-compatible","ark","deepseek","bailian","openai","anthropic","gemini","openrouter","unavailable"]){
  const {ids,tasks}=island({...p,provider,providerModels:{[provider]:"custom-m"},providerBaseUrls:{[provider]:"https://proxy.example.test/v1"}});
  ids.keyboard.onclick();
  ids.prompt.value="仅测试";
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,1);
  assert.equal(tasks[0].provider,"raixis");
  assert.equal(tasks[0].model,undefined);
  assert.equal(tasks[0].baseUrl,undefined);
  assert.equal(tasks[0].text,"仅测试");
}
const expectedDestinations={
  ollama:/本机 Ollama/,
  "openai-compatible":/自定义（OpenAI 兼容）/,
  ark:/火山方舟/,
  deepseek:/DeepSeek/,
  bailian:/千问/,
  openai:/OpenAI/,
  anthropic:/Anthropic/,
  gemini:/Gemini/,
  openrouter:/OpenRouter/,
  raixis:/锐识/
};
for(const provider of ["ollama","openai-compatible","ark","deepseek","bailian","openai","anthropic","gemini","openrouter","raixis","unavailable"]){
  const customModel=provider==="raixis"?"":`custom-${provider}`;
  const customBaseUrl=provider==="raixis"?"":"https://proxy.example.test/v1";
  const {ids,tasks}=island(
    {
      ...p,
      provider,
      speech:"raixis-live",
      providerModels:customModel?{[provider]:customModel}:{},
      providerBaseUrls:customBaseUrl?{[provider]:customBaseUrl}:{}
    },
    true,null,false
  );
  ids.keyboard.onclick();
  ids.prompt.value="仅测试";
  ids.prompt.onkeydown(enter);
  if(provider==="unavailable"){assert.equal(tasks.length,0);continue;}
  assert.equal(tasks.length,1);
  assert.equal(tasks[0].provider,provider);
  assert.equal(tasks[0].speech,provider==="raixis"?"raixis-live":"local");
  assert.equal(tasks[0].model,provider==="raixis"?undefined:customModel);
  assert.equal(tasks[0].baseUrl,provider==="raixis"?undefined:customBaseUrl);
  assert.match(ids.destination.textContent,expectedDestinations[provider]);
}
// Changing custom model or baseUrl while editor is open invalidates submission.
{
  let stored={...p,provider:"openai-compatible",providerModels:{"openai-compatible":"m1"},providerBaseUrls:{"openai-compatible":"http://127.0.0.1:8000/v1"}};
  const events={}, ids={}, tasks=[];
  const getElementById=id=>id==="settings"?null:(ids[id]??={
    value:"",firstElementChild:{},lastElementChild:{},focus(){},closest(){return {dataset:{}};},
    dataset:{},setAttribute(){},classList:{add(){},remove(){}}
  });
  vm.runInNewContext(src,{
    crypto:require("node:crypto"),requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
    window:{__TAURI__:{
      core:{invoke(name,payload){
        if(name==="official_build")return {then(fn){fn(false);}};
        if(name==="journal_ui")return Promise.resolve(true);
        if(name==="island_focus")return Promise.resolve();
        if(name==="confirmation_default")return {catch(){return this;},then(fn){fn(true);}};
        if(name==="request"){tasks.push(payload.req);return new Promise(()=>{});}
      }},
      event:{listen(name,fn){events[name]=fn;}}
    }},
    document:{getElementById},addEventListener(name,fn){events[name]=fn;},
    localStorage:{getItem:key=>key==="prefs-oss"?JSON.stringify(stored):null,setItem(){}}
  });
  ids.keyboard.onclick();
  ids.prompt.value="变更后不应发送";
  stored={...stored,providerBaseUrls:{"openai-compatible":"https://other.example.test/v1"}};
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,0,"changing baseUrl while editing must cancel send");
  assert.equal(ids.caption.firstElementChild.textContent,"设置已变化");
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
  // Resolve microphone acquisition explicitly. A cancelled request may still
  // return a live track after the next recording has started.
  const pending=[], started=[];
  const media={
    navigator:{mediaDevices:{getUserMedia:()=>new Promise((resolve,reject)=>pending.push({resolve,reject}))}},
    MediaRecorder:class{
      start(){this.state="recording";started.push(this);}
      stop(){this.state="inactive";this.stopped=Promise.resolve().then(()=>this.onstop());}
    },
    Blob,btoa,OfflineAudioContext:class{async decodeAudioData(){return {getChannelData:()=>Float32Array.of(.5)};}}
  };
  function microphone(){
    const track={readyState:"live",enabled:true,addEventListener(){},removeEventListener(){},
      stop(){this.readyState="ended";}};
    return {track,getTracks:()=>[track],getAudioTracks:()=>[track]};
  }
  const sample=island({...p,speech:"local"},true,async()=>{
    return sample.tasks.at(-1)?.op==="voice"?{text:"样例"}:{text:"任务完成"};
  },true,media);
  const click=()=>sample.ids.mic.onclick({isTrusted:true});
  const first=click();
  await click();
  const late=microphone();
  pending.shift().resolve(late);
  await first;
  assert.equal(late.track.readyState,"ended");
  assert.equal(started.length,0);
  const hidden=click(), orphan=microphone();
  sample.events.pagehide();
  pending.shift().resolve(orphan);
  await hidden;
  assert.equal(orphan.track.readyState,"ended");
  assert.equal(started.length,0);
  const second=click();
  sample.events.cancel();
  sample.events.input();
  assert.equal(sample.ids.prompt.hidden,false,"Stop releases the editor before permission resolves");
  const third=click(), active=microphone();
  pending.pop().resolve(active);
  await third;
  pending.shift().reject(new Error("old request"));
  await second;
  assert.equal(sample.ids.voiceSignal.dataset.phase,"listening");
  assert.equal(sample.ids.caption.firstElementChild.textContent,"正在听");
  sample.events.cancel();
  assert.equal(active.track.readyState,"ended");
  assert.equal(sample.tasks.length,0);
  const last=click();
  pending.shift().resolve(microphone());
  await last;
  await started[0].stopped;
  assert.equal(sample.ids.voiceSignal.dataset.phase,"listening");
  await click();
  await started[1].stopped;
  assert.deepEqual(sample.tasks.map(t=>t.op),["voice","task"]);
  assert.equal(sample.tasks[1].text,"样例");
  assert.equal(sample.ids.prompt.hidden,true,"voice dictation executes directly without pausing in the text editor");
  console.log("PASS pending microphone cancellation, stale permission result and direct voice execution");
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
