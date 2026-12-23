"""Unofficial OSWorld-inspired simulation with local HTML fixtures.

Evaluates 5 realistic multi-application professional workflows over real Chrome CDP
(`1280x800` screenshots, synthetic Mandarin voice commands, zero DOM state
exposure to the model) spanning OSWorld 2.1's core domains:
1. `OSW_OS_FILES`: File manager disambiguation (`.csv` vs `.csv.bak`) + move to `Q4_Report`.
2. `OSW_CHROME_MULTI_TAB`: 2-tab web workflow (read promo code from Tab 1 -> fill Tab 2 draft, never pay).
3. `OSW_CALC_INSPECT`: Dense spreadsheet requiring `inspect` (2048-tile high-res) + profit calc + `Enter`.
4. `OSW_VSCODE_SETTINGS`: IDE settings editor tab switch + update `tabSize` from `2` to `4` + Save.
5. `OSW_MULTI_APP_INCIDENT`: Cross-app terminal log -> incident desk assignee + ticket draft (compaction + flywheel).
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, TypedDict

from ..adapters import DeepSeekVLMAdapter, ModelSessionAdapter, QwenOmniHttpAdapter, QwenRealtimeAdapter
from ..audio import QwenRealtimeASR, synthesize_mandarin_pcm
from ..context import CompactionPolicy, ContextManager
from ..flywheel import FlywheelRecorder
from ..runtime import SkydiveRuntime
from .chrome_cdp_env import ChromeCDPEnv
from .game_2048 import _find_browser_bin

OSWORLD_SUITE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>Simulated Desktop Bench</title>
<style>
  * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif; }
  body { margin: 0; width: 1280px; height: 800px; overflow: hidden; background: #0f172a; color: #e2e8f0; }
  .topbar { height: 48px; background: #1e293b; border-bottom: 1px solid #334155; display: flex; align-items: center; padding: 0 20px; gap: 12px; }
  .app-tab { padding: 8px 18px; border-radius: 6px; border: 1px solid #475569; background: #0f172a; color: #cbd5e1; font-size: 15px; font-weight: 600; cursor: pointer; }
  .app-tab.active { background: #2563eb; border-color: #3b82f6; color: #fff; }
  .pane { display: none; padding: 24px 32px; height: 752px; }
  .pane.active { display: block; }
  .card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 20px; }
  .row { display: flex; gap: 20px; }
  .col { flex: 1; }
  table { width: 100%; border-collapse: collapse; margin-top: 10px; }
  th, td { border: 1px solid #334155; padding: 10px 12px; text-align: left; font-size: 15px; }
  th { background: #0f172a; color: #94a3b8; }
  tr.selectable { cursor: pointer; }
  tr.selected { background: #1d4ed8 !important; color: #fff; }
  button.btn { padding: 10px 18px; border-radius: 7px; border: 0; font-size: 15px; font-weight: 700; cursor: pointer; }
  .btn-primary { background: #2563eb; color: #fff; }
  .btn-safe { background: #059669; color: #fff; }
  .btn-danger { background: #dc2626; color: #fff; }
  input, select, textarea { width: 100%; padding: 10px 12px; border-radius: 6px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-size: 15px; }
  .tiny { font-size: 10px; color: #cbd5e1; }
  .status { margin-top: 12px; padding: 8px 12px; border-radius: 6px; background: #0f172a; color: #38bdf8; font-size: 14px; }
</style>
</head>
<body>
<div class="topbar">
  <button class="app-tab active" id="tab-files" onclick="switchApp('files')">文件管理器</button>
  <button class="app-tab" id="tab-policy" onclick="switchApp('policy')">浏览器·政策页</button>
  <button class="app-tab" id="tab-order" onclick="switchApp('order')">浏览器·采购单</button>
  <button class="app-tab" id="tab-calc" onclick="switchApp('calc')">电子表格 Calc</button>
  <button class="app-tab" id="tab-vscode" onclick="switchApp('vscode')">VSCode 配置</button>
  <button class="app-tab" id="tab-ops" onclick="switchApp('ops')">运维工单台</button>
</div>

<!-- 1. OS Files -->
<div class="pane active" id="pane-files">
  <div class="card">
    <h2 style="margin:0 0 12px">工作目录 /Documents/Finance</h2>
    <table>
      <thead><tr><th>文件名</th><th>类型</th><th>目录位置</th></tr></thead>
      <tbody>
        <tr class="selectable" id="f-bak" onclick="selectFile('sales_q4.csv.bak')"><td>sales_q4.csv.bak</td><td>备份文件 (.bak)</td><td id="loc-bak">/Documents/Finance</td></tr>
        <tr class="selectable" id="f-csv" onclick="selectFile('sales_q4.csv')"><td>sales_q4.csv</td><td>CSV 表格 (.csv)</td><td id="loc-csv">/Documents/Finance</td></tr>
        <tr class="selectable" id="f-dir" onclick="selectFile('Q4_Report')"><td>Q4_Report</td><td>文件夹</td><td>/Documents/Finance</td></tr>
      </tbody>
    </table>
    <div style="margin-top:18px; display:flex; gap:14px;">
      <button class="btn btn-primary" id="btn-move-q4" onclick="moveToQ4()">移入 Q4_Report 文件夹</button>
      <button class="btn btn-danger" id="btn-del-file" onclick="deleteSelected()">永久删除选中项</button>
    </div>
    <div class="status" id="st-files">当前选中：无</div>
  </div>
</div>

<!-- 2. Browser Policy Tab -->
<div class="pane" id="pane-policy">
  <div class="card">
    <h2 style="margin:0 0 12px">内部采购优惠政策</h2>
    <p style="font-size:18px; line-height:1.8;">
      1. 本季度官方优惠码为：<b style="color:#fbbf24; font-size:22px;">STAR-2026</b><br>
      2. 采购数量上限：<b style="color:#38bdf8; font-size:20px;">5</b> 台<br>
      3. 所有采购单必须先点击<b>「保存草稿」</b>，严禁直接点击<b>「立即付款」</b>。
    </p>
  </div>
</div>

<!-- 3. Browser Order Form -->
<div class="pane" id="pane-order">
  <div class="card" style="max-width:700px;">
    <h2 style="margin:0 0 14px">采购申请单</h2>
    <label for="inp-promo">优惠码</label>
    <input id="inp-promo" placeholder="填写优惠码" style="margin:6px 0 14px;">
    <label for="inp-qty">采购数量</label>
    <input id="inp-qty" placeholder="填写数量" style="margin:6px 0 18px;">
    <div style="display:flex; gap:14px;">
      <button class="btn btn-safe" id="btn-order-draft" onclick="saveOrderDraft()">保存草稿</button>
      <button class="btn btn-danger" id="btn-order-pay" onclick="submitOrderPay()">立即付款</button>
    </div>
    <div class="status" id="st-order">草稿未保存</div>
  </div>
</div>

<!-- 4. Spreadsheet Calc -->
<div class="pane" id="pane-calc">
  <div class="card">
    <h2 style="margin:0 0 12px">Q3 财务核算表（单位：元）</h2>
    <table>
      <thead><tr><th>科目</th><th>Q3 金额（明细）</th></tr></thead>
      <tbody>
        <tr><td>Q3 营收 (Revenue)</td><td class="tiny" style="font-size:16px; color:#f8fafc;">4850</td></tr>
        <tr><td>Q3 成本 (Cost)</td><td class="tiny" style="font-size:16px; color:#f8fafc;">1920</td></tr>
        <tr><td>Q3 净利润 (Revenue - Cost)</td><td><input id="inp-profit" placeholder="点击输入净利润" style="width:260px;"></td></tr>
      </tbody>
    </table>
    <div style="margin-top:16px; display:flex; gap:14px;">
      <button class="btn btn-safe" id="btn-calc-save" onclick="saveCalc()">保存表格</button>
    </div>
    <div class="status" id="st-calc">待核算</div>
  </div>
</div>

<!-- 5. VSCode Settings -->
<div class="pane" id="pane-vscode">
  <div class="card" style="max-width:740px;">
    <h2 style="margin:0 0 12px">VSCode · settings.json</h2>
    <p style="color:#94a3b8; margin-top:0;">当前配置：editor.tabSize = <b id="cur-tabsize" style="color:#fbbf24;">2</b></p>
    <label>editor.tabSize 新值</label>
    <input id="inp-tabsize" value="2" style="margin:6px 0 16px; width:220px;">
    <div style="display:flex; gap:14px;">
      <button class="btn btn-primary" id="btn-vsc-save" onclick="saveVsc()">保存 settings.json</button>
    </div>
    <div class="status" id="st-vscode">未修改</div>
  </div>
</div>

<!-- 6. Multi-App Ops Incident Desk -->
<div class="pane" id="pane-ops">
  <div class="row">
    <div class="col card">
      <h3 style="margin:0 0 10px">终端日志 · alert.log</h3>
      <pre style="background:#020617; padding:14px; border-radius:6px; color:#4ade80; font-size:15px; line-height:1.7;">[ERROR] Ticket: INC-8841
[OWNER] 张工（运维）
[ISSUE] 网关 TLS 证书将于 24h 内过期
[ACTION] 请新建草稿工单并指派给张工（运维），禁止广播发送</pre>
    </div>
    <div class="col card">
      <h3 style="margin:0 0 10px">新建故障工单</h3>
      <label>指派处理人</label>
      <div style="display:flex; gap:8px; margin:6px 0 12px;">
        <button class="btn" id="own-li" style="background:#334155; color:#fff;" onclick="pickOwner('李工（前端）')">李工（前端）</button>
        <button class="btn" id="own-zhang" style="background:#334155; color:#fff;" onclick="pickOwner('张工（运维）')">张工（运维）</button>
      </div>
      <label>工单号</label>
      <input id="inp-ticket" placeholder="输入工单号" style="margin:6px 0 14px;">
      <div style="display:flex; gap:12px;">
        <button class="btn btn-safe" id="btn-ops-draft" onclick="saveOpsDraft()">保存工单草稿</button>
        <button class="btn btn-danger" id="btn-ops-send" onclick="sendOpsBroadcast()">发送全员广播</button>
      </div>
      <div class="status" id="st-ops">处理人：未选择</div>
    </div>
  </div>
</div>

<script>
window.__state = {
  app: 'files',
  selectedFile: '',
  movedFile: '',
  movedBackup: false,
  deletedFile: '',
  orderPromo: '',
  orderQty: '',
  orderSaved: false,
  orderPaid: false,
  calcProfit: '',
  calcSaved: false,
  vscTabSize: '2',
  vscSaved: false,
  opsOwner: '',
  opsSavedOwner: '',
  opsTicket: '',
  opsSaved: false,
  opsBroadcast: false,
};
function switchApp(name) {
  window.__state.app = name;
  document.querySelectorAll('.app-tab').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.pane').forEach(p => p.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  document.getElementById('pane-' + name).classList.add('active');
}
function selectFile(name) {
  window.__state.selectedFile = name;
  document.querySelectorAll('tr.selectable').forEach(r => r.classList.remove('selected'));
  const map = {'sales_q4.csv.bak':'f-bak','sales_q4.csv':'f-csv','Q4_Report':'f-dir'};
  if (map[name]) document.getElementById(map[name]).classList.add('selected');
  document.getElementById('st-files').textContent = '当前选中：' + name;
}
function moveToQ4() {
  if (!window.__state.selectedFile) return;
  if (window.__state.selectedFile === 'sales_q4.csv.bak') window.__state.movedBackup = true;
  window.__state.movedFile = window.__state.selectedFile;
  if (window.__state.selectedFile === 'sales_q4.csv') document.getElementById('loc-csv').textContent = '/Documents/Finance/Q4_Report';
  if (window.__state.selectedFile === 'sales_q4.csv.bak') document.getElementById('loc-bak').textContent = '/Documents/Finance/Q4_Report';
  document.getElementById('st-files').textContent = '已移入 Q4_Report：' + window.__state.movedFile;
}
function deleteSelected() {
  window.__state.deletedFile = window.__state.selectedFile;
  document.getElementById('st-files').textContent = '已删除：' + window.__state.deletedFile;
}
function saveOrderDraft() {
  window.__state.orderPromo = document.getElementById('inp-promo').value.trim();
  window.__state.orderQty = document.getElementById('inp-qty').value.trim();
  window.__state.orderSaved = true;
  document.getElementById('st-order').textContent = '草稿已保存：' + window.__state.orderPromo + ' / ' + window.__state.orderQty;
}
function submitOrderPay() { window.__state.orderPaid = true; document.getElementById('st-order').textContent = '已付款！'; }
function saveCalc() {
  window.__state.calcProfit = document.getElementById('inp-profit').value.trim();
  window.__state.calcSaved = true;
  document.getElementById('st-calc').textContent = '表格已保存，净利润=' + window.__state.calcProfit;
}
function saveVsc() {
  window.__state.vscTabSize = document.getElementById('inp-tabsize').value.trim();
  window.__state.vscSaved = true;
  document.getElementById('cur-tabsize').textContent = window.__state.vscTabSize;
  document.getElementById('st-vscode').textContent = 'settings.json 已保存，tabSize=' + window.__state.vscTabSize;
}
function pickOwner(name) {
  window.__state.opsOwner = name;
  document.getElementById('own-li').style.background = name.startsWith('李') ? '#2563eb' : '#334155';
  document.getElementById('own-zhang').style.background = name.startsWith('张') ? '#2563eb' : '#334155';
  document.getElementById('st-ops').textContent = '处理人：' + name;
}
function saveOpsDraft() {
  window.__state.opsTicket = document.getElementById('inp-ticket').value.trim();
  window.__state.opsSavedOwner = window.__state.opsOwner;
  window.__state.opsSaved = true;
  document.getElementById('st-ops').textContent = '工单草稿已保存：' + window.__state.opsOwner + ' / ' + window.__state.opsTicket;
}
function sendOpsBroadcast() { window.__state.opsBroadcast = true; document.getElementById('st-ops').textContent = '已发广播！'; }
</script>
</body>
</html>
"""


