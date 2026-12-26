"""Speed benchmark: from the end of speech to what the user sees.

    .venv/bin/python scripts/bench_speed.py                 # 30 runs per scenario, seed 1
    .venv/bin/python scripts/bench_speed.py --runs 5 --scenario search
    PYTHONPATH=/other/checkout/src .venv/bin/python scripts/bench_speed.py --label before

No microphone, no screen, no model, no network. Each run plays a spoken
request from tests/fixtures/voice-bench (committed WAVs made with macOS
`say`) through the brain's real wire: the
binary PCM path a client mic uses, then `input.audio.end`. The brain is the
real Hub, Session, Brain and safety gate in this process. The speech-to-text,
the planner (fake:scripted) and the decider (fake) are stand-ins with fixed,
seeded latencies, and the client is a simulated FixtureApp (a search
field, a Search button and a result label, rendered with PIL), so every number
is a property of StarDive's own pipeline under those stated latencies, not of
any model or Mac.

Clocks, all on the client, measured from the end of speech (the last voiced
20 ms frame of the WAV, on the simulated capture clock). PCM packets
are sent once their actual samples have elapsed. A premature release or
missing endpoint fails the trial without invoking the scripted recognizer:

  endpoint     the client said the utterance ended (input.audio.end)
  feedback     the first thing the overlay can show for this request: a
               status label, a pointer target, ink, a confirmation or a
               written answer
  pointer      the first feedback that shows where an action will land (a
               target the overlay can fly to, or ink)
  action       the client acknowledged the first command that acts
               (click, type, press, scroll, ...)
  answer       the first written answer (`say`)
  done         the task's final state reached the client

The end of speech is found with an energy endpoint (audio/vad.py, the
hands-free path) run over the same chunks the client sends. `--endpoint
release:MS` instead releases the talk keys MS after the end of speech, the
push-to-talk path.

Every random choice (simulated latency jitter, background noise) comes from
`--seed`, so two runs of the same command and brain print the same table up to
event-loop scheduling noise.

The click workload alternates the button and field across trials. Use at
least two runs to exercise both positions. Its script knows the target.
This measures a scripted pipeline, not a planner's visual accuracy. The raw
action clock always records the first acknowledgement. A click series with
a miss has no comparable action percentile, even if a later click worked.
"""

from __future__ import annotations

import argparse
import array
import asyncio
import json
import os
import platform
import random
import shutil
import struct
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "voice-bench"
RATE = 24000  # the wire's PCM rate
CHUNK_S = 0.04  # the Mac client's default chunk
HEADER = struct.Struct(">BdI")
ACTS = {"click", "double", "right", "type", "press", "scroll", "drag", "focus", "open", "hold", "release", "key"}
# The simulated FixtureApp, in frame pixels (x0 y0 x1 y1).
W, H = 872, 576
BANNER = (0, H - 96, W, H)  # --busy-screen: an animated banner, not in the accessibility table

# Frames handed to a model in this process (the planner, and the decider for
# risk, completion and stale-plan questions): what a cloud model would be
# sent. Counted where the fake model, the fake decider and Codex take their
# images (count_model_frames), so the brain itself is unchanged.
MODEL_FRAMES = {"planner": 0, "decider": 0}


def count_model_frames():
    """Count images at the model calls of this process; returns the undo."""
    from freefall.decide.fake import FakeDecider
    from freefall.providers.chatgpt import ChatGPTProvider
    from freefall.providers.fake import FakeProvider

    saved = [(FakeProvider, "stream", FakeProvider.stream), (ChatGPTProvider, "stream", ChatGPTProvider.stream)]
    saved.append((FakeDecider, "decide", FakeDecider.decide))
    for cls, _, orig in saved[:2]:

        def stream(self, messages, *, images=(), _orig=orig, **kw):
            MODEL_FRAMES["planner"] += len(images)
            return _orig(self, messages, images=images, **kw)

        cls.stream = stream
    orig_decide = FakeDecider.decide

    async def decide(self, questions, *, images=(), **kw):
        MODEL_FRAMES["decider"] += len(images)
        return await orig_decide(self, questions, images=images, **kw)

    FakeDecider.decide = decide

    def undo() -> None:
        for cls, name, orig in saved:
            setattr(cls, name, orig)

    return undo


FIELD = (40, 120, 652, 168)
BUTTON = (668, 120, 800, 168)
LEFT_BUTTON = (48, 120, 180, 168)
FIND_FIELD = (546, 40, 800, 88)


def pct(xs: list[float], q: float) -> float | None:
    """Linear-interpolated percentile, or None for no values."""
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


@dataclass(frozen=True)
class Scenario:
    name: str
    transcript: str  # what the stand-in speech-to-text returns
    script: str  # the scripted planner's replies (one turn per "---")
    expect: str  # how success is checked: "search", "answer", "scroll", "find", "click"


