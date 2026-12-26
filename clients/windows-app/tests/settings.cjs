// Run against our own local assets only. No native bridge, microphone or real user profile.
const {chromium}=require("playwright");
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
const evidence=path.resolve(process.argv[2]);
const assets=path.resolve(__dirname,"../ui");
(async()=>{
 const browser=await chromium.launch({channel:process.platform==="win32"?"msedge":"chrome",headless:true});
 try {
  const page=await browser.newPage({viewport:{width:900,height:650}});
  const errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*",route=>{
    const u=new URL(route.request().url());
    if(u.hostname!=="settings.invalid"||!["/index.html","/app.js","/style.css","/mark.png","/wechat-feedback-qr.png"].includes(u.pathname))return route.abort();
    return route.fulfill({path:path.join(assets,u.pathname)});
  });
  await page.addInitScript(()=>{
    window.calls=[];
    window.owner=JSON.parse(sessionStorage.getItem("ownerFixture")||"null");
    window.micRequests=0;
    if(sessionStorage.loggedOut)window.account={signed:false};
    navigator.mediaDevices.getUserMedia=async()=>{window.micRequests++;throw Error("offline");};
    navigator.mediaDevices.enumerateDevices=async()=>[
      {kind:"audioinput",deviceId:"test-a",label:"样例麦克风"},
      {kind:"audiooutput",deviceId:"test-b",label:"音箱"}
    ];
    window.samples=[];
    window.SpeechSynthesisUtterance=class{constructor(text){this.text=text;}};
    Object.defineProperty(window,"speechSynthesis",{value:Object.assign(new EventTarget(),{
      getVoices:()=>[{voiceURI:"remote",name:"在线",localService:false,default:true},
        {voiceURI:"one",name:"本机声音 A",lang:"zh-CN",localService:true},
        {voiceURI:"two",name:"本机声音 B",lang:"zh-CN",localService:true}],
      speak:line=>samples.push([line.voice.voiceURI,line.rate]),cancel:()=>samples.push("cancel")
    })});
    window.modelReady=!!sessionStorage.testModelInstalled;
    window.prepares=0;
    window.__TAURI__={event:{listen(name,fn){if(name==="voice-model-progress")window.modelProgress=fn;}},core:{invoke:async(name,args={})=>{
      const {req}=args||{};
      if(name==="island_activity")return window.islandActive===true;
      if(name==="official_build")return localStorage.edition!=="opensource";
      if(name==="set_overlay_visible"){(window.overlayCalls??=[]).push(Boolean(args.visible));return Boolean(args.visible);}
      if(name==="set_voice_shortcut"){(window.shortcutCalls??=[]).push(String(args.spec??""));return String(args.spec??"");}
      if(name==="set_voice_shortcut_suspended"){(window.shortcutSuspended??=[]).push(Boolean(args.suspended));return null;}
      if(!req)return;
      calls.push(req.op);
      if(/^(ark|deepseek|bailian|openai|anthropic|gemini|openrouter|openai-compatible)_(status|save|verify|remove)$/.test(req.op)){
        const [provider,op]=req.op.split("_");
        const store=window.keysSaved??={};
        if(op==="save"){
          if(req.key!=="synthetic")throw Error("unexpected key");
          store[provider]=true;
        }
        if(op==="remove")store[provider]=false;
        if(op==="verify"&&provider==="openai-compatible"&&!req.baseUrl)throw Error("missing baseUrl");
        return {saved:!!store[provider],...(op==="verify"?{status:200,visible:true}:{})};
      }
      if(req.op==="asr_model"){
        if(req.action==="install")window.downloaded=req.asrModel;
        return {installed:window.downloaded===req.asrModel};
      }
      if(req.op==="speaker"){
        if(req.action==="remove")window.savedSpeaker=false;
        return {saved:window.savedSpeaker??true};
      }
      if(req.op==="voice_profile"){
        const state=window.owner??={enrolled:false,enabled:false,broken:false,migrated:false};
        if(req.action==="prepare"){
          ++window.prepares;
          sessionStorage.prepareCount=String(Number(sessionStorage.prepareCount||0)+1);
          await new Promise((resolve,reject)=>{window.finishModel=resolve;window.failModel=reject;});
          window.modelReady=true;sessionStorage.testModelInstalled="1";
        }
        if(req.action==="enroll"){
          if(atob(req.pcm).length!==480000)throw Error("wrong enrollment length");
          state.enrolled=true;
          state.migrated=state.broken=false;
          if(req.enabled===true)state.enabled=true;
        }
        if(req.action==="delete")state.enrolled=state.enabled=state.migrated=false;
        if(req.action==="toggle")state.enabled=req.enabled;
        return {...state,modelReady:window.modelReady};
      }
      if(req.op==="memory"){
        const m=window.memory??={enabled:true,tasks:["测试任务"],preferences:[]};
        if(req.action==="toggle")m.enabled=req.enabled;
        if(req.action==="add")m.preferences.unshift(req.text);
        if(req.action==="edit"){
          const idx=m.preferences.indexOf(req.old_text);
          if(idx>=0)m.preferences[idx]=req.text;
        }
        if(req.action==="remove")m[req.kind]=m[req.kind].filter(t=>t!==req.text);
        if(req.action==="clear"){m.tasks=[];m.preferences=[];}
        return structuredClone(m);
      }
      if(req.op==="notes"){
        const notes=window.notes??={};
        if(req.action==="add")(notes[req.app]??=[]).push(req.text);
        if(req.action==="update"&&notes[req.app])notes[req.app][req.index]=req.text;
        if(req.action==="remove_line"&&notes[req.app]){
          notes[req.app].splice(req.index,1);
          if(!notes[req.app].length)delete notes[req.app];
        }
        if(req.action==="remove")delete notes[req.app];
        return {choices:["Sample"],notes};
      }
      if(req.op==="funnel")return {ok:true,stage:req.stage};
      if(req.op==="whoami"){
        if(window.offline)throw new Error("服务暂不可用");
        return window.account||{signed:true,name:"示例账号",credits:123,debt:0};
      }
      if(req.op==="logout")return window.account={signed:false};
      if(req.op==="login")return window.account={signed:true,name:"示例账号",credits:0,debt:0};
      if(req.op==="apps")return window.apps||[{key:"one",label:"记事本"}];
      if(req.op==="screens")return [{key:"one",label:"显示器 1"}];
      if(req.op==="version_info")return window.versionInfo||{version:"0.0.25",bundled_version:"0.0.25",patch_version:null,patch_healthy:false};
      if(req.op==="update_check")return {status:"available",kind:"brain_patch",current:"0.0.25",version:"0.0.25.1",size:1048576};
      if(req.op==="update_apply"){
        window.versionInfo={version:"0.0.25.1",bundled_version:"0.0.25",patch_version:"0.0.25.1",patch_healthy:false};
        return {status:"applied",version:"0.0.25.1",current:"0.0.25",files:42};
      }
      if(req.op==="history")return {items:[
        {id:"a",title:"整理今天的会议纪要",status:"done",mode:"drive",scope:"记事本",startedAt:Date.now(),durationMs:8600,result:"已整理出三项待办，并按截止日期排序。",provider:"raixis"},
        {id:"b",title:"查找上周的项目周报",status:"stopped",mode:"background",scope:"文件资源管理器",startedAt:Date.now()-120000,result:"已停止",provider:"raixis"}
      ]};
      if(req.op==="feedback_qr")return window.feedbackQrResp||{ok:true,source:"remote",dataUrl:""};
      throw new Error("unexpected command: "+req.op);
    }}};
  });
  page.setDefaultTimeout(6000);
  const snap=name=>page.screenshot({path:path.join(evidence,name+".png")});
  await page.goto("https://settings.invalid/index.html");
  await page.waitForSelector("#onboardingModal[open]");
  assert.equal(await page.textContent("#obHeading"),"登录锐识账号");
  assert.equal(await page.locator("#sourceModels,#connectionMode,#customProviderArea,#providerKey,[data-provider]").count(),0);
  assert.equal(await page.isVisible("#raixisPanel"),true);
  assert.doesNotMatch(await page.innerText("#onboardingModal"),/模型与接入方式|自有密钥|Ollama|OpenAI/);
  await page.click("#logout");
  assert.equal(await page.isVisible("#obNext"),false);
  assert.match(await page.innerText("#accountHighlights"),/看屏理解/);
  assert.match(await page.innerText("#obKeys"),/左 Shift \+ Z/);
  await snap("setup-login");
  await page.click("#login");
  await page.waitForSelector("#voiceWizardModal[open]");
  // A fresh status lookup should detect missing files without opening the microphone.
  assert.equal(await page.textContent("#vwHeading"),"录制个人声纹");
  assert.equal(await page.evaluate(()=>micRequests),0);
  assert.equal(await page.textContent("#vwStart"),"下载模型");
  assert.equal(await page.evaluate(()=>prepares),0);
  await snap("voice-model-needed");
  await page.click("#vwStart");
  await page.waitForFunction(()=>window.prepares===1);
  assert.equal(await page.isVisible("#vwCancel"),false);
  assert.equal(await page.textContent("#vwPercent"),"0%");
  assert.equal(await page.isVisible("#vwDownload"),true);
  await snap("voice-model-start");
  await page.keyboard.press("Escape");
  assert.equal(await page.isVisible("#voiceWizardModal[open]"),true);
  assert.equal(await page.isVisible("#obSharing"),false);
  assert.equal(await page.isDisabled("#vwStart"),true);
  await page.evaluate(()=>modelProgress({payload:{received:44040192,total:71441527,speaker:true}}));
  assert.equal(await page.textContent("#vwPercent"),"61%");
  assert.match(await page.textContent("#vwBytes"),/42.0 MB .*68.1 MB/);
  assert.equal(await page.isVisible(".obScriptCard"),true);
  for(const [width,height] of [[900,650],[750,550]]){
    await page.setViewportSize({width,height});
    const bar=await page.locator("#vwFoot #vwDownload").boundingBox();
    const note=await page.locator("#vwModelTitle").boundingBox();
    const btn=await page.locator("#vwStart").boundingBox();
    assert.ok(bar.y>=note.y+note.height&&Math.abs(bar.x-note.x)<1);
    assert.ok(bar.x+bar.width<btn.x&&bar.y+bar.height<=height);
    assert.equal(await page.locator("#vwFoot").evaluate(el=>el.scrollWidth<=el.clientWidth),true);
    await snap(width===900?"voice-model-progress":"voice-model-compact");
  }
  await page.setViewportSize({width:900,height:650});
  await page.evaluate(()=>failModel("下载失败，请检查网络后重试。"));
  await page.waitForSelector("#voiceWizardModal[data-stage=downloadError]");
  assert.equal(await page.isVisible("#vwCancel"),true);
  await snap("voice-model-error");
  await page.click("#vwStart");
  await page.waitForFunction(()=>window.prepares===2);
  await page.evaluate(()=>modelProgress({payload:{received:71441527,total:71441527,speaker:true}}));
  assert.match(await page.textContent("#vwModelTitle"),/校验/);
  assert.equal(await page.isVisible("#vwCancel"),false);
  assert.equal(await page.textContent("#vwStart"),"校验中…");
  await page.evaluate(()=>finishModel());
  await page.waitForSelector("#voiceWizardModal[data-stage=ready]");
  assert.equal(await page.evaluate(()=>micRequests),0);
  assert.equal(await page.isVisible("#vwModel"),false);
  assert.equal(await page.isVisible(".modelReady"),true);
  assert.equal(await page.isVisible("#vwCancel"),true);
  assert.match(await page.textContent("#vwStart"),/开始录制/);
  await snap("voice-welcome");
  await page.click("#vwCancel");
  assert.equal(await page.evaluate(()=>micRequests),0);
  await page.waitForSelector("#obNext:enabled");
  await page.evaluate(()=>window.account={signed:true,name:"示例账号",credits:123,debt:0,realtime:true});

  await page.waitForSelector("#obNext:enabled");
  assert.equal(await page.inputValue("#obTarget"),"pointer");
  assert.equal(await page.textContent("#obPermissionStep"),"3权限");
  await snap("setup-permissions");
  await page.click("#obScopes button:last-child");
  assert.equal(await page.isDisabled("#obNext"),true);
  await page.selectOption("#obTarget","one");
  await page.setViewportSize({width:750,height:550});
  await page.emulateMedia({colorScheme:"dark"});
  await snap("setup-app-dark");
  assert.equal(await page.evaluate(()=>document.querySelector("#obBody").scrollWidth<=document.querySelector("#obBody").clientWidth),true);
  await page.emulateMedia({colorScheme:"light"});
  await page.setViewportSize({width:900,height:650});
  await page.keyboard.press("Escape");
  assert.equal(await page.isVisible("#obModel"),true);
  await page.click("#obNext");
  await page.click("#vwCancel");
  await page.waitForSelector("#obNext:enabled");
  assert.equal(await page.inputValue("#obTarget"),"one");
  await page.click("#obClose");
  assert.equal(await page.evaluate(()=>localStorage.prefs),undefined);
  await page.reload();
  await page.waitForSelector("#modes button");
  assert.equal(await page.isVisible("#onboardingModal"),false);
  await snap("general");
  assert.deepEqual(await page.evaluate(()=>calls.filter(x=>x==="whoami")),["whoami"]);
  assert.equal(await page.textContent("#profile"),"示例账号 · 123 积分");
  assert.match(await page.innerText("#modelSummary"),/星图锐识/);
  assert.match(await page.innerText("#speechSummary"),/连续语音.*星图锐识/);
  assert.match(await page.innerText("#summary"),/开始共享时鼠标所在屏幕/);
  assert.equal(await page.locator('#modes button.active').getAttribute("data-mode"),"drive");
  assert.equal(await page.inputValue("#pace"),"1");
  assert.deepEqual(await page.locator("#modes button").evaluateAll(nodes=>nodes.map(b=>b.dataset.mode)),["drive","background"]);
  assert.equal(await page.isChecked("#confirmRisky"),true);
  assert.equal(await page.inputValue("#tolerance"),"standard");
  assert.equal(await page.textContent("#countdownValue"),"3 秒");
  await snap("general");
  const security=async()=>{
    await page.click('[data-page="2"]');
    await page.click("#tabs button:last-child");
    await page.waitForSelector("#confirmRisky");
  };
  await security();
  assert.equal(await page.isVisible(".prefCard #confirmRisky"),true);
  for(const [button,count] of [["Minus",2],["Plus",9]]){
    for(let i=0;i<count;i++)await page.click("#countdown"+button);
    assert.equal(await page.isDisabled("#countdown"+button),true);
  }
  await page.uncheck("#confirmRisky");
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),false);
  assert.equal(await page.textContent("#countdownValue"),"10 秒");
  await page.evaluate(()=>localStorage.prefs=JSON.stringify({confirmRisky:false,confirmTimeout:5}));
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),true);
  assert.equal(await page.textContent("#countdownValue"),"5 秒");
  await snap("confirmation-settings");
  await page.click("#countdownMinus");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).confirmRisky),false);
  await page.uncheck("#confirmRisky");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).confirmReviewed),true);
  await page.check("#confirmRisky");
  await page.reload();
  await security();
  assert.equal(await page.textContent("#countdownValue"),"4 秒");
  assert.equal(await page.isChecked("#confirmRisky"),true);
  await page.evaluate(()=>localStorage.prefs="{corrupt");
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),true);
  assert.equal(await page.textContent("#countdownValue"),"3 秒");
  await page.evaluate(()=>localStorage.removeItem("prefs"));
  await page.reload();
  await page.waitForSelector("#modes button");
  await page.click('[data-jump="2"]');
  assert.equal(await page.locator("[data-provider]").count(),0);
  assert.equal(await page.locator("#providerKey").count(),0);
  assert.equal(await page.locator("#seedKey").count(),0);
  assert.doesNotMatch(await page.innerText("body"),/DeepSeek|火山方舟|API Key|豆包|Doubao|OpenAI|Anthropic|Gemini|OpenRouter/i);
  await snap("gateway");
  assert.equal(await page.isVisible("#login"),false);
  assert.equal(await page.isVisible("#logout"),true);
  assert.equal(await page.isVisible("#recharge"),true);
  await page.evaluate(()=>window.account={signed:true,name:"示例账号",email:"demo@example.org",credits:123,debt:0,realtime:true});
  await page.click("#whoami");
  assert.equal(await page.innerText("#accountEmail"),"demo@example.org");
  await snap("account-online");
  await page.click("#logout");
  assert.equal(await page.isVisible("#recharge"),false);
  await snap("account-offline");
  assert.equal(await page.textContent("#profile"),"未登录");
  assert.equal(await page.isVisible("#logout"),false);
  assert.equal(await page.isVisible("#login"),true);
  assert.match(await page.textContent("#login"),/锐识账号/);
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
  // Local and cloud transcription share the same interaction mode selector.
  await page.click("#tabs button:last-child");
  await page.selectOption("#micDevice","test-a");
  assert.equal(await page.locator("#micDevice option").count(),2);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).micDevice),"test-a");
  await page.selectOption("#micDevice","");
  assert.equal(await page.isVisible("#speechService"),false);
  assert.deepEqual(await page.locator("#speech option").evaluateAll(els=>els.map(e=>e.value)),["raixis"]);
  await snap("voice-official");
  // A prior choice of on-device transcription must survive the upgrade.
  await page.evaluate(()=>localStorage.prefs=JSON.stringify({...JSON.parse(localStorage.prefs),speech:"local"}));
  await page.reload();
  await page.click('[data-page="1"]');
  await page.click("#tabs button:last-child");
  assert.equal(await page.inputValue("#speech"),"local");
  const speechOptions=await page.locator("#speech option").evaluateAll(els=>els.map(e=>e.value));
  assert.deepEqual(speechOptions,["local","whisper-local","raixis"]);
  await page.selectOption("#speech","whisper-local");
  assert.match(await page.innerText("#speechHint"),/127\.0\.0\.1:8178/);
  await page.selectOption("#speechLanguage","zh");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).speechLanguage),"zh");
  assert.equal(await page.isDisabled("#speechMode"),true);
  await page.selectOption("#speech","local");
  assert.equal(await page.inputValue("#asrModel"),"sensevoice:small");
  for(const model of ["qwen3-asr:0.6b","qwen3-asr:1.7b"]){
    await page.selectOption("#asrModel",model);
    await page.waitForSelector("#asrInstall:visible");
    assert.notEqual(await page.evaluate(()=>window.downloaded),model);
    await page.click("#asrInstall");
    await page.waitForFunction(()=>document.querySelector("#asrStatus").textContent.includes("已安装"));
    await page.selectOption("#speechMode","live");
    assert.equal(await page.isVisible("#gatewayVoice"),true);
    assert.match(await page.innerText("#liveDisclosure"),/仅将转写文字/);
    assert.deepEqual(await page.evaluate(()=>{const p=JSON.parse(localStorage.prefs);return [p.provider,p.speech,p.asrModel]}),["raixis","local-live",model]);
    await snap(model.endsWith("0.6b")?"qwen-small":"qwen-large");
    await page.selectOption("#speechMode","single");
    assert.equal(await page.isVisible("#gatewayVoice"),false);
  }
  await page.selectOption("#speech","raixis");
  assert.equal(await page.isVisible("#asrModel"),false);
  await page.selectOption("#speechMode","live");
  assert.match(await page.innerText("#speechHint"),/按句/);
  await page.evaluate(()=>window.account={signed:true,name:"示例账号",credits:123,debt:0,realtime:true});
  await page.click("#tabs button:first-child");
  await page.click("#whoami");
  await page.click("#tabs button:last-child");
  assert.match(await page.innerText("#speechHint"),/实时音视频/);
  assert.match(await page.innerText("#liveDisclosure"),/按时长计费/);
  await snap("voice-hosted");
  await page.evaluate(()=>window.account.qwenRealtime=true);
  await page.click("#tabs button:first-child");
  await page.click("#whoami");
  await page.click("#tabs button:last-child");
  assert.match(await page.innerText("#liveDisclosure"),/锐识.*阿里云千问.*音频.*所选画面.*停止.*Esc/);
  assert.doesNotMatch(await page.innerText("#liveDisclosure"),/最长 5 分钟/);
  assert.equal(await page.inputValue("#idlePause"),"5");
  assert.deepEqual(await page.locator("#idlePause option").allTextContents(),["关闭","1 分钟","3 分钟","5 分钟","10 分钟"]);
  await page.selectOption("#idlePause","10");
  assert.match(await page.innerText("#liveDisclosure"),/连续静默 10 分钟后自动暂停聆听/);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).idlePauseMinutes),10);
  await page.selectOption("#idlePause","0");
  assert.match(await page.innerText("#liveDisclosure"),/已关闭静默自动暂停/);
  await page.selectOption("#idlePause","5");
  await snap("voice-qwen");
  assert.equal(await page.inputValue("#speaker"),"off");
  assert.match(await page.innerText("#speakerHint"),/不区分说话人/);
  await page.selectOption("#speaker","session");
  assert.match(await page.innerText("#speakerHint"),/通话结束即清除/);
  await snap("speaker-session");
  // Unified personalVoice is visible in BOTH live and single modes (no duplicate 6s setup).
  assert.equal(await page.isVisible("#personalVoice"),true);
  assert.equal(await page.locator("#speakerSetup").count(),0);
  await page.selectOption("#speaker","saved");
  await page.waitForSelector("#voiceWizardModal[open]");
  await page.click("#vwCancel");
  assert.equal(await page.inputValue("#speaker"),"session");
  assert.equal(await page.locator("#gatewaySpeak").count(),0);
  assert.equal(await page.locator("#realtime").count(),0);
  assert.deepEqual(await page.evaluate(()=>{const p=JSON.parse(localStorage.prefs);return [p.provider,p.speech]}),["raixis","raixis-live"]);
  await snap("gateway-voice");
  assert.equal(await page.isChecked("#read"),false);
  assert.equal(await page.isDisabled("#previewVoice"),true);
  assert.deepEqual(await page.locator("#voiceName option").allTextContents(),["系统默认","本机声音 A","本机声音 B"]);
  await page.check("#read");
  await page.selectOption("#voiceName","two");
  await page.locator("#voiceRate").press("ArrowRight");
  assert.equal(await page.innerText("#rateValue"),"1.1×");
  await page.click("#previewVoice");
  await page.keyboard.press("Escape");
  assert.deepEqual(await page.evaluate(()=>samples),[["two",1.1],"cancel"]);
  assert.deepEqual(await page.evaluate(()=>{const p=JSON.parse(localStorage.prefs);return [p.read,p.voiceName,p.voiceRate]}),[true,"two",1.1]);
  await page.locator("#replyHint").scrollIntoViewIfNeeded();
  await snap("spoken-replies");
  await page.uncheck("#read");
  assert.equal(await page.isDisabled("#voiceRate"),true);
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
      async decodeAudioData(){return {getChannelData:()=>new Float32Array(240000)};}
    };
  });
  assert.equal(await page.isVisible("#personalVoice"),true);
  await page.selectOption("#speech","local");
  await page.selectOption("#speechMode","single");
  assert.equal(await page.isVisible("#personalVoice"),true);
  await page.click("#voiceRecord");
  await page.waitForSelector("#voiceWizardModal[open]");
  await page.click("#vwStart");
  await page.click("#vwCancel");
  assert.equal(await page.evaluate(()=>owner.enrolled),false);
  assert.equal(await page.evaluate(()=>closedCount>0),true);
  assert.equal(await page.isChecked("#ownerOnly"),false);
  await page.click("#voiceRecord");
  await page.click("#vwStart");
  await page.waitForFunction(()=>document.querySelector(".obScriptLine:nth-child(2)").classList.contains("active"));
  await snap("voice-recording");
  await page.evaluate(()=>capture.stop());
  await page.waitForFunction(()=>owner.enrolled&&owner.enabled);
  await snap("voice-complete");
  await page.click("#vwStart");
  assert.equal(await page.isChecked("#ownerOnly"),true);
  assert.equal(await page.inputValue("#speaker"),"saved");
  assert.equal(await page.evaluate(()=>Number(sessionStorage.prepareCount)),2,"no new download after the initial failure and retry");
  await snap("voice-profile");
  await page.click("#voiceRecord");
  await page.click("#vwCancel");
  assert.equal(await page.evaluate(()=>owner.enabled),true);
  await page.click('[data-page="3"]');
  await page.click("#openOnboarding");
  await page.click("#obNext");
  assert.equal(await page.textContent("#obHeading"),"权限与共享范围");
  assert.doesNotMatch(await page.innerText("#obBody"),/声纹/);
  await page.click("#obScopes button:last-child");
  await page.selectOption("#obTarget","one");
  await page.click("#obNext");
  assert.equal(await page.evaluate(()=>owner.enabled),true);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).speaker),"saved");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).target),"one");
  await page.evaluate(()=>window.apps=[]);
  await page.click('[data-page="0"]');
  await page.click("#showPermissions");
  await page.waitForFunction(()=>document.querySelector("#obScopeNote").textContent.includes("失效"));
  assert.equal(await page.isDisabled("#obNext"),true);
  await page.click("#obScopes button:first-child");
  await page.selectOption("#obTarget","pointer");
  await page.click("#obNext");
  await page.click('[data-page="1"]');
  await page.click("#tabs button:last-child");
  await page.click("#voiceDelete");
  await page.click("#voiceCancel");
  assert.equal(await page.evaluate(()=>owner.enabled),true);
  await page.click("#voiceDelete");
  await page.click("#voiceDelete");
  await page.waitForFunction(()=>!owner.enrolled);
  assert.equal(await page.inputValue("#speaker"),"off");
  // Legacy prefs (ark / deepseek / seed) auto-migrate cleanly to raixis / raixis-live on reload.
  await page.evaluate(()=>{
    localStorage.prefs=JSON.stringify({...JSON.parse(localStorage.prefs),provider:"ark",speech:"seed"});
  });
  await page.reload();
  await page.click('[data-jump="2"]');
  assert.deepEqual(await page.evaluate(()=>{const p=JSON.parse(localStorage.prefs);return [p.provider,p.speech]}),["raixis","raixis-live"]);
  assert.equal(await page.isVisible("#raixisPanel"),true);
  await page.click('[data-page="0"]');
  await page.click("#tabs button:last-child");
  assert.equal(await page.innerText("#voiceShortcutCap"),"左 Shift + Z");
  await page.click("#voiceShortcutCap");
  assert.equal(await page.innerText("#voiceShortcutCap"),"请按键…");
  assert.equal(await page.evaluate(()=>window.shortcutSuspended.at(-1)),true);
  // Releasing modifiers updates the pending combination without saving it.
  await page.keyboard.down("ControlLeft");
  await page.keyboard.down("AltLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"Ctrl + Alt + …");
  await page.keyboard.up("AltLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"Ctrl + …");
  await page.keyboard.up("ControlLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"请按键…");
  await page.keyboard.down("ShiftLeft");
  await page.keyboard.down("ControlLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"Ctrl + Shift + …");
  await page.keyboard.up("ControlLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"左 Shift + …");
  await page.keyboard.up("ShiftLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"请按键…");
  assert.equal(await page.evaluate(()=>window.shortcutSuspended.at(-1)),true);
  assert.equal(await page.evaluate(()=>window.shortcutCalls.at(-1)),"LeftShift+Z");
  await page.evaluate(()=>window.dispatchEvent(new KeyboardEvent("keydown",{code:"KeyV",ctrlKey:true,altKey:true,bubbles:true,cancelable:true})));
  await page.waitForFunction(()=>document.querySelector("#voiceShortcutCap").textContent==="Ctrl + Alt + V");
  assert.equal(await page.evaluate(()=>window.shortcutSuspended.at(-1)),false);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).voiceShortcut),"Ctrl+Alt+V");
  assert.equal(await page.evaluate(()=>window.shortcutCalls.at(-1)),"Ctrl+Alt+V");
  // Copy and Windows virtual desktop shortcuts must never replace the saved binding.
  const bindings=await page.evaluate(()=>window.shortcutCalls);
  for(const [code,metaKey] of [["KeyC",false],["ArrowLeft",true],["ArrowRight",true],["KeyD",true],["F4",true]]){
    await page.click("#voiceShortcutCap");
    await page.evaluate(({code,metaKey})=>window.dispatchEvent(new KeyboardEvent("keydown",{
      code,ctrlKey:true,metaKey,bubbles:true,cancelable:true
    })),{code,metaKey});
    assert.equal(await page.isVisible("#voiceShortcutNote.blocking"),true,code);
    assert.equal(await page.innerText("#voiceShortcutCap"),"Ctrl + Alt + V");
    assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).voiceShortcut),"Ctrl+Alt+V");
    assert.deepEqual(await page.evaluate(()=>window.shortcutCalls),bindings);
    assert.equal(await page.evaluate(()=>window.shortcutSuspended.at(-1)),false);
  }
  // Re-record default Left Shift + Z by clicking the keycap again.
  await page.click("#voiceShortcutCap");
  await page.evaluate(()=>{
    window.dispatchEvent(new KeyboardEvent("keydown",{code:"ShiftLeft",shiftKey:true,bubbles:true,cancelable:true}));
    window.dispatchEvent(new KeyboardEvent("keydown",{code:"KeyZ",shiftKey:true,bubbles:true,cancelable:true}));
  });
  await page.waitForFunction(()=>document.querySelector("#voiceShortcutCap").textContent==="左 Shift + Z");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).voiceShortcut),"LeftShift+Z");
  // A stored desktop shortcut must not reach the native hook on reload.
  await page.evaluate(()=>{
    localStorage.prefs=JSON.stringify({...JSON.parse(localStorage.prefs),voiceShortcut:"Ctrl+Win+D"});
  });
  await page.reload();
  await page.click("#voiceShortcutSummary");
  assert.deepEqual(await page.evaluate(()=>window.shortcutCalls),["LeftShift+Z"]);
  assert.equal(await page.innerText("#voiceShortcutCap"),"左 Shift + Z");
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
  assert.equal(await page.isChecked("#overlayVisible"),false);
  await page.check("#overlayVisible");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).overlayVisible),true);
  assert.equal(await page.evaluate(()=>window.overlayCalls.at(-1)),true);
  await page.uncheck("#overlayVisible");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).overlayVisible),false);
  assert.equal(await page.evaluate(()=>window.overlayCalls.at(-1)),false);
  await page.waitForSelector("#memoryOn:enabled");
  assert.equal(await page.isChecked("#memoryOn"),true);
  await page.uncheck("#memoryOn");
  await page.click('[data-page="0"]');
  await page.click('[data-page="2"]');
  assert.equal(await page.isChecked("#overlayVisible"),false);
  await page.check("#overlayVisible");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).overlayVisible),true);
  assert.equal(await page.evaluate(()=>window.overlayCalls.at(-1)),true);
  await page.uncheck("#overlayVisible");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).overlayVisible),false);
  assert.equal(await page.evaluate(()=>window.overlayCalls.at(-1)),false);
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
  await page.click('#memoryList button[aria-label="编辑这条偏好"]');
  await page.fill("#memoryList .inlineEdit","默认用简明中文回复");
  await page.press("#memoryList .inlineEdit","Enter");
  assert.match(await page.innerText("#memoryList"),/默认用简明中文回复/);
  await page.click('#memoryList button[aria-label="删除这条偏好"]');
  assert.doesNotMatch(await page.innerText("#memoryList"),/默认用简明中文回复/);
  await page.click("#memoryClear");
  await page.click("#memoryCancel");
  assert.match(await page.innerText("#memoryList"),/测试任务/);
  await page.click("#memoryClear");
  await page.click("#memoryClear");
  assert.match(await page.innerText("#memoryList"),/还没有/);
  assert.match(await page.innerText("#noteList"),/只在这个应用/);
  await page.click('#noteList button[aria-label="编辑这条备注"]');
  await page.fill("#noteList .inlineEdit","只在这个应用里改过一次");
  await page.press("#noteList .inlineEdit","Enter");
  assert.match(await page.innerText("#noteList"),/只在这个应用里改过一次/);
  await page.click('#noteList button[aria-label="删除这条备注"]');
  await page.click('#noteList button[aria-label="删除这条备注"]');
  assert.equal(await page.innerText("#noteList"),"");
  await page.uncheck("#memoryOn");
  await page.fill("#memoryText","尚未添加");
  await page.click('[data-page="0"]');
  assert.equal(await page.inputValue("#memoryText"),"");
  await page.click('[data-page="3"]');
  assert.equal(await page.textContent("#appVersion"),"0.0.25");
  assert.equal(await page.isVisible("#openWeChatQr"),true);
  assert.equal(await page.isVisible("#officialFeedbackCard"),true);
  assert.equal(await page.isVisible("#ossFeedbackCard"),false);
  assert.equal(await page.evaluate(()=>document.querySelector("#feedbackQrImg").complete&&document.querySelector("#feedbackQrImg").naturalWidth>0),true);
  await page.waitForFunction(()=>document.querySelector("#feedbackQrStatus").textContent.includes("云端最新群码"));
  await page.setViewportSize({width:900,height:650});
  await page.locator("#officialFeedbackCard").scrollIntoViewIfNeeded();
  await snap("about-feedback");
  await page.click("#openWeChatQr");
  await page.waitForSelector("#feedbackQrModal:not([hidden])");
  await snap("about-feedback-modal");
  await page.keyboard.press("Escape");
  assert.equal(await page.isVisible("#feedbackQrModal"),false);
  await page.setViewportSize({width:750,height:550});
  await page.click("#checkUpdate");
  assert.equal(await page.isVisible("#applyUpdate"),true);
  await page.click("#applyUpdate");
  assert.equal(await page.textContent("#appVersion"),"0.0.25.1（热更新）");
  assert.deepEqual(errors,[]);
  console.log("PASS memory default on, opt-out, display, deletion, clear, notes, privacy and draft reset");
  console.log("PASS Raixis-only account startup, login/logout, refresh, expiry, offline, legacy migration, voice modes, minimum layout");
  await page.evaluate(()=>localStorage.edition="opensource");
  await page.reload();
  await page.waitForSelector("#onboardingModal[open]");
  assert.equal(await page.textContent("#obHeading"),"模型与接入方式");
  assert.equal(await page.isVisible("#ollamaPanel"),true);
  await page.setViewportSize({width:900,height:650});
  await snap("setup-oss");
  await page.fill("#ollamaBaseUrl","invalid");
  await page.press("#ollamaBaseUrl","Tab");
  assert.equal(await page.isDisabled("#obNext"),true);
  await page.fill("#ollamaBaseUrl","https://model.example.org/v1?token=synthetic");
  await page.press("#ollamaBaseUrl","Tab");
  await page.click("#obNext");
  assert.match(await page.innerText("#obDisclosure"),/model\.example\.org/);
  assert.doesNotMatch(await page.innerText("#obDisclosure"),/synthetic/);
  await page.click("#obBack");
  await page.fill("#ollamaBaseUrl","");
  await page.press("#ollamaBaseUrl","Tab");
  await page.click('[data-provider="ark"]');
  assert.equal(await page.isDisabled("#obNext"),true);
  await page.click('[data-provider="ollama"]');
  await page.click("#obNext");
  await page.waitForSelector("#obNext:enabled");
  assert.match(await page.innerText("#obDisclosure"),/本机 Ollama/);
  await page.click("#obNext");
  await page.click('[data-jump="2"]');
  const modeLabels=await page.locator("#connectionMode button").allTextContents();
  assert.match(modeLabels[0],/自有密钥/);
  assert.match(modeLabels[1],/锐识.*可选/);
  assert.equal(await page.isVisible("#raixisPanel"),false);
  assert.equal(await page.evaluate(()=>calls.includes("whoami")),false);
  assert.equal(await page.inputValue("#ollamaModel"),"qwen3-vl:4b-instruct");
  await page.fill("#ollamaModel","my-local-vision:latest");
  await page.press("#ollamaModel","Tab");
  await page.fill("#ollamaBaseUrl","http://127.0.0.1:18080/v1");
  await page.press("#ollamaBaseUrl","Tab");
  await snap("source-local");
  await page.click('[data-page="2"]');
  assert.equal(await page.isVisible("#memoryPanel"),false);
  await page.click('[data-page="1"]');
  // OpenAI-compatible supports keyless verification once Base URL is configured.
  await page.click('[data-provider="openai-compatible"]');
  assert.equal(await page.isDisabled("#keyVerify"),true);
  await page.fill("#providerModel","qwen3-vl:8b");
  await page.press("#providerModel","Tab");
  await page.fill("#providerBaseUrl","http://127.0.0.1:8000/v1");
  await page.press("#providerBaseUrl","Tab");
  assert.equal(await page.isDisabled("#keyVerify"),false);
  await page.click("#keyVerify");
  assert.match(await page.innerText("#keyNote"),/密钥有效/);
  for(const provider of ["ark","deepseek","bailian","openai","anthropic","gemini","openrouter"]){
    await page.click('[data-provider="'+provider+'"]');
    assert.equal(await page.isDisabled("#keyVerify"),true);
    await page.fill("#providerModel","custom-"+provider);
    await page.press("#providerModel","Tab");
    await page.fill("#providerBaseUrl","https://proxy.example.test/"+provider+"/v1");
    await page.press("#providerBaseUrl","Tab");
    await page.fill("#providerKey","synthetic");
    await page.click("#keySave");
    assert.equal(await page.inputValue("#providerKey"),"");
    assert.doesNotMatch(await page.evaluate(()=>JSON.stringify(localStorage)),/synthetic/);
    await page.click("#keyVerify");
    assert.match(await page.innerText("#keyNote"),/密钥有效/);
    if(provider==="ark"||provider==="deepseek")await snap("source-"+provider);
    await page.click("#keyRemove");
    assert.equal(await page.isDisabled("#keyVerify"),true);
    await page.fill("#providerKey","unsaved");
    await page.click("#tabs button:last-child");
    assert.equal(await page.inputValue("#providerKey"),"");
    assert.equal(await page.isDisabled("#speechMode"),true);
    assert.equal(await page.inputValue("#speech"),"local");
    await page.click("#tabs button:first-child");
  }
  assert.equal(await page.evaluate(()=>document.querySelector("article").scrollWidth<=document.querySelector("article").clientWidth),true);
  await page.reload();
  await page.click('[data-jump="2"]');
  assert.match(await page.innerText("#keyTitle"),/OpenRouter/);
  assert.equal(await page.inputValue("#providerModel"),"custom-openrouter");
  assert.equal(await page.inputValue("#providerBaseUrl"),"https://proxy.example.test/openrouter/v1");
  assert.equal(await page.evaluate(()=>calls.includes("whoami")),false);
  await page.click('[data-provider="ollama"]');
  assert.equal(await page.inputValue("#ollamaModel"),"my-local-vision:latest");
  assert.equal(await page.inputValue("#ollamaBaseUrl"),"http://127.0.0.1:18080/v1");
  await page.click('#connectionMode [data-provider="raixis"]');
  assert.equal(await page.isVisible("#raixisPanel"),true);
  assert.equal(await page.evaluate(()=>calls.includes("whoami")),true);
  await page.click('[data-page="3"]');
  assert.equal(await page.isVisible("#openWeChatQr"),false);
  assert.equal(await page.isVisible("#officialFeedbackCard"),false);
  assert.equal(await page.isVisible("#ossFeedbackCard"),true);
  assert.equal(await page.evaluate(()=>calls.includes("feedback_qr")),false);
  await snap("source-about-feedback");
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),true);
  await page.uncheck("#confirmRisky");
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),false);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).confirmRisky),true);
  await page.evaluate(()=>localStorage.edition="official");
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),true);
  await page.evaluate(()=>{
    const original=Storage.prototype.setItem;
    Storage.prototype.setItem=function(key,value){
      if(key==="prefs")throw new Error("unavailable");
      original.call(this,key,value);
    };
  });
  await page.click("#confirmRisky");
  assert.equal(await page.isChecked("#confirmRisky"),true);
  assert.match(await page.$eval("#confirmRisky",el=>el.validationMessage),/未保存/);
  await page.evaluate(()=>sessionStorage.failPrefsRead="1");
  await page.addInitScript(()=>{
    const original=Storage.prototype.getItem;
    Storage.prototype.getItem=function(key){
      if(key==="prefs"&&sessionStorage.failPrefsRead)throw new Error("unavailable");
      return original.call(this,key);
    };
  });
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),true);
  assert.equal(await page.textContent("#countdownValue"),"3 秒");
  assert.deepEqual(errors,[]);
  console.log("PASS source build local model, direct keys, disclosure, settings separation and optional account");
  await page.evaluate(()=>sessionStorage.removeItem("failPrefsRead"));
  // Reinstall on the same PC: old device template and stale island state.
  await page.evaluate(()=>{
    localStorage.clear();
    localStorage.state="处理中";
    sessionStorage.ownerFixture=JSON.stringify({enrolled:false,enabled:false,broken:false,migrated:true});
    sessionStorage.loggedOut="1";
  });
  await page.reload();
  await page.waitForSelector("#login:enabled");
  await page.waitForSelector("#voiceRecord:enabled",{state:"attached"});
  assert.equal(await page.isVisible("#voiceWizardModal"),false,"legacy file must not interrupt first login");
  await page.click("#login");
  await page.waitForSelector("#voiceWizardModal[open]");
  assert.equal(await page.textContent("#vwHeading"),"录制个人声纹");
  assert.match(await page.textContent("#vwIntro"),/替换/);
  assert.equal(await page.isVisible("#vwSteps"),true);
  assert.equal(await page.evaluate(()=>micRequests),0);
  assert.equal(await page.evaluate(()=>prepares),0);
  assert.equal(await page.isVisible("#vwModel"),false);
  assert.match(await page.textContent("#vwStart"),/开始录制/);
  await snap("voice-first-existing");
  await page.evaluate(()=>window.islandActive=true);
  await page.click("#vwStart");
  await page.waitForSelector("#voiceWizardModal[data-stage=busy]");
  assert.equal(await page.evaluate(()=>micRequests),0);
  assert.doesNotMatch(await page.innerText("#vwBody"),/录制未完成/);
  await page.evaluate(()=>{
    window.islandActive=false;
    navigator.mediaDevices.getUserMedia=async()=>{++micRequests;return {getTracks:()=>[{stop(){}}]};};
    window.MediaRecorder=class{
      start(){this.state="recording";}
      stop(){this.state="inactive";queueMicrotask(()=>this.onstop());}
    };
  });
  await page.click("#vwStart");
  await page.waitForSelector("#voiceWizardModal[data-stage=recording]");
  assert.equal(await page.evaluate(()=>micRequests),1);
  await snap("voice-first-recording");
  await page.click("#vwCancel");
  await page.waitForSelector("#obSharing");
  assert.equal(await page.evaluate(()=>owner.migrated&&!owner.enrolled),true);
  await page.evaluate(()=>{
    sessionStorage.removeItem("loggedOut");
    sessionStorage.removeItem("ownerFixture");
    localStorage.prefs=JSON.stringify({provider:"raixis",speaker:"saved"});
  });
  await page.reload();
  await page.waitForSelector("#voiceRecord:enabled",{state:"attached"});
  assert.equal(await page.isVisible("#voiceWizardModal"),false,"preference alone is not an old template");
  assert.equal(await page.isVisible("#voiceWarning"),false);
  console.log("PASS first login with legacy template, stale busy flag, active call, retry and missing template");
  await page.evaluate(()=>{
    localStorage.removeItem("edition");
    localStorage.prefs=JSON.stringify({provider:"raixis",speaker:"saved",speech:"raixis-live"});
    sessionStorage.ownerFixture=JSON.stringify({enrolled:false,enabled:false,broken:false,migrated:true});
  });
  await page.reload();
  await page.waitForSelector("#voiceWizardModal[open]");
  assert.match(await page.textContent("#vwHeading"),/当前声纹不可用，请重新录制/);
  await snap("voice-upgrade");
  await page.click("#vwCancel");
  assert.equal(await page.evaluate(()=>micRequests),0);
  assert.equal(await page.isVisible("#voiceWarning"),true);
  await snap("voice-reminder");
  await page.click("#repairVoice");
  await page.click("#vwStart");
  await page.waitForSelector("#voiceWizardModal[data-stage=error]");
  await snap("voice-failed");
  await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).speaker),"saved");
  await page.evaluate(()=>sessionStorage.ownerFixture=JSON.stringify({enrolled:false,enabled:false,broken:true,migrated:false}));
  await page.reload();
  await page.waitForSelector("#voiceWizardModal[open]");
  await page.evaluate(()=>{
    navigator.mediaDevices.getUserMedia=async()=>({getTracks:()=>[{stop(){}}]});
    window.MediaRecorder=class{
      start(){this.state="recording";window.take=this;}
      stop(){this.state="inactive";queueMicrotask(()=>this.onstop());}
    };
    window.OfflineAudioContext=class{async decodeAudioData(){return {getChannelData:()=>new Float32Array(240000)};}};
  });
  await page.click("#vwStart");
  await page.waitForFunction(()=>!!window.take);
  await page.evaluate(()=>take.stop());
  await page.waitForSelector("#voiceWizardModal[data-stage=done]");
  await page.click("#vwStart");
  assert.equal(await page.isVisible("#voiceWarning"),false);
  await page.evaluate(()=>sessionStorage.ownerFixture=JSON.stringify(owner));
  await page.reload();
  await page.waitForSelector("#voiceRecord:enabled",{state:"attached"});
  assert.equal(await page.isVisible("#voiceWizardModal"),false);
  assert.equal(await page.isVisible("#voiceWarning"),false);
  assert.deepEqual(errors,[]);
  console.log("PASS first-login opt-in, migration, broken profiles, skip, retry, replacement and valid profile");
  await page.evaluate(()=>{window.account={signed:true,name:"示例账号",credits:123,debt:0,realtime:true,qwenRealtime:true};});
  await page.click('[data-page="1"]');
  await page.click("#whoami");
  await page.waitForFunction(()=>document.querySelector("#speechHint").textContent.includes("千问"));
  for(const [group,tab,name] of [[0,0,"general"],[0,1,"shortcuts"],[1,0,"models"],[1,1,"voice"],[2,0,"privacy"],[2,1,"safety"],[3,0,"about"],[4,0,"history"]]){
    await page.click('[data-page="'+group+'"]');
    if(tab)await page.click("#tabs button:last-child");
    if(group===2&&!tab)await page.waitForSelector("#memoryOn:enabled");
    if(group===3)await page.waitForSelector("#feedbackQrStatus:not(:empty)");
    if(group===4)await page.waitForSelector(".historyItem");
    await page.evaluate(()=>document.querySelector("article").scrollTop=0);
    await snap("page-"+name);
    const extra=await page.evaluate(()=>{const a=document.querySelector("article");return a.scrollHeight-a.clientHeight;});
    if(extra>0){
      await page.setViewportSize({width:900,height:650+extra+12});
      await snap("full-"+name);
      await page.setViewportSize({width:900,height:650});
    }
  }
  assert.deepEqual(errors,[]);
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
