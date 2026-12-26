/* StarDive Declarative Micro-Surface Engine (A2UI v1 Subset — 10 Whitelisted Primitives)
 * Strictly CSP-safe: zero innerHTML, zero eval, zero remote resources.
 * Shared by Windows island.html (ephemeral cards) and pinned.html (top-right pinned widgets),
 * and directly testable in Node.js via module.exports.
 */
(function(root, factory){
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root) root.StarDiveSurface = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function(){
  "use strict";

  const MAX_COMPONENTS = 32;
  const MAX_DEPTH = 8;
  const MAX_PINNED = 3;
  const CATALOG = new Set([
    "Column", "Row", "Text", "Badge", "Countdown",
    "Stopwatch", "Checklist", "KeyValue", "ChoiceList", "Button",
  ]);
  const LOCAL_OPS = new Set(["toggle_pause", "reset", "dismiss"]);

  function resolvePointer(path, data){
    if (typeof path !== "string" || !path.startsWith("/") || !data || typeof data !== "object") return undefined;
    const parts = path.slice(1).split("/").map(s => s.replace(/~1/g, "/").replace(/~0/g, "~"));
    let cur = data;
    for (const part of parts){
      if (!cur || typeof cur !== "object" || !(part in cur)) return undefined;
      cur = cur[part];
    }
    return cur;
  }

  function mergeData(base, patch){
    if (!patch || typeof patch !== "object" || Array.isArray(patch)) return base;
    const out = (base && typeof base === "object" && !Array.isArray(base)) ? { ...base } : {};
    for (const [k, v] of Object.entries(patch)){
      if (v && typeof v === "object" && !Array.isArray(v) && out[k] && typeof out[k] === "object" && !Array.isArray(out[k])){
        out[k] = mergeData(out[k], v);
      } else {
        out[k] = v;
      }
    }
    return out;
  }

  function resolveText(val, data){
    if (typeof val === "string") return val;
    if (val && typeof val === "object" && typeof val["@path"] === "string"){
      const r = resolvePointer(val["@path"], data);
      return r === undefined || r === null ? "" : String(r);
    }
    return "";
  }

  function resolveContext(ctx, data){
    if (!ctx || typeof ctx !== "object" || Array.isArray(ctx)) return undefined;
    const out = {};
    for (const [k, v] of Object.entries(ctx)){
      if (v && typeof v === "object" && Object.keys(v).length === 1 && typeof v["@path"] === "string"){
        const r = resolvePointer(v["@path"], data);
        if (r !== undefined) out[k] = r;
      } else {
        out[k] = v;
      }
    }
    return Object.keys(out).length ? out : undefined;
  }

  function formatClock(totalSeconds){
    const s = Math.max(0, Math.floor(totalSeconds));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    const pad = n => String(n).padStart(2, "0");
    return h > 0 ? `${h}:${pad(m)}:${pad(sec)}` : `${pad(m)}:${pad(sec)}`;
  }

  function parseSurface(wire){
    if (!wire || typeof wire !== "object") return null;
    if (typeof wire.surface_id !== "string" || !wire.surface_id || wire.op !== "upsert") return null;
    const comps = wire.components;
    if (!Array.isArray(comps) || comps.length < 1 || comps.length > MAX_COMPONENTS) return null;

    const nodes = Object.create(null);
    let firstId = "";
    for (const raw of comps){
      if (!raw || typeof raw !== "object") return null;
      const id = raw.id, type = raw.type;
      if (typeof id !== "string" || !id || typeof type !== "string" || !CATALOG.has(type)) return null;
      if (nodes[id]) return null;
      if (!firstId) firstId = id;

      if ((type === "Column" || type === "Row") && (!Array.isArray(raw.children) || !raw.children.length)) return null;
      if (type === "Countdown" && !(typeof raw.duration_ms === "number" || typeof raw.end_ts === "number")) return null;
      if (type === "Checklist" && (!Array.isArray(raw.items) || !raw.items.length || raw.items.length > 12)) return null;
      if (type === "KeyValue" && (!Array.isArray(raw.items) || !raw.items.length || raw.items.length > 12)) return null;
      if (type === "ChoiceList" && (!Array.isArray(raw.items) || !raw.items.length || raw.items.length > 8 || typeof raw.action !== "string" || !raw.action)) return null;
      if (type === "Button"){
        if (typeof raw.label !== "string" || !raw.label) return null;
        const hasLocal = Boolean(raw.local_op && typeof raw.local_op === "object" && LOCAL_OPS.has(raw.local_op.op));
        const hasAction = Boolean(raw.action && typeof raw.action === "object" && typeof raw.action.name === "string" && raw.action.name);
        if (hasLocal === hasAction) return null;
      }
      nodes[id] = raw;
    }

    const rootId = nodes["root"] ? "root" : firstId;
    const visiting = new Set(), visited = new Set();
    function walk(nid, depth){
      if (depth > MAX_DEPTH || visiting.has(nid) || visited.has(nid) || !nodes[nid]) return false;
      visiting.add(nid);
      const node = nodes[nid];
      if (node.type === "Column" || node.type === "Row"){
        for (const cid of node.children){
          if (typeof cid !== "string" || !walk(cid, depth + 1)) return false;
        }
      }
      visiting.delete(nid);
      visited.add(nid);
      return true;
    }
    if (!walk(rootId, 1)) return null;

    return {
      surfaceId: wire.surface_id,
      placement: wire.placement === "corner_pill" ? "corner_pill" : "island",
      lifecycle: wire.lifecycle === "pinned" ? "pinned" : "ephemeral",
      epoch: typeof wire.epoch === "number" ? wire.epoch : undefined,
      ttlMs: typeof wire.ttl_ms === "number" ? wire.ttl_ms : undefined,
      fallbackText: String(wire.fallback_text || ""),
      rootId,
      nodes,
      data: wire.data && typeof wire.data === "object" ? { ...wire.data } : {},
    };
  }

  function defaultChime(){
    try {
      const AudioCtx = globalThis.AudioContext || globalThis.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(880, ctx.currentTime);
      gain.gain.setValueAtTime(0.08, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.35);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.36);
      setTimeout(() => ctx.close?.().catch?.(() => {}), 500);
    } catch {}
  }

  function createStore(opts){
    const nowFn = (opts && opts.now) || (() => Date.now() / 1000);
    const chimeFn = (opts && opts.playChime) || defaultChime;
    const onAction = (opts && opts.onAction) || (() => {});
    const onInsert = (opts && opts.onInsert) || (() => {});
    const onCopy = (opts && opts.onCopy) || (text => {
      try { globalThis.navigator?.clipboard?.writeText?.(text).catch?.(() => {}); } catch {}
    });
    const onChange = (opts && opts.onChange) || (() => {});
    const onTick = (opts && opts.onTick) || onChange;

    let ephemeral = null;
    let pinned = [];
    let tickHandle = null;
    const ttlTimers = new Map();

    function allEntries(){
      return (ephemeral ? [ephemeral] : []).concat(pinned);
    }

    function findEntry(surfaceId){
      if (ephemeral && ephemeral.surface.surfaceId === surfaceId) return ephemeral;
      return pinned.find(e => e.surface.surfaceId === surfaceId) || null;
    }

    function clearTtl(surfaceId){
      const t = ttlTimers.get(surfaceId);
      if (t){ clearTimeout(t); ttlTimers.delete(surfaceId); }
    }

    function hasActiveTimer(){
      for (const entry of allEntries()){
        for (const cd of Object.values(entry.countdowns)){
          if (!cd.isPaused && !cd.isFinished) return true;
        }
        for (const sw of Object.values(entry.stopwatches)){
          if (!sw.isPaused) return true;
        }
      }
      return false;
    }

    function syncTickTimer(){
      if (hasActiveTimer()){
        if (!tickHandle && typeof setInterval === "function"){
          tickHandle = setInterval(() => tickNow(), 100);
        }
      } else if (tickHandle){
        clearInterval(tickHandle);
        tickHandle = null;
      }
    }

    function initEntry(parsed){
      const now = nowFn();
      const countdowns = Object.create(null);
      const stopwatches = Object.create(null);
      const checklistChecked = Object.create(null);
      for (const [cid, node] of Object.entries(parsed.nodes)){
        if (node.type === "Countdown"){
          let rem = 10;
          if (typeof node.duration_ms === "number"){
            rem = Math.max(1, Math.min(86400, node.duration_ms / 1000));
          } else if (typeof node.end_ts === "number"){
            rem = Math.max(0, node.end_ts - Date.now() / 1000);
          }
          const finished = rem <= 0;
          countdowns[cid] = {
            total: Math.max(1, rem),
            remaining: rem,
            isPaused: false,
            isFinished: finished,
            finishInvalidated: false,
            deadline: finished ? null : now + rem,
          };
        } else if (node.type === "Stopwatch"){
          const auto = node.autostart !== false;
          stopwatches[cid] = {
            elapsed: 0,
            isPaused: !auto,
            startedAt: auto ? now : null,
          };
        } else if (node.type === "Checklist"){
          const map = Object.create(null);
          for (let i = 0; i < node.items.length; i++){
            const item = node.items[i];
            map[item.id || `item_${i + 1}`] = Boolean(item.checked);
          }
          checklistChecked[cid] = map;
        }
      }
      return { surface: parsed, countdowns, stopwatches, checklistChecked };
    }

    function apply(wire){
      if (!wire || typeof wire !== "object") return false;
      if (wire.op === "patch_data"){
        const entry = findEntry(wire.surface_id);
        if (!entry) return false;
        entry.surface.data = mergeData(entry.surface.data, wire.data);
        onChange();
        return true;
      }
      const parsed = parseSurface(wire);
      if (!parsed) return false;
      const entry = initEntry(parsed);
      if (parsed.lifecycle === "pinned"){
        const idx = pinned.findIndex(e => e.surface.surfaceId === parsed.surfaceId);
        if (idx >= 0){
          clearTtl(parsed.surfaceId);
          pinned[idx] = entry;
        } else {
          while (pinned.length >= MAX_PINNED){
            const evicted = pinned.shift();
            clearTtl(evicted.surface.surfaceId);
          }
          pinned.push(entry);
        }
      } else {
        if (ephemeral) clearTtl(ephemeral.surface.surfaceId);
        ephemeral = entry;
      }
      if (parsed.ttlMs && parsed.ttlMs > 0 && typeof setTimeout === "function"){
        clearTtl(parsed.surfaceId);
        ttlTimers.set(parsed.surfaceId, setTimeout(() => dismiss(parsed.surfaceId), parsed.ttlMs));
      }
      syncTickTimer();
      onChange();
      return true;
    }

    function dismiss(surfaceId){
      clearTtl(surfaceId);
      let changed = false;
      if (ephemeral && ephemeral.surface.surfaceId === surfaceId){
        ephemeral = null;
        changed = true;
      }
      const nextPinned = pinned.filter(e => e.surface.surfaceId !== surfaceId);
      if (nextPinned.length !== pinned.length){
        pinned = nextPinned;
        changed = true;
      }
      syncTickTimer();
      if (changed) onChange();
    }

    function close(wire){
      if (!wire || typeof wire.surface_id !== "string") return;
      if (wire.surface_id === "*"){
        if (ephemeral){ clearTtl(ephemeral.surface.surfaceId); ephemeral = null; }
        if (wire.include_pinned === true){
          for (const e of pinned) clearTtl(e.surface.surfaceId);
          pinned = [];
        }
        syncTickTimer();
        onChange();
        return;
      }
      dismiss(wire.surface_id);
    }

    function handleEscapeStop(){
      if (ephemeral){
        clearTtl(ephemeral.surface.surfaceId);
        ephemeral = null;
      }
      for (const entry of pinned){
        for (const cd of Object.values(entry.countdowns)){
          cd.finishInvalidated = true;
        }
      }
      syncTickTimer();
      onChange();
    }

    function performLocalOp(surfaceId, localOp){
      if (!localOp) return;
      if (localOp.op === "dismiss"){ dismiss(surfaceId); return; }
      const entry = findEntry(surfaceId);
      if (!entry) return;
      const now = nowFn();
      const cd = entry.countdowns[localOp.target];
      const sw = entry.stopwatches[localOp.target];
      if (localOp.op === "toggle_pause"){
        if (cd){
          if (cd.isFinished){
            cd.remaining = cd.total;
            cd.isPaused = false;
            cd.isFinished = false;
            cd.deadline = now + cd.total;
          } else if (cd.isPaused){
            cd.isPaused = false;
            cd.deadline = now + cd.remaining;
          } else if (cd.deadline !== null && cd.deadline <= now){
            // Use the normal finish path if the pause beat the next tick.
            tickNow();
            return;
          } else {
            cd.remaining = Math.max(0, (cd.deadline ?? now) - now);
            cd.isPaused = true;
            cd.deadline = null;
          }
        }
        if (sw){
          if (sw.isPaused){
            sw.isPaused = false;
            sw.startedAt = now - sw.elapsed;
          } else {
            sw.elapsed = Math.max(0, now - (sw.startedAt || now));
            sw.isPaused = true;
            sw.startedAt = null;
          }
        }
      } else if (localOp.op === "reset"){
        if (cd){
          cd.remaining = cd.total;
          cd.isPaused = false;
          cd.isFinished = false;
          cd.deadline = now + cd.total;
        }
        if (sw){
          sw.elapsed = 0;
          sw.startedAt = sw.isPaused ? null : now;
        }
      }
      syncTickTimer();
      onChange();
    }

    function toggleChecklist(surfaceId, compId, itemId){
      const entry = findEntry(surfaceId);
      if (!entry) return;
      if (!entry.checklistChecked[compId]) entry.checklistChecked[compId] = Object.create(null);
      entry.checklistChecked[compId][itemId] = !entry.checklistChecked[compId][itemId];
      onChange();
    }

    function triggerAction(surfaceId, spec){
      const entry = findEntry(surfaceId);
      if (!entry || !spec || !spec.name) return;
      const payload = {
        surface_id: surfaceId,
        action: spec.name,
        epoch: entry.surface.epoch,
        context: resolveContext(spec.context, entry.surface.data),
      };
      if (entry.surface.lifecycle === "ephemeral") dismiss(surfaceId);
      onAction(payload);
    }

    function selectChoice(surfaceId, actionName, item, index){
      const entry = findEntry(surfaceId);
      if (!entry) return;
      const payload = {
        surface_id: surfaceId,
        action: actionName,
        epoch: entry.surface.epoch,
        context: { id: item.id, index, title: item.title },
      };
      if (entry.surface.lifecycle === "ephemeral") dismiss(surfaceId);
      onAction(payload);
    }

    function tickNow(){
      const now = nowFn();
      let dirty = false;
      const finishedQueue = [];
      for (const entry of allEntries()){
        for (const [cid, cd] of Object.entries(entry.countdowns)){
          if (cd.isPaused || cd.isFinished || cd.deadline === null) continue;
          const next = cd.deadline - now;
          if (next <= 0){
            cd.remaining = 0;
            cd.isFinished = true;
            cd.deadline = null;
            dirty = true;
            const node = entry.surface.nodes[cid];
            const sound = node.sound_on_end !== false;
            let cb = null;
            if (node.on_finish && !cd.finishInvalidated){
              cb = {
                surface_id: entry.surface.surfaceId,
                action: node.on_finish.name,
                epoch: entry.surface.epoch,
                context: resolveContext(node.on_finish.context, entry.surface.data),
              };
            }
            finishedQueue.push({ sound, cb });
          } else {
            cd.remaining = next;
            dirty = true;
          }
        }
        for (const sw of Object.values(entry.stopwatches)){
          if (sw.isPaused || sw.startedAt === null) continue;
          sw.elapsed = Math.max(0, now - sw.startedAt);
          dirty = true;
        }
      }
      for (const item of finishedQueue){
        if (item.sound) chimeFn();
        if (item.cb) onAction(item.cb);
      }
      syncTickTimer();
      if (dirty){
        if (finishedQueue.length) onChange();
        else onTick();
      }
    }

    function dispose(){
      if (tickHandle){ clearInterval(tickHandle); tickHandle = null; }
      for (const t of ttlTimers.values()) clearTimeout(t);
      ttlTimers.clear();
    }

    return {
      get ephemeral(){ return ephemeral; },
      get pinned(){ return pinned; },
      apply, close, dismiss, handleEscapeStop, performLocalOp,
      toggleChecklist, triggerAction, selectChoice, tickNow, dispose,
      copyValue: onCopy,
      insertValue: onInsert,
    };
  }

  // Each WebView owns one layout request and the clocks in its current DOM.
  // Normal ticks must not replace buttons or ask the native window to resize.
  function createView(doc){
    const updates = [];
    let frame = null, generation = 0, disposed = false;
    function reset(){
      generation++;
      updates.length = 0;
      if (frame != null) cancelAnimationFrame(frame);
      frame = null;
    }
    function layout(measure){
      if (disposed) return;
      const current = generation;
      frame = requestAnimationFrame(() => {
        if (current !== generation) return;
        frame = null;
        measure();
      });
    }
    function tick(){
      if (!doc.hidden) for (const update of updates) update();
    }
    function connect(store, listen){
      const handlers = [
        ["ui_surface", store.apply],
        ["ui_surface_close", store.close],
        ["ui_surface_escape", store.handleEscapeStop],
      ].map(([name, fn]) => listen(name, event => {
        if (!disposed) fn(event?.payload);
      }));
      function shutdown(event){
        if (event.persisted) return;
        disposed = true;
        reset();
        store.dispose();
        doc.removeEventListener("visibilitychange", tick);
        globalThis.removeEventListener("pagehide", shutdown);
        for (const handler of handlers) Promise.resolve(handler).then(off => off?.()).catch(() => {});
      }
      doc.addEventListener("visibilitychange", tick);
      globalThis.addEventListener("pagehide", shutdown);
    }
    return { reset, layout, tick, connect, updates };
  }

  function renderEntryDom(doc, entry, store, opts){
    function bind(read, write){
      let value = read();
      write(value);
      opts?.view?.updates.push(() => {
        const next = read();
        if (value !== next){ value = next; write(next); }
      });
    }
    const compact = Boolean(opts && opts.compact);
    const data = entry.surface.data;
    const el = (tag, cls, text) => {
      const n = doc.createElement(tag);
      if (cls) n.className = cls;
      if (text !== undefined) n.textContent = text;
      return n;
    };

    function renderNode(id){
      const node = entry.surface.nodes[id];
      if (!node) return el("span");

      if (node.type === "Column" || node.type === "Row"){
        const cls = node.type === "Column"
          ? `sf-col sf-gap-${node.gap || "sm"}`
          : `sf-row sf-gap-${node.gap || "sm"} sf-justify-${node.justify || "start"}`;
        const box = el("div", cls);
        for (const cid of node.children) box.appendChild(renderNode(cid));
        return box;
      }

      if (node.type === "Text"){
        return el("div", `sf-text sf-text-${node.style || "body"}`, resolveText(node.text, data));
      }

      if (node.type === "Badge"){
        return el("span", `sf-badge sf-tone-${node.tone || "neutral"}`, resolveText(node.text, data));
      }

      if (node.type === "Countdown"){
        const cd = entry.countdowns[id];
        const finished = Boolean(cd && cd.isFinished);
        const paused = Boolean(cd && cd.isPaused);
        const wrap = el("div", `sf-countdown${finished ? " is-finished" : ""}${paused ? " is-paused" : ""}`);
        const head = el("div", "sf-countdown-head");
        const clock = el("span", "sf-clock");
        bind(() => finished ? 0 : Math.ceil(cd ? cd.remaining : 0), n => { clock.textContent = formatClock(n); });
        head.appendChild(clock);
        head.appendChild(el("span", "sf-label", finished ? "时间到" : (node.label || "倒计时")));
        const track = el("div", "sf-progress-track");
        const fill = el("div", "sf-progress-fill");
        bind(() => {
          const ratio = finished ? 1 : (cd && cd.total > 0 ? Math.max(0, Math.min(1, cd.remaining / cd.total)) : 0);
          return Math.round(ratio * 100);
        }, n => { fill.style.width = n + "%"; });
        track.appendChild(fill);
        wrap.appendChild(head);
        wrap.appendChild(track);
        return wrap;
      }

      if (node.type === "Stopwatch"){
        const sw = entry.stopwatches[id];
        const paused = Boolean(sw && sw.isPaused);
        const wrap = el("div", `sf-stopwatch${paused ? " is-paused" : ""}`);
        const clock = el("span", "sf-clock");
        bind(() => Math.floor(sw ? sw.elapsed : 0), n => { clock.textContent = formatClock(n); });
        wrap.appendChild(clock);
        wrap.appendChild(el("span", "sf-label", node.label || "计时"));
        return wrap;
      }

      if (node.type === "Checklist"){
        const checkedMap = entry.checklistChecked[id] || {};
        const doneCount = node.items.filter((it, idx) => Boolean(checkedMap[it.id || `item_${idx + 1}`])).length;
        const wrap = el("div", "sf-checklist");
        const head = el("div", "sf-checklist-head");
        if (node.title) head.appendChild(el("span", "sf-text sf-text-title", node.title));
        head.appendChild(el("span", `sf-badge ${doneCount === node.items.length ? "sf-tone-success" : "sf-tone-neutral"}`, `${doneCount}/${node.items.length}`));
        wrap.appendChild(head);
        for (let i = 0; i < node.items.length; i++){
          const item = node.items[i];
          const itemId = item.id || `item_${i + 1}`;
          const isDone = Boolean(checkedMap[itemId]);
          const btn = el("button", `sf-check-item${isDone ? " is-done" : ""}`);
          btn.type = "button";
          btn.appendChild(el("span", "sf-check-box", isDone ? "✓" : ""));
          btn.appendChild(el("span", "sf-check-text", item.text));
          btn.onclick = () => store.toggleChecklist(entry.surface.surfaceId, id, itemId);
          wrap.appendChild(btn);
        }
        return wrap;
      }

      if (node.type === "KeyValue"){
        const wrap = el("div", "sf-kv-list");
        for (const item of node.items){
          const val = resolveText(item.value, data);
          const row = el("div", "sf-kv-row");
          const meta = el("div", "sf-kv-meta");
          meta.appendChild(el("span", "sf-kv-label", item.label));
          meta.appendChild(el("span", "sf-kv-value", val));
          const acts = el("div", "sf-kv-actions");
          if (item.copyable !== false){
            const cbtn = el("button", "sf-btn sf-btn-secondary sf-btn-xs", "复制");
            cbtn.type = "button";
            cbtn.onclick = () => {
              store.copyValue(val);
              cbtn.textContent = "已复制";
              if (typeof setTimeout === "function") setTimeout(() => { cbtn.textContent = "复制"; }, 1200);
            };
            acts.appendChild(cbtn);
          }
          if (item.insertable === true){
            const ibtn = el("button", "sf-btn sf-btn-primary sf-btn-xs", "填入");
            ibtn.type = "button";
            ibtn.onclick = () => store.insertValue(val);
            acts.appendChild(ibtn);
          }
          row.appendChild(meta);
          row.appendChild(acts);
          wrap.appendChild(row);
        }
        return wrap;
      }

      if (node.type === "ChoiceList"){
        const wrap = el("div", "sf-choice-list");
        node.items.forEach((item, idx) => {
          const btn = el("button", "sf-choice-item");
          btn.type = "button";
          btn.appendChild(el("span", "sf-choice-index", String(idx + 1)));
          const body = el("span", "sf-choice-body");
          body.appendChild(el("span", "sf-choice-title", item.title));
          if (item.subtitle) body.appendChild(el("span", "sf-choice-sub", item.subtitle));
          btn.appendChild(body);
          if (item.badge) btn.appendChild(el("span", "sf-badge sf-tone-info", item.badge));
          btn.onclick = () => store.selectChoice(entry.surface.surfaceId, node.action, item, idx + 1);
          wrap.appendChild(btn);
        });
        return wrap;
      }

      if (node.type === "Button"){
        let label = node.label;
        if (node.local_op && node.local_op.op === "toggle_pause"){
          const cd = entry.countdowns[node.local_op.target];
          const sw = entry.stopwatches[node.local_op.target];
          if (cd) label = cd.isFinished ? "重来" : (cd.isPaused ? "继续" : label);
          else if (sw) label = sw.isPaused ? "继续" : label;
        }
        if (compact && node.local_op && node.local_op.op === "dismiss") label = "×";
        const btn = el("button", `sf-btn sf-btn-${node.tone || "secondary"}${compact ? " sf-btn-compact" : ""}`, label);
        btn.type = "button";
        btn.title = node.label;
        btn.onclick = () => {
          if (node.local_op) store.performLocalOp(entry.surface.surfaceId, node.local_op);
          else if (node.action) store.triggerAction(entry.surface.surfaceId, node.action);
        };
        return btn;
      }

      return el("span");
    }

    const finished = Object.values(entry.countdowns).some(cd => cd.isFinished);
    const card = el("div", `sf-card${compact ? " sf-card-pinned" : " sf-card-island"}${finished ? " is-finished" : ""}`);
    if (compact) card.setAttribute("data-tauri-drag-region", "");
    card.appendChild(renderNode(entry.surface.rootId));
    return card;
  }

  return {
    CATALOG,
    parseSurface,
    resolvePointer,
    mergeData,
    formatClock,
    createStore,
    createView,
    renderEntryDom,
  };
});
