/* Usage: node webview.cjs <staged directory> <empty test profile> <evidence dir>.
 * Only connects to the WebView2 instance started by this test. No task submission. */
const {chromium}=require("playwright");
const fs=require("node:fs"), path=require("node:path"),net=require("node:net");
const {spawn}=require("node:child_process"),assert=require("node:assert/strict");
const [stage,profile,evidence]=process.argv.slice(2).map(p=>path.resolve(p));
const sleep=ms=>new Promise(done=>setTimeout(done,ms));
(async()=>{
  fs.mkdirSync(profile);
  fs.mkdirSync(evidence,{recursive:true});
  const socket=net.createServer();
  await new Promise(resolve=>socket.listen(0,"127.0.0.1",resolve));
  const port=socket.address().port;
  await new Promise(resolve=>socket.close(resolve));
  const proc=spawn(path.join(stage,"StarDiveDesktop.exe"),[],{cwd:stage,windowsHide:true,env:{
    ...process.env, LOCALAPPDATA:profile,WEBVIEW2_USER_DATA_FOLDER:path.join(profile,"wv"),
    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS:"--remote-debugging-address=127.0.0.1 --remote-debugging-port="+port
  }});
  let browser, settings;
  try{
    for(let i=0;i<65;i++){
      if(proc.exitCode!==null)throw new Error("desktop exited "+proc.exitCode);
      await sleep(200);
      try{
        const ep=await (await fetch("http://127.0.0.1:"+port+"/json/version")).json();
        browser=await chromium.connectOverCDP(ep.webSocketDebuggerUrl,{timeout:2500});break;
      }catch{}
    }
    assert.ok(browser,"WebView2 did not open");
    let island;
    for(let i=0;i<40;i++){
      await sleep(200);
      const pages=browser.contexts()[0].pages().filter(p=>/^https?:\/\/tauri.localhost\//.test(p.url()));
      settings=pages.find(p=>p.url().endsWith("/")||p.url().endsWith("/index.html"));
      island=pages.find(p=>p.url().endsWith("/island.html"));
      if(settings&&island)break;
    }
    assert.ok(island&&settings,"Missing WebViews");
    const errors=[];
    for(const p of [settings,island]){
      p.setDefaultTimeout(5000);p.on("pageerror",e=>errors.push(e.message));
      if(p===island)await p.locator(".pill").hover();
      await p.waitForSelector("#stop");
    }
    await settings.waitForSelector("#modes button");
    await settings.screenshot({path:path.join(evidence,"settings.png")});
    await island.screenshot({path:path.join(evidence,"island.png"),omitBackground:true});
    const click=(p,s)=>p.locator(s).evaluate(b=>b.click());
    assert.match(await settings.textContent("#modelSummary"),/锐识/);
    await click(settings,'button[data-jump="2"]');
    await click(settings,'[data-provider="ark"]');
    await settings.waitForFunction(()=>document.querySelector("#arkNote").textContent.includes("尚未保存"));
    assert.equal(await settings.isDisabled("#arkVerify"),true);
    await settings.screenshot({path:path.join(evidence,"ark.png")});
    assert.equal(await settings.getAttribute("#arkKey","type"),"password");
    const fixture="synthetic-test-ark-key";
    await settings.fill("#arkKey",fixture);
    await click(settings,"#arkSave");
    await settings.waitForFunction(()=>document.querySelector("#arkNote").textContent.includes("已保存到本机"));
    assert.equal(await settings.isEnabled("#arkVerify"),true);
    await settings.screenshot({path:path.join(evidence,"saved.png")});
    await settings.fill("#arkKey","masked****key");
    assert.equal(await settings.isDisabled("#arkVerify"),true);
    await click(settings,"#arkSave");
    await settings.waitForFunction(()=>document.querySelector("#arkNote").textContent.includes("遮挡"));
    assert.equal(await settings.isEnabled("#arkVerify"),true);
    assert.equal(await settings.inputValue("#arkKey"),"");
    assert.equal(await settings.evaluate(key=>JSON.stringify(localStorage).includes(key),fixture),false);
    const encrypted=fs.readFileSync(path.join(profile,"StarDiveIslandTest007","Service",".stardive","ark_key.bin"));
    assert.ok(!encrypted.includes(fixture));
    assert.equal(await island.evaluate(()=>JSON.parse(localStorage.prefs).provider),"ark");
    assert.equal(await island.evaluate(()=>window.__TAURI__.core.invoke("request",{req:{op:"ark_status"}})
      .then(()=>false,()=>true)),true);
    await settings.reload();
    await settings.waitForSelector("#modes button");
    assert.match(await settings.textContent("#modelSummary"),/方舟/);
    await click(settings,'button[data-jump="2"]');
    await settings.waitForFunction(()=>document.querySelector("#arkNote").textContent.includes("已保存到本机"));
    await settings.fill("#arkKey","discard-this-draft");
    assert.equal(await settings.locator('[data-provider="deepseek"]').count(),0);
    await click(settings,'#tabs button:last-child');
    assert.equal(await settings.inputValue("#arkKey"),"");
    await settings.selectOption("#speech","seed");
    assert.equal(await settings.isVisible("#realtime"),true);
    await settings.screenshot({path:path.join(evidence,"speech.png")});
    await settings.selectOption("#speech","local");
    await settings.evaluate(()=>localStorage.prefs=JSON.stringify({...JSON.parse(localStorage.prefs),provider:"deepseek"}));
    const keyDir=path.join(profile,"StarDiveIslandTest007","Service",".stardive");
    assert.ok(fs.readFileSync(path.join(keyDir,"ark_key.bin")).equals(encrypted));
    assert.equal(await island.evaluate(()=>JSON.parse(localStorage.prefs).provider),"deepseek");
    assert.equal(await island.evaluate(()=>window.__TAURI__.core.invoke("request",{req:{op:"deepseek_status"}})
      .then(()=>false,()=>true)),true);
    await settings.reload();
    await settings.waitForSelector("#modes button");
    assert.match(await settings.textContent("#modelSummary"),/重新选择/);
    await click(settings,'button[data-jump="2"]');
    await settings.waitForSelector("#chooseProvider");
    await click(settings,'[data-provider="raixis"]');
    assert.equal(await settings.inputValue("#arkKey"),"");
    assert.equal(await island.evaluate(()=>JSON.parse(localStorage.prefs).provider),"raixis");
    await settings.screenshot({path:path.join(evidence,"raixis.png")});
    await click(settings,'nav button:first-child');
    console.log("PASS two routes, legacy choice, settings-only access, reload, island sync");
    await click(settings,'button[data-mode="drive"]');
    await settings.waitForSelector("#drive");
    assert.equal(await settings.isChecked("#drive"),false);
    await click(settings,'#tabs button:first-child');
    await settings.waitForFunction(()=>document.querySelector("#target").options.length>=3);
    await click(settings,"#scopes button:last-child");
    await settings.waitForFunction(()=>document.querySelector("#scopeNote").textContent.startsWith("只共享"));
    await click(island,"#keyboard");
    await island.locator("#prompt").fill("Sample 007");
    await click(island,"#keyboard");
    await island.waitForFunction(()=>document.querySelector("strong").textContent.includes("请选择"));
    await click(island,"#keyboard");
    assert.equal(await island.inputValue("#prompt"),"Sample 007");
    await click(island,"#stop");
    await island.waitForFunction(()=>document.querySelector("strong").textContent==="已停止");
    await click(settings,'nav button:first-child');
    await click(settings,'button[data-mode="background"]');
    await island.waitForFunction(()=>document.querySelector("small").textContent.includes("后台"));
    assert.deepEqual(errors,[]);
    console.log("WebView2 passed: settings, drive gate, screens/apps IPC, shared preferences, draft, stop");
  }finally{
    if(settings)await settings.evaluate(()=>window.__TAURI__.core.invoke("panel",{action:"quit"})).catch(()=>{});
    if(browser)await browser.close().catch(()=>{});
    await sleep(1000);
    if(proc.exitCode===null)proc.kill();
  }
})().catch(e=>{console.error(e.message);process.exitCode=1;});