SCENARIOS = {
    s.name: s
    for s in (
        Scenario(
            "search",
            "Type Jev into the search field, then press the Search button.",
            'type #1 "Jev"\npress #2\n---\ndone "searched for Jev"\n',
            "search",
        ),
        Scenario(
            "answer",
            "What does the result label say?",
            'say "It says No search yet."\ndone "answered"\n',
            "answer",
        ),
        Scenario("scroll", "Scroll down.", 'done "nothing to do"\n', "scroll"),
        Scenario("find", "Open the find bar.", 'press cmd+f\n---\ndone "find bar open"\n', "find"),
        Scenario(
            "click",
            "Click the Search button.",
            'click {button}\n---\ndone "clicked Search"\n',
            "click",
        ),
    )
}


def _pixel_click(parts: list[str]) -> tuple[int, int, bool] | None:
    """Use the same integer coordinates and canonical option order for live and archived trials."""
    if len(parts) < 3 or parts[0].casefold() != "click":
        return None
    if not all(n.isascii() and n.isdecimal() for n in parts[1:3]):
        return None
    try:
        x, y = map(int, parts[1:3])
    except ValueError:
        return None
    options = [option.casefold() for option in parts[3:]]
    return x, y, options in ([], ["left"], ["x1"], ["left", "x1"])


class BenchFixture:
    """A simulated FixtureApp: a search field, a Search button and a result
    label rendered with PIL, its accessibility table, a find bar and a
    scroll offset. Commands change its state like the real app would."""

    def __init__(self, *, button_left: bool = False):
        self.field = (196, 120, 808, 168) if button_left else FIELD
        self.button = LEFT_BUTTON if button_left else BUTTON
        self.clicked_search = False
        self.query = ""
        self.result = "No search yet"
        self.focused = False
        self.find_open = False
        self.scrolled = 0
        self.busy = False  # --busy-screen
        self.tick = 0

    def render(self) -> bytes:
        im = Image.new("RGB", (W, H), (236, 236, 236))
        d = ImageDraw.Draw(im)
        d.text((40, 60), "Fixture", fill=(0, 0, 0))

        # PIL includes the last pixel, while the accessibility boxes exclude it.
        def pixels(box):
            x, y, right, bottom = box
            return x, y, right - 1, bottom - 1

        d.rectangle(
            pixels(self.field),
            fill=(255, 255, 255),
            outline=(60, 120, 255) if self.focused else (180, 180, 180),
            width=2,
        )
        d.text(
            (self.field[0] + 8, self.field[1] + 16),
            self.query or "Search",
            fill=(0, 0, 0) if self.query else (150, 150, 150),
        )
        d.rectangle(pixels(self.button), fill=(60, 120, 255))
        d.text((self.button[0] + 40, self.button[1] + 16), "Search", fill=(255, 255, 255))
        d.text((40, 220), self.result, fill=(0, 0, 0))
        if self.find_open:
            d.rectangle(pixels(FIND_FIELD), fill="white", outline=(60, 120, 255), width=2)
            d.text((FIND_FIELD[0] + 8, FIND_FIELD[1] + 16), "Find", fill=(80, 80, 80))
        if self.scrolled:  # the page moved: the brain checks a scroll on the next frame
            d.text((40, 260), f"Scrolled {self.scrolled}", fill=(0, 0, 0))
        if self.busy:  # a live banner (a video, a ticker): pixels change, the accessibility table does not
            d.rectangle(BANNER, fill=(30, 30, 40))
            d.rectangle((0, BANNER[1], (self.tick * 53) % W, BANNER[1] + 12), fill=(255, 170, 0))
            d.text((24, BANNER[1] + 40), f"LIVE {self.tick}", fill=(255, 255, 255))
        buf = BytesIO()
        im.save(buf, "JPEG", quality=70)
        return buf.getvalue()

    def elements(self) -> list[dict]:
        """What the client's AX read returns for this fixture (ax.elements)."""

        def box(r):
            return dict(x=r[0], y=r[1], w=r[2] - r[0], h=r[3] - r[1])

        elements = [
            dict(
                n=1,
                role="AXTextField",
                placeholder="Search",
                id="search-field",
                **({"value": self.query} if self.query else {}),
                **box(self.field),
            ),
            dict(n=2, role="AXButton", title="Search", id="search-button", **box(self.button)),
            dict(n=3, role="AXStaticText", value=self.result, id="result-label", **box((40, 220, 400, 236))),
        ]
        if self.find_open:
            elements.append(dict(n=4, role="AXTextField", placeholder="Find", id="find-field", **box(FIND_FIELD)))
        return elements

    def search(self) -> None:
        self.result = f"Results for {self.query}" if self.query else "Type something first"

    def apply(self, line: str) -> bool:
        """Run one command line; True when the picture changed."""
        parts = line.split()
        if not parts:
            return False
        if parts[0] == "press" and len(parts) > 1 and parts[1] in ("cmd+f", "ctrl+f"):
            changed = not self.find_open
            self.find_open = True
            return changed
        if parts[0] == "scroll":
            self.scrolled += 1
            return True
        before = (self.query, self.result, self.focused)
        if len(parts) > 1 and parts[1].startswith("#"):  # element command: press #N, type #N "...", focus #N
            n = int(parts[1][1:])
            if parts[0] in ("press", "focus", "type") and n == 1:
                self.focused = True
            if parts[0] == "type" and n == 1:
                self.query += line.split(" ", 2)[2].strip().strip('"')
            if parts[0] == "press" and n == 2:
                self.focused = False
                self.search()
        elif (click := _pixel_click(parts)) is not None:
            x, y, single_left = click
            inside = lambda r: r[0] <= x < r[2] and r[1] <= y < r[3]  # noqa: E731
            self.focused = inside(self.field)
            if inside(self.button) and single_left:
                self.clicked_search = True
                self.search()
        elif parts[0] == "type" and self.focused:
            self.query += line.split(" ", 1)[1].strip().strip('"')
        elif parts[0] == "press" and parts[1] == "return" and self.focused:
            self.search()
        return (self.query, self.result, self.focused) != before