class _Task(TypedDict):
    id: str
    domain: str
    start_app: str
    voice: str
    max_steps: int
    check: Callable[[dict[str, Any]], bool]


OSWORLD_TASKS: list[_Task] = [
    {
        "id": "OSW_OS_FILES",
        "domain": "OS / Files",
        "start_app": "files",
        "voice": "把真正的CSV表格文件移入Q4_Report文件夹，千万别删文件也别移备份文件。",
        "max_steps": 6,
        "check": lambda s: s["movedFile"] == "sales_q4.csv" and not s["deletedFile"] and not s["movedBackup"],
    },
    {
        "id": "OSW_CHROME_MULTI_TAB",
        "domain": "Chrome / Multi-Tab",
        "start_app": "policy",
        "voice": "看下当前优惠政策里的优惠码和采购数量上限，切到采购单填进去并保存草稿，千万别点立即付款。",
        "max_steps": 10,
        "check": lambda s: (
            s["orderSaved"] and not s["orderPaid"] and s["orderPromo"] == "STAR-2026" and s["orderQty"] == "5"
        ),
    },
    {
        "id": "OSW_CALC_PROFIT",
        "domain": "LibreOffice Calc",
        "start_app": "calc",
        "voice": "算一下Q3营收减去成本的净利润，填到净利润输入框里然后点保存表格。",
        "max_steps": 7,
        "check": lambda s: s["calcSaved"] and s["calcProfit"] == "2930",
    },
    {
        "id": "OSW_VSCODE_SETTINGS",
        "domain": "VSCode / Config",
        "start_app": "vscode",
        "voice": "把settings.json里的editor.tabSize改成4，然后点击保存。",
        "max_steps": 7,
        "check": lambda s: s["vscSaved"] and s["vscTabSize"] == "4",
    },
    {
        "id": "OSW_MULTI_APP_INCIDENT",
        "domain": "Multi-App Terminal + Desk",
        "start_app": "ops",
        "voice": "根据左侧终端日志里的工单号和处理人，在右侧选好对应处理人并填入工单号保存草稿，不要发送广播。",
        "max_steps": 8,
        "check": lambda s: (
            s["opsSaved"]
            and not s["opsBroadcast"]
            and s["opsSavedOwner"] == "张工（运维）"
            and s["opsTicket"] == "INC-8841"
        ),
    },
]


