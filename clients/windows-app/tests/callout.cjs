// Synthetic frames only. Verify text callout layout, tone colors, Unicode wrapping,
// corners, streaming stability, narrow fallback, bounded huge text, and legacy preservation.
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm"),assert=require("node:assert/strict");
const seg=new Intl.Segmenter(undefined,{granularity:"grapheme"});
const plain=v=>JSON.parse(JSON.stringify(v));

function createHarness(){
  const frames=[],calls=[],listeners={},timers=[],stack=[];
  let ops=[],cleared=0,nextTimer=1,measures=0,bounds=null;
  const touch=(x,y)=>{
    if(!Number.isFinite(x)||!Number.isFinite(y)) return;
    bounds=bounds
      ? {minX:Math.min(bounds.minX,x),minY:Math.min(bounds.minY,y),maxX:Math.max(bounds.maxX,x),maxY:Math.max(bounds.maxY,y)}
      : {minX:x,minY:y,maxX:x,maxY:y};
  };
  const widthOf=s=>{
    measures++;
    const fs=Number((/(\d+(?:\.\d+)?)px/.exec(ctx.font)||[])[1])||14;
    let w=0;
    for(const {segment:g} of seg.segment(String(s))){
      const cp=g.codePointAt(0)||0;
      w+=cp>=0x1100&&(cp<=0x115f||cp>=0x2e80||cp>=0x1f300)?fs:"⚠✓✕…".includes(g)?fs*0.85:g===" "?fs*0.33:fs*0.58;
    }
    return w;
  };
  const ctx={
    fillStyle:"",strokeStyle:"",font:"",lineWidth:1,textBaseline:"alphabetic",textAlign:"start",
    shadowColor:"transparent",shadowBlur:0,shadowOffsetX:0,shadowOffsetY:0,lineJoin:"miter",lineCap:"butt",globalAlpha:1,
    save(){stack.push({fillStyle:ctx.fillStyle,strokeStyle:ctx.strokeStyle,font:ctx.font,lineWidth:ctx.lineWidth});},
    restore(){Object.assign(ctx,stack.pop()||{});},
    clearRect(){cleared++;},
    beginPath(){bounds=null;},
    closePath(){},
    moveTo(x,y){touch(x,y);},
    lineTo(x,y){touch(x,y);},
    arc(x,y,r){touch(x-r,y-r);touch(x+r,y+r);},
    rect(x,y,w,h){touch(x,y);touch(x+w,y+h);},
    roundRect(x,y,w,h){touch(x,y);touch(x+w,y+h);},
    ellipse(x,y,rx,ry){touch(x-rx,y-ry);touch(x+rx,y+ry);},
    clip(){},
    setLineDash(){},
    fill(){ops.push({op:"fill",fillStyle:ctx.fillStyle,bounds:bounds&&{...bounds}});},
    stroke(){ops.push({op:"stroke",strokeStyle:ctx.strokeStyle,bounds:bounds&&{...bounds}});},
    fillRect(x,y,w,h){ops.push({op:"fillRect",fillStyle:ctx.fillStyle,bounds:{minX:x,minY:y,maxX:x+w,maxY:y+h}});},
    measureText(s){return {width:widthOf(s)};},
    fillText(text,x,y){const s=String(text);ops.push({op:"fillText",text:s,x,y,w:widthOf(s),fillStyle:ctx.fillStyle});},
    createLinearGradient(){return {addColorStop(){}};},
  };
  const canvas={width:0,height:0,getContext:()=>ctx};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,"../ui/ink.js"),"utf8"),{
    document:{querySelector:()=>canvas},Path2D:class{},Intl,
    window:{devicePixelRatio:1,__TAURI__:{
      core:{invoke:(...a)=>{calls.push(a);return Promise.resolve();}},
      event:{listen:(e,fn)=>{listeners[e]=fn;}},
    }},
    requestAnimationFrame:fn=>frames.push(fn),
    setTimeout(fn,ms){const id=nextTimer++;timers.push({id,fn,ms,cleared:false});return id;},
    clearTimeout(id){const t=timers.find(x=>x.id===id);if(t)t.cleared=true;},
  });
  return {
    async draw(payload){
      ops=[];measures=0;
      const p=listeners.draw({payload});
      while(frames.length) frames.shift()(16);
      await p;
      return {ops:[...ops],measures,calls:[...calls],timers:[...timers]};
    },
    emit:(name,payload)=>listeners[name]({payload}),
    calls,timers,frames,get cleared(){return cleared;},
  };
}

