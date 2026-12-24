const canvas=document.querySelector("canvas");
const {invoke}=window.__TAURI__.core;
const {listen}=window.__TAURI__.event;
let timer, revision=0, flight, anchor;
const clamp=(v,a,b)=>Math.max(a,Math.min(b,v));
const dist=(a,b)=>Math.hypot(a.x-b.x,a.y-b.y);
const arrow=new Path2D("M0 0 Q0 -1 1 0 L30 18 Q32 20 29 21 L19 22 L25 34 Q26 36 24 37 L19 39 Q17 40 16 38 L10 26 L3 34 Q1 36 1 33 Z");
const facet=new Path2D("M1 1 L28 19 L16 20 L22 35 L18 37 L10 23 L3 31 Z");
const PAPER="#FCFBF8", INK="#171C1F", BRAND="#006781", OUTER="rgba(23,28,31,0.24)";
const TONES=new Map([
  ["#2563eb",BRAND],["#d97706","#945700"],["#dc2626","#B62D40"],
  ["#16a34a","#146A50"],["#475569","#50595D"],
]);
const segmenter=new Intl.Segmenter(undefined,{granularity:"grapheme"});
const graphemes=s=>Array.from(segmenter.segment(s),x=>x.segment);
const calloutAccent=color=>typeof color==="string"?TONES.get(color.trim().toLowerCase())||BRAND:BRAND;

function wrapText(raw,maxW,maxLines,measure){
  let end=Math.min(raw.length,Math.max(256,maxLines*80));
  if(end<raw.length&&raw.charCodeAt(end-1)>=0xd800&&raw.charCodeAt(end-1)<=0xdbff) end--;
  let over=end<raw.length;
  const lines=[];
  const push=s=>{ if(lines.length<maxLines) lines.push(s); else over=true; };
  for(const para of raw.slice(0,end).replace(/\r\n?/g,"\n").replace(/\t/g,"  ").split("\n")){
    if(lines.length>=maxLines){ over=true; break; }
    if(!para){ push(""); continue; }
    let line="", word="";
    const emit=tok=>{
      if(lines.length>=maxLines){ if(tok!==" ") over=true; return; }
      if(!line&&tok===" ") return;
      if(measure(line+tok)<=maxW){ line+=tok; return; }
      if(line){ push(line.trimEnd()); line=""; }
      if(lines.length>=maxLines||tok===" "){ if(tok!==" ") over=true; return; }
      if(measure(tok)<=maxW){ line=tok; return; }
      for(const g of graphemes(tok)){
        if(lines.length>=maxLines){ over=true; return; }
        if(line&&measure(line+g)>maxW){ push(line); line=g; }
        else line+=g;
      }
    };
    for(const {segment:g} of segmenter.segment(para)){
      if(over&&lines.length>=maxLines) break;
      if(g.length===1&&g>="!"&&g<="~"){
        word+=g;
        if(g==="/"||g==="-"){ emit(word); word=""; }
      } else {
        if(word){ emit(word); word=""; }
        emit(g);
      }
    }
    if(word) emit(word);
    if(line) push(line.trimEnd());
  }
  if(!lines.length) lines.push("");
  if(over){
    const gs=graphemes(lines.at(-1).trimEnd());
    while(gs.length&&measure(gs.join("")+"…")>maxW) gs.pop();
    lines[lines.length-1]=gs.length?gs.join("")+"…":(measure("…")<=maxW?"…":graphemes(lines.at(-1))[0]||"…");
  }
  return {lines,maxW:Math.min(maxW,Math.max(0,...lines.map(measure)))};
}

