"""Real StarDive 2048 Benchmark (`"帮我玩到 2048"`).

Drives a genuine 4x4 Gabrielecirulli-rules 2048 web app in real Chrome/Edge
via CDP through StarDive's real `Session` + `QwenDirectLiveAgent` (or optional
DeepSeek VLM comparison), sending real binary StarDive audio/video packets and
real StarDive `computer.commands` (`press up/down/left/right`).

Strict anti-cheat: the model ONLY observes rendered screenshots of the 2048
board (`Page.captureScreenshot`) and hears a synthetic Mandarin voice instruction
`"帮我玩到2048"`. DOM score/max_tile/moves/won are read solely for ground-truth
metrics (用时、按键数、分数、最大方块、每秒按键数).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image

from ...config import Config
from ...live.base import resample_pcm16
from ...live.qwen_direct import QwenDirectLiveAgent
from ...server.session import HEADER, Session
from ..adapters import ArkSeedAdapter, DeepSeekVLMAdapter, ModelSessionAdapter, QwenOmniHttpAdapter, QwenRealtimeAdapter
from ..audio import QwenRealtimeASR, _find_ffmpeg, pcm16_to_wav, synthesize_mandarin_pcm
from ..vision import TileDiffDetector
from .chrome_cdp_env import ChromeCDPEnv

GAME_2048_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>2048 · StarDive 实测</title>
<style>
  * { box-sizing: border-box; user-select: none; }
  html, body { width: 100%; height: 100%; overflow: hidden; }
  body {
    margin: 0; padding: 8px 12px; background: #0b1622; color: #f8fafc;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
    display: flex; flex-direction: column; align-items: center; justify-content: space-between;
  }
  .banner {
    width: 356px; display: flex; justify-content: space-between; align-items: center;
    font-size: 11px; color: #94a3b8;
  }
  .banner strong { color: #f8fafc; font-size: 12px; }
  .card {
    width: 356px; background: #faf8ef; color: #776e65; border-radius: 10px; padding: 10px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.45);
  }
  .top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }
  .title { font-size: 32px; font-weight: 800; line-height: 1; color: #776e65; }
  .scores { display: flex; gap: 6px; }
  .sbox {
    background: #bbada0; color: #fff; border-radius: 5px; padding: 3px 10px; text-align: center; min-width: 68px;
  }
  .sbox small { display: block; font-size: 9px; color: #eee4da; letter-spacing: 0.8px; }
  .sbox b { font-size: 15px; }
  .sub { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; font-size: 11px; }
  .btn { background: #8f7a66; color: #fff; border: 0; border-radius: 5px; padding: 4px 10px; font-size: 11px; font-weight: 700; cursor: pointer; }
  .board-wrap { position: relative; background: #bbada0; border-radius: 6px; padding: 7px; width: 336px; height: 300px; }
  .grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 7px; width: 100%; height: 100%; }
  .cell {
    border-radius: 5px; display: flex; align-items: center; justify-content: center;
    font-weight: 800; font-size: 28px; background: rgba(238,228,218,0.35); color: #776e65;
  }
  .v2 { background:#eee4da; color:#776e65; }
  .v4 { background:#ede0c8; color:#776e65; }
  .v8 { background:#f2b179; color:#f9f6f2; }
  .v16 { background:#f59563; color:#f9f6f2; }
  .v32 { background:#f67c5f; color:#f9f6f2; }
  .v64 { background:#f65e3b; color:#f9f6f2; }
  .v128 { background:#edcf72; color:#f9f6f2; font-size:24px; }
  .v256 { background:#edcc61; color:#f9f6f2; font-size:24px; }
  .v512 { background:#edc850; color:#f9f6f2; font-size:24px; }
  .v1024 { background:#edc53f; color:#f9f6f2; font-size:20px; }
  .v2048 { background:#edc22e; color:#f9f6f2; font-size:20px; box-shadow:0 0 18px rgba(243,215,116,0.9); }
  .overlay {
    position: absolute; inset: 0; border-radius: 6px; display: none;
    align-items: center; justify-content: center; flex-direction: column;
    font-size: 36px; font-weight: 800;
  }
  .overlay.win { display: flex; background: rgba(237,194,46,0.72); color: #fff; }
  .overlay.over { display: flex; background: rgba(238,228,218,0.78); color: #776e65; }
  .hud {
    width: 356px; display: flex; justify-content: space-between; align-items: center;
    font-size: 13px;
  }
  .keys { display: flex; gap: 4px; }
  .kbadge {
    width: 24px; height: 24px; border-radius: 4px; background: #1e293b; color: #cbd5e1;
    display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 13px;
  }
  .kbadge.last { background: #38bdf8; color: #0b1622; }
</style>
</head>
<body>
  <div class="banner"><strong>StarDive · Qwen-Direct</strong><span id="elapsed">实测用时 00:00</span></div>
  <div class="card">
    <div class="top">
      <div class="title">2048</div>
      <div class="scores">
        <div class="sbox"><small>SCORE</small><b id="score">0</b></div>
        <div class="sbox"><small>MAX</small><b id="maxtile">2</b></div>
      </div>
    </div>
    <div class="sub">
      <span>Join the tiles, get to <b>2048!</b></span>
      <button class="btn" onclick="initGame()">New Game</button>
    </div>
    <div class="board-wrap">
      <div class="grid" id="grid"></div>
      <div class="overlay" id="overlay"></div>
    </div>
  </div>
  <div class="hud">
    <div>按键 <b id="moves">0</b></div>
    <div class="keys" id="keys"></div>
  </div>
<script>
let board, score, moves, validMoves, won, over, recentKeys, startedAt;
const SYM = { ArrowUp: '↑', ArrowDown: '↓', ArrowLeft: '←', ArrowRight: '→' };

function emptyCells() {
  const res = [];
  for (let r = 0; r < 4; r++) for (let c = 0; c < 4; c++) if (board[r][c] === 0) res.push([r, c]);
  return res;
}
function spawn() {
  const e = emptyCells();
  if (!e.length) return;
  const [r, c] = e[Math.floor(Math.random() * e.length)];
  board[r][c] = Math.random() < 0.9 ? 2 : 4;
}
function slideRow(row) {
  const nz = row.filter(v => v !== 0);
  const out = [];
  let gain = 0;
  for (let i = 0; i < nz.length; i++) {
    if (i + 1 < nz.length && nz[i] === nz[i + 1]) {
      const m = nz[i] * 2;
      out.push(m);
      gain += m;
      i++;
    } else {
      out.push(nz[i]);
    }
  }
  while (out.length < 4) out.push(0);
  return { out, gain };
}
function canMove() {
  if (emptyCells().length > 0) return true;
  for (let r = 0; r < 4; r++) {
    for (let c = 0; c < 4; c++) {
      if (c + 1 < 4 && board[r][c] === board[r][c + 1]) return true;
      if (r + 1 < 4 && board[r][c] === board[r + 1][c]) return true;
    }
  }
  return false;
}
function move(dir) {
  if (won || over) return false;
  if (!startedAt) startedAt = performance.now();
  moves++;
  recentKeys.push(SYM[dir] || '?');
  if (recentKeys.length > 7) recentKeys.shift();
  let changed = false;
  const applyLine = (get, set) => {
    const line = [0,1,2,3].map(get);
    const { out, gain } = slideRow(line);
    score += gain;
    for (let i = 0; i < 4; i++) {
      if (line[i] !== out[i]) changed = true;
      set(i, out[i]);
    }
  };
  if (dir === 'ArrowLeft') for (let r = 0; r < 4; r++) applyLine(c => board[r][c], (c, v) => board[r][c] = v);
  else if (dir === 'ArrowRight') for (let r = 0; r < 4; r++) applyLine(c => board[r][3 - c], (c, v) => board[r][3 - c] = v);
  else if (dir === 'ArrowUp') for (let c = 0; c < 4; c++) applyLine(r => board[r][c], (r, v) => board[r][c] = v);
  else if (dir === 'ArrowDown') for (let c = 0; c < 4; c++) applyLine(r => board[3 - r][c], (r, v) => board[3 - r][c] = v);

  if (changed) {
    validMoves++;
    spawn();
    let mx = 0;
    for (let r = 0; r < 4; r++) for (let c = 0; c < 4; c++) mx = Math.max(mx, board[r][c]);
    if (mx >= 2048) won = true;
    else if (!canMove()) over = true;
  }
  render();
  return changed;
}
function render() {
  const g = document.getElementById('grid');
  g.innerHTML = '';
  let mx = 0;
  for (let r = 0; r < 4; r++) {
    for (let c = 0; c < 4; c++) {
      const v = board[r][c];
      mx = Math.max(mx, v);
      const d = document.createElement('div');
      d.className = 'cell' + (v ? ' v' + Math.min(2048, v) : '');
      d.textContent = v ? String(v) : '';
      g.appendChild(d);
    }
  }
  document.getElementById('score').textContent = String(score);
  document.getElementById('maxtile').textContent = String(mx);
  document.getElementById('moves').textContent = String(moves);
  const ks = document.getElementById('keys');
  ks.innerHTML = '';
  recentKeys.forEach((k, i) => {
    const b = document.createElement('div');
    b.className = 'kbadge' + (i === recentKeys.length - 1 ? ' last' : '');
    b.textContent = k;
    ks.appendChild(b);
  });
  if (startedAt) {
    const sec = Math.floor((performance.now() - startedAt) / 1000);
    const mm = String(Math.floor(sec / 60)).padStart(2, '0');
    const ss = String(sec % 60).padStart(2, '0');
    document.getElementById('elapsed').textContent = '实测用时 ' + mm + ':' + ss;
  }
  const ov = document.getElementById('overlay');
  ov.className = 'overlay' + (won ? ' win' : (over ? ' over' : ''));
  ov.textContent = won ? 'You win!' : (over ? 'Game over!' : '');
}
function initGame() {
  board = Array.from({ length: 4 }, () => [0, 0, 0, 0]);
  score = 0; moves = 0; validMoves = 0; won = false; over = false; recentKeys = []; startedAt = 0;
  spawn(); spawn(); render();
}
document.addEventListener('keydown', e => {
  if (SYM[e.key]) { e.preventDefault(); move(e.key); }
});
window.__gameState = () => {
  let mx = 0;
  for (let r = 0; r < 4; r++) for (let c = 0; c < 4; c++) mx = Math.max(mx, board[r][c]);
  return { score, max_tile: mx, moves, valid_moves: validMoves, won, over };
};
initGame();
</script>
</body>
</html>
"""

