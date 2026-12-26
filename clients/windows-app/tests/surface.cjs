/* Offline Node.js unit tests for Windows Tauri UI micro-surface engine (ui/surface.js). */
"use strict";

const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const Surface = require("../ui/surface.js");

// Minimal virtual DOM verifying zero innerHTML / XSS safety and real click dispatch.
function makeFakeDoc(){
  function createElement(tag){
    const node = {
      tagName: tag.toUpperCase(),
      className: "",
      type: "",
      title: "",
      style: {},
      attrs: {},
      children: [],
      _text: "",
      onclick: null,
      get textContent(){ return this._text; },
      set textContent(v){ this._text = String(v); },
      setAttribute(k, v){ this.attrs[k] = String(v); },
      appendChild(child){ this.children.push(child); return child; },
      click(){ if (typeof this.onclick === "function") this.onclick({ isTrusted: true }); },
    };
    return node;
  }
  return { createElement };
}

function collect(node, pred, out = []){
  if (pred(node)) out.push(node);
  for (const c of node.children) collect(c, pred, out);
  return out;
}

// 1. Static CSP & XSS audit: surface.js and pinned.js must never assign innerHTML or call eval.
for (const file of ["surface.js", "pinned.js"]){
  const src = fs.readFileSync(path.join(__dirname, "../ui", file), "utf8");
  assert.equal(/\.innerHTML\b/.test(src), false, `${file} must not use .innerHTML`);
  assert.equal(/\beval\s*\(/.test(src), false, `${file} must not call eval`);
}

// 2. Parser rejects unknown components, cycles, and malformed nodes.
assert.equal(Surface.parseSurface({
  surface_id: "bad", op: "upsert", placement: "island", lifecycle: "ephemeral", fallback_text: "x",
  components: [{ id: "root", type: "Html", html: "<img onerror=alert(1)>" }],
}), null);
assert.equal(Surface.parseSurface({
  surface_id: "cyc", op: "upsert", placement: "island", lifecycle: "ephemeral", fallback_text: "x",
  components: [
    { id: "root", type: "Row", children: ["c"] },
    { id: "c", type: "Column", children: ["root"] },
  ],
}), null);

// 3. Countdown 10 -> 9 -> 8 -> 0, pause/resume, chime once, Escape preserves widget but invalidates on_finish.
{
  let now = 100.0;
  let chimes = 0;
  const actions = [];
  const store = Surface.createStore({
    now: () => now,
    playChime: () => { chimes += 1; },
    onAction: a => actions.push(a),
  });
  const ok = store.apply({
    surface_id: "cd_10",
    op: "upsert",
    placement: "corner_pill",
    lifecycle: "pinned",
    epoch: 2,
    fallback_text: "10秒倒计时",
    components: [
      { id: "root", type: "Row", justify: "between", children: ["timer", "pause", "close"] },
      { id: "timer", type: "Countdown", duration_ms: 10000, label: "倒计时", sound_on_end: true, on_finish: { name: "timer_done" } },
      { id: "pause", type: "Button", label: "暂停", local_op: { target: "timer", op: "toggle_pause" } },
      { id: "close", type: "Button", label: "关闭", local_op: { target: "surface", op: "dismiss" } },
    ],
  });
  assert.equal(ok, true);
  assert.equal(store.pinned.length, 1);

  now = 102.0;
  store.tickNow();
  const doc = makeFakeDoc();
  const dom = Surface.renderEntryDom(doc, store.pinned[0], store, { compact: true });
  const clocks = collect(dom, n => n.className === "sf-clock");
  assert.equal(clocks[0].textContent, "00:08");

  // Double-Esc keeps pinned widget visible but invalidates on_finish callback.
  store.handleEscapeStop();
  assert.equal(store.pinned.length, 1);
  now = 111.0;
  store.tickNow();
  assert.equal(chimes, 1);
  assert.equal(actions.length, 0);

  // Clicking pause button after finish resets countdown cleanly via local_op.
  const domDone = Surface.renderEntryDom(doc, store.pinned[0], store, { compact: true });
  const resetBtn = collect(domDone, n => n.tagName === "BUTTON" && n.textContent === "重来")[0];
  assert.ok(resetBtn, "expected pause button to switch to 重来 when finished");
  resetBtn.click();
  assert.equal(store.pinned[0].countdowns.timer.isFinished, false);
  store.dispose();
}

// 4. Phase 2: Stopwatch, Checklist local toggle, KeyValue copy/insert, ChoiceList action dispatch.
{
  let now = 50.0;
  const copied = [];
  const inserted = [];
  const actions = [];
  const store = Surface.createStore({
    now: () => now,
    onCopy: t => copied.push(t),
    onInsert: t => inserted.push(t),
    onAction: a => actions.push(a),
  });

  assert.equal(store.apply({
    surface_id: "p2_card",
    op: "upsert",
    placement: "island",
    lifecycle: "ephemeral",
    epoch: 7,
    fallbackText: "Phase 2",
    fallback_text: "Phase 2",
    data: { email: "ming@example.com" },
    components: [
      { id: "root", type: "Column", children: ["sw", "cl", "kv", "ch"] },
      { id: "sw", type: "Stopwatch", label: "专注", autostart: true },
      { id: "cl", type: "Checklist", title: "待办", items: [{ id: "t1", text: "发周报", checked: false }, { id: "t2", text: "回邮件", checked: true }] },
      { id: "kv", type: "KeyValue", items: [{ label: "邮箱", value: { "@path": "/email" }, copyable: true, insertable: true }] },
      { id: "ch", type: "ChoiceList", action: "pick_contact", items: [{ id: "c1", title: "张明", subtitle: "产品组", badge: "微信" }] },
    ],
  }), true);

  now = 115.0;
  store.tickNow();
  const doc = makeFakeDoc();
  let dom = Surface.renderEntryDom(doc, store.ephemeral, store, { compact: false });
  assert.equal(collect(dom, n => n.className === "sf-clock")[0].textContent, "01:05");

  // Toggle first checklist item locally (no brain action).
  const checkBtns = collect(dom, n => n.className.includes("sf-check-item"));
  checkBtns[0].click();
  assert.equal(store.ephemeral.checklistChecked.cl.t1, true);
  assert.equal(actions.length, 0);

  // Copy & insert on KeyValue row.
  collect(dom, n => n.tagName === "BUTTON" && n.textContent === "复制")[0].click();
  collect(dom, n => n.tagName === "BUTTON" && n.textContent === "填入")[0].click();
  assert.deepEqual(copied, ["ming@example.com"]);
  assert.deepEqual(inserted, ["ming@example.com"]);

  // Select choice item -> dispatches structured ui.action and dismisses ephemeral card.
  collect(dom, n => n.className.includes("sf-choice-item"))[0].click();
  assert.equal(store.ephemeral, null);
  assert.deepEqual(actions, [{
    surface_id: "p2_card",
    action: "pick_contact",
    epoch: 7,
    context: { id: "c1", index: 1, title: "张明" },
  }]);
  store.dispose();
}

console.log("PASS Windows micro-surface engine (10 primitives, CSP/XSS, timers, checklist, KV copy/insert, choices, Esc)");