function drawCallout(c,W,H,a){
  const raw=typeof a.text==="string"?a.text:typeof a.label==="string"?a.label:"";
  if(!(raw.trim()&&W>0&&H>0&&Number.isFinite(a.x)&&Number.isFinite(a.y))) return false;
  const minD=Math.min(W,H);
  const fs=W<240||H<160?clamp(Math.floor(minD*0.11),10,13):clamp(Math.round(minD*0.022),13,18);
  const lh=Math.ceil(fs*1.38), m=minD<80?2:clamp(Math.floor(minD*0.02),4,12);
  const dotR=minD<120?3:4, gap0=minD<140?dotR+5:clamp(Math.round(fs*1.15),10,18);
  const padY=clamp(Math.round(fs*0.55),4,10), padR=clamp(Math.round(fs*0.8),6,13);
  const barW=fs<12?3:3.5, barX=fs<12?4:5, padL=barX+barW+clamp(Math.round(fs*0.5),5,9);
  const chromeW=padL+padR, r=clamp(Math.round(fs*0.6),5,10);
  const pin=(v,lim)=>lim>dotR*2+4?clamp(v,dotR+2,lim-dotR-2):lim/2;
  const dx=pin(a.x,W), dy=pin(a.y,H);
  const availW=Math.max(1,W-m*2), availH=Math.max(1,H-m*2);
  const maxW=Math.min(availW,clamp(Math.round(W*0.34),220,340));
  c.save();
  c.font=`600 ${fs}px "Segoe UI","Microsoft YaHei UI","PingFang SC",sans-serif`;
  const measure=s=>c.measureText(s).width;
  const box=(wLim,hLim)=>{
    const maxLines=Math.min(8,Math.max(1,Math.floor((hLim-padY*2)/lh)));
    const {lines,maxW:tw}=wrapText(raw,Math.max(fs,wLim-chromeW),maxLines,measure);
    return {lines,rw:Math.min(wLim,Math.ceil(Math.max(chromeW+tw,chromeW+fs*2))),rh:Math.min(hLim,Math.ceil(lines.length*lh+padY*2))};
  };
  const place=(side,gap,b)=>{
    const rx=side==="right"?Math.ceil(dx+gap):side==="left"?Math.floor(dx-gap-b.rw):clamp(Math.round(dx-b.rw/2),m,W-m-b.rw);
    const ry=side==="below"?Math.ceil(dy+gap):side==="above"?Math.floor(dy-gap-b.rh):clamp(Math.round(dy-Math.min(b.rh/2,padY+lh*0.5)),m,H-m-b.rh);
    return rx>=m&&ry>=m&&rx+b.rw<=W-m&&ry+b.rh<=H-m?{side,rx,ry,...b}:null;
  };
  const spaces=g=>({right:W-m-(dx+g),left:dx-g-m,below:H-m-(dy+g),above:dy-g-m});
  const sp=spaces(gap0), base=box(maxW,availH);
  const h=sp.right>=sp.left?["right","left"]:["left","right"];
  const v=sp.below>=sp.above?["below","above"]:["above","below"];
  const order=sp.right>=maxW?["right","left",...v]:sp.left>=maxW?["left","right",...v]
    :Math.max(sp.right,sp.left)>=Math.min(maxW,140)?[...h,...v]:[...v,...h];
  let p=order.reduce((acc,s)=>acc||place(s,gap0,base),null);
  if(!p){
    const g=Math.min(gap0,dotR+4), s=spaces(g);
    const best=[["right",s.right,availH],["left",s.left,availH],["below",availW,s.below],["above",availW,s.above]]
      .filter(([,sw,sh])=>sw>=chromeW+fs&&sh>=lh+padY*2)
      .sort((u,w)=>Math.floor((w[2]-padY*2)/lh)*(w[1]-chromeW)-Math.floor((u[2]-padY*2)/lh)*(u[1]-chromeW))[0];
    if(best) p=place(best[0],g,box(Math.min(maxW,Math.floor(best[1])),Math.floor(best[2])));
  }
  const {side,rx,ry,rw,rh,lines}=p||{
    side:"overlap",rx:clamp(Math.round(dx-base.rw/2),m,W-m-base.rw),
    ry:clamp(Math.round(dy-base.rh/2),m,H-m-base.rh),...base,
  };
  const accent=calloutAccent(a.color);
  if(side!=="overlap"){
    const ix=Math.min(r,rw/2), iy=Math.min(r,rh/2);
    const lx=side==="right"?rx:side==="left"?rx+rw:clamp(dx,rx+ix,rx+rw-ix);
    const ly=side==="below"?ry:side==="above"?ry+rh:clamp(dy,ry+iy,ry+rh-iy);
    const len=Math.hypot(lx-dx,ly-dy);
    if(len>dotR+1){
      c.lineCap="round";
      c.beginPath(); c.moveTo(dx,dy); c.lineTo(lx,ly);
      c.strokeStyle="rgba(252,251,248,0.92)"; c.lineWidth=4; c.stroke();
      c.strokeStyle=accent; c.lineWidth=2; c.setLineDash(len>=14?[4,3]:[]); c.stroke(); c.setLineDash([]);
    }
    c.beginPath(); c.arc(dx,dy,dotR+1.5,0,Math.PI*2); c.fillStyle=PAPER; c.fill();
    c.strokeStyle=OUTER; c.lineWidth=1; c.stroke();
    c.beginPath(); c.arc(dx,dy,dotR,0,Math.PI*2); c.fillStyle=accent; c.fill();
  }
  c.shadowColor="rgba(23,28,31,0.16)"; c.shadowBlur=10; c.shadowOffsetY=3;
  c.beginPath(); c.roundRect(rx,ry,rw,rh,r); c.fillStyle=PAPER; c.fill();
  c.shadowColor="transparent"; c.shadowBlur=0; c.shadowOffsetY=0;
  c.strokeStyle="#D6D5D1"; c.lineWidth=1; c.stroke();
  c.beginPath(); c.roundRect(rx-0.5,ry-0.5,rw+1,rh+1,r+0.5); c.strokeStyle=OUTER; c.stroke();
  const barH=Math.max(4,rh-padY*2);
  c.beginPath(); c.roundRect(rx+barX,ry+Math.round((rh-barH)/2),barW,barH,barW/2); c.fillStyle=accent; c.fill();
  c.beginPath(); c.roundRect(rx,ry,rw,rh,r); c.clip();
  c.fillStyle=INK; c.textAlign="left"; c.textBaseline="middle";
  lines.forEach((line,i)=>c.fillText(line,rx+padL,ry+padY+(i+0.5)*lh));
  c.restore();
  return true;
}

