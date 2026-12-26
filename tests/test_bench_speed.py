"""scripts/bench_speed.py (make bench-speed): the end-of-speech timing trace
runs offline and reports what it measured. Exported with the public tree."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import socket
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from coarse_clock import as_windows_clock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bench_speed.py"
pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="needs scripts/bench_speed.py")


@pytest.fixture(scope="module")
def bench():
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("bench_speed", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_speed"] = mod  # its dataclasses look themselves up there
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("bench_speed", None)
    sys.path.remove(str(SCRIPT.parent))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def args(tmp_path, **kw):
    base = dict(
        runs=1,
        scenario="all",
        label="t",
        seed=1,
        port=free_port(),
        endpoint="vad",
        stt_ms=10,
        ttft_ms=50,
        decide_ms=10,
        jitter=0.1,
        exec_ms=5,
        render_ms=20,
        ax_ms=10,
        timeout=20,
        scratch=str(tmp_path),
        planner="fake",
        codex_start_ms=0,
        busy_screen=False,
        busy_ms=250,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_every_scenario_has_its_fixture_and_speech_ends_inside_it(bench):
    for name in bench.SCENARIOS:
        pcm = bench.load_pcm(name)
        end = bench.last_voiced_s(pcm)
        assert 0.3 < end <= len(pcm) / 2 / bench.RATE, name


def test_silence_has_no_speech_end(bench):
    assert bench.last_voiced_s(b"\0\0" * bench.RATE) == 0.0


def test_replay_covers_every_fixture_a_fan_and_a_cough(bench, tmp_path):
    results = bench.replay(args(tmp_path, runs=2))
    assert {"pause", "trailing", "scroll+fan", "scroll+cough", *bench.SCENARIOS} <= set(results)
    for name, runs in results.items():
        assert len(runs) == 2
        for r in runs:
            assert r["no_end"] == (r["endpoint_ms"] is None), name
            if not r["no_end"] and not r["cut_off"]:
                assert r["endpoint_ms"] > 0, name
    table = bench.replay_table(results).splitlines()
    assert table[0].startswith("| audio |") and len(table) == 2 + len(results)


@pytest.mark.parametrize(
    "endpoint,segments,expected_ms,state",
    [
        ("release:0", (1000,), 0, "done"),
        ("release:0", (980, 100), 0, "done"),
        ("release:14", (957,), 14, "done"),
        ("vad", (1000,), 520, "done"),
        ("release:-80", (1000,), None, "cut_off"),
        ("vad", (400, 640, 200), None, "cut_off"),
        ("vad", (40,), None, "no_endpoint"),
    ],
)
def test_speed_uses_pcm_deadlines_and_never_scores_incomplete_speech(
    bench, monkeypatch, endpoint, segments, expected_ms, state
):
    import json

    from websockets.asyncio import client

    clock = SimpleNamespace(now=0.0, early=True)
    packets, endings = [], []
    finished = asyncio.Event()
    sc = bench.SCENARIOS["answer"]
    pcm = b"".join((b"\x00\x10" if i % 2 == 0 else b"\0\0") * (24 * n) for i, n in enumerate(segments))

    async def sleep(delay):
        if delay == 1.0:  # the fixture heartbeat
            await asyncio.Future()
        if clock.early and 0 < delay <= bench.CHUNK_S + 1e-6:
            clock.early = False
            delay *= 0.5
        clock.now += delay

    class Wire:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def close(self):
            finished.set()

        async def send(self, raw):
            if isinstance(raw, bytes):
                kind, stamp, seq = bench.HEADER.unpack_from(raw)
                if kind == 2:
                    packets.append((stamp, seq, raw[bench.HEADER.size :]))
            elif (msg := json.loads(raw))["type"] == "input.audio.end":
                endings.append(msg["data"])
                finished.set()

        async def __aiter__(self):
            yield json.dumps({"type": "session.created", "data": {}})
            await finished.wait()
            if endings == [{}]:
                yield json.dumps({"type": "say", "data": {"text": "No search yet"}})
                yield json.dumps({"type": "task.updated", "data": {"title": sc.transcript, "state": "done"}})

    monkeypatch.setattr(client, "connect", lambda *a, **k: Wire())
    monkeypatch.setattr(bench, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(
        bench,
        "asyncio",
        SimpleNamespace(Event=asyncio.Event, timeout=asyncio.timeout, create_task=asyncio.create_task, sleep=sleep),
    )
    fx = bench.BenchFixture()
    monkeypatch.setattr(fx, "render", lambda: b"")
    options = SimpleNamespace(timeout=2, busy_screen=False, ax_ms=0, endpoint=endpoint)
    end = bench.last_voiced_s(pcm)
    result = asyncio.run(bench.one_run(0, sc, pcm, end, options, bench.random.Random(1), fx))
    assert result["ok"] is (state == "done") and result["state"] == state
    assert result["endpoint_ms"] == expected_ms
    assert endings == ([{}] if state == "done" else [{"discard": True}])
    sent = bytearray()
    for index, (stamp, seq, chunk) in enumerate(packets, 1):
        sent.extend(chunk)
        assert seq == index and stamp == pytest.approx(0.3 + len(sent) / 2 / bench.RATE)
    assert sent[: len(pcm)] == pcm[: len(sent)]
    if expected_ms is not None:
        assert len(sent) == round((end + expected_ms / 1000) * bench.RATE) * 2


@pytest.mark.parametrize("value", ["", "slow", "nan", "inf", "-inf"])
def test_invalid_release_is_rejected_before_starting_the_bench(bench, monkeypatch, tmp_path, value):
    monkeypatch.setattr(sys, "argv", ["bench_speed", "--endpoint", f"release:{value}", "--scratch", str(tmp_path)])

    async def unexpected(args):
        pytest.fail("An invalid endpoint started a timed run")

    monkeypatch.setattr(bench, "main_async", unexpected)
    with pytest.raises(SystemExit) as ex:
        bench.main()
    assert ex.value.code == 2


@pytest.mark.parametrize("key", ["cmd+f", "ctrl+f"])
def test_find_paints_a_new_field_without_renumbering_the_search_controls(bench, key):
    fx = bench.BenchFixture()
    before = fx.elements()
    assert fx.apply("press " + key)
    fields = fx.elements()
    assert fields[:-1] == before
    bar = fields[-1]
    assert (bar["n"], bar["role"], bar["placeholder"]) == (4, "AXTextField", "Find")
    with bench.Image.open(bench.BytesIO(fx.render())) as picture:
        assert min(picture.getpixel((bar["x"] + bar["w"] // 2, bar["y"] + bar["h"] // 2))) > 248
    assert not fx.apply("press " + key)


@pytest.mark.parametrize("busy", [False, True])
@pytest.mark.parametrize("finish", ["before", "after", "sending"])
def test_find_requires_a_painted_frame_sent_before_completion(bench, monkeypatch, busy, finish):
    import json

    from websockets.asyncio import client

    sc = bench.SCENARIOS["find"]
    clock = SimpleNamespace(now=0.0)
    ended, repaint, paint, ready, tables, delivered = (asyncio.Event() for _ in range(6))
    pictures, counts = [], {}

    async def sleep(delay):
        if delay in (1.0, 0.25):
            if busy and delay == 1.0:
                await asyncio.Future()
            await repaint.wait()
            repaint.clear()
        elif delay == 0.1:
            await tables.wait()
        elif 0.14 < delay < 0.16:
            ready.set()
            await paint.wait()
        else:
            clock.now += delay

    class Wire:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            tables.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        async def send(self, raw):
            if isinstance(raw, bytes):
                kind, stamp, seq = bench.HEADER.unpack_from(raw)
                if kind == 1:
                    with bench.Image.open(bench.BytesIO(raw[bench.HEADER.size :])) as image:
                        pictures.append(min(image.getpixel((720, 64))) > 248)
                    delivered.set()
                    if seq == 3 and finish == "sending":
                        try:
                            await asyncio.Future()
                        except asyncio.CancelledError:
                            return  # send completed during teardown, too late to count
            else:
                e = json.loads(raw)
                if e["type"] == "input.audio.end":
                    ended.set()
                if e["type"] == "ax.elements":
                    row = e["data"]
                    counts[row["frame_seq"]] = len(row.get("elements", []))

        async def __aiter__(self):
            yield json.dumps({"type": "session.created", "data": {}})
            await ended.wait()
            yield json.dumps({"type": "computer.commands", "data": {"cmds": [{"line": "press cmd+f", "cmd_id": "a"}]}})
            await ready.wait()
            delivered.clear()
            clock.now += 0.05
            repaint.set()  # a heartbeat or banner before the app can repaint
            await delivered.wait()
            await asyncio.sleep(0)  # the delayed accessibility read has started
            if finish != "before":
                delivered.clear()
                clock.now += 0.11
                paint.set()
                await delivered.wait()
                tables.set()
                await asyncio.sleep(0)
            yield json.dumps({"type": "task.updated", "data": {"title": sc.transcript, "state": "done"}})

    monkeypatch.setattr(client, "connect", lambda *a, **k: Wire())
    monkeypatch.setattr(bench, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(
        bench,
        "asyncio",
        SimpleNamespace(Event=asyncio.Event, timeout=asyncio.timeout, create_task=asyncio.create_task, sleep=sleep),
    )
    args = SimpleNamespace(
        timeout=2, busy_screen=busy, busy_ms=250, ax_ms=100, exec_ms=0, render_ms=150, endpoint="release:0"
    )
    pcm = b"\0\x10" * 960
    result = asyncio.run(bench.one_run(0, sc, pcm, 0.04, args, bench.random.Random(1), bench.BenchFixture()))
    assert result["state"] == "done" and result["acted"] == ["press cmd+f"]
    assert result["ok"] is (finish == "after")
    assert pictures == ([False, False] if finish == "before" else [False, False, True])
    if finish == "after":
        assert counts == {1: 3, 2: 0, 3: 4}


def test_table_reports_p50_p95_and_success(bench):
    runs = [
        dict(
            endpoint_ms=500,
            feedback_ms=800,
            pointer_ms=None,
            action_ms=None,
            answer_ms=2000,
            done_ms=2400,
            planner_turns=1,
            model_frames=3,
            ok=True,
        ),
        dict(
            endpoint_ms=520,
            feedback_ms=820,
            pointer_ms=None,
            action_ms=None,
            answer_ms=None,
            done_ms=2600,
            planner_turns=1,
            model_frames=2,
            ok=False,
        ),
    ]
    out = bench.table({"answer": runs})
    row = out.splitlines()[-1]
    assert row == "| answer | 510 / 519 | 810 / 819 | - | - | 2000 / 2000 | 2500 / 2590 | 1.0 | 2.5 | 1/2 |"


@pytest.mark.parametrize("clock", ["fine", "windows"])
def test_trace_runs_offline_through_the_real_wire(bench, tmp_path, monkeypatch, clock):
    """One run per scenario, fast stand-in latencies: every clock is measured
    from the end of speech and in order; the instant scroll needs no planner.
    "In order" allows equal readings: the first feedback can come within the
    same millisecond, or the same 15.6 ms Windows clock tick, as the endpoint
    (the Windows runner read endpoint 548 ms and feedback 548 ms)."""
    if clock == "windows":
        as_windows_clock(monkeypatch)
    # The bench drops API keys and sets the fake provider's timings for its
    # process: give it a copy so the rest of the suite sees the old values.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    a = args(tmp_path, scenario="all")
    results = {}
    for name in ("search", "answer", "scroll", "click"):
        a.scenario = name
        a.port = free_port()
        results.update(asyncio.run(bench.main_async(a)))
    search, answer, scroll = results["search"][0], results["answer"][0], results["scroll"][0]
    for r in (search, answer, scroll):
        assert r["ok"], r
        assert 0 < r["endpoint_ms"] <= r["feedback_ms"] <= r["done_ms"], r
    assert search["feedback_ms"] <= search["action_ms"] and search["planner_turns"] >= 1
    assert answer["action_ms"] is None and answer["feedback_ms"] <= answer["answer_ms"]
    assert scroll["planner_turns"] == 0 and scroll["action_ms"] is not None
    click = results["click"][0]
    assert click["ok"] and click["pointer_ms"] is not None and click["pointer_ms"] <= click["action_ms"], click


@pytest.mark.skipif(sys.platform == "win32", reason="no Codex is trusted on Windows yet")
def test_codex_stub_planner_runs_a_task_with_its_start_up_delay(bench, tmp_path, monkeypatch):
    """--planner codex-stub: the chatgpt: provider on tests/codex_stub.py, a
    fresh app-server per run that takes --codex-start-ms to answer."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    a = args(tmp_path, scenario="search", planner="codex-stub", codex_start_ms=400)
    (run,) = asyncio.run(bench.main_async(a))["search"]
    assert run["ok"] and run["planner_turns"] == 1, run
    assert run["action_ms"] > run["endpoint_ms"]


