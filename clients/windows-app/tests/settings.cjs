// Run against our own local assets only. No native bridge, microphone or real user profile.
const {chromium}=require("playwright");
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
const evidence=path.resolve(process.argv[2]);
const assets=path.resolve(__dirname,"../ui");
(async()=>{
 const browser=await chromium.launch({channel:"msedge",headless:true});
 try {
  const page=await browser.newPage({viewport:{width:900,height:650}});
  const errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*",route=>{
    const u=new URL(route.request().url());
    if(u.hostname!=="settings.invalid"||!["/index.html","/app.js","/style.css","/mark.png"].includes(u.pathname))return route.abort();
    return route.fulfill({path:path.join(assets,u.pathname)});
  });
  await page.addInitScript(()=>{
    window.calls=[];
    window.__TAURI__={event:{listen(){}},core:{invoke:async(name,{req}={})=>{
      if(name==="confirmation_default")return true;
      if(!req)return;
      calls.push(req.op);
      if(req.op==="speaker"){
        if(req.action==="remove")window.savedSpeaker=false;
        return {saved:window.savedSpeaker??true};
      }
      if(req.op==="voice_profile"){
        const state=window.owner??={enrolled:false,enabled:false};
        if(req.action==="enroll"){
          if(atob(req.pcm).length!==576000)throw Error("wrong enrollment length");
          state.enrolled=true;
        }
        if(req.action==="delete")state.enrolled=state.enabled=false;
        if(req.action==="toggle")state.enabled=req.enabled;
        return {...state};
      }
      if(req.op==="memory"){
        const m=window.memory??={enabled:true,tasks:["测试任务"],preferences:[]};
        if(req.action==="toggle")m.enabled=req.enabled;
        if(req.action==="add")m.preferences.unshift(req.text);
        if(req.action==="remove")m[req.kind]=m[req.kind].filter(t=>t!==req.text);
        if(req.action==="clear"){m.tasks=[];m.preferences=[];}
        return structuredClone(m);
      }
      if(req.op==="notes"){
        const notes=window.notes??={};
        if(req.action==="add")notes[req.app]=[req.text];
        if(req.action==="remove")delete notes[req.app];
        return {choices:["Sample"],notes};
      }
      if(req.op==="whoami"){
        if(window.offline)throw new Error("服务暂不可用");
        return window.account||{signed:true,name:"示例账号",credits:123,debt:0};
      }
      if(req.op==="logout")return window.account={signed:false};
      if(req.op==="login")return window.account={signed:true,name:"示例账号",credits:0,debt:0};
      if(req.op==="screens"||req.op==="apps")return [{key:"one",label:"样例"}];
      if(req.op==="ark_status"||req.op==="seed_status")return {saved:false};
      throw new Error("unexpected command");
    }}};
  });
  const snap=name=>page.screenshot({path:path.join(evidence,name+".png")});
  await page.goto("https://settings.invalid/index.html");
  await page.waitForSelector("#modes button");
  assert.deepEqual(await page.evaluate(()=>calls.filter(x=>x==="whoami")),["whoami"]);
  assert.equal(await page.textContent("#profile"),"示例账号 · 123 积分");
  assert.match(await page.innerText("#modelSummary"),/锐识网关/);
  await snap("general");
  await page.click('[data-jump="2"]');
  assert.equal(await page.locator("[data-provider]").count(),2);
  assert.doesNotMatch(await page.innerText("body"),/DeepSeek/i);
  await snap("gateway");
  assert.equal(await page.isVisible("#login"),false);
  assert.equal(await page.isVisible("#logout"),true);
  await page.click("#logout");
  assert.equal(await page.textContent("#profile"),"未登录");
  assert.equal(await page.isVisible("#logout"),false);
  await page.click("#login");
  assert.equal(await page.textContent("#profile"),"示例账号 · 0 积分");
  await page.evaluate(()=>window.offline=true);
  await page.click("#whoami");
  assert.equal(await page.textContent("#profile"),"账号状态暂时无法确认");
  assert.match(await page.textContent("#accountNote"),/服务暂不可用/);
  await page.evaluate(()=>{window.offline=false;window.account={signed:false,expired:true}});
  await page.click("#whoami");
  assert.equal(await page.textContent("#profile"),"登录已过期，请重新登录");
  assert.equal(await page.isVisible("#login"),true);
  await page.click('[data-provider="ark"]');
  await page.waitForSelector("#arkKey");
  await page.reload();
  await page.click('[data-jump="2"]');
  assert.equal(await page.evaluate(()=>calls.includes("whoami")),false);
  await snap("direct");
  await page.fill("#arkKey","sample-do-not-store");
  await page.click("#tabs button:last-child");
  assert.equal(await page.inputValue("#arkKey"),"");
  for(const mode of ["raixis","seed","local","seed"]){
    await page.selectOption("#speech",mode);
    assert.equal(await page.isVisible("#realtime"),mode==="seed");
    assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).provider),"ark");
  }
  await snap("realtime");
  await page.click("#route");
  await page.click('[data-provider="raixis"]');
  assert.equal(await page.textContent("#profile"),"示例账号 · 123 积分");
  assert.equal(await page.evaluate(()=>calls.filter(x=>x==="whoami").length),1);
  await page.click("#tabs button:last-child");
  assert.match(await page.innerText("#routeState"),/手动/);
  await page.selectOption("#speech","raixis-live");
  assert.equal(await page.isVisible("#gatewayVoice"),true);
  assert.equal(await page.isVisible("#seedKey"),false);
  await page.check("#gatewaySpeak");
  assert.equal(await page.isVisible("#seedKey"),true);
  assert.match(await page.innerText("#speechHint"),/仅用于播报/);
  await page.uncheck("#gatewaySpeak");
  assert.equal(await page.isVisible("#seedKey"),false);
  assert.equal(await page.inputValue("#speaker"),"session");
  assert.match(await page.innerText("#speakerHint"),/通话结束即清除/);
  await snap("speaker-session");
  await page.selectOption("#speaker","saved");
  await page.waitForSelector("#speakerRemove");
  await snap("speaker-saved");
  await page.click("#speakerRemove");
  assert.equal(await page.innerText("#speakerRemove"),"确定删除");
  await page.click("#speakerRemove");
  assert.match(await page.innerText("#speakerStatus"),/尚未录入/);
  await page.selectOption("#speaker","off");
  assert.equal(await page.isVisible("#speakerSetup"),false);
  await page.selectOption("#speaker","session");
  assert.equal(await page.isVisible("#realtime"),false);
  assert.doesNotMatch(await page.innerText("#gatewayState"),/手动/);
  assert.equal(await page.isChecked("#gatewaySpeak"),false);
  await page.check("#gatewaySpeak");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).gatewaySpeak),true);
  await page.uncheck("#gatewaySpeak");
  assert.deepEqual(await page.evaluate(()=>{const p=JSON.parse(localStorage.prefs);return [p.provider,p.speech]}),["raixis","raixis-live"]);
  await snap("gateway-voice");
  await page.evaluate(()=>{
    window.opened=window.closedCount=0;
    Object.defineProperty(navigator,"mediaDevices",{value:{getUserMedia:async()=>{
      ++opened;return {getTracks:()=>[{stop(){++closedCount;}}]};
    }}});
    window.MediaRecorder=class {
      start(){this.state="recording";window.capture=this;}
      stop(){this.state="inactive";queueMicrotask(()=>this.onstop());}
    };
    window.OfflineAudioContext=class {
      async decodeAudioData(){return {getChannelData:()=>new Float32Array(288000)};}
    };
  });
  assert.equal(await page.isVisible("#personalVoice"),false);
  await page.selectOption("#speech","local");
  assert.equal(await page.isVisible("#personalVoice"),true);
  assert.equal(await page.isDisabled("#ownerOnly"),true);
  await page.click("#voicePrepare");
  assert.equal(await page.evaluate(()=>opened),0);
  await page.click("#voiceRecord");
  await page.click("#voiceCancel");
  assert.equal(await page.evaluate(()=>owner.enrolled),false);
  assert.equal(await page.evaluate(()=>closedCount>0),true);
  await page.click("#voiceRecord");
  await page.evaluate(()=>capture.stop());
  await page.waitForFunction(()=>!document.querySelector("#ownerOnly").disabled);
  assert.equal(await page.isChecked("#ownerOnly"),false);
  await page.check("#ownerOnly");
  await page.waitForFunction(()=>owner.enabled);
  await snap("voice-profile");
  await page.click("#voiceDelete");
  await page.click("#voiceCancel");
  assert.equal(await page.evaluate(()=>owner.enabled),true);
  await page.click("#voiceDelete");
  await page.click("#voiceDelete");
  assert.equal(await page.evaluate(()=>owner.enrolled),false);
  await page.selectOption("#speech","seed");
  await page.evaluate(()=>localStorage.prefs=JSON.stringify({...JSON.parse(localStorage.prefs),provider:"deepseek"}));
  await page.reload();
  await page.click('[data-jump="2"]');
  await page.waitForSelector("#chooseProvider");
  assert.equal(await page.isVisible("#arkPanel"),false);
  assert.equal(await page.isVisible("#raixisPanel"),false);
  assert.deepEqual(await page.evaluate(()=>calls),["seed_status"]);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).provider),"deepseek");
  await page.click('[data-provider="raixis"]');
  await page.setViewportSize({width:750,height:550});
  for(const i of [0,1,2,3]){
    await page.click('[data-page="'+i+'"]');
    const buttons=page.locator("#tabs button");
    for(let j=0;j<Math.max(1,await buttons.count());j++){
      if(await buttons.count())await buttons.nth(j).click();
      assert.equal(await page.evaluate(()=>document.querySelector("article").scrollWidth<=document.querySelector("article").clientWidth),true);
    }
  }
  await page.click('[data-page="2"]');
  await page.waitForSelector("#memoryOn:enabled");
  assert.equal(await page.isChecked("#memoryOn"),true);
  await page.uncheck("#memoryOn");
  await page.click('[data-page="0"]');
  await page.click('[data-page="2"]');
  await page.waitForSelector("#memoryOn:enabled");
  assert.equal(await page.isChecked("#memoryOn"),false);
  await page.check("#memoryOn");
  await page.fill("#memoryText","默认用中文回复 <b>示例</b>");
  await page.press("#memoryText","Enter");
  assert.match(await page.innerText("#memoryList"),/<b>示例<\/b>/);
  assert.equal(await page.locator("#memoryList b").count(),0);
  assert.doesNotMatch(await page.evaluate(()=>JSON.stringify(localStorage)),/测试任务|默认用中文回复/);
  await page.selectOption("#noteApp","Sample");
  await page.fill("#noteText","只在这个应用里生效");
  await page.click("#noteAdd");
  await page.locator("#memoryOn").scrollIntoViewIfNeeded();
  await snap("memory");
  await page.click("#memoryList button");
  assert.doesNotMatch(await page.innerText("#memoryList"),/默认用中文回复/);
  await page.click("#memoryClear");
  await page.click("#memoryCancel");
  assert.match(await page.innerText("#memoryList"),/测试任务/);
  await page.click("#memoryClear");
  await page.click("#memoryClear");
  assert.match(await page.innerText("#memoryList"),/还没有/);
  assert.match(await page.innerText("#noteList"),/只在这个应用/);
  await page.click("#noteList button");
  await page.click("#noteList button");
  assert.equal(await page.innerText("#noteList"),"");
  await page.uncheck("#memoryOn");
  await page.fill("#memoryText","尚未添加");
  await page.click('[data-page="0"]');
  assert.equal(await page.inputValue("#memoryText"),"");
  assert.deepEqual(errors,[]);
  console.log("PASS memory default on, opt-out, display, deletion, clear, notes, privacy and draft reset");
  console.log("PASS account startup, login/logout, refresh, expiry, offline, service choice, settings navigation, independent speech, draft clearing, stale selection, minimum layout");
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