function glass(c,p,dpi,press){
  const k=dpi*(1-.1*press);
  c.save();
  c.translate(p.x,p.y);
  // Keep the hotspot fixed even at the bottom-right of a scaled display.
  c.scale(p.x>canvas.width-32*k?-k:k,p.y>canvas.height-41*k?-k:k);
  c.lineJoin="round";
  const ice=c.createLinearGradient(1,2,21,37);
  for(const [s,v] of [[0,"#ffffff"],[.32,"#86f5ffec"],[.57,"#2c83e9df"],[.76,"#6872f5de"],[1,"#baf8ff"]])
    ice.addColorStop(s,v);
  c.shadowColor="#081d4988";c.shadowBlur=7*k;c.shadowOffsetY=3*k;
  c.fillStyle=ice;c.fill(arrow);
  c.shadowColor="transparent";
  c.strokeStyle="#072552ce";c.lineWidth=3.4;c.stroke(arrow);
  c.strokeStyle="#f5ffff";c.lineWidth=1.8;c.stroke(arrow);
  const shine=c.createLinearGradient(0,0,18,0);
  shine.addColorStop(0,"#ffffffcc");shine.addColorStop(.54,"#b0eeff22");shine.addColorStop(1,"#ffffff99");
  c.fillStyle=shine;c.fill(facet);
  c.fillStyle="#1638a879";
  c.beginPath();c.moveTo(1,1);c.lineTo(16,20);c.lineTo(10,23);c.closePath();c.fill();
  c.strokeStyle="#ffffffbe";c.lineWidth=1;
  c.beginPath();c.moveTo(3,5);c.lineTo(16,20);c.lineTo(27,19);c.stroke();
  c.restore();
}