PROMPT_2048 = """\
You are StarDive playing 2048 on the user's screen.
Reply ONLY with ONE plain-text DSL command per turn (no markdown, no prose):
- key right
- key up
- key left
- key down
- done 2048

Strict Corner-Snake Strategy to reach 2048 fast:
1. Keep the highest tile PERMANENTLY pinned in the TOP-RIGHT corner (row 1, col 4).
2. Build a monotonic snake across row 1 right-to-left (col4 >= col3 >= col2 >= col1) and row 2 directly below it.
3. Default moves are `key right` and `key up`: visually check which one merges tiles or slides tiles toward top-right, and pick that move.
4. NEVER press `key left` unless row 1 already has all 4 cells non-empty with NO horizontal merge possible AND neither `key right` nor `key up` changes the board. Pressing `key left` with an incomplete row 1 breaks the top-right anchor!
5. NEVER press `key down` unless `key right`, `key up`, and `key left` are ALL impossible.
6. Before replying, visually verify that your chosen direction will actually move or merge at least one tile on the 4x4 grid.
7. If `prev_receipt` contains `rejected:board_unchanged`, NEVER repeat that same direction — immediately pick a different valid direction in priority order: right -> up -> left -> down.
8. Output `done 2048` ONLY when you visually see a `2048` tile, `You win!`, or `Game over!`.
"""


