// Offline island exercise. The synthetic stream is silent and the Tauri transport is a stub.
const {chromium}=require("playwright");
const path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
 const browser=await chromium.launch({channel:"msedge",headless:true});
 try{
  for(const [provider,speech,ok] of [["raixis","seed",false],["ark","raixis-live",false],
      ["raixis","raixis-live",true],["ark","seed",true]]){
   const page=await browser.newPage({viewport:{width:540,height:82},reducedMotion:"no-preference"});
   const errors=[];
   page.on("pageerror",e=>errors.push(e.message));
   await page.route("**/*",route=>{
    const u=new URL(route.request().url());
    if(u.hostname!=="island.invalid"||!["/island.html","/app.js","/style.css","/mark.png"].includes(u.pathname))return route.abort();
    return route.fulfill({path:path.resolve(__dirname,"../ui",u.pathname.slice(1))});
   });
   await page.addInitScript(({provider,speech})=>{
    localStorage.prefs=JSON.stringify({provider,speech,mode:"dry-run"});
    window.captures=0;window.handlers={};window.panels=[];
    navigator.mediaDevices.getUserMedia=async()=>{
     window.captures++;
     return new AudioContext().createMediaStreamDestination().stream;
    };
    window.__TAURI__={event:{listen(name,fn){handlers[name]=fn;return ()=>{};}},core:{invoke:async(name,args)=>{
     if(name==="confirmation_default")return true;
     if(name==="panel")panels.push(args.action);
     if(name==="request"&&args.req.op==="live"){window.req=args.req;return new Promise(()=>{});}
    }}};
   },{provider,speech});
   await page.goto("https://island.invalid/island.html");
   const pill=page.locator(".pill");
   await page.locator("#mic").waitFor({state:"hidden"});
   assert.equal(await pill.evaluate(el=>el.offsetHeight),36);
   const angle=()=>page.locator(".orbit").evaluate(el=>getComputedStyle(el,"::before").transform);
   await page.waitForFunction(first=>getComputedStyle(document.querySelector(".orbit"),"::before").transform!==first,
     await angle(),{timeout:1500});
   await pill.hover();
   await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===70);
   await page.click("#mic",{timeout:4000});
   if(!ok){
    assert.equal(await page.evaluate(()=>panels.includes("voice-settings")&&!window.req&&!captures),true);
   }else{
    await page.waitForFunction(()=>window.req,null,{timeout:4000});
    assert.deepEqual(await page.evaluate(()=>[req.provider,req.speech,captures]),[provider,speech,1]);
    await page.evaluate(()=>handlers.live({payload:{stream:req.stream,kind:"state",on:true}}));
    assert.match(await page.innerText("#caption"),provider==="ark"?/实时聆听/:/自动断句/);
    if(provider==="raixis"){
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
     await page.evaluate(()=>{
      for(const m of [{kind:"transcript",role:"user",final:true,text:"下一句"},{kind:"turn",state:"done"}])
       handlers.live({payload:{stream:req.stream,...m}});
     });
     assert.doesNotMatch(await page.innerText("#caption"),/蓝色/);
    }
   }
   await page.mouse.move(0,0);
   await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===36);
   assert.equal(await page.locator("#caption strong").isVisible(),true);
   assert.equal(await page.locator("#caption small").isVisible(),false);
   assert.equal(await page.locator("#stop").isVisible(),false);
   assert.deepEqual(errors,[]);
   console.log("PASS",provider,speech,ok?"live":"blocked before capture");
   await page.close();
  }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