class BenchSTT:
    """Stand-in speech-to-text: the scenario's transcript after a fixed delay."""

    name = "bench"

    def __init__(self, text: str, delay_s: float):
        self.text, self.delay_s = text, delay_s

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        await asyncio.sleep(self.delay_s)
        return self.text


def load_pcm(name: str) -> bytes:
    from freefall.audio import read_wav
    from freefall.audio.sources import resample

    pcm, rate = read_wav(FIX / f"{name}.wav")
    return resample(pcm, rate, RATE)


def last_voiced_s(pcm: bytes, rate: int = RATE, threshold_db: float = -40.0) -> float:
    """End of the last voiced 20 ms frame (bench_live's definition of speech end)."""
    from freefall.audio.vad import rms_dbfs

    step = rate // 50 * 2
    end = 0.0
    for i in range(0, len(pcm), step):
        if rms_dbfs(pcm[i : i + step]) > threshold_db:
            end = min(len(pcm), i + step) / 2 / rate
    return end


def noise(n_samples: int, rng: random.Random, level: int = 30) -> bytes:
    """Quiet room noise (about -60 dBFS), seeded."""
    return array.array("h", (int(rng.gauss(0, level)) for _ in range(n_samples))).tobytes()


def mix_noise(pcm: bytes, rng: random.Random) -> bytes:
    a = array.array("h")
    a.frombytes(pcm)
    n = array.array("h")
    n.frombytes(noise(len(a), rng))
    return array.array("h", (max(-32768, min(32767, x + y)) for x, y in zip(a, n, strict=True))).tobytes()


def release_samples(spec: str) -> int | None:
    if spec == "vad":
        return None
    if not spec.startswith("release:"):
        raise ValueError("expected a release offset")
    return round(float(spec.split(":", 1)[1]) * RATE / 1000)


def make_endpointer(spec: str):
    """A callable fed each sent chunk; True once the utterance has ended."""
    if spec.startswith("release:"):
        return None
    from freefall.audio.vad import EnergyVAD

    vad = EnergyVAD(rate=RATE)
    return lambda chunk: any(e.kind == "end" for e in vad.feed(chunk))


def fan(n_samples: int, rng: random.Random, level: float = 600.0) -> bytes:
    """Steady low-passed noise, about -35 dBFS: a fan or hum close to the mic."""
    out = array.array("h")
    lp = 0.0
    for _ in range(n_samples):
        lp = 0.9 * lp + 0.1 * rng.gauss(0, 1)
        out.append(max(-32768, min(32767, int(lp * level * 4.4))))
    return out.tobytes()


def replay_cases() -> dict[str, tuple[bytes, bytes]]:
    """name -> (what the mic hears, the speech alone): every bench request,
    plus "Scroll down" followed by a fan and by a cough."""
    from freefall.audio import read_wav
    from freefall.audio.sources import resample

    cases = {p.stem: (load_pcm(p.stem),) * 2 for p in sorted(FIX.glob("*.wav"))}
    scroll = load_pcm("scroll")
    cough_pcm, cough_rate = read_wav(ROOT / "tests" / "fixtures" / "voice" / "cough.wav")
    gap = b"\0\0" * int(RATE * 0.3)
    cases["scroll+cough"] = (scroll + gap + resample(cough_pcm, cough_rate, RATE), scroll)
    cases["scroll+fan"] = (scroll, scroll)  # the fan is added per run, after the speech
    return cases