PROMPT_2048_VISUAL_COT = """\
You are StarDive playing 2048 on the user's screen purely from screenshots.
On each turn, output TWO short plain-text lines ONLY (no markdown, no prose):
Line 1: `note R1=[c1,c2,c3,c4] R2=[c1,c2,c3,c4] best=<dir>` (read top two rows from the image, check which move preserves the largest tile in TOP-RIGHT corner and creates the biggest merge)
Line 2: ONE command: `key right`, `key up`, `key left`, `key down`, or `done 2048`.

Strict Pure-Vision Corner-Snake Policy:
1. Keep the largest tile PERMANENTLY in top-right (R1 col4) and monotonic decreasing across R1 (col4 >= col3 >= col2 >= col1).
2. Prefer `key right` or `key up` that merges tiles or increases top-row monotonicity.
3. NEVER pick `key left` if R1 has any empty cell or any horizontal merge; pressing left with an open R1 breaks the top-right corner!
4. NEVER pick `key down` unless right, up, and left are ALL blocked.
5. Check visually BEFORE choosing whether your direction actually shifts or merges at least one tile.
6. If `prev_receipt` says `rejected:board_unchanged`, immediately pick a DIFFERENT valid direction.
7. Emit `done 2048` ONLY when you visually see a `2048` tile, `You win!`, or `Game over!`.
"""


