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
    if(await settings.isVisible("#onboardingModal")){
      await settings.screenshot({path:path.join(evidence,"setup.png")});
      await settings.click("#obClose");
    }
    await settings.screenshot({path:path.join(evidence,"settings.png")});
    await island.screenshot({path:path.join(evidence,"island.png"),omitBackground:true});
    const click=(p,s)=>p.locator(s).evaluate(b=>b.click());
    const official=await settings.evaluate(()=>window.__TAURI__.core.invoke("official_build"));
    assert.match(await settings.textContent("#modelSummary"),official?/锐识/:/Ollama/);
    await click(settings,'button[data-jump="2"]');
    if(official){
      assert.equal(await settings.locator("[data-provider]").count(),0);
      assert.equal(await settings.evaluate(()=>window.__TAURI__.core.invoke("request",{req:{op:"ark_status"}})
        .then(()=>false,()=>true)),true);
    }else{
      await click(settings,'[data-provider="ark"]');
      await settings.waitForFunction(()=>document.querySelector("#keyNote").textContent.includes("尚未保存"));
      assert.equal(await settings.isDisabled("#keyVerify"),true);
      await settings.screenshot({path:path.join(evidence,"ark.png")});
      assert.equal(await settings.getAttribute("#providerKey","type"),"password");
      const fixture="synthetic-test-ark-key";
      await settings.fill("#providerKey",fixture);
      await click(settings,"#keySave");
      await settings.waitForFunction(()=>document.querySelector("#keyNote").textContent.includes("已在本机加密保存"));
      assert.equal(await settings.isEnabled("#keyVerify"),true);
      await settings.screenshot({path:path.join(evidence,"saved.png")});
      await settings.fill("#providerKey","masked****key");
      assert.equal(await settings.isDisabled("#keyVerify"),true);
      await click(settings,"#keySave");
      await settings.waitForFunction(()=>document.querySelector("#keyNote").textContent.includes("遮挡"));
      assert.equal(await settings.isEnabled("#keyVerify"),true);
      assert.equal(await settings.inputValue("#providerKey"),"");
      assert.equal(await settings.evaluate(key=>JSON.stringify(localStorage).includes(key),fixture),false);
      const file=path.join(profile,"StarDiveIslandTest007","Service",".stardive","ark_key.bin");
      const encrypted=fs.readFileSync(file);
      assert.ok(!encrypted.includes(fixture));
      const provider=()=>island.evaluate(()=>JSON.parse(localStorage["prefs-oss"]).provider);
      assert.equal(await provider(),"ark");
      for(const op of ["ark_status","deepseek_status"]){
        assert.equal(await island.evaluate(op=>window.__TAURI__.core.invoke("request",{req:{op}})
          .then(()=>false,()=>true),op),true);
      }
      await settings.reload();
      await settings.waitForSelector("#modes button");
      assert.match(await settings.textContent("#modelSummary"),/方舟/);
      await click(settings,'button[data-jump="2"]');
      await settings.waitForFunction(()=>document.querySelector("#keyNote").textContent.includes("已在本机加密保存"));
      await settings.fill("#providerKey","discard-this-draft");
      await click(settings,'#tabs button:last-child');
      assert.equal(await settings.inputValue("#providerKey"),"");
      assert.equal(await settings.isDisabled("#speechMode"),true);
      await settings.screenshot({path:path.join(evidence,"speech.png")});
      await click(settings,'#tabs button:first-child');
      await click(settings,'[data-provider="deepseek"]');
      await settings.waitForFunction(()=>document.querySelector("#keyNote").textContent.includes("尚未保存"));
      assert.ok(fs.readFileSync(file).equals(encrypted));
      assert.equal(await provider(),"deepseek");
      await click(settings,'[data-provider="raixis"]');
      assert.equal(await provider(),"raixis");
    }
    await settings.waitForSelector("#raixisPanel");
    await settings.screenshot({path:path.join(evidence,"raixis.png")});
    await click(settings,'nav button:first-child');
    console.log("PASS edition-specific providers, settings-only access and island sync");
    await click(settings,'button[data-mode="drive"]');
    await click(settings,'nav button[data-page="2"]');
    await click(settings,'#tabs button:last-child');
    await settings.waitForSelector("#drive");
    assert.equal(await settings.isChecked("#drive"),true);
    await click(settings,'#drive');
    assert.equal(await settings.isChecked("#drive"),false);
    await click(settings,'nav button:first-child');
    await click(settings,'button[data-mode="drive"]');
    await settings.waitForSelector("#drive");
    assert.equal(await settings.isChecked("#drive"),false);
    await click(settings,'#tabs button:first-child');
    await settings.waitForFunction(()=>document.querySelector("#target").options.length>=3);
    await click(settings,"#scopes button:last-child");
    await settings.waitForFunction(()=>document.querySelector("#scopeNote").textContent.startsWith("只共享"));
    await click(island,"#keyboard");
    assert.equal(await settings.inputValue("#target"),"");
    await island.locator("#prompt").fill("Sample 007");
    await island.locator("#prompt").press("Enter");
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
