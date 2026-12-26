// Offline island exercise. The synthetic stream is silent and the Tauri transport is a stub.
const {chromium}=require("playwright");
const path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
 const browser=await chromium.launch({channel:process.platform==="win32"?"msedge":"chrome",headless:true});
 try{
  for(const [provider,speech] of [["raixis","seed"],["ark","raixis-live"],
      ["raixis","raixis-live"],["ark","seed"],["raixis","local-live"]]){
   const page=await browser.newPage({viewport:{width:540,height:82},reducedMotion:"no-preference"});
   const errors=[];
   page.on("pageerror",e=>errors.push(e.message));
   await page.route("**/*",route=>{
    const u=new URL(route.request().url());
    if(u.hostname!=="island.invalid"||!["/island.html","/app.js","/style.css","/mark.png"].includes(u.pathname))return route.abort();
    return route.fulfill({path:path.resolve(__dirname,"../ui",u.pathname.slice(1))});
   });
   await page.addInitScript(({provider,speech})=>{
    localStorage.prefs=JSON.stringify({provider,speech,asrModel:"qwen3-asr:1.7b",mode:"drive",micDevice:"mock-mic",speechLanguage:"zh"});
    window.captures=0;window.liveRequests=0;window.handlers={};window.panels=[];
    window.lines=[];window.stops=0;
    window.SpeechSynthesisUtterance=class{constructor(text){this.text=text;}};
    Object.defineProperty(window,"speechSynthesis",{value:{
     getVoices:()=>[{voiceURI:"cloud",default:true,localService:false},
       {voiceURI:"local",lang:"zh-CN",localService:true}],
     speak:line=>lines.push([line.text,line.voice.voiceURI,line.rate]),cancel:()=>stops++
    }});
    navigator.mediaDevices.getUserMedia=async options=>{
     if(window.missingMic)throw new DOMException("deviceId","OverconstrainedError");
     if(window.holdMic)return new Promise(resolve=>window.grantMic=resolve);
     window.audioSource=options.audio.deviceId?.exact;
     window.captures++;
     const stream=new AudioContext().createMediaStreamDestination().stream;
     window.track=stream.getAudioTracks()[0];
     return stream;
    };
    window.__TAURI__={event:{listen(name,fn){handlers[name]=fn;return ()=>{};}},core:{invoke:async(name,args)=>{
     if(name==="official_build"||name==="confirmation_default")return true;
     if(name==="set_overlay_visible"){(window.overlayCalls??=[]).push(Boolean(args.visible));return Boolean(args.visible);}
     if(name==="set_voice_shortcut"){(window.shortcutCalls??=[]).push(String(args.spec??""));return String(args.spec??"");}
     if(name==="island_shape"){window.bounds=args.bounds;window.radius=args.radius;}
     if(name==="panel")panels.push(args.action);
     if(name==="request"&&args.req.op==="live"){
      window.liveRequests++;window.req=args.req;
      return new Promise(resolve=>window.finishLive=resolve);
     }
    }}};
   },{provider,speech});
   await page.goto("https://island.invalid/island.html");
   const pill=page.locator(".pill");
   await page.locator("#mic").waitFor({state:"hidden"});
   assert.equal(await pill.evaluate(el=>el.offsetHeight),36);
   const checkShape=async expected=>{
     await page.waitForFunction(expected=>window.bounds?.every((v,i)=>
       Math.abs(v*(i%2?innerHeight:innerWidth)-expected[i])<0.05),expected);
   };
   await checkShape([186,5,354,41]);
   assert.equal(await page.evaluate(()=>Math.round(radius*innerHeight)),11);
   const surface=()=>page.locator("#islandSurface").evaluate(canvas=>{
     const ctx=canvas.getContext("2d"),y=Math.round(canvas.height*23/82);
     const row=ctx.getImageData(0,y,canvas.width,1).data;
     const alpha=Array.from(row).filter((_,i)=>i%4===3);
     return [alpha[0],alpha[Math.floor(canvas.width/2)],alpha.some(a=>a>0&&a<255)];
   });
   assert.deepEqual(await surface(),[0,255,true]);
   const angle=()=>page.locator(".orbit").evaluate(el=>getComputedStyle(el,"::before").transform);
   const signal=()=>page.locator(".orbit").evaluate(el=>[
     getComputedStyle(el,"::before").content,getComputedStyle(el.querySelector("svg")).display
   ]);
   assert.deepEqual(await signal(),["none","none"]);
   await pill.hover();
   await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===70);
   await checkShape([5,5,535,75]);
   assert.equal(await page.evaluate(()=>Math.round(radius*innerHeight)),16);
   if(speech==="local-live"){
    await page.evaluate(()=>window.holdMic=true);
    await page.click("#mic",{timeout:4000});
    await page.waitForFunction(()=>!!window.grantMic);
    await page.evaluate(()=>{handlers.cancel();window.holdMic=false;});
    assert.equal(await page.isEnabled("#keyboard"),true,"Stop must not wait for microphone permission");
    assert.equal(await page.isEnabled("#mic"),true);
    assert.equal(await page.evaluate(()=>localStorage.state),"待命");
   }
   if(provider==="raixis"&&speech==="raixis-live"){
    await page.evaluate(()=>{window.missingMic=true;window.req=null;});
    await page.click("#mic",{timeout:4000});
    await page.waitForFunction(()=>document.querySelector("#caption").title.includes("系统默认"));
    assert.equal(await page.evaluate(()=>window.req),null);
    assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).micDevice),"mock-mic");
    await page.evaluate(()=>window.missingMic=false);
    // Let the failed attempt release the button and finish its hover transition before the next click.
    await page.waitForFunction(()=>{
      const mic=document.querySelector("#mic");
      return !mic.disabled&&!mic.getAnimations().some(animation=>animation.playState==="running");
    });
   }
   await page.click("#mic",{timeout:4000});
    await page.waitForFunction(()=>window.req,null,{timeout:4000});
    assert.equal(await page.evaluate(()=>window.audioSource),"mock-mic");
    assert.equal(await page.evaluate(()=>"micDevice" in req),false);
    assert.equal(await page.evaluate(()=>req.speechLanguage),"zh");
    assert.deepEqual(await page.evaluate(()=>[req.provider,req.speech,captures]),["raixis",speech==="local-live"?speech:"raixis-live",1]);
    if(speech==="local-live")assert.equal(await page.evaluate(()=>req.asrModel),"qwen3-asr:1.7b");
    assert.deepEqual(await signal(),['""',"none"]);
    await page.mouse.move(0,0);
    await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===36);
    await page.waitForFunction(first=>getComputedStyle(document.querySelector(".orbit"),"::before").transform!==first,
      await angle(),{timeout:1500});
    await page.evaluate(()=>handlers.live({payload:{stream:req.stream,kind:"state",on:true}}));
    if(speech==="local-live"){
     // Grant the cancelled permission while its replacement is listening.
     await page.evaluate(()=>{
      const late=new AudioContext().createMediaStreamDestination().stream;
      window.lateTrack=late.getAudioTracks()[0];
      grantMic(late);
     });
     await page.waitForFunction(()=>lateTrack.readyState==="ended");
     assert.deepEqual(await page.evaluate(()=>[liveRequests,track.readyState,localStorage.state]),[1,"live","处理中"]);
     assert.equal(await page.evaluate(()=>localStorage.getItem("raixisBalanceRefresh")),null);
     assert.equal(await page.isDisabled("#keyboard"),true);
    }
    assert.deepEqual(await signal(),["none","block"]);
    assert.equal(await page.locator(".orbit rect").evaluate(el=>getComputedStyle(el).fill),"rgb(255, 158, 73)");
    assert.equal(await page.innerText("#caption strong"),"正在聆听");
    await pill.hover();
    await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===70);
    assert.match(await page.innerText("#caption"),/自动断句/);
    {
     const speech=(stage,text="")=>page.evaluate(([stage,text])=>handlers.live({payload:{
       stream:req.stream,kind:"speech",stage,text
     }}),[stage,text]);
     for(const verb of ["wait","do"]){
       await page.evaluate(verb=>handlers.progress({payload:{event:"step",verb}}),verb);
       const prior=await page.innerText("#caption");
       assert.match(prior,/可插话/);
       await speech("onset");
       assert.match(await page.innerText("#caption"),/正在听你说/);
       await speech("preview","预览文字");
       assert.match(await page.innerText("#caption"),/预览文字/);
       await speech("recognizing");
       await speech("preview","较晚返回的预览");
       assert.match(await page.innerText("#caption"),/正在理解/);
       await speech("ignored");
       assert.equal(await page.innerText("#caption"),prior);
     }
     await speech("understood","正式结果");
     await speech("preview","过期预览");
     assert.match(await page.innerText("#caption"),/正式结果/);
     await page.evaluate(()=>{
      for(const m of [{kind:"transcript",role:"agent",final:true,text:"蓝色"},{kind:"turn",state:"done"}])
       handlers.live({payload:{stream:req.stream,...m}});
     });
     assert.match(await page.innerText("#caption"),/蓝色/);
     assert.deepEqual(await page.evaluate(()=>lines),[]);
     await page.evaluate(()=>{
      window.output=options=>{
       const oldValue=localStorage.prefs;
       localStorage.prefs=JSON.stringify({...JSON.parse(oldValue),...options});
       dispatchEvent(new StorageEvent("storage",{key:"prefs",oldValue,newValue:localStorage.prefs}));
      };
      window.report=(kind,data)=>handlers.live({payload:{stream:req.stream,kind,...data}});
      output({read:true,voiceName:"local",voiceRate:1.3});
      report("transcript",{role:"agent",final:false,text:"未确认"});
      report("turn",{state:"done"});
      report("transcript",{role:"agent",final:true,text:"已完成"});
     });
     assert.deepEqual(await page.evaluate(()=>lines),[]);
     await page.evaluate(()=>{report("turn",{state:"done"});report("turn",{state:"done"});});
     assert.deepEqual(await page.evaluate(()=>lines),[["已完成","local",1.3]]);
     await page.evaluate(()=>{
      report("interrupted");
      report("transcript",{role:"agent",final:true,text:"过期回复"});
      report("turn_error",{text:"超时"});
      report("turn",{state:"done"});
      output({voiceRate:0.8});
      report("transcript",{role:"agent",final:true,text:"请补充"});
      report("turn",{state:"asked"});
      output({read:false});
      report("transcript",{role:"agent",final:true,text:"只显示文字"});
      report("turn",{state:"done"});
     });
     assert.match(await page.innerText("#caption"),/只显示文字/);
     assert.deepEqual(await page.evaluate(()=>[lines,stops,panels.includes("stop")]),
       [[["已完成","local",1.3],["请补充","local",.8]],2,false]);
     await page.evaluate(()=>{
      for(const m of [{kind:"transcript",role:"user",final:true,text:"下一句"},{kind:"turn",state:"done"}])
       handlers.live({payload:{stream:req.stream,...m}});
     });
     assert.doesNotMatch(await page.innerText("#caption"),/蓝色/);
     await page.evaluate(()=>{
      report("route",{hosted:true});
      report("transcript",{role:"user",final:true,text:"一段话"});
     });
     assert.match(await page.innerText("#caption"),/判断意图/);
     await page.evaluate(()=>report("reply_only",{}));
     assert.match(await page.innerText("#caption"),/未提交操作/);
     await page.evaluate(()=>{
      report("task",{state:"active"});
      report("speaker",{state:"other"});
     });
     assert.match(await page.innerText("#caption"),/任务已提交/);
     await page.evaluate(()=>handlers.progress({payload:{event:"step",verb:"click"}}));
     assert.match(await page.innerText("#caption"),/执行中/);
     await page.evaluate(()=>report("review",{}));
     assert.match(await page.innerText("#caption"),/正在复查/);
     await page.evaluate(()=>report("task",{state:"done"}));
     assert.match(await page.innerText("#caption"),/任务已完成/);
     await page.evaluate(()=>{
      report("task",{state:"active"});
      report("turn_error",{text:"当前画面无法核对"});
      report("task",{state:"stopped"});
     });
     assert.match(await page.innerText("#caption"),/当前画面无法核对/);
    }
   await page.mouse.move(0,0);
   await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===36);
   await checkShape([186,5,354,41]);
   assert.equal(await page.locator("#caption strong").isVisible(),true);
   assert.equal(await page.locator("#caption small").isVisible(),false);
   assert.equal(await page.locator("#stop").isVisible(),false);
   assert.deepEqual(await signal(),["none","block"]);
   // Stop with an outstanding approval. Neither a delayed confirmation
   // nor a progress callback may replace the stopped state.
   await page.evaluate(()=>{
     window.oldJournal=req.journalId;
     handlers.confirm_request({payload:{journalId:oldJournal,confirmId:"42:old",summary:"模拟确认",countdownS:10}});
   });
   assert.equal(await page.locator("#confirmBar").evaluate(el=>el.hidden),false);
   await page.evaluate(()=>{
     handlers.cancel();
     handlers.confirm_request({payload:{confirmId:"42:old",summary:"过期确认"}});
     handlers.progress({payload:{event:"answer",text:"过期回调"}});
     handlers.live({payload:{stream:req.stream,kind:"state",on:true}});
   });
   assert.equal(await page.locator("#confirmBar").evaluate(el=>el.hidden&&el.childElementCount===0),true);
   assert.match(await page.innerText("#caption"),/已停止/);
   assert.equal(await page.evaluate(()=>track.readyState),"ended");
   assert.deepEqual(await signal(),["none","none"]);
   assert.equal(await page.isDisabled("#mic"),true,"A submitted call still owns the native session");
   await page.evaluate(()=>finishLive());
   await page.waitForFunction(()=>!document.querySelector("#mic").disabled);
   assert.equal(await page.evaluate(()=>localStorage.state),"待命");
   // The native bridge can wake a click-through window without a DOM mousemove.
   await page.evaluate(()=>handlers["island-hover"]({payload:true}));
   await checkShape([5,5,535,75]);
   await page.evaluate(()=>handlers["island-hover"]({payload:false}));
   await checkShape([186,5,354,41]);
   assert.deepEqual(await surface(),[0,255,true]);
   // Overlay visibility and voice shortcut updates sync without interrupting an active live session.
   assert.deepEqual(await page.evaluate(()=>window.overlayCalls),[false]);
   assert.deepEqual(await page.evaluate(()=>window.shortcutCalls),["LeftShift+Z"]);
   await page.evaluate(()=>{
     window.req=null;
     handlers["voice-toggle"]();
   });
   await page.waitForFunction(()=>window.req,null,{timeout:4000});
   await page.evaluate(()=>handlers.confirm_request({payload:{journalId:oldJournal,confirmId:"42:old",summary:"旧任务"}}));
   assert.equal(await page.locator("#confirmBar").evaluate(el=>el.hidden),true);
   await page.evaluate(()=>{
     const oldValue=localStorage.prefs;
     localStorage.prefs=JSON.stringify({...JSON.parse(oldValue),overlayVisible:true,voiceShortcut:"Ctrl+Alt+V"});
     dispatchEvent(new StorageEvent("storage",{key:"prefs",oldValue,newValue:localStorage.prefs}));
   });
   await page.waitForFunction(()=>window.overlayCalls.at(-1)===true&&window.shortcutCalls.at(-1)==="Ctrl+Alt+V");
   assert.equal(await page.evaluate(()=>panels.includes("stop")),false,"overlayVisible and voiceShortcut must not stop an active live call");
   await page.evaluate(()=>handlers["voice-toggle"]());
   assert.equal(await page.evaluate(()=>panels.includes("stop")),true,"second voice-toggle must stop active live call");
   await page.evaluate(()=>{handlers.cancel();finishLive();});
   await page.waitForFunction(()=>!document.querySelector("#mic").disabled);
  // A double Escape consumes both presses. A cancellation also clears
  // a lone first press so a fresh call cannot be stopped by one Escape.
  const sequence=await page.evaluate(()=>{
    const start=panels.length;
    const press=()=>dispatchEvent(new KeyboardEvent("keydown",{key:"Escape"}));
    press();press();press();
    handlers.cancel();
    press();press();
    return panels.slice(start).filter(x=>x==="stop"||x==="dismiss-ink");
  });
  assert.deepEqual(sequence,["dismiss-ink","stop","dismiss-ink","dismiss-ink","stop"]);
   assert.deepEqual(errors,[]);
   console.log("PASS",provider,speech,"->",speech==="local-live"?speech:"raixis-live");
   await page.close();
  }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