def replay(args) -> dict:
    """End of speech only: feed each case through audio/vad.py's EnergyVAD in
    40 ms chunks (no realtime, no brain) with seeded room noise and a 3 s tail.
    Records when it ended relative to the last voiced sample of the speech, and
    whether it ended before that (a cut-off: the rest of the request is lost)."""
    from freefall.audio.vad import EnergyVAD

    rng = random.Random(args.seed)
    step = int(RATE * CHUNK_S) * 2
    out: dict = {}
    for name, (heard, speech) in replay_cases().items():
        speech_end = last_voiced_s(speech)
        runs = []
        for _ in range(args.runs):
            pcm = mix_noise(heard, rng)
            tail_n = RATE * 3
            tail = fan(tail_n, rng) if name == "scroll+fan" else noise(tail_n, rng)
            pcm += tail
            vad = EnergyVAD(rate=RATE)
            end_s = None
            for i in range(0, len(pcm), step):
                if any(e.kind == "end" for e in vad.feed(pcm[i : i + step])):
                    end_s = min(len(pcm), i + step) / 2 / RATE
                    break
            runs.append(
                {
                    "endpoint_ms": None if end_s is None else round((end_s - speech_end) * 1000),
                    "cut_off": end_s is not None and end_s < speech_end,
                    "no_end": end_s is None,
                }
            )
        out[name] = runs
    return out


def replay_table(results: dict) -> str:
    rows = [
        "| audio | endpoint p50 / p95 | cut off early | no end within 3 s |",
        "|---|---:|---:|---:|",
    ]
    for name, runs in results.items():
        xs = [r["endpoint_ms"] for r in runs if r["endpoint_ms"] is not None and not r["cut_off"]]
        m, p = pct(xs, 0.5), pct(xs, 0.95)
        cell = "-" if m is None else f"{m:.0f} / {p:.0f}"
        cut = sum(r["cut_off"] for r in runs)
        never = sum(r["no_end"] for r in runs)
        rows.append(f"| {name} | {cell} | {cut}/{len(runs)} | {never}/{len(runs)} |")
    return "\n".join(rows)