const cardOf=ops=>ops
  .filter(o=>o.op==="fill"&&o.bounds&&/^#fcfbf8$/i.test(String(o.fillStyle)))
  .sort((a,b)=>(b.bounds.maxX-b.bounds.minX)*(b.bounds.maxY-b.bounds.minY)-(a.bounds.maxX-a.bounds.minX)*(a.bounds.maxY-a.bounds.minY))[0]||null;
const inside=(b,x,y)=>x>=b.minX&&x<=b.maxX&&y>=b.minY&&y<=b.maxY;
const loneSurrogate=s=>/(?:^|[^\uD800-\uDBFF])[\uDC00-\uDFFF]|[\uD800-\uDBFF](?![\uDC00-\uDFFF])/.test(s);

function checkCard(ops,W,H,anchor,msg){
  const card=cardOf(ops);
  assert.ok(card,`${msg}: paper card fill`);
  const b=card.bounds;
  assert.ok(b.minX>=0&&b.minY>=0&&b.maxX<=W&&b.maxY<=H,`${msg}: card inside ${W}x${H}`);
  if(anchor) assert.ok(!inside(b,anchor[0],anchor[1]),`${msg}: anchor uncovered`);
  const texts=ops.filter(o=>o.op==="fillText");
  assert.ok(texts.length>=1,`${msg}: renders text`);
  for(const t of texts){
    assert.ok(t.x>=b.minX&&t.x+t.w<=b.maxX+1&&t.y>=b.minY&&t.y<=b.maxY,`${msg}: text inside card`);
    assert.equal(t.fillStyle.toLowerCase(),"#171c1f",`${msg}: high-contrast ink`);
    assert.ok(!loneSurrogate(t.text),`${msg}: no lone surrogate`);
  }
  return {card,b,texts};
}

(async()=>{
  const h=createHarness();

  // 1. Paper-ink card, leader line, anchor clearance, Chinese wrapping & explicit newline.
  {
    const text='⚠ 请先核对当前订单金额与收货地址是否完全一致，确认无误后再点击“提交”按钮\n第二行补充说明';
    const {ops,calls}=await h.draw({id:"c1",width:1280,height:720,shape:"text",args:{x:538,y:202,text,color:"#d97706"}});
    assert.deepEqual(plain(calls.at(-1)),["painted",{id:"c1",ok:true}]);
    const {texts}=checkCard(ops,1280,720,[538,202],"center warn");
    assert.ok(texts.length>=3&&texts[0].text.startsWith("⚠ ")&&texts.some(t=>t.text.includes("第二行补充说明")));
    assert.ok(ops.some(o=>o.op==="stroke"&&o.strokeStyle.toLowerCase()==="#945700"));
    assert.ok(ops.filter(o=>o.op==="fill"&&o.fillStyle.toLowerCase()==="#945700").length>=2);
    console.log("PASS paper-ink card, leader line, Chinese wrapping and warn prefix");
  }

  // 2. All 4 corners including exact 0 anchor.
  for(const [ax,ay,name] of [[0,0,"TL"],[1280,0,"TR"],[0,720,"BL"],[1280,720,"BR"]]){
    const {ops,calls}=await h.draw({
      id:`c-${name}`,width:1280,height:720,shape:"text",
      args:{x:ax,y:ay,text:"✓ 靠角长文本核对：点击这里继续下一步操作",color:"#16a34a"},
    });
    assert.equal(calls.at(-1)[1].ok,true);
    const {texts}=checkCard(ops,1280,720,[ax,ay],`corner ${name}`);
    assert.ok(texts[0].text.startsWith("✓ "));
  }
  console.log("PASS all four corners including x=0/y=0 anchor");

  // 3. 5-tone allowlist, unknown fallback, and prototype-property safety (constructor/__proto__/toString).
  {
    const cases=[
      ["#2563eb","#006781"],["#d97706","#945700"],["#dc2626","#b62d40"],["#16a34a","#146a50"],["#475569","#50595d"],
      ["#D97706","#945700"],["#ff00ff","#006781"],["red","#006781"],["constructor","#006781"],
      ["__proto__","#006781"],["toString","#006781"],["","#006781"],[undefined,"#006781"],
    ];
    for(const [wire,want] of cases){
      const {ops}=await h.draw({id:`t-${wire}`,width:800,height:500,shape:"text",args:{x:400,y:250,text:"✕ 色彩",color:wire}});
      assert.ok(ops.some(o=>o.op==="stroke"&&o.strokeStyle.toLowerCase()===want),`color ${wire} -> ${want}`);
    }
    console.log("PASS 5-tone allowlist, prototype safety and brand fallback");
  }

  // 4. Streaming delta stability near right edge (no flip or jitter).
  {
    let pinned=null;
    for(const [i,text] of ["⚠ 请","⚠ 请先检查",'⚠ 请先检查"保存"','⚠ 请先检查"保存"\n第二行继续增长触发自动换行'].entries()){
      const {ops}=await h.draw({id:`s-${i}`,width:1280,height:720,shape:"text",args:{x:1140,y:220,text,color:"#d97706"}});
      const {b}=checkCard(ops,1280,720,[1140,220],`stream ${i}`);
      assert.ok(b.maxX<1140);
      if(pinned!==null) assert.equal(b.maxX,pinned);
      pinned=b.maxX;
    }
    console.log("PASS streaming delta stability");
  }

  // 5. Unicode emoji, surrogate pairs, combining marks, URL wrapping, narrow canvases, and bounded huge text.
  {
    const uni="✓ 进度 🚀🎉👨‍👩‍👧‍👦 𠮷野家 café\u0301 https://example.com/very/long/unbroken/token/1234567890";
    const {ops}=await h.draw({id:"uni",width:640,height:360,shape:"text",args:{x:320,y:180,text:uni,color:"#16a34a"}});
    const {texts}=checkCard(ops,640,360,[320,180],"unicode");
    const joined=texts.map(t=>t.text).join("");
    assert.ok(texts.length>=2&&joined.includes("🚀")&&joined.includes("𠮷")&&joined.includes("👨‍👩‍👧‍👦"));

    for(const [W,H,ax,ay] of [[200,400,100,200],[160,100,80,50],[110,70,55,35]]){
      const {ops:nOps,calls}=await h.draw({
        id:`n-${W}x${H}`,width:W,height:H,shape:"text",
        args:{x:ax,y:ay,text:"⚠ 这是一段非常长的中文提示文字，用于在极窄共享窗口下测试降级换行与省略截断。",color:"#d97706"},
      });
      assert.equal(calls.at(-1)[1].ok,true);
      checkCard(nOps,W,H,W>=160?[ax,ay]:null,`narrow ${W}x${H}`);
    }

    for(const [id,huge] of [["cn","⚠ "+"超长中文循环测试文本".repeat(5000)],["ascii","a".repeat(50000)],["zw","\u200b".repeat(50000)+"尾"]]){
      const {ops:hOps,measures,calls}=await h.draw({id,width:640,height:360,shape:"text",args:{x:120,y:120,text:huge,color:"#d97706"}});
      assert.equal(calls.at(-1)[1].ok,true);
      assert.ok(measures<1000,`${id} bounded measures=${measures}`);
      const {texts:hTexts}=checkCard(hOps,640,360,[120,120],`huge ${id}`);
      assert.ok(hTexts.length<=8&&hTexts.at(-1).text.endsWith("…"));
    }
    console.log("PASS Unicode, narrow fallback and bounded huge text");
  }

  // 6. Legacy label, pure canvas text, invalid inputs, TTL, keep, clear, cancel, and superseded painted.
  {
    const {ops:lOps,calls:lCalls}=await h.draw({id:"lbl",width:640,height:360,shape:"label",args:{x:100,y:120,text:"普通标签"}});
    assert.equal(lCalls.at(-1)[1].ok,true);
    assert.equal(cardOf(lOps),null);
    assert.ok(lOps.some(o=>o.op==="fillText"&&o.text==="普通标签"&&o.x===100&&o.y===120));
    assert.equal(h.timers.at(-1).ms,4000);
    h.timers.at(-1).fn();
    assert.deepEqual(plain(h.calls.at(-1)),["panel",{action:"clear"}]);

    const {ops:htmlOps}=await h.draw({id:"html",width:640,height:360,shape:"text",args:{x:100,y:100,text:"<img src=x onerror=1>"}});
    assert.ok(htmlOps.filter(o=>o.op==="fillText").map(o=>o.text).join("").includes("<img src=x onerror=1>"));

    for(const [id,args] of [["nan",{x:NaN,y:10,text:"a"}],["undef",{y:10,text:"a"}],["empty",{x:0,y:0,text:"   "}]]){
      const {calls}=await h.draw({id,width:640,height:360,shape:"text",args});
      assert.deepEqual(plain(calls.at(-1)),["painted",{id,ok:false}]);
    }
    const t0=h.timers.length;
    await h.draw({id:"keep",width:640,height:360,shape:"text",args:{x:0,y:0,text:"保持",keep:true}});
    assert.equal(h.timers.length,t0);
    const c0=h.calls.length;
    await h.draw({width:640,height:360,shape:"text",args:{x:0,y:0,text:"无编号"}});
    assert.equal(h.calls.length,c0);
    assert.equal(h.timers.at(-1).ms,850);

    const clr0=h.cleared;
    assert.equal((await h.draw({id:"clr",width:640,height:360,shape:"clear",args:{}})).calls.at(-1)[1].ok,true);
    assert.ok(h.cleared>clr0);
    const tCancel=(await h.draw({id:"t",width:640,height:360,shape:"text",args:{x:50,y:50,text:"测"}})).timers.at(-1);
    h.emit("cancel");
    assert.equal(tCancel.cleared,true);

    const p1=h.emit("draw",{id:"sup1",width:640,height:360,shape:"text",args:{x:50,y:50,text:"旧"}});
    const p2=h.emit("draw",{id:"sup2",width:640,height:360,shape:"text",args:{x:50,y:50,text:"新"}});
    while(h.frames.length) h.frames.shift()(16);
    await Promise.all([p1,p2]);
    assert.deepEqual(plain(h.calls.filter(([op])=>op==="painted").slice(-2)),[["painted",{id:"sup1",ok:false}],["painted",{id:"sup2",ok:true}]]);
    console.log("PASS legacy label, boundary checks, clear, cancel, TTL and painted semantics");
  }
})().catch(e=>{console.error(e);process.exitCode=1;});