def _find_browser_bin() -> str:
    candidates = (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    )
    for c in candidates:
        if os.path.exists(c):
            return c
    raise FileNotFoundError("Chrome/Edge binary not found")


class _ChromeSessionBridgeWS:
    """Bridges real StarDive `Session` outgoing `computer.commands` directly into Chrome CDP."""

    def __init__(self, env: ChromeCDPEnv, *, record_dir: Path | None = None, max_keys: int = 0) -> None:
        self.env = env
        self.max_keys = max_keys
        self.session: Session | None = None
        self.dispatched_keys: list[str] = []
        self.key_timestamps: list[float] = []
        self.last_board_changed: bool = True
        self._diff = TileDiffDetector(pixel_threshold=10, changed_tile_ratio=0.004, settle_ms=20.0)
        self._frame_seq = 0
        self._record_dir = record_dir
        self.recorded_frames: list[tuple[float, Path]] = []

    async def push_frame(self) -> tuple[bytes, bool]:
        """Capture real Chrome JPEG frame and feed it into StarDive `Session.media`.

        Computes visual board-change strictly on the 4x4 board crop pixels so
        the top elapsed clock or bottom key-history HUD never masks a no-op move.
        """
        assert self.session is not None
        res = await self.env._cdp("Page.captureScreenshot", {"format": "jpeg", "quality": 74})
        import base64
        from io import BytesIO

        now = time.monotonic()
        jpeg = base64.b64decode(res["data"])
        with Image.open(BytesIO(jpeg)) as im:
            w, h = im.size
            board_crop = im.crop((int(w * 0.06), int(h * 0.24), int(w * 0.94), int(h * 0.89)))
            changed, _, _ = self._diff.feed(board_crop, now)
        self._frame_seq += 1
        if self._record_dir is not None:
            fpath = self._record_dir / f"f_{self._frame_seq:06d}.jpg"
            fpath.write_bytes(jpeg)
            self.recorded_frames.append((now, fpath))
        self.session.media(HEADER.pack(1, now, self._frame_seq) + jpeg)
        return jpeg, changed

    async def send(self, raw) -> None:
        if not isinstance(raw, str):
            return
        msg = json.loads(raw)
        if msg.get("type") != "computer.commands":
            return
        assert self.session is not None
        for item in (msg.get("data") or {}).get("cmds") or []:
            line = str(item.get("line", "")).strip()
            parts = line.split()
            key_name = parts[1].lower().removeprefix("arrow") if len(parts) == 2 else ""
            ok = parts[:1] == ["press"] and key_name in ("up", "down", "left", "right")
            err = "" if ok else "unsupported_game_input"
            if ok and 0 < self.max_keys <= len(self.dispatched_keys):
                ok = False
                err = "max_keys"
            if ok:
                cdp_key = {
                    "up": "ArrowUp",
                    "down": "ArrowDown",
                    "left": "ArrowLeft",
                    "right": "ArrowRight",
                }[key_name]
                await self.env._cdp("Input.dispatchKeyEvent", {"type": "keyDown", "key": cdp_key})
                await self.env._cdp("Input.dispatchKeyEvent", {"type": "keyUp", "key": cdp_key})
                self.dispatched_keys.append(key_name)
                self.key_timestamps.append(time.monotonic())
                _, changed = await self.push_frame()
                self.last_board_changed = changed
                if not changed:
                    ok = False
                    err = "board_unchanged"
            self.session.resolve(item["cmd_id"], {"ok": ok, **({"error": err} if err else {})})


