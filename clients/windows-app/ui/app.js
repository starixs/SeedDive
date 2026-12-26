const { invoke } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;
const $ = id => document.getElementById(id);
const panel = action => invoke("panel", {action});
const request = (op, options = {}) => invoke("request", {req: sessionOptions(options,op)});
const continuous=p=>p.speech==="raixis-live"||p.speech==="local-live";
const onDevice=p=>p.speech==="local"||p.speech==="local-live";
// Playback is local to the WebView. Never pass installed voice identifiers or UI-only prefs to the service.
function sessionOptions({voiceName,voiceRate,read,micDevice,uiLanguage,dailyUpdates,confirmTimeout,overlayVisible,voiceShortcut,idlePauseMinutes,...options},op) {return {...options,op};}
const DEFAULT_IDLE_PAUSE_MINUTES=5;
const IDLE_PAUSE_OPTIONS=[0,1,3,5,10];
function normalizeIdlePauseMinutes(value){
  const n=Number(value);
  return IDLE_PAUSE_OPTIONS.includes(n)?n:DEFAULT_IDLE_PAUSE_MINUTES;
}
const DEFAULT_VOICE_SHORTCUT="LeftShift+Z";
const SHORTCUT_KEY_NAMES={
  Space:"Space",Enter:"Enter",Tab:"Tab",Backspace:"Backspace",Delete:"Delete",
  Home:"Home",End:"End",PageUp:"PageUp",PageDown:"PageDown",
  Up:"↑",Down:"↓",Left:"←",Right:"→",
  Backquote:"`",Minus:"-",Equal:"=",BracketLeft:"[",BracketRight:"]",
  Backslash:"\\",Semicolon:";",Quote:"'",Comma:",",Period:".",Slash:"/"
};
const BLOCKED_WIN_SHORTCUTS=new Set([
  "Ctrl+Shift+Space","Ctrl+C","Ctrl+V","Ctrl+X","Ctrl+Z","Ctrl+Y","Ctrl+A","Ctrl+S",
  "Ctrl+P","Ctrl+N","Ctrl+O","Ctrl+F","Ctrl+W","Ctrl+T","Ctrl+Tab","Ctrl+Shift+Z",
  "Ctrl+Shift+Esc","Ctrl+Alt+Delete","Alt+F4","Alt+Tab","Win+L","Win+D","Win+E",
  "Win+R","Win+Tab","Win+V","Win+Shift+S","Win+Space",
  "Ctrl+Win+Left","Ctrl+Win+Right","Ctrl+Win+D","Ctrl+Win+F4"
]);
function voiceShortcutDisplay(spec){
  if(!spec)return "未设置";
  return spec.split("+").map(part=>part==="LeftShift"?"左 Shift":(SHORTCUT_KEY_NAMES[part]||part)).join(" + ");
}
function codeToShortcutKey(code){
  if(!code)return "";
  if(/^Key[A-Z]$/.test(code))return code.slice(3);
  if(/^Digit[0-9]$/.test(code))return code.slice(5);
  if(/^F([1-9]|1[0-2])$/.test(code))return code;
  if(/^Arrow(Up|Down|Left|Right)$/.test(code))return code.slice(5);
  if(Object.hasOwn(SHORTCUT_KEY_NAMES,code))return code;
  return "";
}
function voiceShortcutConflict(spec){
  if(!spec)return null;
  const parts=spec.split("+");
  const key=parts[parts.length-1];
  const mods=new Set(parts.slice(0,-1));
  if(key==="Escape"||key==="Esc")return {blocking:true,message:"Esc 固定用于急停（双击停止所有任务）。"};
  if(spec==="Ctrl+Shift+Space")return {blocking:true,message:"与「打开指令框（Ctrl + Shift + Space）」冲突，请更换组合键。"};
  const isFn=/^F([1-9]|1[0-2])$/.test(key);
  const hasStrong=mods.has("Ctrl")||mods.has("Alt")||mods.has("Win")||mods.has("LeftShift");
  if(!hasStrong&&!isFn){
    return {blocking:true,message:"请加上 Ctrl、Alt、Win 或使用左 Shift（也支持 F1–F12），避免正常打字时误触。"};
  }
  if(BLOCKED_WIN_SHORTCUTS.has(spec)){
    return {blocking:true,message:voiceShortcutDisplay(spec)+" 已被系统或常用应用占用，请更换组合键。"};
  }
  if(spec==="Ctrl+Space"){
    return {blocking:false,message:"Ctrl + Space 也可能用于切换输入法，如有冲突可更换其他组合键。"};
  }
  return null;
}
function normalizeVoiceShortcut(value){
  if(typeof value!=="string")return DEFAULT_VOICE_SHORTCUT;
  const trimmed=value.trim();
  if(!trimmed)return "";
  const conflict=voiceShortcutConflict(trimmed);
  return conflict?.blocking?DEFAULT_VOICE_SHORTCUT:trimmed;
}
const names = {drive:"前台",background:"后台"};
const providers = {
  ollama:"本机 Ollama",
  "openai-compatible":"自定义（OpenAI 兼容）",
  ark:"火山方舟北京区",
  deepseek:"DeepSeek",
  bailian:"千问",
  openai:"OpenAI",
  anthropic:"Anthropic",
  gemini:"Gemini",
  openrouter:"OpenRouter",
  raixis:"星图锐识（可选）"
};
const directModels = {
  ark:"coze-2-2-turbo-261215",
  deepseek:"deepseek-flash",
  bailian:"qwen3-vl-plus",
  openai:"gpt-6-luna",
  anthropic:"claude-haiku-5-5",
  gemini:"gemini-3.1-flash-lite",
  openrouter:"anthropic/claude-haiku-5.5",
  "openai-compatible":""
};
const defaultBaseUrls = {
  ollama:"http://localhost:11434/v1",
  ark:"https://ark.cn-beijing.volces.com/api/v3",
  deepseek:"https://api.deepseek.com",
  bailian:"https://maas.qianwenaiapi.com/compatible-mode/v1",
  openai:"https://api.openai.com/v1",
  anthropic:"https://api.anthropic.com/v1",
  gemini:"https://generativelanguage.googleapis.com/v1beta",
  openrouter:"https://openrouter.ai/api/v1",
  "openai-compatible":""
};
const isDirect=provider=>Object.hasOwn(directModels,provider);
const keyOptional=provider=>provider==="openai-compatible";
function effectiveModel(p){
  if(p.provider==="ollama")return (p.providerModels?.ollama||p.ollamaModel||"").trim();
  if(isDirect(p.provider))return (p.providerModels?.[p.provider]||"").trim()||directModels[p.provider];
  return "";
}
function effectiveBaseUrl(p){
  if(official||p.provider==="raixis")return "";
  return (p.providerBaseUrls?.[p.provider]||"").trim();
}
function cleanStringMap(value){
  if(!value||typeof value!=="object"||Array.isArray(value))return {};
  const out={};
  for(const [k,v] of Object.entries(value)){
    if(Object.hasOwn(providers,k)&&typeof v==="string"&&v.trim())out[k]=v.trim();
  }
  return out;
}
let official=true;
// Keep a locally chosen destination and sharing scope separate from the official app.
const prefKey=()=>official?"prefs":"prefs-oss";
const defaults = {mode:"drive",scope:"screen",target:"pointer",label:"开始共享时鼠标所在屏幕",
  confirmRisky:false,confirmTimeout:5,pace:1,tolerance:"standard",pointer:true,read:false,speaker:"off",speech:"raixis-live",provider:"raixis",providerModels:{},providerBaseUrls:{},uiLanguage:"system",dailyUpdates:false,overlayVisible:false,voiceShortcut:DEFAULT_VOICE_SHORTCUT,idlePauseMinutes:DEFAULT_IDLE_PAUSE_MINUTES};
function prefs(raw=localStorage.getItem(prefKey())) {
  const p={...defaults,...JSON.parse(raw || "{}")};
  if(!["drive","background"].includes(p.mode))p.mode="drive";
  delete p.drive;
  p.read=p.read===true;
  p.dailyUpdates=p.dailyUpdates===true;
  p.overlayVisible=p.overlayVisible===true;
  p.voiceShortcut=normalizeVoiceShortcut(p.voiceShortcut);
  p.idlePauseMinutes=normalizeIdlePauseMinutes(p.idlePauseMinutes);
  p.confirmTimeout=Number.isFinite(Number(p.confirmTimeout))?Math.max(1,Math.min(10,Math.round(Number(p.confirmTimeout)))):5;
  if(!["system","zh-Hans","en"].includes(p.uiLanguage))p.uiLanguage="system";
  p.voiceName=typeof p.voiceName==="string"?p.voiceName:"";
  p.voiceRate=Number.isFinite(p.voiceRate)?Math.max(.5,Math.min(1.5,p.voiceRate)):1;
  p.providerModels=cleanStringMap(p.providerModels);
  p.providerBaseUrls=cleanStringMap(p.providerBaseUrls);
  if(typeof p.ollamaModel==="string"&&p.ollamaModel.trim()&&!p.providerModels.ollama){
    p.providerModels.ollama=p.ollamaModel.trim();
  }
  if(p.providerModels.ollama)p.ollamaModel=p.providerModels.ollama;
  if(official){
    p.provider="raixis";
    p.providerModels={};
    p.providerBaseUrls={};
  }else if(typeof p.provider!=="string"||!Object.hasOwn(providers,p.provider))p.provider="";
  if(p.provider!=="raixis"){
    if(p.speech!=="whisper-local")p.speech="local";
  }else if(!["local","local-live","whisper-local","raixis","raixis-live"].includes(p.speech)){
    p.speech=official?"raixis-live":"local";
  }
  if(!["qwen3-asr:0.6b","qwen3-asr:1.7b"].includes(p.asrModel))p.asrModel="sensevoice:small";
  p.micDevice=typeof p.micDevice==="string"?p.micDevice:"";
  if(!["zh","yue","en","ja","ko"].includes(p.speechLanguage))p.speechLanguage="";
  delete p.gatewaySpeak;
  return p;
}
function save(p) { localStorage.setItem(prefKey(),JSON.stringify(p)); }
const localVoices=()=>window.speechSynthesis?.getVoices().filter(v=>v.localService)??[];
let spoken=null;
function stopSpeech(){
  if(!spoken)return;
  spoken=null;
  window.speechSynthesis?.cancel();
}
function readReply(text,p,finish){
  stopSpeech();
  if(!p.read||!text?.trim())return;
  const voices=localVoices();
  const voice=voices.find(v=>v.voiceURI===p.voiceName)||voices.find(v=>v.default)||
    voices.find(v=>v.lang.startsWith("zh"))||voices[0];
  if(!voice){finish("未找到本机声音，请在 Windows 语音设置中安装语音包。");return;}
  const line=new SpeechSynthesisUtterance(text);
  line.voice=voice;line.lang=voice.lang;line.rate=p.voiceRate;
  spoken=line;
  const done=message=>{if(spoken===line){spoken=null;finish(message);}};
  line.onend=()=>done("");
  line.onerror=()=>done("朗读失败，请检查 Windows 语音包和音频输出。");
  try{window.speechSynthesis.speak(line);}catch{line.onerror();}
}
addEventListener("pagehide",stopSpeech);
const svg = path => '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="'+path+'"/></svg>';
$("stop").onclick = () => panel("stop");
if($("clearInk"))$("clearInk").onclick=()=>panel("dismiss-latest");
let escapeAt = -1000;
addEventListener("keydown", e=>{
  if(e.key!=="Escape" || e.repeat) return;
  stopSpeech();
  const now=performance.now();
  if(now-escapeAt<600) panel("stop");
  else panel("dismiss-ink");
  escapeAt=now;
});

