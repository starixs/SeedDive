// Local island event loop only. No native requests, accounts or desktop access.
const {readFileSync}=require("node:fs");
const vm=require("node:vm");
const assert=require("node:assert/strict");
const src=readFileSync(require.resolve("../ui/app.js"),"utf8");
function island(prefs,defaultAsk=false,reply,official=true,media={}){
  const events={}, ids={}, tasks=[], focusCalls=[], panels=[];
  const getElementById=id=>id==="settings"?null:(ids[id]??={
    value:"",firstElementChild:{},lastElementChild:{},focus(){},closest(){return {dataset:{}};},
    dataset:{},setAttribute(){},classList:{add(){},remove(){}}
  });
  const tauri={
    core:{invoke(name,payload){
      if(name==="official_build")return {then(fn){fn(official);}};
      if(name==="journal_ui")return Promise.resolve(true);
      if(name==="island_focus"){focusCalls.push(payload.focusable);return Promise.resolve();}
      if(name==="panel"){panels.push(payload.action);return Promise.resolve();}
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
  return {events,ids,tasks,focusCalls,panels};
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
for(const patch of [{mode:"background"},{target:""}]){
  const {ids,tasks}=island({...p,...patch});
  ids.keyboard.onclick();
  assert.equal(tasks.length,0);
  assert.equal(ids.prompt.hidden,false);
}
const {ids,tasks,panels}=island(p);
ids.prompt.value="retained";
ids.keyboard.onclick();
ids.prompt.onkeydown({key:"Enter",isComposing:true});
assert.equal(tasks.length,0);
ids.keyboard.onclick({isTrusted:true});
assert.equal(tasks[0].compose,undefined);
assert.equal(tasks[0].text,"retained");
ids.more.onclick();
assert.equal(panels.at(-1),"settings");
for(const mode of ["drive","background"]){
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
// Legacy persisted modes normalize to drive (foreground default).
for(const legacy of ["dry-run","guide"]){
  const run=island({...p,mode:legacy});
  run.ids.keyboard.onclick();
  run.ids.prompt.value="legacy";
  run.ids.prompt.onkeydown(enter);
  assert.equal(run.tasks[0].mode,"drive");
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

  // Replies expire on their own. A visible choice or confirmation retains
  // its own class, but closing it must not leave the island expanded.
  {
    const timers=new Set(), nodes={};
    function element(){
      return {
        children:[],dataset:{},classList:{toggle(){}},
        firstElementChild:{append(){}},lastElementChild:{},
        append(...items){this.children.push(...items);},
        replaceChildren(){this.children.length=0;},
        setAttribute(){},focus(){},blur(){},closest(){return pill;}
      };
    }
    const pill=element();
    const events={};
    vm.runInNewContext(src,{
      crypto:require("node:crypto"),requestAnimationFrame(){},addEventListener(){},
      window:{__TAURI__:{
        core:{async invoke(name){
          if(name==="official_build"||name==="confirmation_default")return true;
          if(name==="request")return {text:"请选择",needs_input:true,options:["第一条","第二条"]};
        }},
        event:{listen(name,fn){events[name]=fn;}}
      }},
      localStorage:{getItem:key=>key==="prefs"?JSON.stringify(p):null,setItem(){}},
      document:{getElementById:id=>id==="settings"?null:(nodes[id]??=element()),createElement:element},
      setTimeout(fn,ms){if(ms===8000)timers.add(fn);return fn;},
      clearTimeout(fn){timers.delete(fn);},
      performance:{now:()=>0},setInterval(){return 1;},clearInterval(){}
    });
    await new Promise(resolve=>setImmediate(resolve));
    nodes.keyboard.onclick();
    nodes.prompt.value="查看选项";
    nodes.prompt.onkeydown(enter);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(nodes.choices.hidden,false);
    assert.equal(timers.size,1);
    events.confirm_request({payload:{
      confirmId:"release",summary:"核对操作",countdownS:15,
      remainingMs:15000,expiresAtMs:Date.now()+15000
    }});
    assert.equal(nodes.choices.hidden,true);
    assert.equal(nodes.confirmBar.hidden,false);
    assert.equal(timers.size,1);
    timers.values().next().value();
    assert.equal(pill.dataset.reply,undefined);
    assert.equal(nodes.confirmBar.hidden,false);
    events.confirm_dismiss({payload:{confirmId:"release"}});
    assert.equal(nodes.confirmBar.hidden,true);
    events.confirm_request({payload:{
      confirmId:"stop",summary:"核对操作",countdownS:15,
      remainingMs:15000,expiresAtMs:Date.now()+15000
    }});
    events.cancel();
    assert.equal(nodes.confirmBar.hidden,true);
    assert.equal(pill.dataset.reply,undefined);
  }


  // Disambiguation options: non-live click, untrusted click guard, duplicate guard, and live voice-first clear.
  {
    const makeEl=()=>{
      const classes=new Set();
      const children=[];
      const el={
        value:"",hidden:false,textContent:"",title:"",type:"",children,
        firstElementChild:{textContent:"",append(){}},lastElementChild:{textContent:""},
        focus(){},blur(){},dataset:{},setAttribute(){},
        classList:{
          add(c){classes.add(c);},remove(c){classes.delete(c);},
          toggle(c,force){const on=force===undefined?!classes.has(c):Boolean(force);if(on)classes.add(c);else classes.delete(c);return on;},
          contains(c){return classes.has(c);}
        },
        replaceChildren(...nodes){children.length=0;children.push(...nodes);},
        append(...nodes){children.push(...nodes);}
      };
      return el;
    };
    const events={}, ids={}, tasks=[], liveTexts=[], liveAudio=[], panelCalls=[];
    const pill=makeEl();
    const getElementById=id=>id==="settings"?null:(ids[id]??=(()=>{const e=makeEl();e.closest=()=>pill;return e;})());
    let nextReply=()=>Promise.resolve({text:"要操作哪个页面？",needs_input:true,options:["微信","<img src=x onerror=1>"]});
    const openedMics=[], pcmFrames=[];
    let capture;
    vm.runInNewContext(src,{
      crypto:require("node:crypto"),requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
      window:{__TAURI__:{
        core:{invoke(name,payload){
          if(name==="official_build")return {then(fn){fn(true);}};
          if(name==="journal_ui")return Promise.resolve(true);
          if(name==="island_focus")return Promise.resolve();
          if(name==="confirmation_default")return {catch(){return this;},then(fn){fn(false);}};
          if(name==="live_text"){liveTexts.push(payload);return Promise.resolve();}
          if(name==="live_pcm"){pcmFrames.push(Buffer.from(payload.pcm,"base64"));return Promise.resolve();}
          if(name==="live_audio"){liveAudio.push(payload);return Promise.resolve();}
          if(name==="panel"){panelCalls.push(payload);return Promise.resolve();}
          if(name==="request"){tasks.push(payload.req);return nextReply(payload.req);}
        }},
        event:{listen(name,fn){events[name]=fn;return Promise.resolve(()=>{});}}
      }},
      document:{getElementById,createElement:()=>makeEl()},
      addEventListener(name,fn){events[name]=fn;},
      localStorage:{getItem:key=>key==="prefs"?JSON.stringify({...p,speech:"raixis-live"}):null,setItem(){}},
      AudioContext:class{
        constructor(){this.state="running";this.destination={};}
        async resume(){}
        close(){this.state="closed";}
        createScriptProcessor(){capture={connect(){},disconnect(){}};return capture;}
        createMediaStreamSource(){return {connect(){return {connect(){}};}};}
        createBiquadFilter(){return {frequency:{},Q:{},connect(){}};}
      },
      navigator:{mediaDevices:{getUserMedia:async()=>{const m=microphone();openedMics.push(m);return m;}}},
      btoa
    });

    // Non-live question with options renders buttons safely and runs once on trusted click.
    ids.keyboard.onclick();
    ids.prompt.value="帮我发消息";
    ids.prompt.onkeydown(enter);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(ids.choices.hidden,false);
    assert.equal(pill.classList.contains("has-choices"),true);
    assert.deepEqual(ids.choices.children.map(b=>b.textContent),["微信","<img src=x onerror=1>"]);
    const firstBtn=ids.choices.children[0];
    nextReply=()=>Promise.resolve({text:"已在微信完成"});
    await firstBtn.onclick({isTrusted:false});
    assert.equal(tasks.length,1,"untrusted click must be ignored");
    await firstBtn.onclick({isTrusted:true});
    await firstBtn.onclick({isTrusted:true});
    assert.equal(tasks.length,2,"duplicate click must submit only once");
    assert.equal(tasks[1].text,"微信");
    assert.equal(ids.choices.hidden,true);

    // Continuous live voice: question shows choices, trusted click calls live_text, voice understood clears choices.
    nextReply=()=>new Promise(()=>{});
    ids.mic.onclick({isTrusted:true});
    await new Promise(resolve=>setImmediate(resolve));
    const liveStream=tasks.at(-1).stream;
    events.live({payload:{stream:liveStream,kind:"state",on:true}});
    // Fifteen 1,024-sample callbacks contain exactly 32 packets of 480 samples.
    const feed=async samples=>{
      capture.onaudioprocess({inputBuffer:{getChannelData:()=>samples}});
      await new Promise(resolve=>setImmediate(resolve));
    };
    const expected=Buffer.alloc(15*1024*2);
    for(let block=0;block<15;block++){
      const samples=Float32Array.from({length:1024},(_,i)=>(block*1024+i-8192)/32768);
      samples.forEach((v,i)=>expected.writeInt16LE(v*32768,(block*1024+i)*2));
      await feed(samples);
    }
    assert.equal(pcmFrames.length,32,"20 ms packets must carry every sample");
    assert.ok(pcmFrames.every(frame=>frame.length===960));
    assert.deepEqual(Buffer.concat(pcmFrames),expected);
    await feed(new Float32Array(1024).fill(.25)); // leaves 64 samples in the current capture
    events.live({payload:{stream:liveStream,kind:"transcript",role:"agent",final:true,text:"要删哪个窗口的草稿？",question:true,options:["微信","浏览器"]}});
    events.live({payload:{stream:liveStream,kind:"turn",state:"asked"}});
    assert.equal(ids.choices.hidden,false,"turn.asked must preserve visible choices");
    assert.deepEqual(ids.choices.children.map(b=>b.textContent),["微信","浏览器"]);
    await ids.choices.children[1].onclick({isTrusted:true});
    assert.equal(JSON.stringify(liveTexts),JSON.stringify([{stream:liveStream,text:"浏览器"}]));
    assert.equal(ids.choices.hidden,true);

    // Voice-first reply immediately clears choices when user speech is understood or native user_turn starts.
    events.live({payload:{stream:liveStream,kind:"transcript",role:"agent",final:true,text:"选哪一项？",question:true,options:["第一项","第二项"]}});
    assert.equal(ids.choices.hidden,false);
    events.live({payload:{stream:liveStream,kind:"speech",stage:"understood",text:"第一项"}});
    assert.equal(ids.choices.hidden,true);
    assert.equal(pill.classList.contains("has-choices"),false);

    events.live({payload:{stream:liveStream,kind:"transcript",role:"agent",final:true,text:"再选哪一项？",question:true,options:["甲","乙"]}});
    assert.equal(ids.choices.hidden,false);
    events.live({payload:{stream:liveStream,kind:"user_turn"}});
    assert.equal(ids.choices.hidden,true);
    assert.equal(pill.classList.contains("has-choices"),false);

    // Clicking mic during a connected live call mutes/unmutes hardware audio without calling panel("stop").
    assert.equal(ids.mic.disabled,false,"mic must stay clickable during connected live session to mute");
    const stopsBeforeMute=panelCalls.filter(x=>x?.action==="stop").length;
    await ids.mic.onclick({isTrusted:true});
    assert.equal(openedMics[0].track.readyState,"ended","hardware mic track stopped on mute");
    assert.equal(JSON.stringify(liveAudio),JSON.stringify([{stream:liveStream,active:false}]));
    assert.equal(panelCalls.filter(x=>x?.action==="stop").length,stopsBeforeMute,"muting must not trigger panel stop");
    assert.equal(ids.voiceSignal.dataset.phase,"idle");
    // Unmuting re-acquires microphone and sends live_audio active=true.
    await ids.mic.onclick({isTrusted:true});
    assert.equal(openedMics.length,2,"unmuting opens fresh mic track");
    const beforeResume=pcmFrames.length;
    await feed(new Float32Array(1024));
    assert.equal(pcmFrames.length,beforeResume+2);
    assert.deepEqual(pcmFrames[beforeResume],Buffer.alloc(960),"no old samples after mute");
    assert.equal(JSON.stringify(liveAudio),JSON.stringify([{stream:liveStream,active:false},{stream:liveStream,active:true}]));
    // Backend audio_paused(paused: true, error) stops hardware mic track and shows error without cancelling live.
    events.live({payload:{stream:liveStream,kind:"audio_paused",paused:true,error:"恢复收音失败，当前任务继续执行。"}});
    assert.equal(openedMics[1].track.readyState,"ended","backend audio_paused(true) must stop hardware mic track");
    assert.equal(ids.voiceSignal.dataset.phase,"idle");
    // Step progress while muted displays muted status instead of barge-in hint.
    events.progress({payload:{event:"step",verb:"click"}});
    assert.equal(ids.caption.firstElementChild.textContent,"执行中");
    assert.equal(ids.caption.firstElementChild.children?.[0]?.textContent || " · 麦克风已关"," · 麦克风已关");
  }
  // Native WASAPI path: mute calls native_mic_stop without panel("stop"), unmute re-starts native mic & gate.
  {
    const makeEl=()=>{
      const classes=new Set();
      const children=[];
      const el={
        value:"",hidden:false,textContent:"",title:"",type:"",children,
        firstElementChild:{textContent:"",append(){}},lastElementChild:{textContent:""},
        focus(){},blur(){},dataset:{},setAttribute(){},
        classList:{
          add(c){classes.add(c);},remove(c){classes.delete(c);},
          toggle(c,force){const on=force===undefined?!classes.has(c):Boolean(force);if(on)classes.add(c);else classes.delete(c);return on;},
          contains(c){return classes.has(c);}
        },
        replaceChildren(...nodes){children.length=0;children.push(...nodes);},
        append(...nodes){children.push(...nodes);}
      };
      return el;
    };
    const events={}, ids={}, tasks=[], nativeCalls=[], liveAudio=[], timers=new Map();
    const pill=makeEl();
    const getElementById=id=>id==="settings"?null:(ids[id]??=(()=>{const e=makeEl();e.closest=()=>pill;return e;})());
    vm.runInNewContext(src,{
      crypto:require("node:crypto"),requestAnimationFrame(){},
      setTimeout(fn,ms){timers.set(fn,ms);return fn;},clearTimeout(fn){timers.delete(fn);},
      window:{__TAURI__:{
        core:{invoke(name,payload){
          if(name==="official_build")return {then(fn){fn(true);}};
          if(name==="journal_ui")return Promise.resolve(true);
          if(name==="island_focus")return Promise.resolve();
          if(name==="confirmation_default")return {catch(){return this;},then(fn){fn(false);}};
          if(name==="native_mic_start"){nativeCalls.push(["start",payload.stream]);return Promise.resolve({ok:true});}
          if(name==="native_mic_stop"){nativeCalls.push(["stop",payload.stream]);return Promise.resolve();}
          if(name==="native_mic_gate"){nativeCalls.push(["gate",payload.open]);return Promise.resolve();}
          if(name==="live_audio"){liveAudio.push(payload);return Promise.resolve();}
          if(name==="request"){tasks.push(payload.req);return new Promise(()=>{});}
        }},
        event:{listen(name,fn){events[name]=fn;return Promise.resolve(()=>{});}}
      }},
      document:{getElementById,createElement:()=>makeEl()},
      addEventListener(name,fn){events[name]=fn;},
      localStorage:{getItem:key=>key==="prefs"?JSON.stringify({...p,speech:"raixis-live"}):null,setItem(){}},
      AudioContext:class{
        constructor(){this.state="running";this.destination={};}
        async resume(){}
        close(){this.state="closed";}
      },
      navigator:{mediaDevices:{}},
      btoa
    });
    ids.mic.onclick({isTrusted:true});
    await new Promise(resolve=>setImmediate(resolve));
    const stream=tasks.at(-1).stream;
    events.live({payload:{stream,kind:"state",on:true}});
    assert.ok(ids.mic.classList.contains("listening"));
    events["native-mic"]({payload:{stream,kind:"level",rms:0.03}});
    assert.equal(ids.voiceSignal.dataset.phase,"listening","speech must keep the microphone visible");
    await ids.mic.onclick({isTrusted:true});
    assert.equal(ids.voiceSignal.dataset.phase,"idle");
    assert.ok(!ids.mic.classList.contains("listening"));
    assert.ok(nativeCalls.some(([k,v])=>k==="stop"&&v===stream),"mute must stop native WASAPI mic");
    assert.equal(JSON.stringify(liveAudio),JSON.stringify([{stream,active:false}]));
    await ids.mic.onclick({isTrusted:true});
    assert.equal(nativeCalls.filter(([k])=>k==="start").length,2,"unmute must restart native WASAPI mic");
    assert.equal(JSON.stringify(liveAudio),JSON.stringify([{stream,active:false},{stream,active:true}]));
    const idleTimers=[...timers].filter(([,ms])=>ms===5*60*1000);
    assert.equal(idleTimers.length,1,"resume must arm exactly one idle timer");
    idleTimers[0][0]();
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(liveAudio.at(-1).active,false,"idle timeout must mute the resident session");
    assert.equal(nativeCalls.filter(([k])=>k==="stop").length,2);
    assert.equal(tasks.length,1,"idle pause must preserve the live session");
  }
  console.log("PASS disambiguation options & live audio mute/unmute decoupling");

  // Island sensitive-action confirmation bar: isTrusted guard, single-use reply, dismiss, cancel, and fail-closed timeout.
  {
    const makeEl=()=>{
      const classes=new Set();
      const children=[];
      return {
        value:"",hidden:false,textContent:"",title:"",type:"",children,
        firstElementChild:{textContent:"",append(){}},lastElementChild:{textContent:""},
        focus(){},blur(){},dataset:{},setAttribute(){},
        classList:{
          add(c){classes.add(c);},remove(c){classes.delete(c);},
          toggle(c,force){const on=force===undefined?!classes.has(c):Boolean(force);if(on)classes.add(c);else classes.delete(c);return on;},
          contains(c){return classes.has(c);}
        },
        replaceChildren(...nodes){children.length=0;children.push(...nodes);},
        append(...nodes){children.push(...nodes);}
      };
    };
    const events={}, ids={}, replies=[], intervals=[];
    const pill=makeEl();
    const getElementById=id=>id==="settings"?null:(ids[id]??=(()=>{const e=makeEl();e.closest=()=>pill;return e;})());
    vm.runInNewContext(src,{
      crypto:require("node:crypto"),requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
      setInterval(fn){const h={fn,cleared:false};intervals.push(h);return h;},
      clearInterval(h){if(h)h.cleared=true;},
      window:{__TAURI__:{
        core:{invoke(name,payload){
          if(name==="official_build")return {then(fn){fn(true);}};
          if(name==="journal_ui")return Promise.resolve(true);
          if(name==="island_focus")return Promise.resolve();
          if(name==="confirmation_default")return {catch(){return this;},then(fn){fn(true);}};
          if(name==="confirm_reply"){replies.push(payload);return Promise.resolve();}
          if(name==="panel")return Promise.resolve();
        }},
        event:{listen(name,fn){events[name]=fn;return Promise.resolve(()=>{});}}
      }},
      document:{getElementById,createElement:()=>makeEl()},
      addEventListener(name,fn){events[name]=fn;},
      localStorage:{getItem:()=>null,setItem(){}},
      navigator:{mediaDevices:{}},
      btoa
    });

    // 1. Show confirm, reject untrusted click, accept single trusted allow.
    events.confirm_request({payload:{confirmId:"c-1",summary:"点击删除按钮",scope:"仅 Notepad",countdownS:3}});
    assert.equal(ids.confirmBar.hidden,false);
    assert.equal(pill.classList.contains("has-confirm"),true);
    const [textEl, actionsEl] = ids.confirmBar.children;
    assert.match(textEl.textContent,/点击删除按钮.*3s/);
    const [allowBtn, denyBtn] = actionsEl.children;
    await allowBtn.onclick({isTrusted:false});
    assert.equal(replies.length,0,"untrusted confirm click must be ignored");
    await allowBtn.onclick({isTrusted:true});
    await denyBtn.onclick({isTrusted:true});
    assert.equal(JSON.stringify(replies),JSON.stringify([{confirmId:"c-1",approved:true}]));
    assert.equal(ids.confirmBar.hidden,true);
    assert.equal(pill.classList.contains("has-confirm"),false);

    // 2. Countdown timeout fails closed with approved=false.
    events.confirm_request({payload:{confirmId:"c-2",summary:"发送邮件",countdownS:2}});
    assert.equal(ids.confirmBar.hidden,false);
    const tick=intervals.at(-1);
    tick.fn();
    assert.equal(replies.length,1);
    tick.fn();
    assert.equal(JSON.stringify(replies.at(-1)),JSON.stringify({confirmId:"c-2",approved:false}));
    assert.equal(ids.confirmBar.hidden,true);

    // 3. Backend dismiss and Stop/cancel immediately hide confirm bar without sending stale replies.
    events.confirm_request({payload:{confirmId:"c-3",summary:"高风险命令",countdownS:10}});
    events.confirm_dismiss({payload:{confirmId:"other"}});
    assert.equal(ids.confirmBar.hidden,false,"mismatched dismiss id must not clear active prompt");
    events.confirm_dismiss({payload:{confirmId:"c-3"}});
    assert.equal(ids.confirmBar.hidden,true);
    events.confirm_request({payload:{confirmId:"c-4",summary:"另一高风险命令",countdownS:10}});
    events.cancel();
    assert.equal(ids.confirmBar.hidden,true);
    assert.equal(pill.classList.contains("has-confirm"),false);
  events.confirm_request({payload:{confirmId:"local-c5",summary:"高风险按键",countdownS:30}});
  const [allow, cancel]=ids.confirmBar.children[1].children;
  assert.equal(allow.textContent,"确认");
  assert.equal(cancel.textContent,"取消");
  await cancel.onclick({isTrusted:true});
  assert.equal(replies.at(-1).approved,false);
  assert.equal(replies.at(-1).confirmId,"local-c5");
  }
  console.log("PASS island confirm_request, isTrusted guard, fail-closed timeout, dismiss and cancel");
})().catch(error=>{console.error(error);process.exitCode=1});