function wake(c,history,now,dpi){
  while(history.length && now-history[0].t>340)history.shift();
  if(history.length<2)return;
  const first=history[0],last=history.at(-1);
  c.save();
  const edges=history.map((p,i)=>{
    const a=history[Math.max(0,i-1)],b=history[Math.min(i+1,history.length-1)];
    const s=clamp(1-(now-p.t)/340,0,1)*Math.min(1,i/6)*dpi/Math.max(.1,dist(a,b));
    return {x:p.x,y:p.y,nx:(a.y-b.y)*s,ny:(b.x-a.x)*s};
  });
  c.globalAlpha*=clamp(1-(now-last.t)/340,0,1);
  for(const [width,mid,head] of [[5,"#4943cd5c","#1159bd88"],[2.65,"#836bffda","#30e9ff"],[.95,"#c7ceffb3","#ffffff"]]){
    const fill=c.createLinearGradient(first.x,first.y,last.x,last.y);
    fill.addColorStop(0,"#5956ed00");fill.addColorStop(.48,mid);fill.addColorStop(1,head);
    c.fillStyle=fill;c.beginPath();
    for(const {x,y,nx,ny} of edges)c.lineTo(x+nx*width,y+ny*width);
    for(let i=edges.length-1;i>=0;i--){
      const {x,y,nx,ny}=edges[i];c.lineTo(x-nx*width,y-ny*width);
    }
    c.closePath();c.fill();
  }
  c.restore();
}

function reset(){
  revision++;clearTimeout(timer);flight=anchor=null;
  canvas.getContext("2d").clearRect(0,0,canvas.width,canvas.height);
}
listen("cancel",reset);
listen("reset-ink",reset);

// Foreground input is driven by Rust. Animate only sampled Windows pixels.
// Background/guide projections still use their own visual travel.
function trace(serial,stage){
  if(Number.isSafeInteger(serial))Promise.resolve(invoke("ink_trace",{serial,stage})).catch(()=>{});
}
function sample(f,pos){
  if(!Array.isArray(pos)||!pos.every(Number.isFinite)||pos.length!==2||
      pos[0]<0||pos[0]>=canvas.width||pos[1]<0||pos[1]>=canvas.height){
    f.sample=null;f.history.length=0;return;
  }
  f.sample={x:pos[0],y:pos[1]};
}
listen("motion",({payload:m})=>{
  const f=flight;
  if(!f || !f.live || f.serial!==m.serial || f.done)return;
  sample(f,m.pos);
});

listen("arrival",({payload:m})=>{
  const f=flight;
  if(!f || f.serial!==m.serial || f.done){trace(m.serial,"ink_late_ack");return;}
  if(!m.ok){
    trace(m.serial,"ink_rejected");
    reset();invoke("panel",{action:"fade"});return;
  }
  if(f.verb!==m.verb)return;
  f.done=true;
  if(f.live)sample(f,m.pos);
  const landed=!f.live || (f.sample && dist(f.sample,f.to)<=f.pixelSize);
  trace(m.serial,landed?"ink_landed":f.sample?"ink_off_target":"ink_no_sample");
  f.clicked=landed && ["drive","background"].includes(f.mode) && ["click","double"].includes(m.verb);
});

