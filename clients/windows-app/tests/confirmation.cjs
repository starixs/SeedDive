// Offline Edge/WebView assets, synthetic cards and a stub Tauri bridge only.
const {chromium}=require("playwright");
const path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
  const browser=await chromium.launch({channel:process.platform==="win32"?"msedge":"chrome",headless:true});
  try{
    const page=await browser.newPage({viewport:{width:540,height:82}});
    const errors=[];
    page.on("pageerror",e=>errors.push(e.message));
    await page.route("**/*",route=>{
      const u=new URL(route.request().url());
      if(u.hostname!=="island.invalid"||!["/island.html","/app.js","/style.css","/mark.png"].includes(u.pathname))return route.abort();
      return route.fulfill({path:path.resolve(__dirname,"../ui",u.pathname.slice(1))});
    });
    await page.addInitScript(()=>{
      window.handlers={};
      window.decisions=[];
      window.__TAURI__={event:{listen(name,fn){handlers[name]=fn;}},core:{invoke:async(name,args)=>{
        if(name==="official_build"){
          if(location.search==="?offline")throw new Error("IPC unavailable");
          return true;
        }
        if(name==="request"&&args.req.op==="task")return new Promise(()=>{});
        if(name==="confirm_reply"){
          if(args.confirmId==="fail")throw new Error("no connection");
          decisions.push(args);
        }
      }}};
    });
    await page.goto("https://island.invalid/island.html");
    const showCard=(confirmId,ms)=>page.evaluate(({confirmId,ms})=>handlers.confirm_request({
      payload:{confirmId,summary:"删除样例文件？",scope:"测试应用",remainingMs:ms,expiresAtMs:Date.now()+ms}
    }),{confirmId,ms});
    await page.evaluate(()=>handlers.input());
    await page.fill("#prompt","测试任务");
    await page.press("#prompt","Enter");
    await showCard("sample",30000);
    await page.evaluate(()=>handlers.progress({payload:{event:"status",text:"等待操作确认"}}));
    await page.waitForSelector("#confirmBar .allow:enabled");
    await page.waitForFunction(()=>{
      const pill=document.querySelector(".pill");
      return pill.offsetWidth===530&&pill.offsetHeight===70&&!pill.getAnimations().some(a=>a.playState==="running");
    });
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    if(process.argv[2])await page.screenshot({path:path.resolve(process.argv[2],"confirmation-card.png")});
    assert.match(await page.innerText("#confirmBar"),/秒后拒绝/);
    assert.match(await page.innerText("#caption strong"),/确认敏感操作（可在设置.*隐私与安全.*安全中关闭）/);
    assert.equal(await page.locator("#caption strong").evaluate(el=>el.scrollWidth<=el.clientWidth),true);
    assert.equal(await page.locator("#confirmBar").evaluate(el=>el.scrollWidth<=el.clientWidth),true);
    await page.click("#confirmBar .allow");
    await showCard("expire",1000);
    await page.waitForSelector("#confirmBar",{state:"hidden",timeout:3000});
    assert.deepEqual(await page.evaluate(()=>decisions),[
      {confirmId:"sample",approved:true},{confirmId:"expire",approved:false}
    ]);
    await showCard("cancel",10000);
    await page.evaluate(()=>handlers.cancel());
    assert.equal(await page.isVisible("#confirmBar"),false);
    await showCard("fail",5000);
    await page.click("#confirmBar .allow");
    await page.waitForFunction(()=>document.querySelector("#caption strong").textContent==="确认回传失败");
    assert.equal(await page.evaluate(()=>decisions.length),2);
    await page.evaluate(()=>localStorage.prefs=JSON.stringify({confirmReviewed:true,confirmRisky:false}));
    await showCard("recover",5000);
    assert.equal(await page.textContent("#caption strong"),"确认敏感操作");
    await page.click("#confirmBar .deny");
    assert.deepEqual(await page.evaluate(()=>decisions.at(-1)),{confirmId:"recover",approved:false});
    await page.goto("https://island.invalid/island.html?offline");
    assert.match(await page.textContent("#caption strong"),/已暂停操作/);
    assert.equal(await page.evaluate(()=>!!handlers.confirm_request),false);
    assert.deepEqual(errors,[]);
    console.log("PASS island approval, timeout, stop, IPC failure, recovery and unknown edition");
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