function micOptions({micDevice}=prefs()){
  const audio={channelCount:1,echoCancellation:true,noiseSuppression:true,autoGainControl:true};
  if(micDevice)audio.deviceId={exact:micDevice};
  return {audio};
}
const VOICE_ENROLL_SECONDS=10;
const VOICE_SCRIPT_LINES=[
  "今天的天气很好，我准备沿着河边散步，",
  "看看远处的山和水，",
  "再找一家安静的咖啡馆读书。"
];
function voiceProfile(hooks={}){
  const toggle=$("ownerOnly"),record=$("voiceRecord"),
    remove=$("voiceDelete"),cancel=$("voiceCancel"),note=$("voiceMessage"),badge=$("voiceBadge");
  let status={loaded:false,enrolled:false,enabled:false,broken:false,migrated:false};
  let deleting=false,active=null,pending=false,wizardCtx=null;
  const isEnrolled=()=>Boolean(status.enrolled);
  const modal=$("voiceWizardModal");
  const isEnabled=()=>Boolean(status.enabled&&isEnrolled());
  listen("voice-model-progress",({payload})=>wizardCtx?.progress(payload));
  function render(message){
    const busy=pending||!!active;
    const enrolled=isEnrolled(), enabled=isEnabled(), migrated=Boolean(status.migrated&&!enrolled&&!status.broken);
    toggle.disabled=busy||!status.loaded||!!status.broken;
    toggle.checked=enabled;
    record.hidden=deleting;
    record.disabled=busy||!status.loaded;
    record.textContent=enrolled||migrated||status.broken?"重新录制声纹（"+VOICE_ENROLL_SECONDS+" 秒）":"录制声纹（"+VOICE_ENROLL_SECONDS+" 秒）";
    cancel.hidden=!deleting;
    remove.hidden=!enrolled||busy;
    remove.textContent=deleting?"确认删除":"删除声纹";
    if(badge){
      badge.textContent=!status.loaded?"待确认":status.broken?"需重新录制":enabled?"已开启":enrolled?"已录制 · 已关闭":migrated?"需重新录制":"未录制 · 已关闭";
      badge.className="badge"+(enabled?" ok":status.broken?"":" muted");
    }
    note.textContent=message!==undefined?message:(status.broken?"当前声纹不可用，请重新录制。":
      migrated?"声纹模型已更新，当前声纹不可用，请重新录制 "+VOICE_ENROLL_SECONDS+" 秒声纹。":
      !status.loaded?"尚未确认声纹状态。":"");
    $("voiceRetry").hidden=busy||status.loaded;
    $("speaker").disabled=busy||!status.loaded;
  }
  async function change(action,fields={}){
    if(pending||active)return null;
    pending=true;deleting=false;
    render(({prepare:"正在准备本机模型…",enroll:"正在本机提取并加密保存声纹…",delete:"正在删除本机声纹…"})[action]||"正在读取声纹状态…");
    let failed=false;
    try{
      const res=await request("voice_profile",{action,...fields});
      status={...status,...res,loaded:true};
      if(action==="enroll"&&status.enrolled&&status.enabled){
        hooks.onEnrolled?.();
      }else if(action==="delete"){
        hooks.onDisabled?.("已删除本机声纹，声纹校验已关闭。");
      }else if(action==="toggle"){
        if(status.enabled)hooks.onEnabled?.();
        else hooks.onDisabled?.();
      }
      render(action==="enroll"?"已完成 "+VOICE_ENROLL_SECONDS+" 秒声纹录制，单次录音与连续语音已共用。":undefined);
    }catch(e){
      failed=true;
      if(action==="status")status.loaded=false;
      render(String(e));
    }finally{
      pending=false;
      if(failed)render(note.textContent);
      else render();
      hooks.onStatus?.(status);
    }
    return failed?null:status;
  }
  function release(take){
    clearInterval(take.timer);
    take.stream?.getTracks().forEach(t=>t.stop());
    if(take.rec?.state==="recording")take.rec.stop();
  }
  function closeWizardModal(){
    const old=active;
    active=null;
    if(old){old.cancelled=true;release(old);}
    if(modal.open)modal.close();
    wizardCtx=null;
  }
  function reset(){
    // Hiding the settings window must not dismiss an in-flight download.
    if(modal.open&&modal.dataset.stage==="downloading")return;
    deleting=false;
    closeWizardModal();
    if(!pending)render();
  }
  function buildWizardUI(container,foot,opts={}){
    container.replaceChildren();
    foot.replaceChildren($("vwModel"));
    let stage=status.modelReady===false?"missing":"ready";
    let errorText="";
    function setStageTag(text,ok=false){
      if(opts.stageTag){
        opts.stageTag.textContent=text;
        opts.stageTag.className="badge"+(ok?" ok":"");
      }
    }
    const card=document.createElement("div");card.className="obScriptCard";
    const head=document.createElement("div");head.className="obScriptHead";
    const promptTip=document.createElement("span");promptTip.textContent="请用自然语速，独自朗读下方文字";
    const timerEl=document.createElement("span");timerEl.className="obTimer";timerEl.textContent="00:"+String(VOICE_ENROLL_SECONDS).padStart(2,"0");
    head.append(promptTip,timerEl);

    const linesWrap=document.createElement("div");linesWrap.className="obScriptLines";
    const lineEls=VOICE_SCRIPT_LINES.map(txt=>{
      const d=document.createElement("div");d.className="obScriptLine";d.textContent=txt;linesWrap.append(d);return d;
    });

    const meter=document.createElement("div");meter.className="obMeterTrack";
    const fill=document.createElement("div");fill.className="obMeterFill";meter.append(fill);

    const meta=document.createElement("div");meta.className="obMeterMeta";
    const micName=document.createElement("span");
    micName.textContent="麦克风 · "+($("micDevice").selectedOptions[0]?.text||"系统默认");
    const hintEl=document.createElement("span");hintEl.textContent="保持安静环境，距离麦克风 20–40 厘米";
    meta.append(micName,hintEl);

    card.append(head,linesWrap,meter,meta);

    const feedback=document.createElement("div");
    feedback.setAttribute("role","status");
    container.append(card,feedback);

    const cancelBtn=document.createElement("button");cancelBtn.type="button";cancelBtn.className="regular";
    cancelBtn.id="vwCancel";
    cancelBtn.textContent="取消录制";
    const startBtn=document.createElement("button");startBtn.type="button";startBtn.className="btnPrimary";
    startBtn.id="vwStart";
    startBtn.textContent="开始录制（"+VOICE_ENROLL_SECONDS+" 秒）";
    const modelNote=document.createElement("span");
    modelNote.className="modelReady";
    modelNote.textContent="✓ 声纹模型已就绪";
    const model=$("vwModel"), transfer=$("vwTransfer"), meterDownload=$("vwDownload");
    const sizeText=bytes=>(bytes/1048576).toFixed(1)+" MB";
    function progress({received,total,speaker}){
      if(stage!=="downloading"&&stage!=="extracting")return;
      model.hidden=transfer.hidden=meterDownload.hidden=false;
      const known=Number.isFinite(total)&&total>0;
      const verifying=known&&received>=total;
      if(stage==="downloading"){
        setStageTag(verifying?"正在校验":"正在下载");
        startBtn.textContent=verifying?"校验中…":"下载中…";
      }
      $("vwModelTitle").textContent=verifying?"正在校验文件":speaker?"正在下载声纹模型":"正在下载语音检测模型";
      $("vwBytes").textContent=sizeText(received)+(known?" / "+sizeText(total):"");
      if(known)meterDownload.value=Math.min(100,received/total*100);
      else meterDownload.removeAttribute("value");
      $("vwPercent").textContent=known?Math.floor(meterDownload.value)+"%":"";
    }
    foot.append(modelNote,cancelBtn,startBtn);

    function paintLines(seg){
      lineEls.forEach((el,idx)=>{
        el.className="obScriptLine"+(seg===null?"":idx===seg?" active":idx<seg?" done":"");
      });
    }
    function syncView(){
      feedback.replaceChildren();
      modal.dataset.stage=stage;
      cancelBtn.hidden=stage==="downloading";
      cancelBtn.disabled=cancelBtn.hidden||stage==="extracting";
      const preparing=["missing","downloading","downloadError"].includes(stage);
      model.hidden=!preparing;
      transfer.hidden=meterDownload.hidden=stage!=="downloading";
      modelNote.hidden=stage!=="ready"||!status.modelReady;
      cancelBtn.textContent=stage==="recording"?"取消录制":opts.skipLabel||"取消";
      const startLabel=opts.repair?"重新录制（10 秒）":"开始录制（10 秒）";
      $("vwHeading").textContent=stage==="done"?"个人声纹已开启":opts.repair?"当前声纹不可用，请重新录制":"录制个人声纹";
      $("vwIntro").textContent=stage==="done"?"单次录音与连续语音现在共用这份声纹。":
        opts.repair?"已保存的声纹无法用于当前版本。重新录制后，将替换原有声纹并开启「仅响应我的声音」。":
        opts.replacing?"保存后将替换这台电脑上的旧声纹，并开启「仅响应我的声音」。跳过会保留原有声纹。":
        "录制后将开启「仅响应我的声音」，减少周围交谈和电视声音的干扰。你也可以稍后再录。";
      if(preparing){
        const loading=stage==="downloading", failed=stage==="downloadError";
        setStageTag(loading?"正在下载":failed?"下载未完成":"首次准备");
        $("vwModelTitle").textContent=loading?"正在连接下载服务":failed?errorText:"首次录制需下载约 68 MB 的声纹模型。";
        startBtn.disabled=loading;
        startBtn.textContent=loading?"下载中…":failed?"重试下载":"下载模型";
        if(loading){
          meterDownload.value=0;
          $("vwBytes").textContent=sizeText(0);
          $("vwPercent").textContent="0%";
        }
      }else if(stage==="ready"){
        setStageTag("准备朗读");
        fill.style.width="0%";
        timerEl.textContent="00:"+String(VOICE_ENROLL_SECONDS).padStart(2,"0");
        hintEl.textContent="保持安静环境，距离麦克风 20–40 厘米";
        paintLines(null);
        startBtn.hidden=false;startBtn.disabled=false;
        startBtn.textContent=startLabel;
      }else if(stage==="requesting"){
        setStageTag("等待麦克风");
        startBtn.disabled=true;startBtn.textContent="正在连接…";
        cancelBtn.textContent="取消录制";
      }else if(stage==="recording"){
        setStageTag("正在录制…");
        hintEl.textContent="请跟随高亮文字自然朗读";
        startBtn.hidden=false;startBtn.disabled=true;startBtn.textContent="录制中…";
      }else if(stage==="extracting"){
        setStageTag("提取声纹中…");
        fill.style.width="100%";timerEl.textContent="处理中";
        hintEl.textContent="正在本机加密提取声纹特征，原录音将立即丢弃";
        paintLines(null);
        startBtn.hidden=false;startBtn.disabled=true;startBtn.textContent="本机保存中…";
      }else if(stage==="done"){
        setStageTag("已完成",true);
        fill.style.width="100%";timerEl.textContent="完成";
        hintEl.textContent="个人声纹已在本机加密保存，原录音已丢弃";
        paintLines(null);
        const okBox=document.createElement("div");okBox.className="obSuccessBanner";
        okBox.textContent="✓  声纹已保存。你可以随时在「模型与语音 → 语音」中更改设置。";
        feedback.append(okBox);
        startBtn.hidden=false;startBtn.disabled=false;
        startBtn.textContent=opts.doneLabel||"完成";
        cancelBtn.textContent="重新录制";
      }else if(stage==="busy"||stage==="error"){
        setStageTag(stage==="busy"?"等待小岛空闲":"录制未完成");
        paintLines(null);
        const errBox=document.createElement("div");errBox.className="obAlertBanner";
        errBox.textContent=errorText||"未录到足够清晰的人声，请保持安静环境重试。";
        feedback.append(errBox);
        startBtn.hidden=false;startBtn.disabled=false;
        startBtn.textContent=stage==="busy"?startLabel:"重新录制（"+VOICE_ENROLL_SECONDS+" 秒）";
      }
    }

    async function beginTake(){
      if(pending||active)return;
      const take=active={cancelled:false}, chunks=[];
      stage="requesting";errorText="";syncView();
      // A previous process may have exited while its display label was still "处理中".
      const busy=await invoke("island_activity",{}).catch(()=>null);
      if(active!==take||take.cancelled)return;
      if(busy!==false){
        active=null;
        errorText=busy?"小岛正在执行任务或使用麦克风。结束后可在这里开始录制。":"暂时无法确认小岛状态，请重试。";
        stage=busy?"busy":"error";syncView();return;
      }
      try{
        take.stream=await navigator.mediaDevices.getUserMedia(micOptions());
        if(active!==take||take.cancelled){release(take);return;}
        take.rec=new MediaRecorder(take.stream);
        take.rec.ondataavailable=e=>{if(e.data?.size)chunks.push(e.data);};
        take.rec.onerror=()=>{
          if(active===take){active=null;release(take);errorText="录音失败，请检查麦克风后重试。";stage="error";syncView();}
        };
        take.rec.onstop=async()=>{
          release(take);
          if(active!==take||take.cancelled)return;
          stage="extracting";syncView();
          try{
            const data=await new OfflineAudioContext(1,1,24000).decodeAudioData(await new Blob(chunks).arrayBuffer());
            if(active!==take||take.cancelled)return;
            active=null;
            const samples=data.getChannelData(0).subarray(0,VOICE_ENROLL_SECONDS*24000);
            const pcm=Int16Array.from(samples,v=>Math.max(-1,Math.min(1,v))*32767);
            const bytes=new Uint8Array(pcm.buffer);
            let s="";
            for(let i=0;i<bytes.length;i+=4096)s+=String.fromCharCode(...bytes.subarray(i,i+4096));
            const res=await change("enroll",{pcm:btoa(s),enabled:true});
            if(!modal.open||wizardCtx?.beginTake!==beginTake)return;
            if(res?.enrolled&&res.enabled){
              stage="done";syncView();
            }else{
              errorText=note.textContent||"声纹提取失败，请保持安静环境独自朗读 "+VOICE_ENROLL_SECONDS+" 秒。";
              stage="error";syncView();
            }
          }catch{
            if(active===take)active=null;
            if(take.cancelled)return;
            errorText="未录到有效声音，请检查麦克风后重试。";stage="error";syncView();
          }
        };
        const totalMs=VOICE_ENROLL_SECONDS*1000;
        const startAt=Date.now();
        take.rec.start();stage="recording";syncView();
        paintLines(0);
        take.timer=setInterval(()=>{
          const elapsed=Date.now()-startAt;
          const pct=Math.min(100,(elapsed/totalMs)*100);
          const left=Math.max(0,Math.ceil((totalMs-elapsed)/1000));
          fill.style.width=pct.toFixed(1)+"%";
          timerEl.textContent="00:"+String(left).padStart(2,"0");
          paintLines(pct<34?0:pct<68?1:2);
          if(elapsed>=totalMs){
            clearInterval(take.timer);
            if(take.rec?.state==="recording")take.rec.stop();
          }
        },80);
      }catch{
        if(active===take){active=null;release(take);errorText="麦克风不可用，请检查系统麦克风权限。";stage="error";syncView();}
      }
    }

    cancelBtn.onclick=()=>{
      if(stage==="done"){stage="ready";syncView();return;}
      if(stage!=="extracting")opts.onCancel?.();
    };
    startBtn.onclick=async()=>{
      if(stage==="missing"||stage==="downloadError"){
        if(pending)return;
        stage="downloading";syncView();
        const result=await change("prepare");
        if(!modal.open||wizardCtx?.beginTake!==beginTake)return;
        stage=result?.modelReady?"ready":"downloadError";
        errorText=note.textContent||"请检查网络连接和存储空间后重试。";
        syncView();
        return;
      }
      if(stage==="done"){opts.onDone?.();return;}
      beginTake();
    };
    syncView();
    return {beginTake,progress,cancel:()=>stage==="done"?opts.onDone?.():cancelBtn.click()};
  }
  function openWizard(opts={}){
    if(modal.open||pending||active)return;
    $("vwSteps").hidden=!opts.setup;
    $("vwContext").hidden=!!opts.setup;
    wizardCtx=buildWizardUI($("vwBody"),$("vwFoot"),{
      ...opts,repair:opts.repair??(status.broken||status.migrated),replacing:status.broken||status.migrated,
      stageTag:$("vwStageTag"),
      doneLabel:opts.doneLabel||"完成",
      onDone:()=>{closeWizardModal();opts.onDone?.();},
      onCancel:()=>{closeWizardModal();opts.onCancel?.();},
    });
    modal.showModal();
    $("vwScroll").scrollTop=0;
    $("vwHeading").focus();
  }
  async function setEnabled(enabled){
    if(pending||active)return null;
    if(enabled&&!status.enrolled)return null;
    if(status.loaded&&Boolean(enabled)===isEnabled())return status;
    return change("toggle",{enabled:Boolean(enabled)});
  }
  modal.oncancel=e=>{e.preventDefault();wizardCtx?.cancel();};
  $("voiceRetry").onclick=()=>change("status");
  toggle.onchange=async()=>{
    if(pending||active){toggle.checked=isEnabled();return;}
    if(toggle.checked&&!status.enrolled){
      toggle.checked=false;
      openWizard();
      return;
    }
    await change("toggle",{enabled:toggle.checked});
  };
  remove.onclick=()=>{
    if(deleting)return change("delete");
    deleting=true;render("确认删除本机声纹并关闭过滤？");
  };
  cancel.onclick=()=>{deleting=false;render();};
  record.onclick=event=>{
    if(!event.isTrusted||pending||active)return;
    openWizard();
  };
  addEventListener("pagehide",reset);
  addEventListener("visibilitychange",()=>{if(document.hidden)reset();});
  addEventListener("blur",()=>{if(active?.rec?.state==="recording")reset();});
  addEventListener("storage",e=>{if(e.key==="state"&&e.newValue==="处理中")reset();});
  listen("cancel",reset);
  listen("cancel-recording",reset);
  return {
    refresh:selected=>{reset();if(selected)return change("status");},
    openWizard,
    setEnabled,
    isEnabled,
    hasSpeaker:isEnrolled,
    stop:reset,
  };
}