def test_a_busy_screen_counts_frames_and_skips_uploads_the_table_answers(bench, tmp_path, monkeypatch):
    """--busy-screen: the banner changes the screen while the planner writes.
    Frames to the model are counted, the element table answers the stale-plan
    check, and the counting is undone afterwards."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall.decide.fake import FakeDecider
    from freefall.providers.fake import FakeProvider
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    stream, decide = FakeProvider.stream, FakeDecider.decide
    a = args(tmp_path, scenario="answer", busy_screen=True, busy_ms=60, ttft_ms=600)
    r = asyncio.run(bench.main_async(a))["answer"][0]
    assert r["ok"], r
    assert r["planner_frames"] >= 1 and r["model_frames"] == r["planner_frames"] + r["decider_frames"]
    assert r["replans_skipped"] >= 1, r
    assert FakeProvider.stream is stream and FakeDecider.decide is decide


def click_runs(bench, tmp_path, monkeypatch, script=None, **kw):
    from freefall.server import dispatch, session

    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    if script:
        sc = replace(bench.SCENARIOS["click"], script=script + '\n---\ndone "clicked Search"\n')
        monkeypatch.setitem(bench.SCENARIOS, "click", sc)
    return asyncio.run(bench.main_async(args(tmp_path, scenario="click", **kw)))["click"]


@pytest.mark.parametrize("miss", ["click 400 144", "Click 400 144", "rightclick 400 144", "doubleclick 400 144"])
def test_late_correction_is_not_a_fast_first_click(bench, tmp_path, monkeypatch, miss):
    (run,) = click_runs(bench, tmp_path, monkeypatch, miss + "\nclick 734 144")
    assert run["state"] == "done" and run["acted"] == [miss, "click 734 144"]
    assert not run["ok"]
    assert run["action_ms"] is not None  # retain the raw acknowledgement
    assert bench.table({"click": [run]}).splitlines()[-1].split("|")[5].strip() == "-"


def test_repeating_a_coordinate_misses_the_moved_button(bench, tmp_path, monkeypatch):
    runs = click_runs(bench, tmp_path, monkeypatch, "click 734 144", runs=2)
    assert [r["ok"] for r in runs] == [True, False]
    assert runs[1]["acted"] == runs[0]["acted"]
    assert bench.table({"click": runs}).splitlines()[-1].split("|")[5].strip() == "-"


def test_script_tracks_two_different_targets(bench, tmp_path, monkeypatch):
    runs = click_runs(bench, tmp_path, monkeypatch, runs=2)
    assert all(r["ok"] for r in runs)
    assert runs[0]["acted"] != runs[1]["acted"]
    assert bench.table({"click": runs}).splitlines()[-1].split("|")[5].strip() != "-"
    assert bench.table({"click": runs[:1]}).splitlines()[-1].split("|")[5].strip() == "-"


@pytest.mark.parametrize("x,y", [(800, 144), (734, 168)])
def test_pixel_hit_excludes_right_and_bottom_edges(bench, x, y):
    fx = bench.BenchFixture()
    fx.apply(f"click {x} {y}")
    assert fx.result == "No search yet"


@pytest.mark.parametrize("left", [False, True])
def test_rendered_button_and_accessibility_box_move_together(bench, left):
    from io import BytesIO
    from PIL import Image

    fx = bench.BenchFixture(button_left=left)
    button = fx.elements()[1]
    x, y = button["x"], button["y"]
    with Image.open(BytesIO(fx.render())) as im:
        r, _, b = im.getpixel((x + 8, y + 8))
        assert b > r + 80
    fx.apply(f"click {x} {y}")
    assert fx.clicked_search


@pytest.mark.parametrize("line", ["press #2", "click 734 144 right", "click 734 144 left x2", "click 400 144"])
def test_only_a_single_left_click_activates_the_pixel_target(bench, line):
    fx = bench.BenchFixture()
    fx.apply(line)
    assert not fx.clicked_search


@pytest.mark.parametrize("script", ['open "MissingApp"\n---\nclick {button}', "click 5000 5000\n---\nclick {button}"])
def test_failed_or_rejected_prefix_is_not_a_clean_hit(bench, tmp_path, monkeypatch, script):
    (run,) = click_runs(bench, tmp_path, monkeypatch, script)
    assert run["state"] == "done" and run["acted"] == ["click 734 144"]
    assert run["action_ms"] is not None
    assert not run["ok"]


@pytest.mark.parametrize(
    "other",
    [
        ["click 734 144"],
        ["click 735 144"],
        ["click 114 144 left x2"],
        ["click 114 144 right"],
        ["click 114 168"],
        ["click 180 144"],
        ["press #2"],
        ["click 114 144", "press return"],
        [],
        None,
    ],
)
def test_claimed_success_does_not_prove_two_button_positions(bench, other):
    a = {"ok": True, "action_ms": 15, "acted": ["click 734 144"]}
    b = dict(a, acted=other)
    assert not bench.comparable("click", "action_ms", [a, b])
    assert bench.comparable("click", "feedback_ms", [a, b])
    assert bench.comparable("search", "action_ms", [a, b])


def test_mixed_case_clicks_keep_the_raw_ack_and_match_the_report(bench, tmp_path, monkeypatch):
    runs = click_runs(bench, tmp_path, monkeypatch, "CLICK {button} Left X1", runs=2)
    assert [r["acted"] for r in runs] == [["CLICK 734 144 Left X1"], ["CLICK 114 144 Left X1"]]
    assert all(r["ok"] and r["action_ms"] is not None for r in runs)
    assert bench.comparable("click", "action_ms", runs)


@pytest.mark.parametrize(
    "line, expected",
    [
        ("click 734 144 Left", True),
        ("click 734 144 X1", True),
        ("click 734 144 left left", False),
        ("click 734 144 x1 x1", False),
        ("click 734 144 x1 left", False),
        ("click 734, 144, left", False),
        ("click 734.0 144", False),
        ("rightclick 734 144", False),
    ],
)
def test_fixture_and_recorded_click_agree_on_options(bench, line, expected):
    fx = bench.BenchFixture()
    fx.apply(line)
    assert fx.clicked_search is expected
    assert bool(bench.click_positions([{"acted": [line]}])) is expected


def test_canonical_single_click_variants_and_legacy_summary(bench):
    a = {"ok": True, "action_ms": 15, "acted": ["click 668 120 left x1"]}
    b = dict(a, acted=["  CLICK   179 167   Left "])
    assert bench.comparable("click", "action_ms", [a, b])
    assert bench.comparable("click", "action_ms", [a, dict(b, acted=["click 00000000114 144"])])
    assert bench.comparable("click", "action_ms", [{"ok": True, "action_ms": 2}] * 2)
    assert not bench.comparable("click", "action_ms", [a, {"ok": True, "action_ms": 2}])


def test_offline_trace_never_asks_for_a_system_proxy(bench, tmp_path, monkeypatch):
    # A loopback WebSocket must stay local even when the user has a system
    # proxy and no bypass rule. Proxy discovery itself is the negative control:
    # before proxy=None this raises before the local handshake can complete.
    from websockets.asyncio import client
    from freefall.server import dispatch, session

    def unexpected_proxy(uri):
        pytest.fail("offline benchmark tried to use a system proxy")

    monkeypatch.setattr(client, "get_proxy", unexpected_proxy)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    a = args(tmp_path, scenario="scroll")
    (run,) = asyncio.run(bench.main_async(a))["scroll"]
    assert run["ok"] and run["planner_turns"] == 0