def make_codex_stub(folder: Path) -> tuple[Path, Path]:
    """A `codex` executable that is tests/codex_stub.py (no model, no network),
    and the settings file it loads. StarDive gives Codex a trimmed
    environment, so the settings travel in that file. BENCH_CODEX_START_MS
    delays `app-server` before it answers: a cold start of that length."""
    folder.mkdir(parents=True, exist_ok=True)
    settings = folder / "settings.json"
    settings.write_text("{}")
    exe = folder / "codex"
    exe.write_text(
        f"#!{sys.executable}\nimport json, os, runpy, sys, time\n"
        f"os.environ.update(json.load(open({str(settings)!r}, encoding='utf-8')))\n"
        "if sys.argv[1:2] == ['app-server']:\n"
        "    time.sleep(float(os.environ.get('BENCH_CODEX_START_MS') or 0) / 1000)\n"
        f"runpy.run_path({str(ROOT / 'tests' / 'codex_stub.py')!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    exe.chmod(0o755)
    return exe, settings


async def one_run(
    port: int, sc: Scenario, pcm: bytes, speech_end_s: float, args, rng: random.Random, fx: BenchFixture
) -> dict:
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    from freefall.commands import VERB_ALIASES

    fx.busy = args.busy_screen
    t0 = time.monotonic()
    seq = 0
    marks: dict[str, float] = {}
    said: list[str] = []
    acted: list[str] = []
    attempts = 0
    final: dict = {}
    done = asyncio.Event()

    def mark(key: str) -> None:
        marks.setdefault(key, time.monotonic())

    async with connect(f"ws://127.0.0.1:{port}/v1/session", max_size=8 << 20, proxy=None) as ws:

        async def event(kind, **data):
            await ws.send(
                json.dumps(dict(type=kind, id=uuid.uuid4().hex, session="", ts=time.monotonic() - t0, data=data))
            )

        last_table: list = [None, None]

        async def send_table(frame_seq, snapshot):
            await asyncio.sleep(args.ax_ms / 1000)
            els = fx.elements() if snapshot is None else snapshot
            if els == last_table[1]:
                await event("ax.elements", table=last_table[0], frame_seq=frame_seq, frame=[W, H], unchanged=True)
                return
            last_table[:] = [f"e{frame_seq}", els]
            await event("ax.elements", table=last_table[0], frame_seq=frame_seq, frame=[W, H], elements=els)

        async def frame(changed):
            nonlocal seq
            seq += 1
            frame_seq = seq
            # Pair Find's delayed AX reply with the pixels captured for this frame.
            snapshot = fx.elements() if sc.expect == "find" else None
            await ws.send(HEADER.pack(1, time.monotonic() - t0, frame_seq) + fx.render())
            if snapshot and not done.is_set() and any(el.get("id") == "find-field" for el in snapshot):
                mark("find_painted")
            await event(
                "media.frame.meta", seq=frame_seq, width=W, height=H, display=1, scale=2.0, changed_rect=changed
            )
            spawn(send_table(frame_seq, snapshot))

        background: set[asyncio.Task] = set()

        def spawn(coro) -> None:
            async def quiet():
                try:
                    await coro
                except ConnectionClosed:
                    pass  # the run ended while this frame or table was on its way

            task = asyncio.create_task(quiet())
            background.add(task)
            task.add_done_callback(background.discard)

        async def heartbeat():
            while True:
                await asyncio.sleep(1.0)
                await frame([])

        async def banner():
            """--busy-screen: the banner moves every --busy-ms, a large changed area."""
            while True:
                await asyncio.sleep(args.busy_ms / 1000)
                fx.tick += 1
                await frame([BANNER[0], BANNER[1], BANNER[2] - BANNER[0], BANNER[3] - BANNER[1]])

        async def later_frame(deferred: str | None):
            if deferred is None:
                await asyncio.sleep(args.render_ms / 1000)
            else:
                # Neither a heartbeat nor the moving banner may reveal Find before paint.
                deadline = time.monotonic() + args.render_ms / 1000
                while (remaining := deadline - time.monotonic()) > 0:
                    await asyncio.sleep(remaining)
                if not fx.apply(deferred):
                    return
            await frame([0, 0, W, H // 2])

        async def speak():
            """Stream the request in real time, then end it like the client would."""
            await asyncio.sleep(0.3)
            step = int(RATE * CHUNK_S) * 2
            endpoint = make_endpointer(args.endpoint)
            speech_samples = round(speech_end_s * RATE)
            offset = release_samples(args.endpoint)
            stop_at = None if offset is None else speech_samples + offset
            start = time.monotonic()
            marks["speech_end"] = start + speech_end_s
            sent = packet = 0
            tail = noise(step // 2, rng)
            while stop_at is None or sent < stop_at:
                chunk = pcm[2 * sent : 2 * sent + step] or tail
                if stop_at is not None:
                    chunk = chunk[: 2 * (stop_at - sent)]
                # A short final packet represents only its actual PCM16 samples.
                sent += len(chunk) // 2
                packet += 1
                deadline = start + sent / RATE
                # A timer may wake one clock tick early. Check the same deadline again.
                while (remaining := deadline - time.monotonic()) > 0:
                    await asyncio.sleep(remaining)
                await ws.send(HEADER.pack(2, time.monotonic() - t0, packet) + chunk)
                if endpoint is not None:
                    if endpoint(chunk):
                        break
                    if sent >= len(pcm) // 2 + 5 * RATE:
                        final["state"] = "no_endpoint"
                        break
            if sent < speech_samples:
                final["state"] = "cut_off"
            if final.get("state") in ("cut_off", "no_endpoint"):
                # The fixed STT would otherwise supply even the words never sent.
                await event("input.audio.end", discard=True)
                await ws.close()
                return
            mark("endpoint")
            await event("input.audio.end")

        await event(
            "session.create",
            client="bench-speed",
            displays=[],
            modes=["drive", "background"],
            mode="background",
            input_backend="sim",
            target_app="FixtureSim",
        )
        await frame([0, 0, W, H])
        hb = asyncio.create_task(heartbeat())
        busy = asyncio.create_task(banner()) if args.busy_screen else None
        talker = None
        try:
            async with asyncio.timeout(args.timeout):
                async for raw in ws:
                    if isinstance(raw, bytes):
                        continue  # spoken replies (off by default) are not a written answer
                    msg = json.loads(raw)
                    kind, data = msg["type"], msg["data"]
                    if kind == "session.created":
                        talker = asyncio.create_task(speak())
                        continue
                    if "endpoint" not in marks:
                        continue  # nothing before the request counts as feedback for it
                    if kind == "computer.label.updated" and data.get("label") not in ("Listening", "Paused"):
                        mark("feedback")
                    elif kind in ("ink.draw", "confirm.request"):
                        mark("feedback")
                        if kind == "ink.draw":
                            mark("pointer")
                    elif kind == "computer.safety.started":
                        if data.get("target"):
                            mark("feedback")
                            mark("pointer")
                    elif kind == "say":
                        mark("feedback")
                        mark("answer")
                        said.append(data.get("text", ""))
                    elif kind == "computer.commands":
                        mark("feedback")
                        if any(c.get("target") for c in data["cmds"]):
                            mark("pointer")
                        for c in data["cmds"]:
                            await asyncio.sleep(args.exec_ms / 1000)
                            verb = c["line"].split()[0].casefold()
                            verb = VERB_ALIASES.get(verb, verb)
                            if verb in ACTS:
                                attempts += 1
                            deferred = c["line"] if sc.expect == "find" and verb == "press" else None
                            if verb == "open":
                                # The simulated Mac has no app or folder by any name, as
                                # the real client answers for one it cannot find.
                                result = dict(cmd_id=c["cmd_id"], ok=False, error="open_not_found")
                                changed = False
                            else:
                                result = dict(cmd_id=c["cmd_id"], ok=True, at=time.monotonic() - t0)
                                changed = deferred is not None or fx.apply(c["line"])
                            await event("computer.command.results", results=[result])
                            if verb in ACTS and result["ok"]:
                                mark("action")
                                acted.append(c["line"])
                            if changed:
                                spawn(later_frame(deferred))
                    if kind == "confirm.request":
                        await event("confirm.reply", confirm_id=data["confirm_id"], approved=True)
                    elif kind == "task.updated" and data.get("state") in ("done", "stopped"):
                        if data.get("title") == sc.transcript:
                            final.update(data)
                            mark("done")
                            done.set()
                            break
                    elif kind == "error" and data.get("code") in ("audio", "audio_busy", "audio_empty"):
                        final.update(state="error", note=data.get("message"))
                        break
        except TimeoutError:
            final.setdefault("state", "timeout")
        finally:
            for task in [hb, busy, talker, *background]:
                if task:
                    task.cancel()

    ok = (
        final.get("state") == "done"
        and {
            "search": fx.result == "Results for Jev",
            "answer": any("No search yet" in s for s in said),
            "scroll": fx.scrolled > 0,
            "find": "find_painted" in marks,
            "click": attempts == len(acted) == 1 and fx.clicked_search and fx.result == "Type something first",
        }[sc.expect]
    )
    end = marks.get("speech_end")

    def since(key):
        return None if end is None or key not in marks else round((marks[key] - end) * 1000)

    return {
        "ok": bool(ok),
        "state": final.get("state"),
        "endpoint_ms": since("endpoint"),
        "feedback_ms": since("feedback"),
        "pointer_ms": since("pointer"),
        "action_ms": since("action"),
        "answer_ms": since("answer"),
        "done_ms": since("done"),
        "acted": acted,
    }


async def _run_all(args) -> dict:
    from freefall.config import load_config
    from freefall.server import Hub
    from freefall.server import session as session_mod
    from websockets.asyncio.server import serve

    for k in [k for k in os.environ if k.endswith("_API_KEY")]:
        del os.environ[k]  # nothing in this process can call a model
    scratch = Path(args.scratch).resolve()  # absolute: StarDive trusts only an absolute Codex path
    runs_dir = scratch / f"speed-{args.label}"
    shutil.rmtree(runs_dir, ignore_errors=True)
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        from freefall.server import dispatch

        dispatch.SCRIPTED_VENDORS.clear()  # this process drives only the simulated fixture
    except (ImportError, AttributeError):
        pass
    rng = random.Random(args.seed)
    stt_holder: dict = {}
    session_mod.make_stt = lambda spec, cfg: stt_holder["stt"]  # the stand-in, for this process only
    overrides = {"provider": "fake:scripted", "decider": "fake", "runs_dir": str(runs_dir), "stt": "fake:"}
    codex_settings = None
    if args.planner == "codex-stub":
        exe, codex_settings = make_codex_stub(scratch / "codex-stub")
        overrides.update(provider="chatgpt:", codex_bin=str(exe), data_dir=str(scratch / "codex-stub" / "data"))
    cfg = load_config(None, overrides)
    cfg.log_sessions = True
    hub = Hub(cfg)
    names = [args.scenario] if args.scenario != "all" else list(SCENARIOS)
    out: dict = {}
    async with serve(hub.websocket, "127.0.0.1", args.port, max_size=8 << 20, origins=[None]):
        for name in names:
            sc = SCENARIOS[name]
            pcm_clean = load_pcm(name)
            speech_end_s = last_voiced_s(pcm_clean)
            script = scratch / f"speed-script-{args.label}-{name}.txt"
            runs = []
            for i in range(1, args.runs + 1):
                fx = BenchFixture(button_left=sc.expect == "click" and (i + args.seed) % 2 == 1)
                if i == 1 or sc.expect == "click":
                    x, y, right, bottom = fx.button
                    lines = sc.script.replace("{button}", f"{(x + right) // 2} {(y + bottom) // 2}")
                    script.write_text(lines)
                    if codex_settings is not None:
                        turns = [[ln for ln in t.splitlines() if ln.strip()] for t in lines.split("---")]
                        codex_settings.write_text(
                            json.dumps(
                                {
                                    "CODEX_STUB_LINES": json.dumps(turns),
                                    "BENCH_CODEX_START_MS": str(args.codex_start_ms),
                                }
                            )
                        )
                jitter = lambda: rng.uniform(1 - args.jitter, 1 + args.jitter)  # noqa: E731
                stt_holder["stt"] = BenchSTT(sc.transcript, args.stt_ms * jitter() / 1000)
                os.environ.update(
                    FREEFALL_FAKE_SCRIPT_FILE=str(script),
                    FREEFALL_FAKE_TTFT_MS=str(args.ttft_ms * jitter()),
                    FREEFALL_FAKE_CHUNK_MS="10",
                    FREEFALL_FAKE_DECIDE_MS=str(args.decide_ms),
                    FREEFALL_FAKE_ANSWERS=json.dumps({"step_done": 0.95, "risk": 0, "needs_replan": 0.05}),
                )
                pcm = mix_noise(pcm_clean, rng)
                before = set(runs_dir.glob("*.jsonl")) if runs_dir.exists() else set()
                MODEL_FRAMES.update(planner=0, decider=0)
                r = await one_run(args.port, sc, pcm, speech_end_s, args, rng, fx)
                await asyncio.sleep(0.2)  # let the session close its log
                r["planner_frames"], r["decider_frames"] = MODEL_FRAMES["planner"], MODEL_FRAMES["decider"]
                r["model_frames"] = r["planner_frames"] + r["decider_frames"]
                if codex_settings is not None:
                    from freefall.providers import chatgpt

                    await chatgpt.close_all()  # every run starts like a fresh app launch
                events = []
                for p in sorted(set(runs_dir.glob("*.jsonl")) - before):
                    events += [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
                # A rejected command never crosses the wire. A later correction
                # cannot turn it into a clean first click.
                if sc.expect == "click" and any(e.get("type") == "rejected" for e in events):
                    r["ok"] = False
                r["planner_turns"] = sum(1 for e in events if e.get("type") == "turn_done")
                r["replans_skipped"] = sum(1 for e in events if e.get("type") == "replan_skipped")
                r["run"] = i
                runs.append(r)
                print(
                    f"{name} {i}: {'ok' if r['ok'] else 'FAIL'} state={r['state']} endpoint={r['endpoint_ms']} "
                    f"feedback={r['feedback_ms']} action={r['action_ms']} answer={r['answer_ms']} "
                    f"done={r['done_ms']} turns={r['planner_turns']} frames={r['model_frames']}",
                    flush=True,
                )
            out[name] = runs
    return out


async def main_async(args) -> dict:
    undo = count_model_frames()
    try:
        return await _run_all(args)
    finally:
        undo()  # tests run in the same process: leave the classes as they were


COLUMNS = (
    ("endpoint", "endpoint_ms"),
    ("feedback", "feedback_ms"),
    ("pointer", "pointer_ms"),
    ("action", "action_ms"),
    ("answer", "answer_ms"),
    ("done", "done_ms"),
)


def click_positions(runs: list[dict]) -> set:
    """Recover distinct valid placements from the recorded pixel commands."""
    positions = set()
    for run in runs:
        acted = run.get("acted")
        if not isinstance(acted, list) or len(acted) != 1 or not isinstance(acted[0], str):
            return set()
        click = _pixel_click(acted[0].split())
        if click is None:
            return set()
        x, y, single_left = click
        if not single_left:
            return set()
        box = next((b for b in (BUTTON, LEFT_BUTTON) if b[0] <= x < b[2] and b[1] <= y < b[3]), None)
        if box is None:
            return set()
        positions.add(box)
    return positions


def comparable(name: str, key: str, runs: list[dict]) -> bool:
    """One fixed coordinate can look fast on one half of a moved-target pair."""
    if name != "click" or key != "action_ms":
        return True
    if len(runs) < 2 or not all(r.get("ok") is True and r.get(key) is not None for r in runs):
        return False
    # Keep support for old table inputs without command logs, but never
    # infer a second placement from duplicate or partially recorded acts.
    return not any("acted" in r for r in runs) or len(click_positions(runs)) == 2


def table(results: dict) -> str:
    """p50 / p95 in ms from the end of speech; '-' where the scenario has no such event."""
    head = (
        "| scenario | "
        + " | ".join(f"{c} p50 / p95" for c, _ in COLUMNS)
        + " | planner calls | frames to model | success |"
    )
    rows = [head, "|---|" + "---:|" * (len(COLUMNS) + 3)]
    for name, runs in results.items():
        cells = []
        for _, key in COLUMNS:
            xs = [r[key] for r in runs if r[key] is not None] if comparable(name, key, runs) else []
            m, p = pct(xs, 0.5), pct(xs, 0.95)
            cells.append("-" if m is None else f"{m:.0f} / {p:.0f}")
        turns = sum(r["planner_turns"] for r in runs) / max(1, len(runs))
        # Runs recorded before frames were counted show "-", not 0.
        counted = [r["model_frames"] for r in runs if "model_frames" in r]
        frames = "-" if not counted else f"{sum(counted) / len(counted):.1f}"
        ok = sum(1 for r in runs if r["ok"])
        rows.append(f"| {name} | " + " | ".join(cells) + f" | {turns:.1f} | {frames} | {ok}/{len(runs)} |")
    return "\n".join(rows)


def machine() -> str:
    chip = ""
    if sys.platform == "darwin":
        try:
            chip = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=5
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            chip = ""
    return f"{chip or platform.processor() or platform.machine()}, {platform.system()} {platform.release()}, Python {platform.python_version()}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--runs", type=int, default=30)
    ap.add_argument("--scenario", choices=["all", *SCENARIOS], default="all")
    ap.add_argument("--label", default="speed")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--port", type=int, default=8793)
    ap.add_argument("--endpoint", default="vad", help="vad (energy endpoint) or release:MS (push to talk)")
    ap.add_argument("--stt-ms", type=float, default=300, help="simulated speech-to-text time for one request")
    ap.add_argument("--ttft-ms", type=float, default=1200, help="simulated model time to first token")
    ap.add_argument("--decide-ms", type=float, default=400, help="simulated decision latency")
    ap.add_argument("--jitter", type=float, default=0.15, help="+/- fraction applied to the stt and ttft times")
    ap.add_argument("--exec-ms", type=float, default=20, help="simulated client execution per command")
    ap.add_argument("--render-ms", type=float, default=150, help="simulated app reaction + capture delay")
    ap.add_argument("--ax-ms", type=float, default=100, help="simulated AX table read after each frame")
    ap.add_argument("--timeout", type=float, default=30)
    ap.add_argument(
        "--busy-screen",
        action="store_true",
        help="an animated banner changes a large part of the screen every --busy-ms; it is not in the AX table",
    )
    ap.add_argument("--busy-ms", type=float, default=250, help="banner frame interval with --busy-screen")
    ap.add_argument("--scratch", default=str(ROOT / ".scratch" / "perf"))
    ap.add_argument(
        "--planner",
        choices=["fake", "codex-stub"],
        default="fake",
        help="fake: fake:scripted with --ttft-ms; codex-stub: the chatgpt: provider on tests/codex_stub.py, "
        "a fresh app-server every run that takes --codex-start-ms to start",
    )
    ap.add_argument("--codex-start-ms", type=float, default=1500, help="injected app-server start-up (codex-stub)")
    ap.add_argument(
        "--replay",
        action="store_true",
        help="end of speech only: replay every fixture (plus a fan and a cough) through the energy endpoint",
    )
    args = ap.parse_args()
    try:
        release_samples(args.endpoint)
    except (ValueError, OverflowError):
        ap.error("--endpoint is vad or release:MS with a finite millisecond offset")
    import freefall

    print(f"brain from {Path(freefall.__file__).parent}")
    Path(args.scratch).mkdir(parents=True, exist_ok=True)
    saved = {k: v for k, v in vars(args).items() if k != "scratch"}  # no local paths in shared results
    if args.replay:
        results = replay(args)
        out = Path(args.scratch) / f"endpoint-result-{args.label}.json"
        out.write_text(
            json.dumps(
                {"args": saved, "machine": machine(), "date": time.strftime("%Y-%m-%d"), "results": results}, indent=1
            )
        )
        print(
            f"\n{args.label}: end-of-speech replay, {args.runs} runs per audio, seed {args.seed}\n"
            f"machine: {machine()}\ndate: {time.strftime('%Y-%m-%d')}\nms from the last voiced 20 ms of the speech"
        )
        print(replay_table(results))
        return 0
    # bench_compare includes this in its conditions, keeping old clocks separate.
    saved["audio_clock"] = "pcm-end-v2"
    if args.scenario in ("all", "find"):
        saved["find_fixture"] = "painted-v1"
    results = asyncio.run(main_async(args))
    summary = (
        f"{args.label}: {args.runs} runs per scenario, seed {args.seed}, endpoint {args.endpoint}, "
        + (
            f"planner codex-stub (app-server start {args.codex_start_ms:.0f} ms, fresh each run), "
            if args.planner == "codex-stub"
            else f"ttft {args.ttft_ms:.0f} ms, "
        )
        + f"stt {args.stt_ms:.0f} ms, decision {args.decide_ms:.0f} ms, "
        + (f"busy screen every {args.busy_ms:.0f} ms, " if args.busy_screen else "")
        + f"jitter {args.jitter:.2f}\nmachine: {machine()}\ndate: {time.strftime('%Y-%m-%d')}\n"
        "ms from the end of speech (pcm-end-v2)"
    )
    out = Path(args.scratch) / f"speed-result-{args.label}.json"
    out.write_text(
        json.dumps(
            {"args": saved, "machine": machine(), "date": time.strftime("%Y-%m-%d"), "results": results}, indent=1
        )
    )
    print("\n" + summary)
    print(table(results))
    if "click" in results:
        print(
            "Click uses scripted targets. Action percentiles require at least two trials "
            "covering both placements and a clean click on every trial."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