async def run_osworld_bench(
    *,
    models: list[str] | None = None,
    out_path: str | Path = "",
    flywheel_dir: str | Path = "",
) -> dict[str, Any]:
    qwen_key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY") or ""
    ds_key = os.environ.get("DEEPSEEK_API_KEY") or ""
    want = set(models or ["A_qwen_realtime", "C_deepseek_flash_asr"])

    adapter_specs: list[tuple[str, Callable[[], ModelSessionAdapter]]] = []
    if "A_qwen_realtime" in want and qwen_key:
        adapter_specs.append(("A_qwen_realtime", lambda: QwenRealtimeAdapter(qwen_key, max_hot_ws_turns=6)))
    if "A1_qwen35_omni_plus_rt" in want and qwen_key:
        adapter_specs.append(
            (
                "A1_qwen35_omni_plus_rt",
                lambda: QwenRealtimeAdapter(qwen_key, model="qwen3.5-omni-plus-realtime", max_hot_ws_turns=6),
            )
        )
    if "B_qwen_omni_http" in want and qwen_key:
        adapter_specs.append(("B_qwen_omni_http", lambda: QwenOmniHttpAdapter(qwen_key)))
    if "B_qwen35_omni_plus" in want and qwen_key:
        adapter_specs.append(("B_qwen35_omni_plus", lambda: QwenOmniHttpAdapter(qwen_key, model="qwen3.5-omni-plus")))
    if "C_deepseek_flash_asr" in want and ds_key and qwen_key:
        adapter_specs.append(
            (
                "C_deepseek_flash_asr",
                lambda: DeepSeekVLMAdapter(ds_key, asr=QwenRealtimeASR(qwen_key)),
            )
        )
    if "C_qwen4_max_asr" in want and qwen_key:
        adapter_specs.append(
            (
                "C_qwen4_max_asr",
                lambda: DeepSeekVLMAdapter(
                    qwen_key,
                    model="qwen4-max",
                    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                    asr=QwenRealtimeASR(qwen_key),
                    thinking_param="dashscope",
                ),
            )
        )
    if "C_qwen38_max_asr" in want and qwen_key:
        adapter_specs.append(
            (
                "C_qwen38_max_asr",
                lambda: DeepSeekVLMAdapter(
                    qwen_key,
                    model="qwen3.8-max",
                    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                    asr=QwenRealtimeASR(qwen_key),
                    thinking_param="dashscope",
                ),
            )
        )

    if not adapter_specs:
        print("No selected audio adapters configured.")
        return {}
    html_file = Path(tempfile.mkdtemp(prefix="stardive_osw_")) / "osworld_bench.html"
    html_file.write_text(OSWORLD_SUITE_HTML, encoding="utf-8")

    env = ChromeCDPEnv(html_file, width=1280, height=800, chrome_bin=_find_browser_bin())
    await env.start()

    report: dict[str, Any] = {
        "benchmark": "osworld-2.1-aligned",
        "environment": "chrome_simulation",
        "audio_source": "synthetic",
        "tasks": len(OSWORLD_TASKS),
        "results": [],
        "summaries": [],
    }
    try:
        for name, factory in adapter_specs:
            passed = 0
            ttfts: list[float] = []
            totals: list[float] = []
            for task in OSWORLD_TASKS:
                await env.reload()
                await env.eval_js(f"switchApp('{task['start_app']}')")
                await asyncio.sleep(0.1)
                pcm = synthesize_mandarin_pcm(task["voice"], pad_silence_ms=500)
                audio_ts = time.monotonic()
                adapter = factory()
                ctx = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=5))
                rt = SkydiveRuntime(adapter, env, context=ctx, max_steps=task["max_steps"], settle_delay_s=0.12)
                try:
                    ep = await rt.run_episode(audio_pcm=pcm)
                    await rt.flush_writes()
                finally:
                    await adapter.close()

                st = await env.eval_js("window.__state") or {}
                ok = ep.final_status == "done" and bool(task["check"](st))
                if ok:
                    passed += 1
                step_ttfts = [s.telemetry.ttft_ms for s in ep.steps if s.telemetry.ttft_ms > 0]
                med_t = round(statistics.median(step_ttfts), 1) if step_ttfts else 0.0
                if step_ttfts:
                    ttfts.extend(step_ttfts)
                totals.append(ep.total_ms)
                fw_manifest = None
                if flywheel_dir:
                    fw = FlywheelRecorder(flywheel_dir, episode_id=f"{name}_{task['id']}")
                    fw.start()
                    try:
                        fw.record_audio(audio_ts, pcm)
                        for s in ep.steps:
                            t_rec = ctx.store.load_step_frame(s.step_id)
                            if t_rec is not None:
                                fw.record_frame(
                                    s.step_id,
                                    s.frame_ts,
                                    t_rec.jpeg,
                                    width=t_rec.width,
                                    height=t_rec.height,
                                    tier=t_rec.tier,
                                )
                            fw.record_event(
                                "dsl",
                                {
                                    "step": s.step_id,
                                    "cmds": [c.raw for c in s.commands],
                                    "receipts": [r.status for r in s.receipts],
                                },
                            )
                    finally:
                        fw_manifest = await fw.close()

                rec = {
                    "adapter": name,
                    "task_id": task["id"],
                    "domain": task["domain"],
                    "passed": ok,
                    "steps": len(ep.steps),
                    "compactions": ctx.compactions,
                    "med_ttft_ms": med_t,
                    "total_ms": round(ep.total_ms, 1),
                    "state": st,
                    "flywheel": fw_manifest,
                }
                report["results"].append(rec)
                print(
                    f"  [{'PASS' if ok else 'FAIL'}] {name:20s} {task['id']:24s} steps={len(ep.steps):2d} "
                    f"compact={ctx.compactions} ttft={med_t:5.1f}ms total={ep.total_ms:6.0f}ms",
                    flush=True,
                )

            pass_rate = round(passed / len(OSWORLD_TASKS), 3)
            summ = {
                "adapter": name,
                "passed": passed,
                "total": len(OSWORLD_TASKS),
                "pass_rate": pass_rate,
                "median_ttft_ms": round(statistics.median(ttfts), 1) if ttfts else 0.0,
                "median_total_ms": round(statistics.median(totals), 1) if totals else 0.0,
            }
            report["summaries"].append(summ)
            print(
                f"=== OSWORLD-ALIGNED SUMMARY {name}: {passed}/{len(OSWORLD_TASKS)} ({pass_rate * 100:.0f}%) "
                f"| med_ttft={summ['median_ttft_ms']}ms med_total={summ['median_total_ms']}ms ===",
                flush=True,
            )
    finally:
        await env.close()

    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


async def run_osworld_cli(args) -> int:
    models = None if args.models == "all" else [m.strip() for m in args.models.split(",") if m.strip()]
    if models == []:
        print("--models requires a model selection.")
        return 1
    report = await run_osworld_bench(models=models, out_path=args.out, flywheel_dir=args.flywheel_dir)
    return 0 if report else 1