def _encode_realtime_mp4(
    frames: list[tuple[float, Path]],
    voice_pcm16: bytes,
    out_mp4: Path,
    *,
    hold_end_s: float = 2.5,
) -> dict[str, Any]:
    """Encode captured frames at exact 1x real-time wall-clock timing + opening voice WAV into H.264 MP4."""
    import subprocess

    if not frames:
        return {"ok": False, "error": "no_frames"}
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    work = frames[0][1].parent
    concat_file = work / "frames.txt"
    lines: list[str] = []
    for i, (ts, fpath) in enumerate(frames):
        dur = (frames[i + 1][0] - ts) if (i + 1 < len(frames)) else hold_end_s
        dur = max(0.04, min(5.0, dur))
        lines.append(f"file '{fpath.as_posix()}'")
        lines.append(f"duration {dur:.4f}")
    # Repeat final frame per ffmpeg concat demuxer contract.
    lines.append(f"file '{frames[-1][1].as_posix()}'")
    concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    wav_path = work / "voice_open.wav"
    wav_path.write_bytes(pcm16_to_wav(voice_pcm16))

    ffmpeg = _find_ffmpeg()
    cmd = [
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_file),
        "-i",
        str(wav_path),
        "-vf",
        "scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=30",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return {"ok": False, "error": r.stderr.strip()[:400]}
    return {
        "ok": True,
        "path": str(out_mp4),
        "bytes": out_mp4.stat().st_size,
        "frames_captured": len(frames),
    }