function settings(){
  invoke("journal_enabled").then(value=>{$("journalNotice").hidden=value!==true;}).catch(()=>{});
  const setup=$("onboardingModal"), setupSeen=prefKey()+"-setup-seen";
  const firstRun=!localStorage.getItem(prefKey())&&!localStorage.getItem(setupSeen);
  let signedIn=false, permissionsOnly=false, draftScope=null;
  const p=prefs(), nav=[...document.querySelectorAll("nav button")];
  // A previous local choice must never silently start sending audio to the cloud.
  if(official&&p.speech.startsWith("raixis")){
    $("speechService").hidden=true;
    $("speech").replaceChildren($("speech").querySelector('[value="raixis"]'));
  }
  $("speechSummary").closest("button").hidden=official;
  document.querySelector('[data-jump="1"]').hidden=official;
  const guideSeen=prefKey()+"-voice-guide-v2";
  let profileState=null, prompted=false, loginPending=false, includeVoice=false;
  const needsRepair=()=>profileState?.loaded&&!profileState.enrolled&&
    (profileState.migrated||profileState.broken);
  function renderSpeakerHint(){
    $("speakerHint").textContent=profileState?.loaded&&!profileState.enrolled&&p.speaker==="saved"?
      (needsRepair()?"当前声纹不可用，请重新录制。":"请先录制个人声纹。"):{
      session:"请先独自说一句完整指令。仅识别首位说话人，通话结束即清除。",
      saved:"使用本机保存的个人声纹。",
      off:"不区分说话人。"
    }[p.speaker]+" 短句或多人同时说话时可能误判。";
  }
  function showVoiceGuide(inSetup,repair=needsRepair()){
    const finish=()=>{
      localStorage.setItem(guideSeen,"1");
      if(inSetup&&setup.open)setupStep(true);
    };
    prompted=true;
    loginPending=false;
    voiceCtrl.openWizard({
      setup:inSetup,repair,skipLabel:inSetup?"暂不录制":"稍后再录",
      doneLabel:inSetup?"继续　→":"完成",onCancel:finish,onDone:finish
    });
  }
  function checkVoiceGuide(){
    if(!profileState?.loaded)return;
    const expired=needsRepair();
    $("voiceWarning").hidden=!expired;
    $("voiceBadge").classList.toggle("needsRepair",expired);
    if(expired){
      $("voiceBadge").textContent="需重新录制";
      $("voiceRecord").textContent="重新录制声纹（10 秒）";
    }
    if(profileState.enrolled){
      localStorage.setItem(guideSeen,"1");
      loginPending=false;
    }
    if($("voiceWizardModal").open||accountBusy)return;
    // Device-level legacy files must not interrupt login or replace the welcome step.
    if(setup.open){
      if(!$("obSharing").hidden||permissionsOnly)return;
      syncSetup();
      if(loginPending&&signedIn&&includeVoice)showVoiceGuide(true,false);
      return;
    }
    if(prompted||(official&&!signedIn))return;
    if(loginPending&&signedIn&&!localStorage.getItem(guideSeen)){
      showVoiceGuide(false,false);
    }else if(expired&&!firstRun){
      showVoiceGuide(false);
    }
  }
  $("repairVoice").onclick=()=>showVoiceGuide(false);
  const voiceCtrl=voiceProfile({
    onEnrolled:()=>{p.speaker="saved";save(p);render();},
    onEnabled:()=>{if(p.speaker!=="saved"){p.speaker="saved";save(p);}render();},
    onDisabled:()=>{if(p.speaker==="saved"){p.speaker="off";save(p);}render();},
    onStatus:st=>{
      profileState=st;
      renderSpeakerHint();
      syncSetup();
      const savedPref=JSON.parse(localStorage.getItem(prefKey())||"{}");
      if(st.loaded&&st.enrolled&&st.enabled&&!savedPref.speaker&&p.speaker!=="saved"){
        p.speaker="saved";save(p);render();
      }
      checkVoiceGuide();
    },
  });
  let deviceVersion=0;
  async function listInputs(){
    const version=++deviceVersion, box=$("micDevice");
    let devices=[];
    try{devices=(await navigator.mediaDevices.enumerateDevices()).filter(d=>
      d.kind==="audioinput" && d.deviceId && !["default","communications"].includes(d.deviceId));}catch{}
    if(version!==deviceVersion)return;
    box.replaceChildren(new Option("系统默认",""),...devices.map((d,i)=>new Option(d.label||"麦克风 "+(i+1),d.deviceId)));
    const missing=p.micDevice&&!devices.some(d=>d.deviceId===p.micDevice);
    if(missing)box.add(new Option("所选麦克风不可用",p.micDevice));
    box.value=p.micDevice;
    $("micHint").textContent=missing?"请连接所选麦克风或改用系统默认。":
      devices.length?"下一次录音、通话和声纹录入使用所选设备。":"允许麦克风访问后可选择设备。";
  }
  navigator.mediaDevices?.addEventListener?.("devicechange",listInputs);
  window.addEventListener("focus",listInputs);
  listInputs();
  const voice=$("voiceName"), rate=$("voiceRate"), preview=$("previewVoice"), status=$("voiceStatus");
  function stopPreview(){
    stopSpeech();preview.textContent="试听";status.textContent="";
  }
  function listVoices(){
    const choices=localVoices();
    voice.replaceChildren(new Option("系统默认",""),...choices.map(v=>new Option(v.name,v.voiceURI)));
    const found=choices.some(v=>v.voiceURI===p.voiceName);
    voice.value=found?p.voiceName:"";
    if(p.read&&p.voiceName&&!found&&choices.length)status.textContent="所选声音不可用，已改用本机默认声音。";
  }
  window.speechSynthesis?.addEventListener("voiceschanged",listVoices);
  listVoices();
  function displayRate(){
    $("rateValue").textContent=Number(rate.value).toFixed(1)+"×";
    rate.setAttribute("aria-valuetext",$("rateValue").textContent);
  }
  rate.value=p.voiceRate;rate.oninput=displayRate;displayRate();
  voice.onchange=rate.onchange=()=>{
    stopPreview();p.voiceName=voice.value;p.voiceRate=Number(rate.value);save(p);
  };
  preview.onclick=()=>{
    if(spoken){stopPreview();return;}
    if(localStorage.getItem("state")==="处理中"){status.textContent="请先结束当前任务或通话再试听。";return;}
    preview.textContent="停止";status.textContent="";
    readReply("你好，我是 StarDive。这是你的语音回复。",p,message=>{
      preview.textContent="试听";status.textContent=message;
    });
  };
  addEventListener("keydown",e=>{if(e.key==="Escape")stopPreview();});
  addEventListener("storage",e=>{if(e.key==="state"&&e.newValue==="处理中")stopPreview();});
  listen("cancel-recording",stopPreview);
  listen("cancel",stopPreview);
  const legacyPrefs=JSON.parse(localStorage.getItem(prefKey())||"{}");
  if((legacyPrefs.provider && legacyPrefs.provider!==p.provider) || (legacyPrefs.speech && legacyPrefs.speech!==p.speech) || "gatewaySpeak" in legacyPrefs){
    delete legacyPrefs.gatewaySpeak;
    save({...legacyPrefs,provider:p.provider,speech:p.speech});
  }
  const labels=nav.map(b=>b.textContent);
  const icons=["M3 7h10m4 0h4M3 17h4m4 0h10M13 4h4v6h-4zM7 14h4v6H7z",
    "M3 10v4m4-9v14m5-17v20M17 6v12m4-8v4",
    "M5 10h14v11H5zM8 10V7a4 4 0 1 1 8 0v3",
    "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18M12 11v5m0-9v.5",
    "M12 6v6l4 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z"];
  const tabs=[["通用","快捷键"],["模型与服务","语音"],["隐私与共享","安全"],[],[]];
  const groupStarts=[0,2,4,6,7];
  const sectionToGroup=i=>i>=7?4:Math.floor(i/2);
  function page(i){
    if(setup.open)closeSetup();
    stopPreview();
    voiceCtrl.stop();
    stopShortcutRecord?.();
    if(!official)clearKey();
    voiceCtrl.refresh(i===3);
    if(i===3)updateModel();
    const group=sectionToGroup(i);
    nav.forEach((b,j)=>b.classList.toggle("active",j===group));
    document.querySelector("h1").textContent=labels[group];
    $("tabs").replaceChildren();
    tabs[group].forEach((t,j)=>{
      const b=document.createElement("button");
      b.textContent=t; b.classList.toggle("active",groupStarts[group]+j===i); b.onclick=()=>page(groupStarts[group]+j);
      $("tabs").append(b);
    });
    document.querySelectorAll("section").forEach((s,j)=>s.hidden=j!==i);
    document.querySelector("article").scrollTop=0;
    resetMemory();
    resetNotes();
    if(i===2&&!official&&isDirect(p.provider))keyAction("status");
    if(i===4){refresh();memoryAction("read");notesAction("read");}
    if(i===6){loadVersion();syncFeedbackQr(false);}
    if(i===7){loadHistory();}
  }
  nav.forEach((b,j)=>{b.insertAdjacentHTML("afterbegin",svg(icons[j]));b.onclick=()=>page(groupStarts[j]);});
  document.querySelectorAll("[data-jump]").forEach(b=>b.onclick=()=>page(+b.dataset.jump));
  let requestId=0, downloading=false;
  const modelNote=$("asrStatus"), install=$("asrInstall");
  async function updateModel(){
    if(downloading)return;
    const current=++requestId, asrModel=p.asrModel;
    install.hidden=true;
    if(!onDevice(p))return;
    if(asrModel==="sensevoice:small"){modelNote.textContent="已内置，可离线转写。";return;}
    modelNote.textContent="正在检查本机模型…";
    try{
      const result=await request("asr_model",{action:"status",asrModel});
      if(current!==requestId)return;
      install.hidden=result.installed;
      const small=asrModel==="qwen3-asr:0.6b";
      modelNote.textContent=result.installed?"已安装 · 自动识别语言。":
        (small?"约 987 MB，优先复用本机 Blurt 模型。":"约 2.4 GB。")+"从 Hugging Face 下载 ONNX 模型，完成后可用。";
    }catch(e){if(current===requestId)modelNote.textContent=String(e);}
  }
  listen("asr-progress",({payload})=>{
    if(downloading&&payload.model===p.asrModel)
      modelNote.textContent="正在安装并校验模型 · "+payload.percent+"%";
  });
  install.onclick=async()=>{
    if(downloading)return;
    downloading=true;install.hidden=true;
    $("speech").disabled=$("asrModel").disabled=true;
    modelNote.textContent="正在准备模型…";
    try{
      const result=await request("asr_model",{action:"install",asrModel:p.asrModel});
      if(!result.installed)throw Error("模型安装未完成，请重试。");
      modelNote.textContent="已安装 · 自动识别语言。";
    }catch(e){modelNote.textContent=String(e);install.hidden=false;}
    finally{downloading=false;$("speech").disabled=$("asrModel").disabled=false;}
  };
  let hostedVoice=false,qwenRealtime=false;
  function render(){
    const summaryLabel=p.provider==="raixis"?"星图锐识":(providers[p.provider]||"请选择模型服务");
    $("modelSummary").textContent=summaryLabel+"　〉";
    $("memoryPanel").hidden=$("memorySummary").hidden=!["raixis","ark"].includes(p.provider);
    if(!official){
      const usingRaixis=p.provider==="raixis";
      for(const button of $("connectionMode").children){
        const active=(button.dataset.connection==="raixis")===usingRaixis;
        button.classList.toggle("active",active);
        button.setAttribute("aria-pressed",String(active));
      }
      $("customProviderArea").hidden=usingRaixis;
      for(const button of $("providers").children){
        const active=button.dataset.provider===p.provider;
        button.classList.toggle("active",active);
        button.setAttribute("aria-pressed",String(active));
      }
      $("chooseProvider").hidden=!!p.provider;
      $("raixisPanel").hidden=!usingRaixis;
      $("ollamaPanel").hidden=p.provider!=="ollama";
      $("directPanel").hidden=!isDirect(p.provider);
      $("directSpeech").hidden=usingRaixis||!p.provider;
      $("speech").querySelector('[value="raixis"]').disabled=!usingRaixis;
      if(p.provider==="ollama"){
        $("ollamaModel").value=p.providerModels.ollama||p.ollamaModel||"";
        $("ollamaBaseUrl").value=p.providerBaseUrls.ollama||"";
      }
      if(isDirect(p.provider)){
        const name=providers[p.provider];
        const optionalKey=keyOptional(p.provider);
        const defModel=directModels[p.provider];
        const curModel=effectiveModel(p);
        const curBaseUrl=effectiveBaseUrl(p);
        $("modelTitle").firstChild.textContent=optionalKey?"桌面模型 ID（必填）":"桌面模型 ID";
        $("modelHint").textContent=defModel?"留空默认 "+defModel:"例如 gpt-4o-mini / qwen3-vl";
        $("providerModel").value=p.providerModels[p.provider]||"";
        $("providerModel").placeholder=defModel||"输入模型 ID，例如 gpt-4o-mini";
        $("baseUrlTitle").firstChild.textContent=optionalKey?"接口地址 Base URL（必填）":"自定义接口地址（可选）";
        $("baseUrlHint").textContent=optionalKey?"需以 https:// 开头（本机可用 http://）":"留空使用官方默认地址";
        $("providerBaseUrl").value=p.providerBaseUrls[p.provider]||"";
        $("providerBaseUrl").placeholder=defaultBaseUrls[p.provider]||"https://api.example.com/v1";
        $("keyTitle").textContent=optionalKey?name+" API Key（可选）":name+" API Key";
        const dest=curBaseUrl?name+"（自定义地址）":name;
        $("directInfo").textContent="任务、画面和控件信息直接发给 "+dest+(curModel?" 的 "+curModel+" 模型":"")+(optionalKey?"，按所填服务规则处理。":"，由该服务计费。");
        $("providerKey").oninput();
      }
    }
    voice.disabled=rate.disabled=preview.disabled=!p.read;
    const live=continuous(p), local=onDevice(p);
    $("speech").value=p.speech.replace(/-live$/,"");
    $("speechMode").value=live?"live":"single";
    $("speechMode").disabled=p.provider!=="raixis"||p.speech==="whisper-local";
    $("asrModel").value=p.asrModel;
    $("localAsr").hidden=!local;
    $("speechSummary").textContent=(live?"连续语音 · ":"")+
      (local?$("asrModel").selectedOptions[0].text:$("speech").selectedOptions[0].text)+"　〉";
    $("gatewayVoice").hidden=!live;
    $("personalVoice").hidden=false;
    $("speaker").value=p.speaker;
    if($("idlePause"))$("idlePause").value=String(p.idlePauseMinutes);
    const idleSummary=p.idlePauseMinutes>0?("连续静默 "+p.idlePauseMinutes+" 分钟后自动暂停聆听并关麦省积分。"):"已关闭静默自动暂停，不说话时请手动暂停聆听或连按两次 Esc。";
    $("liveDisclosure").textContent="点小岛麦克风开始。停顿后，"+
      (local?"仅将转写文字、所选画面和控件":"将语音、指令、所选画面和控件")+
      "交给星图锐识，可能消耗锐识积分。前台模式可直接执行任务。"+idleSummary+"点停止或连按两次 Esc 结束。";
    if(hostedVoice&&p.speech==="raixis-live"){
      $("liveDisclosure").textContent=qwenRealtime?
        "锐识通过阿里云千问实时通道处理麦克风音频和所选画面，消耗锐识积分。前台模式可直接执行任务。"+idleSummary+"点停止或连按两次 Esc 可关麦并结束共享。":
        "本机检测到说话后，锐识会向豆包转发声音和所选画面，包括开口前最多半秒的声音。通话按时长计费，语音回复结束后静默约 5 秒自动断开语音连接，进行中的任务继续执行。"+idleSummary+"停止任务仍可按麦克风恢复聆听。";
    }
    renderSpeakerHint();
    const auto=local&&p.asrModel!=="sensevoice:small";
    $("languageRow").hidden=p.speech==="raixis"||(hostedVoice&&p.speech==="raixis-live")||(auto&&!live);
    $("languageLabel").textContent=live&&(!local||auto)?"本机预览语言":"口语语言";
    $("speechHint").textContent={local:"录音留在本机。再次点麦克风结束，转写后直接执行，最长 30 秒。",
      "whisper-local":"需自行启动兼容 Whisper 的本机服务（127.0.0.1:8178）。仅单次转写，服务不可用时不会转发云端。",
      raixis:"将录音发至锐识网关，转写后直接执行，最长 30 秒。",
      "local-live":"录音留在本机，自动断句。"+(auto?"SenseVoice 预览，千问完成最终转写。":"")+"执行任务需要登录锐识。",
      "raixis-live":hostedVoice?(qwenRealtime?"星图锐识 · 千问实时语音":"星图锐识 · 实时音视频"):"停顿后按句发给星图锐识，回复由本机朗读。"}[p.speech];
    $("summary").textContent=(p.label||"请重新选择")+"　〉";
    [...$("modes").children].forEach(b=>b.classList.toggle("active",b.dataset.mode===p.mode));
    $("hint").textContent={
      drive:"使用真实键鼠，按回车直接执行。移动鼠标即可接管。",
      background:"在共享范围内操作，鼠标留给你。"}[p.mode];
    [...$("scopes").children].forEach((b,i)=>b.classList.toggle("active",p.scope===["screen","app"][i]));
    [...$("uiLanguage").children].forEach(b=>b.classList.toggle("active",b.dataset.lang===p.uiLanguage));
    $("countdownValue").textContent=p.confirmTimeout+" 秒";
    $("countdownMinus").disabled=p.confirmTimeout<=1;
    $("countdownPlus").disabled=p.confirmTimeout>=10;
    $("dailyUpdates").checked=!!p.dailyUpdates;
    if($("overlayVisible"))$("overlayVisible").checked=!!p.overlayVisible;
    renderShortcutUI?.();
    syncSetup();
  }
  for (const [mode,label] of Object.entries(names)){
    const b=document.createElement("button");
    b.textContent=label; b.dataset.mode=mode;
    b.onclick=()=>{p.mode=mode; save(p); render();};
    $("modes").append(b);
  }
  if($("idlePause")){
    $("idlePause").onchange=()=>{
      p.idlePauseMinutes=normalizeIdlePauseMinutes(Number($("idlePause").value));
      save(p);render();
    };
  }
  $("speech").onchange=$("speechMode").onchange=$("asrModel").onchange=()=>{
    voiceCtrl.stop();
    const service=$("speech").value;
    p.speech=service+($("speechMode").value==="live"&&service!=="whisper-local"?"-live":"");
    p.asrModel=$("asrModel").value;
    voiceCtrl.refresh(true);
    save(p);render();updateModel();
  };
  for (const b of $("uiLanguage").children){
    b.onclick=()=>{
      if(p.uiLanguage===b.dataset.lang)return;
      p.uiLanguage=b.dataset.lang;
      $("uiLanguageNote").hidden=false;
      save(p);render();
    };
  }
  $("countdownMinus").onclick=()=>{if(p.confirmTimeout>1){p.confirmTimeout--;save(p);render();}};
  $("countdownPlus").onclick=()=>{if(p.confirmTimeout<10){p.confirmTimeout++;save(p);render();}};
  $("sharingDetailsBtn").onclick=()=>{$("sharingDetails").hidden=!$("sharingDetails").hidden;};
  $("dailyUpdates").onchange=()=>{p.dailyUpdates=$("dailyUpdates").checked;save(p);};
  if($("overlayVisible")){
    $("overlayVisible").checked=!!p.overlayVisible;
    Promise.resolve(invoke("set_overlay_visible",{visible:!!p.overlayVisible})).catch(()=>{});
    $("overlayVisible").onchange=()=>{
      p.overlayVisible=$("overlayVisible").checked;
      save(p);
      Promise.resolve(invoke("set_overlay_visible",{visible:p.overlayVisible})).catch(()=>{});
    };
  }
  let recordingShortcut=false, shortcutProblem=null, recLeftShift=false, recRightShift=false;
  function renderShortcutUI(previewText=""){
    const display=voiceShortcutDisplay(p.voiceShortcut);
    if($("voiceShortcutSummary"))$("voiceShortcutSummary").textContent=display+"　〉";
    const cap=$("voiceShortcutCap"), note=$("voiceShortcutNote");
    if(!cap)return;
    cap.textContent=recordingShortcut?(previewText||"请按键…"):display;
    cap.classList.toggle("recording",recordingShortcut);
    if(note){
      const shown=shortcutProblem||voiceShortcutConflict(p.voiceShortcut);
      note.hidden=!shown;
      note.textContent=shown?.message||"";
      note.classList.toggle("blocking",Boolean(shown?.blocking));
      note.classList.toggle("warning",Boolean(shown&&!shown.blocking));
    }
  }
  async function applyVoiceShortcut(spec){
    const normalized=await Promise.resolve(invoke("set_voice_shortcut",{spec})).catch(err=>{
      shortcutProblem={blocking:true,message:String(err||"快捷键设置失败")};
      renderShortcutUI();
      return null;
    });
    if(normalized===null)return false;
    p.voiceShortcut=typeof normalized==="string"?normalized:spec;
    save(p);
    renderShortcutUI();
    return true;
  }
  function shortcutModifiers(e,includeEventKey=false,displayLeftShift=false){
    const mods=[];
    if(e.ctrlKey||(includeEventKey&&e.code.startsWith("Control")))mods.push("Ctrl");
    if(e.altKey||(includeEventKey&&e.code.startsWith("Alt")))mods.push("Alt");
    if(e.metaKey||(includeEventKey&&e.code.startsWith("Meta")))mods.push("Win");
    if(e.shiftKey||(includeEventKey&&e.code.startsWith("Shift"))){
      mods.push(mods.length===0&&recLeftShift&&!recRightShift?(displayLeftShift?"左 Shift":"LeftShift"):"Shift");
    }
    return mods;
  }
  function onShortcutKeyUp(e){
    if(!recordingShortcut)return;
    if(e.code==="ShiftLeft")recLeftShift=false;
    if(e.code==="ShiftRight")recRightShift=false;
    if(["ShiftLeft","ShiftRight","ControlLeft","ControlRight","AltLeft","AltRight","MetaLeft","MetaRight"].includes(e.code)){
      const mods=shortcutModifiers(e,false,true);
      renderShortcutUI(mods.length?mods.join(" + ")+" + …":"");
    }
  }
  async function onShortcutKeyDown(e){
    if(!recordingShortcut)return;
    e.preventDefault();
    e.stopPropagation();
    if(e.code==="ShiftLeft")recLeftShift=true;
    if(e.code==="ShiftRight")recRightShift=true;
    if(["ShiftLeft","ShiftRight","ControlLeft","ControlRight","AltLeft","AltRight","MetaLeft","MetaRight"].includes(e.code)){
      const mods=shortcutModifiers(e,true,true);
      renderShortcutUI(mods.join(" + ")+" + …");
      return;
    }
    if(e.code==="Escape"&&!e.ctrlKey&&!e.altKey&&!e.metaKey&&!e.shiftKey){
      stopShortcutRecord();
      return;
    }
    const key=codeToShortcutKey(e.code);
    if(!key){
      shortcutProblem={blocking:true,message:"暂不支持该按键，请使用字母、数字、方向键或 F1–F12。"};
      stopShortcutRecord(true);
      return;
    }
    const candidate=[...shortcutModifiers(e),key].join("+");
    const conflict=voiceShortcutConflict(candidate);
    shortcutProblem=conflict;
    stopShortcutRecord(true);
    if(!conflict?.blocking){
      await applyVoiceShortcut(candidate);
    }
  }
  function stopShortcutRecord(keepProblem=false){
    if(!recordingShortcut){
      if(!keepProblem)shortcutProblem=null;
      renderShortcutUI();
      return;
    }
    recordingShortcut=false;
    recLeftShift=recRightShift=false;
    removeEventListener("keydown",onShortcutKeyDown,true);
    removeEventListener("keyup",onShortcutKeyUp,true);
    Promise.resolve(invoke("set_voice_shortcut_suspended",{suspended:false})).catch(()=>{});
    if(!keepProblem)shortcutProblem=null;
    renderShortcutUI();
  }
  function startShortcutRecord(){
    stopPreview();
    shortcutProblem=null;
    recordingShortcut=true;
    recLeftShift=recRightShift=false;
    Promise.resolve(invoke("set_voice_shortcut_suspended",{suspended:true})).catch(()=>{});
    addEventListener("keydown",onShortcutKeyDown,true);
    addEventListener("keyup",onShortcutKeyUp,true);
    renderShortcutUI();
  }
  if($("voiceShortcutCap")){
    Promise.resolve(invoke("set_voice_shortcut",{spec:p.voiceShortcut})).catch(()=>{});
    $("voiceShortcutCap").onclick=()=>recordingShortcut?stopShortcutRecord():startShortcutRecord();
    addEventListener("blur",()=>stopShortcutRecord());
    addEventListener("pagehide",()=>stopShortcutRecord());
    renderShortcutUI();
  }
  invoke("launch_at_login",{action:"get"}).then(on=>{if(typeof on==="boolean")$("launchAtLogin").checked=on;}).catch(()=>{});
  $("launchAtLogin").onchange=async()=>{
    const target=$("launchAtLogin").checked;
    $("launchNote").textContent="";
    try{
      const actual=await invoke("launch_at_login",{action:"set",enabled:target});
      if(typeof actual==="boolean")$("launchAtLogin").checked=actual;
    }catch(e){
      $("launchAtLogin").checked=!target;
      $("launchNote").textContent=String(e||"无法更改登录启动设置。");
    }
  };
  for (const id of ["pace","confirmRisky","read","pointer","tolerance","speaker","micDevice","speechLanguage"]){
    const el=$(id), key=el.type==="checkbox"?"checked":"value";
    el[key]=p[id]; el.onchange=async()=>{
      voiceCtrl.stop();
      p[id]=id==="pace"?Number(el.value):el[key];
      if(id==="micDevice")listInputs();
      if(id==="read")stopPreview();
      if(id==="speaker"){
        if(p.speaker==="saved"){
          if(!voiceCtrl.hasSpeaker()){
            p.speaker=prefs().speaker;
            render();
            voiceCtrl.openWizard({repair:needsRepair()});
            return;
          }else if(!voiceCtrl.isEnabled()){
            save(p);render();
            const res=await voiceCtrl.setEnabled(true);
            if(p.speaker==="saved"&&!res?.enabled){p.speaker="off";save(p);render();}
            return;
          }
        }else if(voiceCtrl.isEnabled()){
          save(p);render();
          await voiceCtrl.setEnabled(false);
          return;
        }
      }
      save(p);render();
    };
  }
  // Settings persist immediately. The setup dialog keeps a separate draft until Finish.
  function bindScope(scopes,target,which,note,reload,selection,changed){
    let version=0;
    async function refresh(){
      const n=++version, current=selection(), full=current.scope==="screen";
      [...scopes.children].forEach((b,i)=>{
        const active=full===(i===0);
        b.classList.toggle("active",active);
        b.setAttribute("aria-pressed",String(active));
      });
      target.replaceChildren();
      which.textContent=full?"选择显示器":"选择应用";
      note.textContent="正在读取…";
      syncSetup();
      try {
        const list=await request(full?"screens":"apps");
        if(n!==version||selection()!==current)return;
        if(full)list.unshift({key:"pointer",label:"开始共享时鼠标所在屏幕"});
        target.add(new Option("请选择",""));
        list.forEach(item=>target.add(new Option(item.label,item.key)));
        target.value=list.some(x=>x.key===current.target)?current.target:"";
        note.textContent=full?"该屏幕上的所有可见窗口都会共享，可以跨应用操作。":
          "只共享所选进程的窗口。关闭或重启后需要重新选择。";
        if(!target.value&&current.target)note.textContent="上次选择已失效，请重新选择。";
        else if(!list.length)note.textContent="没有可选目标，请打开应用后刷新列表。";
      }catch(e){if(n===version)note.textContent=String(e);}
      syncSetup();
    }
    [...scopes.children].forEach((b,i)=>b.onclick=()=>{
      const scope=i?"app":"screen", current=selection();
      if(current.scope===scope)return;
      Object.assign(current,{scope,target:"",label:""});
      changed();refresh();
    });
    target.onchange=()=>{
      Object.assign(selection(),{target:target.value,label:target.value?target.selectedOptions[0].text:""});
      changed();
    };
    reload.onclick=refresh;
    return refresh;
  }
  const refresh=bindScope($("scopes"),$("target"),$("which"),$("scopeNote"),$("refresh"),
    ()=>p,()=>{save(p);render();});
  const refreshDraft=bindScope($("obScopes"),$("obTarget"),$("obWhich"),$("obScopeNote"),$("obRefresh"),
    ()=>draftScope,syncSetup);
  let noteVersion=0;
  function noteButton(){
    $("noteAdd").disabled=!$("noteApp").value||!$("noteText").value.trim()||$("noteApp").disabled;
  }
  function resetNotes(){
    ++noteVersion;
    $("noteText").value=$("noteStatus").textContent="";
    $("noteList").replaceChildren();
    $("noteApp").replaceChildren();
    $("noteApp").disabled=$("noteText").disabled=true;
    noteButton();
  }
  async function notesAction(action,app,text,index){
    const n=++noteVersion,chosen=$("noteApp").value;
    $("noteApp").disabled=$("noteText").disabled=true;
    noteButton();
    for(const b of $("noteList").querySelectorAll("button"))b.disabled=true;
    try{
      const payload={action,app,text};
      if(typeof index==="number")payload.index=index;
      const {choices,notes}=await request("notes",payload);
      if(n!==noteVersion)return;
      $("noteStatus").textContent="";
      $("noteApp").replaceChildren(new Option("选择正在运行的应用",""));
      for(const name of choices)$("noteApp").add(new Option(name,name));
      if(choices.includes(chosen))$("noteApp").value=chosen;
      if(action==="add")$("noteText").value="";
      $("noteList").replaceChildren();
      for(const [name,lines] of Object.entries(notes)){
        lines.forEach((line,idx)=>{
          const row=document.createElement("div"),label=document.createElement("strong"),
            body=document.createElement("span"),edit=document.createElement("button"),
            remove=document.createElement("button");
          label.textContent=idx===0?name:"";
          body.textContent=line;
          edit.type="button";
          edit.className="editBtn";
          edit.textContent="编辑";
          edit.setAttribute("aria-label","编辑这条备注");
          edit.onclick=()=>{
            const input=document.createElement("input");
            input.type="text";input.maxLength=200;input.value=line;input.className="inlineEdit";
            const save=document.createElement("button"),cancel=document.createElement("button");
            save.type="button";save.textContent="保存";
            cancel.type="button";cancel.textContent="取消";
            const commit=()=>{const next=input.value.trim();if(next)notesAction("update",name,next,idx);};
            save.onclick=commit;
            cancel.onclick=()=>notesAction("read");
            input.onkeydown=ev=>{if(ev.key==="Enter"){ev.preventDefault();commit();}else if(ev.key==="Escape")notesAction("read");};
            row.replaceChildren(label,input,save,cancel);
            input.focus();
          };
          remove.type="button";
          remove.textContent="删除";
          remove.setAttribute("aria-label","删除这条备注");
          remove.onclick=()=>{
            if(lines.length===1){
              if(remove.textContent==="确认移除全部")notesAction("remove",name);
              else remove.textContent="确认移除全部";
            }else{
              notesAction("remove_line",name,undefined,idx);
            }
          };
          remove.onblur=()=>{remove.textContent="删除";};
          row.append(label,body,edit,remove);
          $("noteList").append(row);
        });
      }
    }catch(e){
      if(n===noteVersion)$("noteStatus").textContent=String(e);
    }finally{
      if(n===noteVersion){
        $("noteApp").disabled=$("noteText").disabled=false;
        for(const b of $("noteList").querySelectorAll("button"))b.disabled=false;
        noteButton();
      }
    }
  }
  $("noteApp").onchange=$("noteText").oninput=noteButton;
  $("noteForm").onsubmit=e=>{
    e.preventDefault();
    if(!$("noteAdd").disabled)notesAction("add",$("noteApp").value,$("noteText").value.trim());
  };
  let memoryVersion=0, stored=null;
  function cancelClear(){
    $("memoryClear").textContent="清空记忆";
    $("memoryCancel").hidden=true;
  }
  function resetMemory(){
    ++memoryVersion;
    stored=null;
    cancelClear();
    $("memoryText").value="";
    $("memoryList").replaceChildren();
    $("memoryNote").textContent="";
    $("memoryOn").checked=false;
    for(const id of ["memoryOn","memoryAdd","memoryText","memoryClear"])$(id).disabled=true;
  }
  function showMemory(value){
    stored=value;
    $("memoryOn").checked=value.enabled;
    const list=$("memoryList");
    list.replaceChildren();
    for(const [kind,label] of [["preferences","偏好"],["tasks","任务"]]){
      for(const text of value[kind]){
        const row=document.createElement("div"),tag=document.createElement("strong"),
          content=document.createElement("span"),remove=document.createElement("button");
        tag.textContent=label;
        content.textContent=text;
        remove.type="button";
        remove.textContent="删除";
        remove.setAttribute("aria-label","删除这条"+label);
        remove.onclick=()=>memoryAction("remove",{kind,text});
        if(kind==="preferences"){
          const edit=document.createElement("button");
          edit.type="button";
          edit.className="editBtn";
          edit.textContent="编辑";
          edit.setAttribute("aria-label","编辑这条偏好");
          edit.onclick=()=>{
            const input=document.createElement("input");
            input.type="text";input.maxLength=200;input.value=text;input.className="inlineEdit";
            const save=document.createElement("button"),cancel=document.createElement("button");
            save.type="button";save.textContent="保存";
            cancel.type="button";cancel.textContent="取消";
            const commit=()=>{const next=input.value.trim();if(next)memoryAction("edit",{old_text:text,text:next});};
            save.onclick=commit;
            cancel.onclick=()=>{if(stored)showMemory(stored);};
            input.onkeydown=ev=>{if(ev.key==="Enter"){ev.preventDefault();commit();}else if(ev.key==="Escape"&&stored)showMemory(stored);};
            row.replaceChildren(tag,input,save,cancel);
            input.focus();
          };
          row.append(tag,content,edit,remove);
        }else{
          row.append(tag,content,remove);
        }
        list.append(row);
      }
    }
    if(!list.children.length)list.textContent="还没有保存的记忆。";
    $("memoryOn").disabled=$("memoryText").disabled=false;
    $("memoryAdd").disabled=!$("memoryText").value.trim();
    $("memoryClear").disabled=!list.children.length&&!value.enabled;
  }
  async function memoryAction(action,fields={}){
    const n=++memoryVersion, provider=p.provider;
    if(provider!=="raixis"&&provider!=="ark")return;
    cancelClear();
    $("memoryRoute").textContent="当前服务 · "+(provider==="raixis"?"星图锐识":providers[provider]);
    $("memoryNote").textContent="正在读取…";
    for(const id of ["memoryOn","memoryAdd","memoryText","memoryClear"])$(id).disabled=true;
    for(const b of $("memoryList").querySelectorAll("button"))b.disabled=true;
    try{
      const value=await request("memory",{provider,action,...fields});
      if(n!==memoryVersion)return;
      if(action==="add"||action==="clear")$("memoryText").value="";
      showMemory(value);
      $("memoryNote").textContent=action==="clear"?"记忆已清空。":"";
    }catch(e){
      if(n!==memoryVersion)return;
      if(stored)showMemory(stored);
      $("memoryNote").textContent=String(e);
    }
  }
  $("memoryOn").onchange=()=>memoryAction("toggle",{enabled:$("memoryOn").checked});
  $("memoryText").oninput=()=>{$("memoryAdd").disabled=!$("memoryText").value.trim();};
  $("memoryForm").onsubmit=e=>{
    e.preventDefault();
    if(!$("memoryAdd").disabled)memoryAction("add",{text:$("memoryText").value});
  };
  $("memoryClear").onclick=()=>{
    if(!$("memoryCancel").hidden){memoryAction("clear");return;}
    $("memoryClear").textContent="确认清空当前服务的记忆";
    $("memoryCancel").hidden=false;
  };
  $("memoryCancel").onclick=cancelClear;
  listen("memory-changed",()=>{
    if(!$("memoryOn").closest("section").hidden)memoryAction("read");
  });
  const buttons=["login","whoami","logout","recharge"].map($);
  let accountBusy=false;
  async function accountAction(op){
    if(accountBusy)return;
    accountBusy=true;
    syncSetup();
    $("cancelLogin").hidden=op!=="login";
    buttons.forEach(x=>x.disabled=true);
    $("accountNote").textContent=op==="whoami"?"正在同步账号…":op==="login"?"请在浏览器中完成登录授权…":"正在退出…";
    try{
      const a=await request(op);
      signedIn=a.signed===true;
      $("accountDescription").hidden=signedIn;
      $("accountBadge").textContent=a.signed?"已登录":a.expired?"已过期":"未登录";
      $("accountEmail").hidden=!a.signed||!a.email||a.email===a.name;
      $("accountEmail").textContent=a.email||"";
      hostedVoice=a.signed===true&&a.realtime===true;
      qwenRealtime=hostedVoice&&a.qwenRealtime===true;
      $("recharge").hidden=!a.signed;
      render();

      $("profile").textContent=a.signed?a.name+" · "+a.credits+" 积分":
        a.expired?"登录已过期，请重新登录":"未登录";
      $("login").hidden=a.signed;
      $("logout").hidden=!a.signed;
      const unlock=a.onboardingUnlock;
      let onboardingNote="";
      if(a.signed&&a.debt<=0&&a.credits>0){
        const parts=[];
        if(a.timedCredits>0)parts.push("含 "+a.timedCredits+" 限时体验分");
        if(unlock&&unlock.status==="active"&&unlock.remaining_credits>0){
          parts.push("待解锁 "+unlock.remaining_credits+" 永久分（已解锁 "+unlock.unlocked_credits+"/"+unlock.total_unlockable+"）");
        }
        onboardingNote=parts.join(" · ");
      }
      $("accountNote").textContent=a.debt>0?"当前欠费 "+a.debt+" 积分，请充值后继续使用。":a.signed&&a.credits<=0?"积分不足，请充值后继续使用。":onboardingNote;
      if(official&&!a.signed){
        $("accountBanner").hidden=false;
        $("accountBannerText").textContent=a.expired?"锐识账号登录已过期，请重新登录":"未登录锐识账号";
        $("accountBannerAction").textContent="立即登录";
        $("accountBannerAction").onclick=()=>{page(2);accountAction("login");};
      }else if(official&&(a.debt>0||a.credits<=0)){
        $("accountBanner").hidden=false;
        $("accountBannerText").textContent=a.debt>0?a.name+" · 欠费 "+a.debt+" 积分":a.name+" · 积分余额不足";
        $("accountBannerAction").textContent="立即充值";
        $("accountBannerAction").onclick=()=>request("recharge").catch(e=>{$("accountNote").textContent=String(e);});
      }else{
        $("accountBanner").hidden=true;
      }
    }catch(e){
      if(op==="whoami"){
        signedIn=false;
        $("accountBadge").textContent="未同步";
        $("accountEmail").hidden=$("recharge").hidden=true;
        $("accountBanner").hidden=true;
        hostedVoice=false;render();
        $("profile").textContent="账号状态暂时无法确认";
        $("login").hidden=$("logout").hidden=false;
      }
      $("accountNote").textContent=String(e);
    }finally{
      accountBusy=false;
      $("cancelLogin").hidden=true;
      buttons.forEach(x=>x.disabled=false);
      if(op==="login"&&signedIn)loginPending=true;
      if(!signedIn)loginPending=false;
      syncSetup();
      checkVoiceGuide();
    }
  }
  buttons.filter(b=>b.id!=="recharge").forEach(b=>b.onclick=()=>accountAction(b.id));
  $("recharge").onclick=async()=>{
    try{await request("recharge");}catch(e){$("accountNote").textContent=String(e);}
  };
  $("cancelLogin").onclick=()=>panel("cancel-login");
  addEventListener("storage",e=>{if(e.key==="raixisBalanceRefresh"&&p.provider==="raixis")accountAction("whoami");});
  // Keys are submitted only to the native settings channel. Never store them in preferences or task requests.
  let keyBusy=false, keySaved=false, lastCustomProvider="ollama";
  function clearKey(){
    $("providerKey").value="";
    $("providerKey").oninput();
  }
  async function keyAction(op){
    const provider=p.provider, field=$("providerKey");
    if(keyBusy||!isDirect(provider))return;
    if(op==="verify"){
      const m=$("providerModel").value.trim(), u=$("providerBaseUrl").value.trim();
      if(m)p.providerModels[provider]=m; else delete p.providerModels[provider];
      if(u)p.providerBaseUrls[provider]=u; else delete p.providerBaseUrls[provider];
      save(p);
    }
    keyBusy=true;
    const data=op==="save"
      ?{key:field.value.trim()}
      :op==="verify"
      ?{model:effectiveModel(p),baseUrl:effectiveBaseUrl(p)}
      :{};
    clearKey();
    field.disabled=true;
    for(const b of [...$("connectionMode").children,...$("providers").children])b.disabled=true;
    $("keyNote").textContent=op==="verify"?"等待确认并查询模型列表…":"正在读取本机设置…";
    try{
      const result=await request(provider+"_"+op,data);
      keySaved=result.saved;
      $("keyNote").textContent=result.status===200
        ?(result.visible?"密钥有效，模型列表中可见当前模型。尚未验证推理权限。":"连接可用，列表中未找到当前模型。请核对模型 ID 与权限。")
        :result.status?"模型列表查询失败（HTTP "+result.status+"），请检查密钥、接口地址和账号权限。"
        :keySaved?"已在本机加密保存。":(keyOptional(provider)?"未保存密钥（该服务支持留空无密钥访问）。":"尚未保存密钥。");
    }catch(e){$("keyNote").textContent=String(e);}
    finally{
      keyBusy=false;field.disabled=false;field.oninput();
      field.placeholder=keySaved
        ?"输入新密钥可替换原密钥"
        :(keyOptional(provider)?"可选：输入 API Key，无鉴权服务可留空":"粘贴你的 "+providers[provider]+" API Key");
      for(const b of [...$("connectionMode").children,...$("providers").children])b.disabled=false;
    }
  }
  const sourceModels=$("sourceModels");
  if(official){
    sourceModels.remove();
  }else{
    if(p.provider&&p.provider!=="raixis")lastCustomProvider=p.provider;
    sourceModels.replaceWith(sourceModels.content.cloneNode(true));
    const box=$("providerKey");
    box.oninput=()=>{
      const draft=!!box.value.trim();
      const typedBaseUrl=$("providerBaseUrl").value.trim();
      const canVerifyWithoutKey=keyOptional(p.provider)&&!!typedBaseUrl;
      $("keySave").disabled=keyBusy||!draft;
      $("keyVerify").disabled=keyBusy||draft||(!keySaved&&!canVerifyWithoutKey);
      $("keyRemove").disabled=keyBusy||!keySaved||draft;
      syncSetup();
    };
    listen("cancel-recording",clearKey);
    addEventListener("pagehide",clearKey);
    document.addEventListener("visibilitychange",()=>{if(document.hidden)clearKey();});
    $("keySave").onclick=()=>keyAction("save");
    $("keyVerify").onclick=()=>keyAction("verify");
    $("keyRemove").onclick=()=>keyAction("remove");
    const syncCustomField=(key,value,mapName)=>{
      const trimmed=value.trim();
      if(trimmed)p[mapName][key]=trimmed;
      else delete p[mapName][key];
      if(mapName==="providerModels"&&key==="ollama")p.ollamaModel=trimmed;
      save(p);render();
    };
    $("ollamaModel").value=p.providerModels.ollama||p.ollamaModel||"";
    $("ollamaModel").onchange=()=>syncCustomField("ollama",$("ollamaModel").value,"providerModels");
    $("ollamaBaseUrl").value=p.providerBaseUrls.ollama||"";
    $("ollamaBaseUrl").onchange=()=>syncCustomField("ollama",$("ollamaBaseUrl").value,"providerBaseUrls");
    $("providerModel").onchange=()=>{if(isDirect(p.provider))syncCustomField(p.provider,$("providerModel").value,"providerModels");};
    $("providerBaseUrl").oninput=()=>box.oninput();
    $("providerBaseUrl").onchange=()=>{if(isDirect(p.provider))syncCustomField(p.provider,$("providerBaseUrl").value,"providerBaseUrls");};
    function chooseProvider(next){
      if(keyBusy||!Object.hasOwn(providers,next)||p.provider===next)return;
      if(next!=="raixis")lastCustomProvider=next;
      keySaved=false;box.placeholder="";clearKey();
      p.provider=next;
      if(p.provider!=="raixis"&&p.speech!=="whisper-local")p.speech="local";
      save(p);render();
      if(p.provider==="raixis")accountAction("whoami");
      else if(isDirect(p.provider))keyAction("status");
    }
    for(const b of $("connectionMode").children)b.onclick=()=>{
      chooseProvider(b.dataset.connection==="raixis"?"raixis":lastCustomProvider);
    };
    for(const b of $("providers").children)b.onclick=()=>chooseProvider(b.dataset.provider);
  }
  let updateBusy=false, pendingInstaller=null, downloadedInstaller=null;
  async function loadVersion(){
    try{
      const info=await request("version_info");
      if(info?.version){
        $("appVersion").textContent=info.patch_version?info.version+"（热更新）":info.version;
      }
    }catch{}
  }
  listen("update-progress",({payload})=>{
    if(!updateBusy||!payload)return;
    const pct=Math.max(0,Math.min(100,Number(payload.percent)||0));
    $("updateProgressWrap").hidden=false;
    $("updateProgress").value=pct;
    const gotMb=payload.got?(payload.got/1048576).toFixed(1):"0.0";
    const totalMb=payload.total?(payload.total/1048576).toFixed(1):"?";
    $("updateProgressText").textContent=pct+"% ("+gotMb+" / "+totalMb+" MB)";
    $("updateNote").textContent="正在下载并校验安装包 "+pendingInstaller?.version+"（支持断点续传）…";
  });
  $("checkUpdate").onclick=async()=>{
    if(updateBusy)return;
    updateBusy=true;
    pendingInstaller=null;
    downloadedInstaller=null;
    $("checkUpdate").disabled=true;
    $("applyUpdate").hidden=$("downloadUpdate").hidden=$("installUpdate").hidden=$("updateProgressWrap").hidden=true;
    $("updateNote").textContent="正在检查更新…";
    try{
      const r=await request("update_check");
      if(r.status==="available"&&r.kind==="brain_patch"){
        const mb=r.size?(r.size/1048576).toFixed(1):"1.0";
        $("applyUpdate").textContent="立即热更新到 "+r.version;
        $("applyUpdate").hidden=false;
        $("updateNote").textContent="发现小版本更新 "+r.version+"（约 "+mb+" MB），无需重装，下次任务立即生效。";
      }else if(r.status==="available"){
        const mb=r.size?(r.size/1048576).toFixed(1):"";
        pendingInstaller={version:r.version,size:r.size};
        $("downloadUpdate").textContent="下载安装包 "+r.version+(mb?"（约 "+mb+" MB）":"");
        $("downloadUpdate").hidden=false;
        $("updateNote").textContent="发现新版本 "+r.version+"（包含底层组件升级）。"+
          (official?"支持在客户端内断点续传下载，安装前验证数字签名。":"官方安装包需要登录锐识账号；如需继续使用自备密钥或本机模型，请更新源码后重新构建。");
      }else if(r.status==="up_to_date"){
        $("updateNote").textContent="已是最新版本（"+(r.current||$("appVersion").textContent)+"）。";
      }else{
        $("updateNote").textContent=r.message||"暂时没有可用更新。";
      }
    }catch(e){
      $("updateNote").textContent=String(e);
    }finally{
      updateBusy=false;
      $("checkUpdate").disabled=false;
    }
  };
  $("applyUpdate").onclick=async()=>{
    if(updateBusy)return;
    if(localStorage.getItem("state")==="处理中"){
      $("updateNote").textContent="请先停止当前任务或通话后再更新。";
      return;
    }
    updateBusy=true;
    $("checkUpdate").disabled=$("applyUpdate").disabled=true;
    $("updateNote").textContent="正在下载并验证签名…";
    try{
      const r=await request("update_apply");
      $("applyUpdate").hidden=true;
      $("updateNote").textContent="已更新到 "+r.version+"，下一次任务将直接使用新版本。";
      await loadVersion();
    }catch(e){
      $("updateNote").textContent=String(e);
    }finally{
      updateBusy=false;
      $("checkUpdate").disabled=$("applyUpdate").disabled=false;
    }
  };
  $("downloadUpdate").onclick=async()=>{
    if(updateBusy||!pendingInstaller)return;
    updateBusy=true;
    $("checkUpdate").disabled=$("downloadUpdate").disabled=true;
    $("installUpdate").hidden=true;
    $("updateProgressWrap").hidden=false;
    $("updateProgress").value=0;
    $("updateProgressText").textContent="0%";
    $("updateNote").textContent="正在下载并验证安装包 "+pendingInstaller.version+"…";
    try{
      const r=await request("update_download",{version:pendingInstaller.version});
      downloadedInstaller=r.version;
      $("updateProgress").value=100;
      $("updateProgressText").textContent="100%";
      $("downloadUpdate").hidden=true;
      $("installUpdate").hidden=false;
      $("updateNote").textContent="StarDive "+r.version+" 已下载并通过签名与 SHA-256 校验。点击「退出并安装」将退出助手并打开安装向导。";
    }catch(e){
      $("updateProgressWrap").hidden=true;
      $("updateNote").textContent=String(e);
    }finally{
      updateBusy=false;
      $("checkUpdate").disabled=$("downloadUpdate").disabled=false;
    }
  };
  $("installUpdate").onclick=async()=>{
    if(updateBusy||!downloadedInstaller)return;
    if(localStorage.getItem("state")==="处理中"){
      $("updateNote").textContent="请先停止当前任务或通话后再安装更新。";
      return;
    }
    updateBusy=true;
    $("installUpdate").disabled=true;
    $("updateNote").textContent="正在复验签名并启动安装向导…";
    try{
      await invoke("install_update",{version:downloadedInstaller});
    }catch(e){
      $("updateNote").textContent=String(e);
      updateBusy=false;
      $("installUpdate").disabled=false;
    }
  };
  $("linkProject").onclick=()=>invoke("open_external",{url:"https://github.com/starixs/StarDive"}).catch(()=>{});
  $("linkLicense").onclick=()=>invoke("open_external",{url:"https://github.com/starixs/StarDive/blob/main/NOTICE.md"}).catch(()=>{});
  $("linkFeedbackIssue").onclick=()=>invoke("open_external",{url:"https://github.com/starixs/StarDive/issues/new?template=bug_report.yml"}).catch(()=>{});
  let feedbackQrSynced=false, feedbackQrBusy=false;
  function setFeedbackQrStatus(text){
    $("feedbackQrStatus").textContent=text;
    $("feedbackQrModalStatus").textContent=text;
  }
  function updateFeedbackUiVisibility(){
    $("openWeChatQr").hidden=!official;
    $("officialFeedbackCard").hidden=!official;
    $("ossFeedbackCard").hidden=official;
    if(!official)$("feedbackQrModal").hidden=true;
  }
  async function syncFeedbackQr(force){
    if(!official||feedbackQrBusy)return;
    if(feedbackQrSynced&&!force)return;
    feedbackQrBusy=true;
    $("refreshFeedbackQr").disabled=$("refreshFeedbackQrModal").disabled=true;
    if(force)setFeedbackQrStatus("正在同步最新群码…");
    try{
      const r=await request("feedback_qr",{remote:true});
      if(r?.dataUrl&&/^data:image\/(png|jpeg|webp);base64,/.test(r.dataUrl)){
        $("feedbackQrImg").src=r.dataUrl;
        $("feedbackQrModalImg").src=r.dataUrl;
      }
      if(r?.source==="remote"){
        feedbackQrSynced=true;
        setFeedbackQrStatus("已同步云端最新群码");
      }else if(r?.source==="cache"){
        feedbackQrSynced=true;
        setFeedbackQrStatus(force?"网络暂不可用，当前显示本地缓存群码":"当前显示本地缓存群码");
      }else if(force){
        setFeedbackQrStatus("网络暂不可用，当前显示内置群码");
      }else{
        setFeedbackQrStatus("");
      }
    }catch{
      if(force)setFeedbackQrStatus("刷新失败，当前显示内置群码");
    }finally{
      feedbackQrBusy=false;
      $("refreshFeedbackQr").disabled=$("refreshFeedbackQrModal").disabled=false;
    }
  }
  function openFeedbackQrModal(){
    if(!official)return;
    $("feedbackQrModal").hidden=false;
    syncFeedbackQr(false);
  }
  function closeFeedbackQrModal(){
    $("feedbackQrModal").hidden=true;
  }
  $("openWeChatQr").onclick=openFeedbackQrModal;
  $("feedbackQrBox").onclick=openFeedbackQrModal;
  $("zoomFeedbackQr").onclick=openFeedbackQrModal;
  $("closeFeedbackQrModal").onclick=closeFeedbackQrModal;
  $("feedbackQrModal").onclick=e=>{if(e.target===$("feedbackQrModal"))closeFeedbackQrModal();};
  $("refreshFeedbackQr").onclick=()=>syncFeedbackQr(true);
  $("refreshFeedbackQrModal").onclick=()=>syncFeedbackQr(true);
  document.addEventListener("keydown",e=>{if(e.key==="Escape"&&!$("feedbackQrModal").hidden)closeFeedbackQrModal();});
  updateFeedbackUiVisibility();
  $("diagDetailsBtn").onclick=()=>{$("diagDetails").hidden=!$("diagDetails").hidden;};
  $("copyDiagnostic").onclick=async()=>{
    $("diagNote").textContent="正在生成诊断报告…";
    try{
      const r=await request("diagnostic_report",{mode:p.mode,provider:p.provider,scope:p.scope,speech:p.speech,confirmRisky:p.confirmRisky});
      if(navigator.clipboard?.writeText)await navigator.clipboard.writeText(r.report);
      $("diagNote").textContent="已复制诊断报告（不含密钥、正文和截图）。";
    }catch(e){$("diagNote").textContent=String(e);}
  };
  let historyItems=[], historySelected=null;
  function historyGroup(ts){
    const d=new Date(ts), now=new Date();
    const start=new Date(now.getFullYear(),now.getMonth(),now.getDate()).getTime();
    if(d.getTime()>=start)return "今天";
    if(d.getTime()>=start-86400000)return "昨天";
    return "更早";
  }
  function renderHistory(){
    const q=$("historySearch").value.trim().toLowerCase();
    const visible=q?historyItems.filter(it=>[it.title,it.result,it.scope].some(v=>String(v||"").toLowerCase().includes(q))):historyItems;
    const done=visible.filter(it=>it.status==="done").length;
    $("historyStats").textContent=visible.length?"共 "+visible.length+" 条记录（已完成 "+done+" 条）":"暂无匹配的任务记录";
    const list=$("historyList");
    list.replaceChildren();
    if(!visible.length){
      $("historyDetail").innerHTML='<p class="mutedNote">还没有任务记录。按 Ctrl + Shift + Space 唤起小岛开始任务。</p>';
      return;
    }
    if(!visible.some(it=>it.id===historySelected))historySelected=visible[0].id;
    let lastGroup="";
    for(const item of visible){
      const g=historyGroup(item.startedAt||Date.now());
      if(g!==lastGroup){
        const gh=document.createElement("div");gh.className="historyGroup";gh.textContent=g;list.append(gh);lastGroup=g;
      }
      const btn=document.createElement("button");
      btn.type="button";btn.className="historyItem"+(item.id===historySelected?" active":"");
      const st={done:"已完成",needs_input:"等你回答",stopped:"已停止",error:"未完成"}[item.status]||item.status;
      const t=new Date(item.startedAt||Date.now()).toLocaleTimeString([],{hour:"2-digit",minute:"2-digit"});
      const strong=document.createElement("strong");strong.textContent=item.title;
      const meta=document.createElement("span");meta.textContent=t+" · "+st+" · "+(names[item.mode]||item.mode);
      btn.append(strong,meta);
      btn.onclick=()=>{historySelected=item.id;renderHistory();};
      list.append(btn);
    }
    const sel=visible.find(it=>it.id===historySelected)||visible[0];
    const st={done:"已完成",needs_input:"等你回答",stopped:"已停止",error:"未完成"}[sel.status]||sel.status;
    const dur=sel.durationMs?(sel.durationMs/1000).toFixed(1)+"s":"—";
    const detail=$("historyDetail");
    detail.replaceChildren();
    const head=document.createElement("div");head.className="historyDetailHead";
    const b1=document.createElement("span");b1.className="badge";b1.textContent=st;
    const b2=document.createElement("span");b2.className="badge muted";b2.textContent=names[sel.mode]||sel.mode;
    const tm=document.createElement("span");tm.className="mono";tm.textContent=new Date(sel.startedAt||Date.now()).toLocaleString()+" · 耗时 "+dur;
    head.append(b1,b2,tm);
    const title=document.createElement("strong");title.textContent=sel.title;
    const resBox=document.createElement("div");resBox.className="historyResult";resBox.textContent=sel.result||"（无文本回复）";
    const foot=document.createElement("div");foot.className="inlineActions";
    const copyBtn=document.createElement("button");copyBtn.type="button";copyBtn.className="regular";copyBtn.textContent="复制结果";
    copyBtn.onclick=async()=>{
      try{if(navigator.clipboard?.writeText)await navigator.clipboard.writeText(sel.result||sel.title);copyBtn.textContent="已复制";setTimeout(()=>{copyBtn.textContent="复制结果";},1500);}catch{}
    };
    const scopeTag=document.createElement("span");scopeTag.className="mutedNote";scopeTag.textContent="范围："+(sel.scope||"—")+" · 服务："+(sel.provider==="raixis"?"星图锐识":providers[sel.provider]||sel.provider||"—");
    foot.append(copyBtn,scopeTag);
    detail.append(head,title,resBox,foot);
  }
  async function loadHistory(){
    $("historyCancel").hidden=true;
    $("historyClear").textContent="清空";
    try{
      const r=await request("history",{action:"list"});
      historyItems=Array.isArray(r?.items)?r.items:[];
    }catch{historyItems=[];}
    renderHistory();
  }
  $("historySearch").oninput=renderHistory;
  $("historyRefresh").onclick=loadHistory;
  $("historyCancel").onclick=()=>{$("historyCancel").hidden=true;$("historyClear").textContent="清空";};
  $("historyClear").onclick=async()=>{
    if($("historyCancel").hidden){$("historyCancel").hidden=false;$("historyClear").textContent="确认清空全部";return;}
    try{await request("history",{action:"clear"});historyItems=[];historySelected=null;}catch{}
    $("historyCancel").hidden=true;$("historyClear").textContent="清空";
    renderHistory();
  };
  function setupModelHint(){
    if(!p.provider)return "请选择模型服务";
    if(p.provider==="raixis")return accountBusy?"正在同步账号…":signedIn?"":"请先登录锐识账号";
    if(keyBusy)return "正在检查模型设置…";
    if($("providerKey").value.trim())return "请先保存或清空密钥";
    if(!effectiveModel(p))return "请输入模型 ID";
    if(keyOptional(p.provider)&&!effectiveBaseUrl(p))return "请填写接口地址";
    if(effectiveBaseUrl(p)&&!setupHost())return "请检查接口地址";
    if(isDirect(p.provider)&&!keyOptional(p.provider)&&!keySaved)return "请先保存密钥";
    return "";
  }
  function setupHost(){
    // Never show userinfo, query parameters or paths in the consent summary.
    try{
      const url=new URL(effectiveBaseUrl(p));
      return ["http:","https:"].includes(url.protocol)?url.host:"";
    }catch{return "";}
  }
  function setupDisclosure(){
    const local=p.provider==="ollama"&&!effectiveBaseUrl(p);
    let recipient=p.provider==="raixis"?"星图锐识":providers[p.provider]||"所选服务";
    if(effectiveBaseUrl(p)){
      recipient=(p.provider==="ollama"?"Ollama":recipient)+"（"+(setupHost()||"请核对接口地址")+"）";
    }
    const task=local?"本机 Ollama 处理指令、共享画面和控件信息。":
      "提交任务后，指令、共享画面和控件信息将发送给"+recipient+"。";
    let voice="语音在本机转写，转写文字随指令提交。";
    if(p.speech.startsWith("raixis")){
      voice=hostedVoice&&continuous(p)
        ?"开启语音后，锐识会将声音和画面转发给"+(qwenRealtime?"千问":"豆包")+"，按积分计费。"
        :"开启语音后，录音将发送给锐识，按积分计费。";
    }
    return task+"\n"+voice;
  }
  function syncSetup(){
    if(!setup.open)return;
    const sharing=!$("obSharing").hidden;
    if(!sharing&&!$("voiceWizardModal").open)includeVoice=p.provider==="raixis"&&!profileState?.enrolled;
    $("obVoiceStep").hidden=$("obVoiceArrow").hidden=!includeVoice;
    $("obPermissionStep").firstElementChild.textContent=includeVoice?"3":"2";
    const welcome=official&&!signedIn&&!permissionsOnly;
    $("accountTitle").textContent=welcome?"看屏、听懂、帮你操作桌面":"星图锐识账号";
    $("accountIntro").hidden=$("accountHighlights").hidden=!welcome;
    $("accountDescription").hidden=welcome||signedIn;
    const issue=permissionsOnly?"":setupModelHint();
    $("obNext").hidden=!sharing&&welcome;
    $("obNext").disabled=(!sharing&&includeVoice&&!profileState)||!!issue||(sharing&&!$("obTarget").value);
    $("obHint").textContent=(sharing&&issue?"请返回检查账号或模型设置":issue)||(sharing&&!$("obTarget").value?"请选择共享目标":"");
    if(sharing){
      $("obControl").textContent=p.mode==="drive"?"前台使用真实键鼠，移动鼠标即可接管。":"后台仅操作共享目标，不切换前台焦点。";
      $("obDisclosure").textContent=setupDisclosure();
      if(!$("obNext").disabled)$("obHint").textContent="连按两次 Esc 可停止任务并关麦";
    }else if(welcome){
      $("obHint").textContent="在浏览器中完成登录。点击「开始录制」前不会开麦，设置期间不共享画面。";
    }else if(!issue){
      $("obHint").textContent=includeVoice?"下一步，录制个人声纹（可跳过）":"下一步，选择共享范围";
    }
  }
  function setupStep(sharing){
    $("obHeading").textContent=sharing?"权限与共享范围":official?"登录锐识账号":"模型与接入方式";
    $("obModel").hidden=sharing;
    $("obSharing").hidden=!sharing;
    $("obKeys").hidden=!official;
    $("obVoiceKey").hidden=!p.voiceShortcut||p.speech==="whisper-local";
    $("obVoiceCap").textContent=voiceShortcutDisplay(p.voiceShortcut);
    $("obFirstLabel").textContent=official?"登录":"模型";
    $("obStepTag").hidden=permissionsOnly;
    [...$("obStepTag").children].forEach((el,i)=>{
      if(i===(sharing?4:0))el.setAttribute("aria-current","step");
      else el.removeAttribute("aria-current");
    });
    $("obBack").hidden=!sharing||permissionsOnly;
    $("obNext").textContent=sharing?(permissionsOnly?"保存范围":official?"开始使用":"同意并完成"):"继续　→";
    if(sharing)refreshDraft();
    else if(isDirect(p.provider))keyAction("status");
    syncSetup();
    $("obBody").scrollTop=0;
    $("obHeading").focus();
  }
  function openSetup(onlyScope){
    permissionsOnly=onlyScope;
    draftScope={scope:p.scope,target:p.target,label:p.label};
    if(!onlyScope)$("obConnection").append($("modelControls"));
    setup.showModal();
    setupStep(onlyScope);
  }
  function closeSetup(){
    setup.close();
    if(!permissionsOnly){
      if(!official)clearKey();
      $("modelHome").append($("modelControls"));
      $("accountTitle").textContent="星图锐识账号";
      $("accountIntro").hidden=$("accountHighlights").hidden=true;
      $("accountDescription").hidden=signedIn;
    }
    draftScope=null;
    localStorage.setItem(setupSeen,"1");
    if(needsRepair()&&!prompted)checkVoiceGuide();
  }
  $("obNext").onclick=()=>{
    if($("obSharing").hidden){
      if(includeVoice)showVoiceGuide(true,false);
      else setupStep(true);
      return;
    }
    if(!$("obTarget").value||$("obTarget").value!==draftScope.target)return;
    Object.assign(p,draftScope,{label:$("obTarget").selectedOptions[0].text});
    save(p);closeSetup();render();
    if(p.provider==="raixis")request("funnel",{stage:"share_selected",mode:p.mode}).catch(()=>{});
  };
  $("obBack").onclick=()=>setupStep(false);
  $("obClose").onclick=closeSetup;
  setup.oncancel=e=>{
    e.preventDefault();
    if($("obBack").hidden)closeSetup();else setupStep(false);
  };
  $("openOnboarding").onclick=()=>openSetup(false);
  $("showPermissions").onclick=()=>openSetup(true);
  $("open").onclick=()=>{panel("hide");panel("input");};
  $("quit").onclick=$("sideQuit").onclick=()=>panel("quit");
  listen("voice-settings",()=>page(3));
  listen("open-history",()=>page(7));
  listen("open-update",()=>{page(6);$("checkUpdate").click();});
  listen("progress",({payload:m})=>{$("service").textContent=m.event==="status"?m.text:"处理中";});
  listen("cancel",()=>{$("service").textContent="已停止";});
  addEventListener("storage",e=>{if(e.key==="state")$("service").textContent=e.newValue;});
  render();page(0);
  voiceCtrl.refresh(true);
  if(p.provider==="raixis")accountAction("whoami");
  if(firstRun)openSetup(false);
}