function travel(e,current){
  const [left,top,w,h]=e.region||[0,0,e.width,e.height];
  const to={x:(e.args.x+.5)*w/e.width,y:(e.args.y+.5)*h/e.height};
  if(!(to.x>=0&&to.x<w&&to.y>=0&&to.y<h))return;
  const previous=flight;
  if(previous && !previous.done)trace(previous.serial,"ink_replaced");
  trace(e.serial,"ink_started");
  const from=e.origin ? {x:e.origin[0],y:e.origin[1]}
    : anchor ? {x:clamp(anchor.x-left,.5,w-.5),y:clamp(anchor.y-top,.5,h-.5)}
    : {x:w/2,y:h/2};
  if(canvas.width!==w)canvas.width=w;
  if(canvas.height!==h)canvas.height=h;
  const c=canvas.getContext("2d"),d=dist(from,to);
  const duration=d<2?0:Math.min(508,200+8.4*Math.sqrt(d));
  const history=previous && previous.left===left && previous.top===top &&
    dist(previous.p,from)<3 ? previous.history : [];
  const f=flight={...e,from,to,left,top,p:from,history,pixelSize:Math.max(2,Math.hypot(w/e.width,h/e.height))};
  if(f.live)sample(f,e.origin);
  let start,arrived,clickedAt;
  function draw(now){
    if(current!==revision)return;
    start??=now;
    const dpi=window.devicePixelRatio||1;
    const t=duration ? clamp((now-start)/duration,0,1) : 1;
    const s=t*t*(3-2*t);
    const p=f.live ? f.sample : {x:from.x+(to.x-from.x)*s,y:from.y+(to.y-from.y)*s};
    // Native actions own the cursor until receipt, cancellation or the command deadline.
    if(f.live ? f.done || now-start>30000 : t===1 || now-start>900)arrived??=now;
    if(!p){
      c.clearRect(0,0,w,h);
      if(arrived==null)requestAnimationFrame(draw);
      else {
        if(!f.done)trace(f.serial,"ink_expired");
        flight=anchor=null;invoke("panel",{action:"fade"});
      }
      return;
    }
    if(f.clicked && arrived!=null)clickedAt??=now;
    f.p=p;anchor={x:p.x+left,y:p.y+top};
    if(!history.length || dist(history.at(-1),p)>.1)history.push({...p,t:now});
    c.clearRect(0,0,w,h);
    const age=now-(clickedAt??arrived??now);
    c.globalAlpha=clamp((880-age)/210,0,1);
    wake(c,history,now,dpi);
    let press=0;
    if(clickedAt!=null && age<380){
      const u=age/380;
      press=Math.sin(Math.PI*Math.min(1,age/175));
      c.save();c.globalAlpha=1-u;
      c.beginPath();c.arc(p.x,p.y,dpi*(8+23*(1-(1-u)**2)),0,Math.PI*2);
      c.lineWidth=5*dpi;c.strokeStyle="#2450ab";c.stroke();
      c.lineWidth=2.4*dpi;c.strokeStyle="#89ffff";c.stroke();c.restore();
      if(!f.rippleLogged){f.rippleLogged=true;trace(f.serial,"ink_ripple_drawn");}
    }
    glass(c,p,dpi,press);c.globalAlpha=1;
    if(age<880)requestAnimationFrame(draw);
    else {
      if(!f.done)trace(f.serial,"ink_expired");
      flight=null;invoke("panel",{action:"fade"});
    }
  }
  requestAnimationFrame(draw);
}

listen("draw",async ({payload:e})=>{
  const current=++revision;
  clearTimeout(timer);
  if(e.shape==="point"&&!e.id){
    travel(e,current);
    return;
  }
  flight=anchor=null;
  let ok=true;
  try {
    await new Promise(resolve=>requestAnimationFrame(resolve));
    if(current!==revision){
      if(e.id)await invoke("painted",{id:e.id,ok:false});
      return;
    }
    canvas.width=e.width; canvas.height=e.height;
    const c=canvas.getContext("2d"), a=e.args||{}, {x,y,w,h}=a;
    c.clearRect(0,0,canvas.width,canvas.height);
    c.strokeStyle="#00a1cd";c.fillStyle="#00a1cd";c.lineWidth=4;c.lineJoin="round";
    c.beginPath();
    switch(e.shape){
      case "clear":case "erase":break;
      case "highlight":c.fillStyle="#ffcb0044";c.fillRect(x,y,w,h);break;
      case "box":case "rect":c.rect(x,y,w,h);break;
      case "ellipse":c.ellipse(x+w/2,y+h/2,w/2,h/2,0,0,2*Math.PI);break;
      case "line":case "arrow":{
        c.moveTo(a.x1,a.y1);c.lineTo(a.x2,a.y2);
        const angle=Math.atan2(a.y2-a.y1,a.x2-a.x1);
        if(e.shape==="arrow")for(const d of [-.55,.55]){
          c.moveTo(a.x2,a.y2);c.lineTo(a.x2-20*Math.cos(angle+d),a.y2-20*Math.sin(angle+d));
        }
        break;
      }
      case "point":case "circle":case "ring":c.arc(x,y,a.r||18,0,Math.PI*2);break;
      case "text":ok=drawCallout(c,canvas.width,canvas.height,a);break;
      case "label":c.font="bold 23px Segoe UI";c.fillText(a.text||a.label,x,y);break;
      default:ok=false;
    }
    if(e.shape!=="text")c.stroke();
    if(a.label&&e.shape!=="label"&&e.shape!=="text"){c.font="bold 20px Segoe UI";c.fillText(a.label,x||a.x2,y||a.y2);}
    if(!a.keep) timer=setTimeout(()=>{
      if(current!==revision)return;
      reset();
      invoke("panel",{action:"fade"});
    },e.id?4000:850);
  } catch {ok=false;}
  if(e.id)await invoke("painted",{id:e.id,ok});
});
