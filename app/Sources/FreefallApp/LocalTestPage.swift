enum LocalTestPage {
    static let html = #"""
<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' file:; style-src 'unsafe-inline'; img-src file:; media-src file:; base-uri 'none'; form-action 'none'">
<title>StarDive · 整场回放</title>
<style>
*{box-sizing:border-box}
body{margin:auto;width:min(1240px,94%);color:#192f35;background:#f6f5ef;font:14px/1.6 -apple-system,"PingFang SC",system-ui,sans-serif;overflow-wrap:anywhere}
header,.row,.controls{display:flex;align-items:center;gap:12px}
header,.row{justify-content:space-between}
header{height:64px;border-bottom:1px solid #d7ddd8;color:#086975}
strong{font-size:19px;letter-spacing:-.6px}
h1,h2{margin:0;line-height:1.4}
h1{font-size:clamp(25px,3vw,34px)}
h2{font-size:18px}
#intro{margin:26px 0 18px}
#meta,#count,footer{color:#526972;font-size:13px}
#state{color:#066674;background:#def1ed;padding:4px 11px;border-radius:7px;flex:none}
#issues:not(:empty){background:#fff0d7;color:#804809;padding:10px 16px;margin-bottom:16px;border-radius:10px;max-height:9em;overflow:auto}
main{display:grid;grid-template-columns:minmax(0,2fr) minmax(320px,1fr);gap:20px}
section,aside{border:1px solid #d9e0da;background:#fffefa;border-radius:15px;overflow:hidden}
figure{display:grid;place-items:center;margin:0;aspect-ratio:16/10;background:#e7eceb;color:#526972}
img{width:100%;height:100%;min-height:0;object-fit:contain}
figure{grid-template:minmax(0,1fr)/minmax(0,1fr)}
.controls,aside>.row{padding:16px 18px}
.controls{flex-wrap:wrap}
button,input{font:inherit;cursor:pointer;color:inherit}
button{border:0;background:none;text-align:left}
button:disabled,input:disabled{opacity:.5;cursor:default}
#play{background:#066e7c;color:white;border-radius:9px;padding:9px 16px}
input{width:100%;margin:0;accent-color:#06768a}
time,#clock,#part{font:13px ui-monospace,Menlo,monospace}
#part{margin-left:auto;color:#526972}
aside{display:flex;flex-direction:column;contain:size}
#events{flex:1;min-height:0;overflow:auto;position:relative}
article{border-top:1px solid #e2e6e2;padding:0 16px;border-left:3px solid transparent}
article:hover{background:#f3f7f5}
article.current{background:#e8f5f3;border-left-color:#087c88}
article button{display:block;width:100%;padding:11px 0}
time{color:#086975;margin-right:14px}
article b{font-size:12px;color:#506672}
article.gap{background:#fff5e3;border-left-color:#cb7c21}
article.gap b,article.gap time{color:#804809}
article.gap.current{background:#ffe4af}
article span{display:block;white-space:pre-wrap;margin-top:3px}
a{display:block;color:#215e9a;margin-bottom:12px}
footer{padding:14px 0 24px}
@media(max-width:800px){
main{grid-template-columns:100%;gap:14px}
aside{contain:none}
#events{flex:none;max-height:55vh}
.controls{padding:12px;gap:8px}
#play{padding:8px 12px}
#intro{margin:16px 0}
#part,#clock{font-size:12px}
}
</style>
<header><strong>StarDive</strong><span>本机诊断　/　离线回放</span></header>
<div id="intro" class="row"><div><h1>整场回放</h1><div id="meta"></div></div><b id="state">读取中</b></div>
<div id="issues" role="status"></div>
<main>
<section>
<figure><img hidden alt="共享画面"><div id="blank">暂无画面</div></figure>
<audio preload="metadata"></audio>
<div class="controls">
<input disabled type="range" min="0" value="0" step="any" aria-label="整场进度">
<button disabled id="play">播放</button><span id="clock"></span><span id="part"></span>
</div>
</section>
<aside><div class="row"><h2>事件时间线</h2><span id="count"></span></div><div id="events"></div></aside>
</main>
<footer>点击事件可跳转。回放不会执行操作。录制可能包含私人画面和声音，请谨慎分享。</footer>
<script src="manifest.js"></script>
<script>
'use strict';
const $ = selector => document.querySelector(selector);
const audio = $('audio'), image = $('img'), slider = $('input'), play = $('#play');
const parts = [], frames = [], events = [], warnings = new Set();
const states = {closed:'已结束', recording:'录制中', partial:'录制不完整'};
const silence = '缺音 · 已用静音对齐，非真人原音';
const labels = {gap:silence, live:'监听', stop:'停止监听', disconnect:'断开连接', action:'动作', issue:'异常',
                scope:'共享范围', hold:'暂停共享', episode:'模型调用'};
const seconds = n => Number.isFinite(n) && n >= 0;
const text = value => typeof value === 'string';
const safe = value => /bearer\s|api[_ -]?key|密钥|authorization|\bsk-[\w-]+|access[_ -]?token/i.test(value)
    ? '已隐藏可能包含凭据的内容' : value;
function stamp(t) {
    return [Math.floor(t/3600), Math.floor(t/60)%60, Math.floor(t)%60]
        .map(n => String(n).padStart(2,'0')).join(':');
}
function warn(message) {
    if (warnings.has(message)) return;
    warnings.add(message);
    const line = document.createElement('div');
    line.textContent = message;
    $('#issues').append(line);
}
function readPart(p, index) {
    const problem = reason => warn('第 '+index+' 段 · '+reason);
    if (!seconds(p?.start) || !seconds(p.end) || p.end <= p.start ||
        !Array.isArray(p.frames) || !Array.isArray(p.events)) return problem('数据缺失或损坏');
    const within = t => seconds(t) && t >= p.start && t <= p.end;
    if (text(p.audio) && /^[\w-]+\.wav$/.test(p.audio)) {
        parts.push({start:p.start, end:p.end, audio:p.audio, index});
    } else problem('音频缺失或路径无效');
    for (const frame of p.frames) {
        if (within(frame?.t) && text(frame.file) && /^[\w-]+\.jpg$/.test(frame.file)) frames.push(frame);
        else problem('画面记录无效');
    }
    for (const event of p.events) {
        if (!within(event?.t) || !text(event.kind) || !text(event.detail)) {
            problem('事件记录无效');
            continue;
        }
        events.push(event);
        if (event.kind === 'hold' || event.kind === 'scope') frames.push({t:event.t});
        if (event.kind === 'gap') warn(stamp(event.t)+' · '+silence);
        if (event.kind === 'issue') warn(stamp(event.t)+' · '+safe(event.detail));
    }
}
// Only accept a callback from the segment currently being read.
window.STARDIVE_PART = data => { document.currentScript.recordingData = data; };
async function load(run) {
    if (!Array.isArray(run?.segments) || !seconds(run.duration) || !text(run.state) ||
        !Object.hasOwn(states,run.state) || !text(run.started) || !Number.isFinite(Date.parse(run.started))) {
        $('#state').textContent = '无法读取';
        return warn('录制清单缺失或损坏，请检查同目录的 manifest.js。');
    }
    $('#state').textContent = states[run.state];
    $('#meta').textContent = new Date(run.started).toLocaleString('zh-CN',{hour12:false})+' 开始';
    if (run.state === 'recording') warn('仅显示已保存的片段，刷新页面可读取最新记录。');
    if (run.state === 'partial') warn('录制未完整写入，仅可回放已保存的内容。');
    if (text(run.issue) && run.issue) warn(safe(run.issue));
    for (const [i,name] of run.segments.entries()) {
        if (!text(name) || !/^[\w-]+\.js$/.test(name) || name === 'manifest.js') {
            warn('第 '+(i+1)+' 段路径无效');
            continue;
        }
        const script = document.createElement('script');
        script.src = name;
        await new Promise(done => {
            script.onload = script.onerror = done;
            document.head.append(script);
        });
        readPart(script.recordingData,i+1);
        script.remove();
    }
    duration = run.duration;
    parts.sort((a,b) => a.start-b.start);
    let end = 0;
    for (const part of parts) {
        if (part.start > end) gap(end,part.start);
        if (part.start < end) warn(stamp(part.start)+' · 录制片段重叠');
        end = Math.max(end,part.end);
    }
    if (end < duration) gap(end,duration);
    if (end > duration) warn('音频超过清单时长');
    frames.sort((a,b) => a.t-b.t);
    events.sort((a,b) => a.t-b.t);
    events.forEach(addEvent);
    $('#count').textContent = events.length+' 条';
    if (!events.length) $('#events').textContent = '暂无事件';
    slider.max = duration;
    slider.disabled = !duration;
    play.disabled = !parts.length || !duration;
    if (play.disabled) warn('暂无可播放的音频');
    seek(0,false);
}
function gap(start,end) {
    warn('音频缺口 '+stamp(start)+' – '+stamp(end)+'，播放时跳过');
    frames.push({t:start});
}
function addEvent(event) {
    const row = document.createElement('article'), jump = document.createElement('button');
    const time = document.createElement('time'), label = document.createElement('b');
    time.textContent = stamp(event.t);
    label.textContent = Object.hasOwn(labels,event.kind) ? labels[event.kind] : '事件';
    if (event.kind === 'gap') row.className = 'gap';
    jump.append(time,label);
    jump.onclick = () => seek(event.t,playing);
    row.append(jump);
    if (event.kind === 'episode' && /^ep-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}$/.test(event.detail)) {
        const link = document.createElement('a');
        link.href = '../'+event.detail+'/index.html';
        link.textContent = '查看 API 原始报文与动作证据 ↗';
        row.append(link);
    } else {
        const detail = document.createElement('span');
        detail.textContent = event.kind === 'episode' ? '调用编号无效' : safe(event.detail);
        jump.append(detail);
    }
    event.row = row;
    $('#events').append(row);
}
function latest(list,t) {
    let lo = 0, hi = list.length;
    while (lo < hi) {
        const mid = Math.floor((lo+hi)/2);
        if (list[mid].t <= t) lo = mid+1;
        else hi = mid;
    }
    return list[lo-1];
}
let duration = 0, active, selected, playing = false;
function draw(t) {
    slider.value = t;
    $('#clock').textContent = stamp(t)+' / '+stamp(duration);
    $('#part').textContent = active ? '第 '+active.index+' 段' : '无音频';
    const file = latest(frames,t)?.file;
    if ((file ?? null) !== image.getAttribute('src')) {
        image.hidden = true;
        $('#blank').hidden = false;
        $('#blank').textContent = file ? '正在读取画面' : '此处没有共享画面';
        if (file) image.src = file;
        else image.removeAttribute('src');
    }
    const event = latest(events,t);
    if (selected !== event) {
        selected?.row.classList.remove('current');
        selected = event;
        selected?.row.classList.add('current');
        revealEvent();
    }
}
function revealEvent() {
    if (!selected) return;
    const list = $('#events'), row = selected.row;
    if (row.offsetTop < list.scrollTop || row.offsetTop+row.offsetHeight > list.scrollTop+list.clientHeight) {
        list.scrollTop = row.offsetTop-list.clientHeight/3;
    }
}
new ResizeObserver(revealEvent).observe($('#events'));
image.onload = () => { image.hidden = false; $('#blank').hidden = true; };
image.onerror = () => { $('#blank').textContent = '画面文件缺失或损坏'; };
function pause() {
    playing = false;
    audio.pause();
    play.textContent = '播放';
}
function seek(t,resume) {
    t = Math.min(t,duration);
    pause();
    active = parts.find(p => p.start <= t && t < p.end);
    if (!active && resume) {
        active = parts.find(p => p.start > t && p.start < duration);
        t = active?.start ?? duration;
    }
    draw(t);
    if (!active) return;
    if (audio.getAttribute('src') !== active.audio) audio.src = active.audio;
    audio.currentTime = t-active.start;
    if (!resume) return;
    playing = true;
    play.textContent = '暂停';
    audio.play().catch(error => {
        if (error.name !== 'AbortError') {
            pause();
            warn(stamp(t)+' · 音频无法播放，请检查文件或浏览器权限');
        }
    });
}
audio.onerror = () => {
    pause();
    warn('音频文件缺失或损坏，可拖动至其他片段');
};
function sync() {
    if (!playing || !active || audio.seeking) return;
    const t = active.start+audio.currentTime;
    if (audio.ended || t >= active.end || t >= duration) {
        if (audio.ended && t+0.01 < active.end) warn(stamp(t)+' · 音频提前结束');
        seek(active.end,true);
    } else draw(t);
}
audio.ontimeupdate = audio.onended = sync;
slider.oninput = () => seek(slider.valueAsNumber,playing);
play.onclick = () => {
    if (playing) {
        pause();
        draw(Math.min(active.start+audio.currentTime,active.end,duration));
    } else seek(slider.valueAsNumber >= duration ? 0 : slider.valueAsNumber,true);
};
load(window.STARDIVE_RUN);
</script>
</html>
"""#
}