// Paint only the surface at monitor resolution. Text, icons and input stay
// in the DOM, outside the soft edge filter. No native mask tracks the animation.
function observeIsland(pill){
  const canvas=$("islandSurface"), ctx=canvas.getContext("2d");
  listen("island-hover",({payload:over})=>{pill.dataset.over=String(over);});
  let pending=null, sending=false;
  async function sync(){
    if(!innerWidth||!innerHeight)return;
    const {left,top,right,bottom,width,height}=pill.getBoundingClientRect();
    const radius=parseFloat(getComputedStyle(pill).borderTopLeftRadius);
    const w=Math.round(innerWidth*devicePixelRatio), h=Math.round(innerHeight*devicePixelRatio);
    if(canvas.width!==w||canvas.height!==h){canvas.width=w;canvas.height=h;}
    ctx.clearRect(0,0,w,h);
    ctx.save();
    ctx.scale(w/innerWidth,h/innerHeight);
    const shade=ctx.createLinearGradient(0,top,0,bottom);
    shade.addColorStop(0,"#242529");shade.addColorStop(1,"#131417");
    ctx.fillStyle=shade;
    ctx.filter="blur("+Math.max(.65,.48*devicePixelRatio)+"px)";
    ctx.beginPath();ctx.roundRect(left,top,width,height,radius);ctx.fill();
    ctx.restore();

    // Never queue a second animation behind a slow IPC round trip.
    pending={bounds:[left/innerWidth,top/innerHeight,right/innerWidth,bottom/innerHeight],radius:radius/innerHeight};
    if(sending)return;
    sending=true;
    try{
      while(pending){
        const geometry=pending;pending=null;
        await invoke("island_shape",geometry).catch(()=>console.warn("Island hit area update failed"));
      }
    }finally{sending=false;}
  }
  new ResizeObserver(sync).observe(pill,{box:"border-box"});
  addEventListener("resize",sync);
}

