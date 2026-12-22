// Synthetic frames only. Exercise the shipping renderer and real event order.
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm"),assert=require("node:assert/strict");
const frames=[],arcs=[],tips=[],calls=[],listeners={},scales=[];
let clock=0,segments=0;
const context=new Proxy({
  arc:(...a)=>arcs.push(a.slice(0,3)),translate:(...a)=>tips.push(a),scale:(...a)=>scales.push(a),
  createLinearGradient:()=>({addColorStop(){}}),lineTo(){segments++;}
},{get:(o,k)=>o[k]??(()=>{})});
const canvas={getContext:()=>context};
const runtime={
  document:{querySelector:()=>canvas},Path2D:class{},
  window:{devicePixelRatio:1.5,__TAURI__:{core:{invoke:(...a)=>calls.push(a)},event:{listen:(e,fn)=>listeners[e]=fn}}},
  requestAnimationFrame:fn=>frames.push(fn),clearTimeout(){},setTimeout(){}
};
vm.runInNewContext(fs.readFileSync(path.join(__dirname,"../ui/ink.js"),"utf8"),runtime);
const event=(name,payload)=>listeners[name]({payload});
const point=(serial,x,y,extra={})=>event("draw",{width:640,height:360,region:[-1280,-100,1280,720],
  mode:"background",shape:"point",args:{x,y},verb:"click",serial,...extra});
function tick(ms){clock+=ms;frames.splice(0).forEach(fn=>fn(clock));}
(async()=>{
  await point(1,639,359);
  tick(0);assert.deepEqual(tips.at(-1),[640,360]);
  for(let i=0;i<12;i++)tick(16);
  assert.ok(tips.at(-1)[0]>640&&tips.at(-1)[0]<1279);
  assert.ok(segments>4*12);
  tick(500);assert.deepEqual(tips.at(-1),[1279,719]);
  assert.deepEqual(scales.at(-1),[-1.5,-1.5]);assert.equal(arcs.length,0);
  event("arrival",{serial:1,ok:true,verb:"click"});tick(16);
  assert.deepEqual(arcs.at(-1),[1279,719,12]);
  tick(910);assert.equal(calls.at(-1)[1].action,"fade");
  console.log("PASS scaled negative-origin projection, tapered travel, anchored edge, pulse only after ack");
  arcs.length=0;
  await point(2,0,0,{verb:"move"});tick(0);assert.deepEqual(tips.at(-1),[1279,719]);
  tick(120);const last=tips.at(-1);
  await point(3,90,20);await point(4,100,50,{verb:"move"});
  event("arrival",{serial:3,ok:true,verb:"click"});tick(0);
  assert.deepEqual(tips.at(-1),last);tick(550);assert.deepEqual(tips.at(-1),[201,101]);
  assert.equal(arcs.length,0);
  console.log("PASS retained anchor, interrupted motion, stale ack ignored");
  await point(5,500,20,{live:true,mode:"drive",origin:[1,15]});tick(0);
  assert.deepEqual(tips.at(-1),[1.5,15.5]);
  tick(350);assert.deepEqual(tips.at(-1),[1.5,15.5],"no speculative movement before Windows moves");
  event("motion",{serial:5,pos:[207,28]});tick(16);assert.deepEqual(tips.at(-1),[207.5,28.5]);
  event("motion",{serial:4,pos:[99,99]});tick(32);assert.deepEqual(tips.at(-1),[207.5,28.5]);
  event("motion",{serial:5,pos:[1000,40]});tick(16);
  assert.deepEqual(tips.at(-1),[1000.5,40.5]);assert.equal(arcs.length,0);
  event("arrival",{serial:5,verb:"click",ok:true,pos:[1000,40]});tick(16);
  assert.deepEqual(tips.at(-1),[1000.5,40.5]);assert.equal(arcs.length,1);
  assert.deepEqual(arcs.at(-1).slice(0,2),tips.at(-1),"pulse at actual landing");
  event("cancel");const count=tips.length;tick(800);assert.equal(tips.length,count);
  await point(6,4,4);event("arrival",{serial:6,ok:false});tick(100);
  assert.equal(tips.length,count);
  console.log("PASS live samples, refusal, cancellation");
  const drive={live:true,mode:"drive",origin:[10,48]};
  await point(7,180,50,drive);tick(0);
  event("arrival",{serial:7,ok:true,verb:"click",pos:[360,100]});tick(16);
  assert.deepEqual(tips.at(-1),[360.5,100.5],"direct jump uses the final OS sample");
  assert.equal(arcs.length,2);
  await point(8,190,12,drive);tick(0);
  event("arrival",{serial:8,ok:true,verb:"click",pos:[10,48]});tick(16);
  assert.equal(arcs.length,2,"no success pulse for off-target final sample");
  await point(9,50,50,{...drive,origin:null});const hidden=tips.length;
  tick(0);tick(90);assert.equal(tips.length,hidden,"outside region stays hidden");
  event("motion",{serial:9,pos:[100,100]});tick(16);
  assert.deepEqual(tips.at(-1),[100.5,100.5]);
  event("motion",{serial:9,pos:null});tick(16);assert.equal(tips.length,hidden+1);
  event("arrival",{serial:9,ok:true,verb:"click",pos:null});tick(16);assert.equal(arcs.length,2);
  console.log("PASS foreground never leads Windows, direct jumps, final physical sample and out-of-bounds");
  const drawing=point(10,11,17,{id:"manual"});tick(16);await drawing;
  assert.equal(calls.at(-1)[0],"painted");assert.equal(calls.at(-1)[1].ok,true);
  assert.deepEqual(arcs.at(-1),[11,17,18]);
  console.log("PASS manual annotation preserved");
})().catch(e=>{console.error(e);process.exitCode=1;});