async def run_2048_benchmark(
    *,
    provider: str = "qwen_realtime",
    max_seconds: float = 0.0,
    max_keys: int = 0,
    out_path: str | Path = "",
    screenshot_path: str | Path = "",
    record_video: str | Path = "",
    flywheel_dir: str | Path = "",
) -> dict[str, Any]:
    qwen_key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY") or ""
    ds_key = os.environ.get("DEEPSEEK_API_KEY") or ""
    ark_key = os.environ.get("ARK_API_KEY_1") or os.environ.get("ARK_API_KEY") or ""

    configured = ark_key if provider.startswith("doubao_seed_") else qwen_key
    if not configured or (provider == "deepseek_flash" and not ds_key):
        print("Missing model or ASR configuration.")
        return {}
    html_file = Path(tempfile.mkdtemp(prefix="stardive_2048_")) / "2048.html"
    model_badges = {
        "qwen_realtime": "qwen3.8-omni-flash-realtime",
        "qwen_realtime_cot": "qwen3.8-omni-flash-realtime (CoT)",
        "qwen35_omni_plus_rt": "qwen3.5-omni-plus-realtime",
        "deepseek_flash": "deepseek-flash",
        "doubao_seed_21_lite": "doubao-seed-2-1-lite",
        "doubao_seed_22_turbo": "doubao-seed-2-2-turbo",
        "qwen_omni_http": "qwen3.8-omni-flash",
        "qwen35_omni_plus": "qwen3.5-omni-plus",
        "qwen4_max": "qwen4-max",
        "qwen38_max": "qwen3.8-max",
    }
    model_badge = model_badges.get(provider, provider)
    html_file.write_text(
        GAME_2048_HTML.replace("StarDive · Qwen-Direct", f"StarDive · {model_badge}"),
        encoding="utf-8",
    )

    rec_dir = Path(tempfile.mkdtemp(prefix="stardive_2048_frames_")) if record_video else None

    # Exact 32x32-aligned 384x448 viewport (168 visual tokens, zero resize, zero Windows scrollbar).
    env = ChromeCDPEnv(html_file, width=384, height=448, chrome_bin=_find_browser_bin())
    bridge = _ChromeSessionBridgeWS(env, record_dir=rec_dir, max_keys=max_keys)

    prompt = PROMPT_2048_VISUAL_COT if provider == "qwen_realtime_cot" else PROMPT_2048
    adapter: ModelSessionAdapter
    if provider == "deepseek_flash":
        adapter = DeepSeekVLMAdapter(
            ds_key, model="deepseek-flash", asr=QwenRealtimeASR(qwen_key) if qwen_key else None, max_tokens=32
        )
    elif provider == "doubao_seed_21_lite":
        adapter = ArkSeedAdapter(
            ark_key, model="doubao-seed-2-1-lite-260915", use_previous_response_id=True, max_tokens=32
        )
    elif provider == "doubao_seed_22_turbo":
        adapter = ArkSeedAdapter(
            ark_key, model="doubao-seed-2-2-turbo-261215", use_previous_response_id=True, max_tokens=32
        )
    elif provider == "qwen_omni_http":
        adapter = QwenOmniHttpAdapter(qwen_key, model="qwen3.8-omni-flash", max_tokens=32)
    elif provider == "qwen35_omni_plus":
        adapter = QwenOmniHttpAdapter(qwen_key, model="qwen3.5-omni-plus", max_tokens=32)
    elif provider == "qwen35_omni_plus_rt":
        adapter = QwenRealtimeAdapter(qwen_key, model="qwen3.5-omni-plus-realtime", max_hot_ws_turns=2)
    elif provider == "qwen4_max":
        adapter = DeepSeekVLMAdapter(
            qwen_key,
            model="qwen4-max",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            asr=QwenRealtimeASR(qwen_key) if qwen_key else None,
            max_tokens=32,
            thinking_param="dashscope",
        )
    elif provider == "qwen38_max":
        adapter = DeepSeekVLMAdapter(
            qwen_key,
            model="qwen3.8-max",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            asr=QwenRealtimeASR(qwen_key) if qwen_key else None,
            max_tokens=32,
            thinking_param="dashscope",
        )
    else:
        adapter = QwenRealtimeAdapter(qwen_key, model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=2)

    cfg = Config(stt="none", live_silence_ms=650)
    session = Session(cfg, bridge)
    session.mode = "drive"
    bridge.session = session

    effective_max_steps = (max_keys + 5) if max_keys > 0 else 100_000

    # Exact 168-tile aligned budget (384x448 zero-copy pass-through) with in-place WS pruning.
    agent = QwenDirectLiveAgent(
        session,
        f"qwen-direct:{adapter.model}",
        adapter=adapter,
        bypass_gate=True,
        max_steps=effective_max_steps,
        stall_limit=0.0,
        max_turn_seconds=0.0,
        max_turn_tokens=0,
        milestone_interval=0,
        cruise_budget=168,
        system_prompt=prompt,
        enable_roi_guard=False,  # 2048 only uses keyboard arrows, never clicks
        flywheel_dir=flywheel_dir or None,
    )
    agent.context.policy.max_turns_before_compact = 40 if adapter.arch == "realtime_ws" else 6
    session.live = agent

    checkpoints: list[dict[str, Any]] = []
    pcm16 = b""
    try:
        await env.start()
        await agent.start()
        # Push initial real Chrome 2048 frame into StarDive Session.
        await bridge.push_frame()

        # Feed synthetic Mandarin voice `"帮我玩到2048"` over StarDive binary 24kHz PCM16 protocol!
        pcm16 = synthesize_mandarin_pcm("帮我玩到2048", pad_silence_ms=800)
        pcm24 = resample_pcm16(pcm16, 16_000, 24_000)
        t_start = time.monotonic()
        step = 960  # 20ms @ 24kHz
        for i in range(0, len(pcm24), step):
            session.media(HEADER.pack(2, t_start + i / 48000.0, i // step + 1) + pcm24[i : i + step])

        agent.flush_audio()
        # The entire clip is fed synchronously, before the worker can consume it.
        if agent._queue.empty():
            print("No speech detected in the synthetic clip.")
            return {}
        last_report_k = 0
        stop_reason = "timeout"
        deadline = (t_start + max_seconds) if max_seconds > 0 else float("inf")
        while time.monotonic() < deadline:
            st = await env.eval_js("window.__gameState()") or {}
            k = len(bridge.dispatched_keys)
            elapsed = time.monotonic() - t_start
            if k >= last_report_k + 25:
                last_report_k = k
                ttfts = agent.stats["ttfts_ms"]
                med_t = round(statistics.median(ttfts), 1) if ttfts else 0.0
                checkpoints.append(
                    {
                        "t_s": round(elapsed, 1),
                        "keys": k,
                        "valid": int(st.get("valid_moves", 0)),
                        "score": int(st.get("score", 0)),
                        "max_tile": int(st.get("max_tile", 0)),
                        "med_ttft_ms": med_t,
                    }
                )
                print(
                    f"  [2048 {provider}] t={elapsed:5.1f}s keys={k:4d} (valid={st.get('valid_moves', 0):4d}) "
                    f"score={st.get('score', 0):6d} max_tile={st.get('max_tile', 0):4d} med_ttft={med_t}ms",
                    flush=True,
                )
            if st.get("won"):
                stop_reason = "won_2048"
                await bridge.push_frame()
                break
            if st.get("over"):
                stop_reason = "game_over"
                await bridge.push_frame()
                break
            if max_keys > 0 and k >= max_keys:
                stop_reason = "max_keys"
                break
            if agent.stats["turns"] >= 1 and not agent._busy:
                stop_reason = f"error:{agent.stats['last_error']}" if agent.stats["last_error"] else "agent_stopped"
                break
            await asyncio.sleep(0.25)

        elapsed_s = round(time.monotonic() - t_start, 2)
        final_st = await env.eval_js("window.__gameState()") or {}
        if screenshot_path:
            await env.save_screenshot(screenshot_path)
    finally:
        try:
            await agent.close()
        finally:
            await env.close()

    video_info: dict[str, Any] = {}
    if record_video and bridge.recorded_frames:
        video_info = _encode_realtime_mp4(bridge.recorded_frames, pcm16, Path(record_video))

    ttfts = agent.stats["ttfts_ms"]
    total_keys = int(final_st.get("moves", len(bridge.dispatched_keys)))
    valid_keys = int(final_st.get("valid_moves", 0))
    result = {
        "environment": "chrome_simulation",
        "audio_source": "synthetic",
        "provider": provider,
        "model": adapter.model,
        "platform": sys.platform,
        "uncapped": (max_seconds <= 0 and max_keys <= 0),
        "elapsed_s": elapsed_s,
        "key_presses": total_keys,
        "valid_moves": valid_keys,
        "invalid_moves": max(0, total_keys - valid_keys),
        "valid_rate": round(valid_keys / max(1, total_keys), 4),
        "keys_per_sec": round(total_keys / max(0.1, elapsed_s), 2),
        "ms_per_key": round((elapsed_s * 1000.0) / max(1, total_keys), 1),
        "score": int(final_st.get("score", 0)),
        "max_tile": int(final_st.get("max_tile", 0)),
        "won_2048": bool(final_st.get("won", False)),
        "game_over": bool(final_st.get("over", False)),
        "median_ttft_ms": round(statistics.median(ttfts), 1) if ttfts else 0.0,
        "steps": agent.stats["steps"],
        "ws_rollovers": agent.stats.get("ws_rollovers", 0),
        "ws_pruned_items": int(getattr(adapter, "_ws_pruned_items", 0)),
        "stop_reason": stop_reason,
        "last_error": agent.stats.get("last_error", ""),
        "checkpoints": checkpoints,
        "screenshot": str(screenshot_path) if screenshot_path else "",
        "video": video_info,
        "flywheel_dir": str(flywheel_dir) if flywheel_dir else "",
    }
    print(
        f"\n=== 2048 RESULT ({provider} / {adapter.model} on {sys.platform}, uncapped={result['uncapped']}) ===\n"
        f"  用时={result['elapsed_s']}s | 按键数={result['key_presses']} (有效={result['valid_moves']}, 无效={result['invalid_moves']}, 有效率={result['valid_rate'] * 100:.1f}%) | "
        f"分数={result['score']} | 最大方块={result['max_tile']} | 达成2048={result['won_2048']} | "
        f"GameOver={result['game_over']} | stop={stop_reason} | 速度={result['keys_per_sec']} keys/s ({result['ms_per_key']} ms/key) | "
        f"med_ttft={result['median_ttft_ms']}ms | ws_pruned={result['ws_pruned_items']} rollovers={result['ws_rollovers']}"
    )
    if video_info:
        print(f"  全程录像={video_info}", flush=True)
    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


async def run_2048_cli(args) -> int:
    if args.max_keys < 0 or args.max_seconds < 0 or not math.isfinite(args.max_seconds):
        print("--max-keys and --max-seconds must be finite and nonnegative (0 = unlimited).")
        return 1
    result = await run_2048_benchmark(
        provider=args.provider,
        max_seconds=float(args.max_seconds),
        max_keys=int(args.max_keys),
        out_path=args.out,
        screenshot_path=args.screenshot,
        record_video=args.record_video,
        flywheel_dir=args.flywheel_dir,
    )
    return 1 if not result or result["stop_reason"].startswith("error:") else 0