function island(){
  // WebView2 populates the installed voices asynchronously on first access.
  localVoices();
  if(window.ResizeObserver)observeIsland($("voiceSignal").parentElement);
  let busy=false, recording=null, generation=0;
  const caption=$("caption"), input=$("prompt");
  const pill=caption.closest(".pill");
  let journalId="", paint=0, collapse, draftId="";
  function stamp(stage,id=journalId,seq=0){
    if(!id)return;
    invoke("journal_ui",{id,stage,timestamp:Date.now(),seq}).catch(()=>{});
  }
  function startLog(stage,id=""){
    journalId=id||Date.now()+"-"+crypto.randomUUID();
    stamp(stage);
  }
  function visible(stage,element){
    const id=journalId, seq=++paint;
    if(!id)return;
    const deadline=Date.now()+600;
    function painted(){
      if(seq!==paint||id!==journalId||document.hidden||!element.getClientRects().length)return;
      const style=getComputedStyle(element);
      if(style.visibility==="visible"&&Number(style.opacity)>0)stamp(stage,id,seq);
      else if(Date.now()<deadline)requestAnimationFrame(painted);
    }
    requestAnimationFrame(()=>requestAnimationFrame(painted));
  }
  // Loading ends on the live service acknowledgement or MediaRecorder.start().
  function voiceSignal(phase){
    const icon=$("voiceSignal");
    icon.dataset.phase=phase;
    icon.setAttribute("aria-label",phase==="loading"?"正在加载语音":phase==="listening"?"麦克风正在收音":"麦克风未收音");
  }
  function watchCapture(stream,active){
    const track=stream.getAudioTracks()[0];
    const update=()=>voiceSignal(active()&&track.readyState==="live"&&!track.muted&&track.enabled?"listening":"idle");
    const events=["mute","unmute","ended"];
    events.forEach(name=>track.addEventListener(name,update));
    return {update,close(){
      events.forEach(name=>track.removeEventListener(name,update));
      voiceSignal("idle");
    }};
  }
  // Only the local WebView hover light uses these values.
  addEventListener("pointermove",e=>{
    const style=document.body.style;
    style.setProperty("--light-x",e.clientX+"px");
    style.setProperty("--light-y",e.clientY+"px");
  },{passive:true});
  const say=(title,note,stage="")=>{
    ++paint;
    const split=title.indexOf(" · ");
    caption.firstElementChild.textContent=split<0?title:title.slice(0,split);
    if(split>=0){
      const detail=document.createElement("span");
      detail.textContent=title.slice(split);
      caption.firstElementChild.append(detail);
    }
    caption.lastElementChild.textContent=note;
    caption.title=title+"　"+note;
    if(stage&&note){
      if(["answer_visible","failure_visible","transcript_visible","preview_visible"].includes(stage)){
        clearTimeout(collapse);
        pill.dataset.reply="true";
        if(!choicesActive)collapse=setTimeout(()=>delete pill.dataset.reply,8000);
      }
      visible(stage,caption.lastElementChild);
    }
  };
  let choicesActive=false, choiceGeneration=0;
  function clearChoices(){
    choicesActive=false;
    choiceGeneration++;
    const box=$("choices");
    if(box){
      box.hidden=true;
      box.replaceChildren?.();
    }
    pill.classList?.toggle("has-choices",false);
  }
  function showChoices(options,{liveStream=""}={}){
    clearChoices();
    const cleaned=(Array.isArray(options)?options:[])
      .map(v=>String(v||"").trim())
      .filter(v=>v&&v.length<=64)
      .slice(0,4);
    const box=$("choices");
    if(!cleaned.length||!box||!box.replaceChildren||typeof document.createElement!=="function")return false;
    const token=++choiceGeneration;
    let picked=false;
    for(const opt of cleaned){
      const btn=document.createElement("button");
      btn.type="button";
      btn.textContent=opt;
      btn.title=opt;
      btn.onclick=async event=>{
        if(!event?.isTrusted||picked||token!==choiceGeneration)return;
        picked=true;
        clearChoices();
        say("正在执行",opt,"transcript_visible");
        if(liveStream&&live?.connected){
          try{await invoke("live_text",{stream:liveStream,text:opt});}
          catch(e){say("未完成",String(e),"failure_visible");}
        }else{
          await submitTask(opt,prefs(),{clearInput:false});
        }
      };
      box.append(btn);
    }
    choicesActive=true;
    box.hidden=false;
    clearTimeout(collapse);
    pill.dataset.reply="true";
    pill.classList?.toggle("has-choices",true);
    return true;
  }
  let activeConfirmId="", confirmTick=null;
  const surfaceSlot=$("surfaceSlot");
  const islandSurfaceStore=globalThis.StarDiveSurface?globalThis.StarDiveSurface.createStore({
    onAction(payload){
      Promise.resolve(invoke("ui_action",{
        surfaceId:payload.surface_id,
        action:payload.action,
        epoch:payload.epoch??null,
        context:payload.context??null,
      })).catch(()=>{});
    },
    onInsert(text){
      Promise.resolve(invoke("answer_insert",{text})).catch(()=>{});
    },
    onChange(){renderIslandSurface();},
  }):null;
  function renderIslandSurface(){
    if(!surfaceSlot||!islandSurfaceStore)return;
    const entry=islandSurfaceStore.ephemeral;
    surfaceSlot.replaceChildren();
    if(!entry){
      surfaceSlot.hidden=true;
      pill.classList?.toggle("has-surface",false);
      Promise.resolve(invoke("island_resize",{height:82})).catch(()=>{});
      return;
    }
    clearChoices();
    surfaceSlot.appendChild(globalThis.StarDiveSurface.renderEntryDom(document,entry,islandSurfaceStore,{compact:false}));
    surfaceSlot.hidden=false;
    clearTimeout(collapse);
    pill.dataset.reply="true";
    pill.classList?.toggle("has-surface",true);
    requestAnimationFrame?.(()=>{
      const h=Math.max(150,Math.min(350,Math.ceil(pill.scrollHeight)+14));
      Promise.resolve(invoke("island_resize",{height:h})).catch(()=>{});
    });
  }
  function clearConfirm(matchId=""){
    if(matchId&&activeConfirmId&&activeConfirmId!==matchId)return;
    activeConfirmId="";
    if(confirmTick){clearInterval(confirmTick);confirmTick=null;}
    const bar=$("confirmBar");
    if(bar){bar.hidden=true;bar.replaceChildren?.();}
    pill.classList?.toggle("has-confirm",false);
  }
  function showConfirm(m){
    const id=String(m?.confirmId||"").trim();
    const summary=String(m?.summary||"敏感操作").trim();
    const scope=String(m?.scope||"").trim();
    let left=Math.max(1,Math.min(60,Math.round(Number(m?.countdownS)||15)));
    const bar=$("confirmBar");
    if(!id||!bar||!bar.replaceChildren||typeof document.createElement!=="function")return;
    clearChoices();
    clearConfirm();
    activeConfirmId=id;
    let settled=false;
    const textEl=document.createElement("span");
    textEl.className="confirm-text";
    const renderText=()=>{
      const head=summary.length>42?summary.slice(0,42)+"…":summary;
      textEl.textContent=`${head}（${left}s · 默认拒绝）`;
      textEl.title=scope?`${scope}\n${summary}`:summary;
    };
    renderText();
    const actions=document.createElement("span");
    actions.className="confirm-actions";
    const sendDecision=approved=>async event=>{
      if(!event?.isTrusted||settled||activeConfirmId!==id)return;
      settled=true;
      clearConfirm(id);
      say(approved?"已允许本步":"已拒绝操作",summary);
      try{await invoke("confirm_reply",{confirmId:id,approved});}catch{}
    };
    const allowBtn=document.createElement("button");
    allowBtn.type="button";allowBtn.className="allow";allowBtn.textContent=id.startsWith("local-")?"确认":"允许本次";
    allowBtn.onclick=sendDecision(true);
    const denyBtn=document.createElement("button");
    denyBtn.type="button";denyBtn.className="deny";denyBtn.textContent=id.startsWith("local-")?"取消":"拒绝";
    denyBtn.onclick=sendDecision(false);
    actions.append(allowBtn,denyBtn);
    bar.append(textEl,actions);
    bar.hidden=false;
    clearTimeout(collapse);
    pill.dataset.reply="true";
    pill.classList?.toggle("has-confirm",true);
    say("确认敏感操作",summary);
    confirmTick=setInterval(()=>{
      left-=1;
      if(left<=0){
        if(!settled&&activeConfirmId===id){
          settled=true;
          clearConfirm(id);
          say("确认已超时","默认拒绝本次敏感操作");
          Promise.resolve(invoke("confirm_reply",{confirmId:id,approved:false})).catch(()=>{});
        }
        return;
      }
      renderText();
    },1000);
  }
  const destination=p=>{
    const scope=p.scope==="screen"?"整屏 "+(p.target==="pointer"?"鼠标所在屏":p.label):p.label;
    const mode=names[p.mode]+(!p.confirmRisky&&["drive","background"].includes(p.mode)?"直接执行":"");
    const provider=p.provider==="raixis"?"锐识网关":providers[p.provider]||"请选择模型服务";
    return [mode,provider,p.target?scope:"请选择共享范围"].join(" · ");
  };
  function ready(){
    const p=prefs(), gateway=continuous(p);
    const check={session:" · 本次自动识别说话人",saved:" · 使用本机声纹",off:""}[p.speaker]||"";
    $("mic").title=gateway?"开始连续语音 · "+(onDevice(p)?"本机转写 + 锐识任务":"锐识网关")+check:"开始语音转写";
    say(gateway?"连续语音":"随时听候",destination(p));
  }
  let live=null;
  async function liveCall(p){
    edit(false);
    let gateway=true;
    if(!continuous(p)||p.provider!=="raixis"){
      say("请匹配语音服务","请选择「连续语音 · 锐识网关」");
      panel("voice-settings");return;
    }
    if(!p.target){
      say("无法开始语音","请先选择共享范围");return;
    }
    const gen=++generation, id=crypto.randomUUID(), sources=new Set();
    startLog("session_start");
    const current=()=>gen===generation;
    let submitted=false;
    let reply="";
    let mut_native = { active: false, unlisten: null };
    let ctx, mic, signal, processor, connected=false, muted=false, pausedByIdleSilence=false, idlePauseTimer=null, togglingMic=false, unlisten, cursor=0, queued=0, tail=Promise.resolve();
    const flush=()=>{for(const s of sources){s.onended=null;s.stop();s.disconnect();}sources.clear();cursor=0;};
    function idleResumeSubtitle(){
      const sc=prefs().voiceShortcut;
      return sc?(voiceShortcutDisplay(sc)+" 或点麦恢复"):"点麦克风恢复收音";
    }
    function clearIdlePauseTimer(){
      if(idlePauseTimer!==null){clearTimeout(idlePauseTimer);idlePauseTimer=null;}
    }
    function scheduleIdlePause(forceReset=false){
      if(forceReset)clearIdlePauseTimer();
      const mins=normalizeIdlePauseMinutes(prefs().idlePauseMinutes);
      if(!current()||!connected||muted||call.planning||call.working||call.hearing||mins<=0){
        clearIdlePauseTimer();
        return;
      }
      if(!forceReset&&idlePauseTimer!==null)return;
      idlePauseTimer=setTimeout(()=>{
        idlePauseTimer=null;
        if(current()&&connected&&!muted&&!call.planning&&!call.working&&!call.hearing){
          toggleMute({byIdleSilence:true});
        }
      },mins*60*1000);
    }
    function syncMicButton(){
      if(live!==call)return;
      $("mic").disabled=busy&&!connected;
      $("mic").classList.toggle("listening",connected&&!muted);
      if(connected){
        $("mic").title=muted?(pausedByIdleSilence?"静默超时已静音 · 点击恢复收音":"麦克风已关（任务继续执行）· 点击恢复收音"):"暂停聆听（关闭麦克风，不影响当前任务继续执行）";
      }
    }
    function stopMicCapture(){
      mut_native.unlisten?.();mut_native.unlisten=null;
      if(mut_native.active){mut_native.active=false;Promise.resolve(invoke("native_mic_stop",{stream:id})).catch(()=>{});}
      if(processor){processor.onaudioprocess=null;processor.disconnect();processor=null;}
      if(mic){
        mic.getAudioTracks().forEach(t=>{t.onended=null;t.stop();});
        mic=null;
      }
      signal?.close();signal=null;
      // A cancelled permission request can finish after another call starts.
      if(live===call)voiceSignal("idle");
    }
    async function attachMicCapture(){
      if(!ctx||ctx.state==="closed"){
        ctx=new AudioContext({sampleRate:24000});
      }
      await ctx.resume();
      if(!current()||muted)return false;
      // Stage 1 + 2: Prefer native Rust WASAPI (IAudioClient3 low-latency +
      // hot-plug + WASAPI loopback local AEC) to bypass WebView ScriptProcessor
      // and avoid Bluetooth HFP degradation / speaker self-interruption.
      let deviceLabel=null;
      if(p.micDevice&&navigator.mediaDevices?.enumerateDevices){
        try{
          const found=(await navigator.mediaDevices.enumerateDevices()).find(d=>d.kind==="audioinput"&&d.deviceId===p.micDevice);
          if(found?.label)deviceLabel=found.label;
        }catch{}
      }
      const nativeInfo=await Promise.resolve(invoke("native_mic_start",{
        stream:id,
        deviceId:p.micDevice||null,
        deviceLabel,
        echoCancel:true,
      })).catch(()=>null);
      if(!current()||muted){
        if(nativeInfo?.ok)Promise.resolve(invoke("native_mic_stop",{stream:id})).catch(()=>{});
        return false;
      }
      if(nativeInfo?.ok===true){
        mut_native.active=true;
        mut_native.unlisten=await listen("native-mic",({payload:ev})=>{
          if(!current()||ev?.stream!==id)return;
          if(ev.kind==="level"&&connected&&!muted){
            const speaking=ev.rms>=0.015;
            voiceSignal("listening");
            if(speaking)scheduleIdlePause(true);
          }else if(ev.kind==="error"){
            if(current()&&!muted)panel("stop");
          }
        });
        if(connected&&!muted){
          Promise.resolve(invoke("native_mic_gate",{stream:id,open:true})).catch(()=>{});
          voiceSignal("listening");
        }
        return true;
      }
      if(nativeInfo?.error==="device_not_found"&&p.micDevice){
        throw new DOMException("deviceId","OverconstrainedError");
      }
      const stream=await navigator.mediaDevices.getUserMedia(micOptions(p));
      if(!current()||muted){
        stream.getTracks().forEach(t=>t.stop());
        return false;
      }
      mic=stream;
      signal=watchCapture(mic,()=>connected&&!muted);
      mic.getAudioTracks()[0].onended=()=>{if(current()&&!muted)panel("stop");};
      // Keep incomplete 20 ms frames only for this capture, never across mute or device changes.
      const frame=new Int16Array(480);
      let filled=0;
      processor=ctx.createScriptProcessor(1024,1,1);
      const capture=processor;
      processor.onaudioprocess=e=>{
        if(!current()||!connected||muted||processor!==capture)return;
        const samples=e.inputBuffer.getChannelData(0);
        let energy=0;
        for(let i=0;i<samples.length;i++)energy+=samples[i]*samples[i];
        if(samples.length&&Math.sqrt(energy/samples.length)>=0.015)scheduleIdlePause(true);
        for(const sample of samples){
          frame[filled++]=Math.max(-32768,Math.min(32767,Math.round(sample*32768)));
          if(filled<frame.length)continue;
          filled=0;
          if(queued>=8){connected=false;panel("stop");return;}
          const pcm=btoa(String.fromCharCode(...new Uint8Array(frame.buffer)));
          queued++;
          tail=tail.then(()=>current()&&connected&&!muted&&processor===capture?invoke("live_pcm",{stream:id,pcm}):null)
            .catch(()=>{if(current()&&!muted&&processor===capture)panel("stop");}).finally(()=>queued--);
        }
      };
      const inputNode=ctx.createMediaStreamSource(mic);
      {
        // Attenuate handling rumble and fan hum before the local speech detector.
        // Keep the original PCM clock and leave the reply audio path untouched.
        const highPass=ctx.createBiquadFilter();
        highPass.type="highpass";highPass.frequency.value=100;highPass.Q.value=-3;
        inputNode.connect(highPass).connect(processor);
      }
      processor.connect(ctx.destination);
      if(connected)signal.update();
      return true;
    }
    async function toggleMute(opts={}){
      const byIdleSilence=Boolean(opts?.byIdleSilence);
      if(!current()||!connected||togglingMic)return;
      togglingMic=true;
      try{
        if(!muted){
          clearIdlePauseTimer();
          muted=true;
          pausedByIdleSilence=byIdleSilence;
          call.muted=true;
          call.pausedByIdleSilence=pausedByIdleSilence;
          stopMicCapture();
          syncMicButton();
          try{
            await invoke("live_audio",{stream:id,active:false});
          }catch(e){
            if(current())say("暂停收音失败",String(e),"failure_visible");
            return;
          }
          if(current()&&connected&&!live.planning&&!live.working){
            say(pausedByIdleSilence?"静默超时已静音":"已暂停聆听",pausedByIdleSilence?idleResumeSubtitle():"点麦克风恢复收音");
          }
        }else{
          muted=false;
          pausedByIdleSilence=false;
          call.muted=false;
          call.pausedByIdleSilence=false;
          voiceSignal("loading");
          const ok=await attachMicCapture();
          if(!ok){
            muted=true;
            call.muted=true;
            stopMicCapture();
            syncMicButton();
            return;
          }
          try{
            await invoke("live_audio",{stream:id,active:true});
          }catch(e){
            muted=true;
            call.muted=true;
            stopMicCapture();
            syncMicButton();
            if(current())say("恢复收音失败",String(e),"failure_visible");
            return;
          }
          syncMicButton();
          scheduleIdlePause(true);
          if(current()&&connected&&!live.planning&&!live.working)say(gateway?"正在聆听 · 自动断句":"正在聆听","直接说出指令即可");
        }
      }catch(e){
        clearIdlePauseTimer();
        muted=true;
        call.muted=true;
        stopMicCapture();
        syncMicButton();
        if(current())say("麦克风暂不可用",String(e),"failure_visible");
      }finally{
        togglingMic=false;
      }
    }
    const call={close,gateway,toggleMute,rescheduleIdlePause:()=>scheduleIdlePause(true),muted:false,pausedByIdleSilence:false};
    function close(finished=false){
      // Permission and listener registration can resolve after Stop, even during a new call.
      clearIdlePauseTimer();
      connected=false;muted=false;pausedByIdleSilence=false;unlisten?.();unlisten=null;
      stopMicCapture();
      if(live!==call)return;
      call.connected=false;call.muted=false;call.pausedByIdleSilence=false;
      clearChoices();
      stopSpeech();reply="";flush();
      if(ctx&&ctx.state!=="closed")ctx.close();
      $("mic").classList.remove("listening");
      // Only a request already sent to the native bridge must wait for it to finish.
      if(!submitted||finished){live=null;state(false);}
      else{$("mic").disabled=true;}
    }
    function receive({payload:m}){
      if(!current()||m.stream!==id)return;
      if(m.kind==="route"){
        gateway=m.hosted!==true;
        live.gateway=gateway;
      }else if(m.kind==="state"){
        connected=m.on;
        live.connected=connected;
        if(mut_native.active)Promise.resolve(invoke("native_mic_gate",{stream:id,open:Boolean(connected&&!muted)})).catch(()=>{});
        syncMicButton();
        signal?.update();
        if(connected&&!muted){voiceSignal("listening");scheduleIdlePause(true);}
        else if(!connected){clearIdlePauseTimer();voiceSignal("loading");}
        if(connected&&!muted&&!live.planning&&!live.working)say(gateway?"正在聆听 · 自动断句":"正在聆听",p.speaker==="session"?"请先独自说一句完整指令":gateway?destination(p):"直接说出指令即可");
        else if(!connected){stopSpeech();reply="";flush();}
      }else if(m.kind==="audio_paused"){
        muted=Boolean(m.paused);
        if(!muted)pausedByIdleSilence=false;
        live.muted=muted;
        live.pausedByIdleSilence=pausedByIdleSilence;
        if(muted){clearIdlePauseTimer();stopMicCapture();}
        else {
          if(mut_native.active)Promise.resolve(invoke("native_mic_gate",{stream:id,open:Boolean(connected)})).catch(()=>{});
          signal?.update();
          scheduleIdlePause(true);
        }
        syncMicButton();
        if(m.error)say("未恢复收音",m.error,"failure_visible");
      }else if(m.kind==="review"&&!gateway&&connected){
        clearIdlePauseTimer();
        say("正在复查","已收到操作回执，正在核对新画面");
      }else if(m.kind==="reply_only"&&!gateway&&connected&&!live.planning){
        scheduleIdlePause(true);
        say("未提交操作",caption.lastElementChild.textContent);
      }else if(m.kind==="task"&&!gateway&&connected){
        live.planning=m.state==="active";
        live.working=live.planning;
        if(live.planning){clearIdlePauseTimer();live.problem=false;live.hasReply=false;}
        else scheduleIdlePause(true);
        if(live.planning)say("任务已提交","正在规划操作");
        else if(m.state==="done"){live.hasReply=true;say(m.needs_input?"需要补充":"任务已完成",m.needs_input?"请继续说明":muted?(pausedByIdleSilence?idleResumeSubtitle():"点麦克风恢复收音"):"正在听下一句");}
        else if(m.state==="stopped"&&!live.problem)say("任务已停止",muted?(pausedByIdleSilence?idleResumeSubtitle():"点麦克风恢复收音"):"正在听下一句");
      }else if(m.kind==="status"&&!gateway&&connected){
        if(m.label==="Working"){clearIdlePauseTimer();live.working=true;live.hasReply=false;live.problem=false;}
        else if(m.label==="Listening"){
          live.working=false;
          scheduleIdlePause(true);
          if(!live.planning&&!live.hearing&&!live.problem&&!live.hasReply){
            say(muted?(pausedByIdleSilence?"静默超时已静音":"已暂停聆听"):"正在聆听",muted?(pausedByIdleSilence?idleResumeSubtitle():"点麦克风恢复收音"):p.speaker==="session"?"请先独自说一句完整指令":"直接说出指令即可");
          }
        }
      }else if(m.kind==="speaker"){
        if(!gateway&&live.planning)return;
        if(m.state==="recognizing"||m.state==="locked"||m.state==="matched")scheduleIdlePause(true);
        const hint={short:"声音太短，请说完整一句",other:"声音未匹配，已忽略",recognizing:"正在转写",locked:"已识别本次说话人",matched:"声音已匹配",ignored:"未收到有效指令",retry:"未能核对这句话，请重试"};
        if(hint[m.state])say(hint[m.state],destination(p));
      }else if(m.kind==="speech"&&gateway&&connected){
        if(m.stage==="onset"){
          clearIdlePauseTimer();
          if(!live.hearing)live.before=[caption.firstElementChild.textContent,caption.lastElementChild.textContent];
          live.partial="";live.hearing=true;live.recognizing=false;
          say("正在听你说","停顿后自动识别");
        }else if(m.stage==="preview"&&live.hearing){
          live.partial=m.text;
          say(live.recognizing?"正在理解":"正在听你说",m.text,"preview_visible");
        }else if(m.stage==="checking"||m.stage==="recognizing"){
          live.recognizing=m.stage==="recognizing";
          say(live.recognizing?"正在理解":"核对语音",live.partial||"可以继续说");
        }else if(m.stage==="understood"){
          clearChoices();
          live.hearing=false;live.before=null;live.partial="";
          scheduleIdlePause(true);
          say("已识别 · 可继续说",m.text,"transcript_visible");
        }else if(m.stage==="ignored"){
          live.hearing=false;live.partial="";
          scheduleIdlePause(true);
          if(live.before)say(...live.before);
          live.before=null;
        }
      }else if(m.kind==="voice_error"){
        say("文字已返回，播报失败",m.text);
      }else if(m.kind==="turn_error"){
        clearChoices();
        stopSpeech();reply="";
        live.hearing=false;live.before=null;
        live.problem=true;
        scheduleIdlePause(true);
        say("本句未完成",m.text,"failure_visible");
      }else if(m.kind==="turn"&&gateway){
        live.working=false;
        scheduleIdlePause(true);
        if(m.state==="done")clearChoices();
        const result=[m.state==="asked"?(choicesActive?"直接说或点选 · "+(live.lastAnswer||"请选择"):"需要补充"):"本句已结束",live.lastAnswer||(muted?(pausedByIdleSilence?idleResumeSubtitle():"点麦克风恢复收音"):"正在听下一句")];
        if(live.hearing)live.before=result;else say(...result,live.lastAnswer?"answer_visible":"");
        // Agent text may arrive before execution finishes. Consume it once at the turn boundary.
        const text=reply;reply="";
        if(connected&&text&&(m.state==="done"||m.state==="asked")){
          readReply(text,prefs(),error=>{if(error&&current()&&connected)say(result[0],text+" · "+error);});
        }
      }else if(m.kind==="view"){
        if(m.status==="stale"){live.stale=true;say("画面已失效","等待重新核对目标");}
        else if(m.status==="ready"&&live.stale){live.stale=false;say("画面已更新","正在重新核对目标");}
      }else if(m.kind==="interrupted"){
        clearChoices();
        stopSpeech();reply="";
        scheduleIdlePause(true);
        flush();if(!gateway)say("已打断","正在听");
      }else if(m.kind==="user_turn"){
        clearChoices();
        stopSpeech();reply="";
        scheduleIdlePause(true);
        live.stale=false;live.lastAnswer="";live.hasReply=false;
      }else if(m.kind==="transcript"){
        if(m.role==="user"&&m.after_reply)return;
        scheduleIdlePause(true);
        if(m.role==="user"&&m.final){clearChoices();stopSpeech();reply="";live.stale=false;live.lastAnswer="";live.hasReply=false;}
        if(m.role==="agent")live.hasReply=true;
        if(gateway&&connected&&m.role==="agent"&&m.final)reply=m.text;
        if(gateway&&m.role==="agent")live.lastAnswer=m.text;
        if(!gateway&&live.planning&&m.role==="user")return;
        if(m.role==="agent"&&m.final&&m.question&&Array.isArray(m.options)&&m.options.length){
          const shown=showChoices(m.options,{liveStream:id});
          if(!live.hearing)say(shown?"直接说或点选 · "+m.text:"需要补充",m.text,"answer_visible");
          return;
        }
        if(m.role==="agent"&&m.final)clearChoices();
        if(!live.hearing)say(m.role==="user"?(gateway?"已识别 · 可继续说":m.acting?"执行中 · 可插话":m.final?"已识别 · 判断意图":"正在听你说"):"星图锐识",m.text,
          m.role==="user"?"transcript_visible":m.final?"answer_visible":"");
      }else if(m.kind==="audio"&&connected&&!gateway&&prefs().read){
        const bytes=Uint8Array.from(atob(m.pcm),c=>c.charCodeAt(0)), pcm=new Int16Array(bytes.buffer);
        const buffer=ctx.createBuffer(1,pcm.length,24000);
        buffer.copyToChannel(Float32Array.from(pcm,v=>v/32768),0);
        const s=ctx.createBufferSource();s.buffer=buffer;s.connect(ctx.destination);sources.add(s);
        s.onended=()=>{
          sources.delete(s);s.disconnect();
          if(m.last&&current()&&connected&&ctx.state==="running")
            invoke("voice_played",{stream:id}).catch(()=>{});
        };
        cursor=Math.max(cursor,ctx.currentTime+.025);s.start(cursor);cursor+=buffer.duration;
      }
    }
    live=call;state(true);panel("clear");stopSpeech();
    voiceSignal("loading");say("正在加载语音",destination(p));
    try{
      if(!await attachMicCapture())return;
      unlisten=await listen("live",receive);
      if(!current())return;
      submitted=true;
      const end=await request("live",{...p,stream:id,journalId});
      if(current()){
        if(end?.muted){
          if(live?.lastAnswer)say("回复",live.lastAnswer,"answer_visible");
          else say("已暂停聆听",end.text||"已停止语音和画面共享");
        }else{
          say("通话已结束",end?.limit?end.text:"已停止语音和画面共享");
        }
      }
    }catch(e){
      if(current()){
        if(e?.name==="OverconstrainedError"&&p.micDevice&&!mic)
          say("所选麦克风不可用","请重新连接设备，或在设置 → 模型与语音 → 语音中选择系统默认。","failure_visible");
        else say(gateway?"连续语音中断":"实时音视频中断",String(e),"failure_visible");
      }
    }
    finally{
      close(true);
      if(submitted)localStorage.setItem("raixisBalanceRefresh",String(Date.now()));
    }
  }
  addEventListener("storage",e=>{
    if(e.key===prefKey()&&live)live.rescheduleIdlePause?.();
  });
  addEventListener("pagehide",()=>{
    if(recording){generation++;recording.cancel();}
    if(live){generation++;live.close();panel("stop");}
  });
  let editing=null;
  function edit(open){
    if(open)clearChoices();
    editing=open?prefs():null;
    $("editor").hidden=input.hidden=!open; caption.hidden=open;
    if(open){
      const info=$("destination");
      info.textContent=destination(editing);
      info.title=info.textContent+(editing.provider==="ollama"?"。指令、画面和控件信息交给本机 Ollama 服务处理。":"。提交后共享指令、画面和控件信息。");
    }
    $("keyboard").innerHTML=svg(open?"M3 3l18 9-18 9 4-9zM7 12h14":"M2 5h20v14H2zM6 9h1m3 0h1m3 0h1m3 0h.1M6 12h1m3 0h1m3 0h1m3 0h.1M8 15h8");
    $("keyboard").title=open?"发送":"打开指令框";
    Promise.resolve(invoke("island_focus",{focusable:Boolean(open)}))
      .then(()=>{if(open&&editing)input.focus();})
      .catch(()=>{});
    if(open)input.focus();
  }
  function publishActivity(){
    const active=busy||!!recording;
    Promise.resolve(invoke("island_activity",{active})).catch(()=>{});
    localStorage.setItem("state",active?"处理中":"待命");
  }
  function state(value){
    busy=value;$("mic").disabled=busy&&!live?.connected;$("keyboard").disabled=busy;
    publishActivity();
  }
  function openInput(){
    if(busy||recording)return;
    edit(true);
  }
  async function submitTask(text,p,{clearInput=false,originDraftId=""}={}){
    const cleaned=String(text||"").trim();
    if(!cleaned)return false;
    if(!p.provider||!p.target){
      input.value=cleaned;
      edit(false);
      say(p.provider?"请选择共享范围":"请选择模型服务","指令已保留");
      panel("settings");
      return false;
    }
    const gen=++generation;
    clearChoices();
    stopSpeech();input.blur?.();
    state(true);edit(false);say("正在准备",p.label);panel("clear");
    try{
      startLog("submitted",originDraftId||draftId);draftId="";
      const model=effectiveModel(p), baseUrl=effectiveBaseUrl(p);
      const taskReq={...p,text:cleaned,journalId,...(model?{model}:{}),...(baseUrl?{baseUrl}:{})};
      const answer=await request("task",taskReq);
      if(gen!==generation)return true;
      if(clearInput)input.value="";
      const hasOptions=answer?.needs_input&&Array.isArray(answer?.options)&&answer.options.length>0;
      const shown=hasOptions&&showChoices(answer.options);
      say(shown?"请选择 · "+answer.text:answer.needs_input?"需要补充":"回复",answer.text,"answer_visible");
      readReply(answer.text,prefs(),error=>{
        if(error&&gen===generation)say(shown?"请选择 · "+answer.text:answer.needs_input?"需要补充":"回复",answer.text+" · "+error);
      });
      return true;
    }catch(e){
      const note=String(e);
      if(gen===generation && note.startsWith("已尝试提交")){
        if(clearInput)input.value="";
        say("待核对",note);return true;
      }
      if(gen===generation)say(/^(已取消|未授权)/.test(note)?"未授权":/^(已连续|键鼠安全|控制通道)/.test(note)?"已停止":"未完成",note);
      return false;
    }
    finally{state(false);}
  }
  async function send(event){
    const text=input.value.trim(), p=prefs();
    if(!event?.isTrusted||event.repeat||event.isComposing||event.keyCode===229||!editing||!text||busy||recording)return;
    if(["scope","target","provider","ollamaModel","mode","confirmRisky"].some(k=>editing[k]!==p[k])
      || effectiveModel(editing)!==effectiveModel(p) || effectiveBaseUrl(editing)!==effectiveBaseUrl(p)){
      edit(false);say("设置已变化","请重新打开指令框，指令已保留");return;
    }
    await submitTask(text,p,{clearInput:true});
  }
  listen("progress",({payload:m})=>{
    if(!busy)return;
    const verbs={open:"打开应用",click:"点击",type:"输入",press:"按键",scroll:"滚动",move:"移动",inspect:"查看",drag:"拖动",wait:"等待画面更新",do:"执行操作",done:"核对结果"};
    if(live?.connected&&m.event==="step"){
      clearChoices();
      live.working=true;
      const verb=String(m.verb||"").toLowerCase();
      const tail=live.muted?"麦克风已关":"可插话";
      const status=[verb==="wait"?"等待中 · "+tail:verb==="done"?"正在核对结果":"执行中 · "+tail,verbs[verb]||m.verb||"正在核对画面"];
      if(live.hearing)live.before=status;else say(...status,"action_visible");
      return;
    }
    say(m.event==="answer"?"回复":"正在处理",m.text||verbs[m.verb]||m.verb||"正在观察",
      m.event==="answer"?"answer_visible":"action_visible");
  });
  listen("input",openInput);
  listen("voice-toggle",async ()=>{
    if(live){
      panel("stop");
      return;
    }
    if(recording){
      if(!recording.recorder){generation++;recording.cancel();ready();}
      else recording.finish();
      return;
    }
    if(busy)return;
    clearChoices();
    stopSpeech();
    const cur=prefs();
    const livePrefs=continuous(cur)
      ?cur
      :(cur.provider==="raixis"?{...cur,speech:cur.speech==="local"?"local-live":"raixis-live"}:cur);
    await liveCall(livePrefs);
  });
  listen("confirm_request",({payload:m})=>showConfirm(m));
  listen("confirm_dismiss",({payload:m})=>clearConfirm(String(m?.confirmId||"")));
  listen("ui_surface",({payload:m})=>{islandSurfaceStore?.apply(m);});
  listen("ui_surface_close",({payload:m})=>{islandSurfaceStore?.close(m);});
  listen("ui_surface_escape",()=>{islandSurfaceStore?.handleEscapeStop();});
  listen("cancel",()=>{
    generation++;clearChoices();clearConfirm();islandSurfaceStore?.handleEscapeStop();stopSpeech();
    live?.close();
    recording?.cancel();
    panel("clear");edit(false);
    say("已停止","已执行的操作不会自动撤销");
  });
  addEventListener("storage",e=>{
    if(e.key!==prefKey())return;
    const before=prefs(e.oldValue),after=prefs(e.newValue);
    if(before.overlayVisible!==after.overlayVisible){
      Promise.resolve(invoke("set_overlay_visible",{visible:!!after.overlayVisible})).catch(()=>{});
    }
    if(before.voiceShortcut!==after.voiceShortcut){
      Promise.resolve(invoke("set_voice_shortcut",{spec:after.voiceShortcut})).catch(()=>{});
    }
    if(!after.read)stopSpeech();
    if(e.newValue&&JSON.stringify(sessionOptions(before))===JSON.stringify(sessionOptions(after)))return;
    if(live){panel("stop");return;}
    if(!busy){if(editing)edit(false);ready();}
  });
  $("more").onclick=()=>panel("settings");
  caption.onclick=()=>openInput();
  $("keyboard").onclick=e=>input.hidden?openInput():send(e);
  input.onkeydown=e=>{if(e.isComposing)return;if(e.key==="Enter")send(e);if(e.key==="Escape")edit(false);};
  $("mic").innerHTML=svg("M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0zM5 11a7 7 0 0 0 14 0M12 18v4m-4 0h8");
  $("mic").onclick=async event=>{
    if(!event.isTrusted)return;
    if(live?.connected){
      await live.toggleMute();
      return;
    }
    if(recording){
      if(!recording.recorder){generation++;recording.cancel();ready();}
      else recording.finish();
      return;
    }
    if(busy)return;
    clearChoices();
    stopSpeech();
    if(continuous(prefs()))return liveCall(prefs());
    edit(false);const gen=++generation, recordingPrefs=prefs();let stream,signal,timer;
    // getUserMedia cannot be aborted. Release the controls now and discard
    // late permission results without touching a newer recording.
    let track,finishing=false;
    const parts=[];
    const take={
      finish(){
        if(recording!==take||finishing)return;
        if(track.readyState!=="live"||take.recorder.state!=="recording")return interrupted();
        finishing=true;
        try{take.recorder.stop();}catch{interrupted();return;}
        if(recording===take){signal?.update();say("正在结束录音","请稍候");}
      },
      cancel(){
        parts.length=0;release();
        if(!finishing&&take.recorder?.state==="recording"){
          try{take.recorder.stop();}catch{} // The tracks are already closed.
        }
      }
    };
    function interrupted(){
      if(recording!==take)return;
      take.cancel();
      say("录音中断","未提交指令，请检查麦克风后重试。");
    }
    recording=take;publishActivity();
    function release(){
      if(recording!==take)return;
      recording=null;publishActivity();clearTimeout(timer);
      track?.removeEventListener("ended",interrupted);
      if(signal)signal.close();else voiceSignal("idle");
      stream?.getTracks().forEach(t=>t.stop());
      $("mic").classList.remove("recording");
    }
    try{
      voiceSignal("loading");say("正在加载语音","正在连接麦克风");
      stream=await navigator.mediaDevices.getUserMedia(micOptions(recordingPrefs));
      if(recording!==take){stream.getTracks().forEach(t=>t.stop());return;}
      track=stream.getAudioTracks()[0];
      if(track?.readyState!=="live")return interrupted();
      track.addEventListener("ended",interrupted);
      const recorder=take.recorder=new MediaRecorder(stream);
      recorder.onerror=interrupted;
      recorder.ondataavailable=e=>{if(recording===take&&e.data?.size)parts.push(e.data);};
      recorder.onstop=async()=>{
        if(recording!==take)return;
        // An error or source loss can still deliver a decodable final chunk and stop.
        if(!finishing||track.readyState!=="live"||!parts.length)return interrupted();
        stamp("recording_stop");release();
        if(gen!==generation)return;
        const {speech,speechLanguage,asrModel}=recordingPrefs;
        if(speech!==prefs().speech||asrModel!==prefs().asrModel){say("语音设置已变化","请重新录音");return;}
        state(true);say("语音转写",speech==="raixis"?"正在识别语音":"正在本机识别");
        let spokenText="", spokenDraftId="";
        try{
          const ctx=new OfflineAudioContext(1,1,24000);
          const data=await ctx.decodeAudioData(await new Blob(parts).arrayBuffer());
          const pcm=Int16Array.from(data.getChannelData(0).subarray(0,720000),v=>Math.max(-1,Math.min(1,v))*32767);
          let s="";const bytes=new Uint8Array(pcm.buffer);
          for(let i=0;i<bytes.length;i+=4096)s+=String.fromCharCode(...bytes.subarray(i,i+4096));
          if(gen!==generation)return;
          const answer=await request("voice",{pcm:btoa(s),speech,speechLanguage,asrModel,journalId});
          if(gen===generation){
            spokenText=String(answer?.text||"").trim();
            spokenDraftId=journalId;
            if(spokenText)say("正在执行",spokenText,"transcript_visible");
          }
        }catch(e){if(gen===generation)say("转写失败",String(e));}
        finally{state(false);}
        if(gen!==generation||!spokenText)return;
        const currentPrefs=prefs();
        if(["scope","target","provider","ollamaModel","mode","confirmRisky"].some(k=>recordingPrefs[k]!==currentPrefs[k])
          || effectiveModel(recordingPrefs)!==effectiveModel(currentPrefs) || effectiveBaseUrl(recordingPrefs)!==effectiveBaseUrl(currentPrefs)){
          input.value=spokenText;
          say("设置已变化","指令已保留，请确认后再试");
          return;
        }
        await submitTask(spokenText,currentPrefs,{clearInput:false,originDraftId:spokenDraftId});
      };
      recorder.start();startLog("recording_start");signal=watchCapture(stream,()=>recorder.state==="recording");signal.update();
      timer=setTimeout(take.finish,30000);
      $("mic").classList.add("recording");say("正在听","再次点麦克风结束录音");
    }catch(e){
      if(recording!==take)return;
      release();
      say("无法录音",e.name==="OverconstrainedError"?"所选麦克风不可用，请重新选择设备":"请检查麦克风权限");
    }
  };
  Promise.resolve(invoke("set_overlay_visible",{visible:!!prefs().overlayVisible})).catch(()=>{});
  Promise.resolve(invoke("set_voice_shortcut",{spec:prefs().voiceShortcut})).catch(()=>{});
  publishActivity();ready();edit(false);
}
invoke("official_build").then(value=>{
  official=value!==false;
  if(!official)Object.assign(defaults,{provider:"ollama",ollamaModel:"qwen3-vl:4b-instruct",speech:"local"});
  invoke("confirmation_default").catch(()=>false).then(enabled=>{
    defaults.confirmRisky=enabled===true;
    if($("settings"))settings();else island();
  });
});
