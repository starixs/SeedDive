"""Offline regressions for FixtureApp benchmark setup (no Mac, capture, or input)."""

import asyncio
import wave
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from freefall import bench_live
from freefall.audio.sources import write_wav
from freefall.commands import Command, parse_all
from freefall.config import Config


class StubProcess:
    def __init__(self, output=b"", returncode=0):
        self.output = output
        self.returncode = returncode

    async def communicate(self):
        return self.output, b""

    async def wait(self):
        return self.returncode


def make_bench(tmp_path):
    return bench_live.Bench(Config(), freefall=tmp_path / "freefall", fixture=tmp_path / "fixture", out_dir=tmp_path)


def test_unpriced_stream_does_not_report_a_free_run():
    run = bench_live.RunResult("live", 1, cost_usd=None, cost_per_min=None)
    assert "unpriced" in bench_live._progress(run, 1)
    assert "0.0000" not in bench_live.table([run])


@pytest.mark.parametrize("source_rate", [16_000, 24_000, 44_100, 48_000])
def test_read_wav_preserves_speech_timing_at_wire_rate(tmp_path, source_rate):
    path = tmp_path / "request.wav"
    half_second = source_rate // 2
    source = b"\x00\x00" * half_second + b"\x00\x10" * half_second
    write_wav(path, source, source_rate)

    pcm, rate = bench_live.read_wav(path)
    assert rate == 24_000
    assert len(pcm) == 24_000 * 2  # one second of PCM16
    assert any(pcm[len(pcm) // 2 :])
    assert bench_live.voiced_span(pcm, rate) == pytest.approx((0.5, 1.0))
    if source_rate == 24_000:
        assert pcm == source


@pytest.mark.parametrize(
    ("channels", "pcm", "truncate_at", "reason"),
    [
        (1, bytes(960), -2, "truncated PCM WAV"),
        (1, bytes(961), None, "incomplete final frame"),
        (1, bytes(960), 4, "incomplete header"),
        (1, b"", None, "no audio"),
        (2, bytes(960), None, "mono"),
    ],
)
def test_invalid_wav_stops_before_benchmark_setup(tmp_path, monkeypatch, capsys, channels, pcm, truncate_at, reason):
    from freefall.cli import build_parser

    path = tmp_path / "request.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setparams((channels, 2, 24_000, 0, "NONE", "not compressed"))
        audio.writeframes(pcm)
    if truncate_at is not None:
        path.write_bytes(path.read_bytes()[:truncate_at])
    root = str(tmp_path)
    args = build_parser().parse_args(
        ["bench", "live", "--wav", str(path), "--client", root, "--fixture", root, "--out-dir", root]
    )
    monkeypatch.setattr(bench_live, "Bench", lambda *a, **kw: pytest.fail("started with an invalid WAV"))
    assert asyncio.run(bench_live.bench_live(args, Config())) == 2
    assert reason in capsys.readouterr().err


def test_calibration_uses_target_crop_only_for_scripts(monkeypatch, tmp_path):
    calls = []

    async def subprocess(_binary, subcommand, *args, **_kwargs):
        calls.append((subcommand, *args))
        if subcommand == "locate":
            ident = args[args.index("--id") + 1]
            positions = {"search-field": (b"1000 565", b"42 54"), "result-2": (b"940 623", b"28 151")}
            return StubProcess(positions[ident]["--in-app-frame" in args])
        if subcommand == "read":
            assert args == ("--app", "FixtureApp", "--id", "result-label")
            return StubProcess(bench_live.EXPECT_SEARCH.encode())
        return StubProcess()

    monkeypatch.setattr(bench_live.asyncio, "create_subprocess_exec", subprocess)
    monkeypatch.setattr(bench_live.asyncio, "sleep", AsyncMock())
    bench = make_bench(tmp_path)
    monkeypatch.setattr(bench, "fixture_up", AsyncMock())

    scripts = asyncio.run(bench.calibrate())
    # The preparatory local operation still uses display pixels.
    assert [call for call in calls if call[0] == "act"] == [
        ("act", "--mode", "background", "--app", "FixtureApp", "click 1000 565", 'type "Jev"', "press enter")
    ]
    assert all(call[1:3] == ("--app", "FixtureApp") for call in calls if call[0] == "locate")
    commands = [parse_all(script, width=436, height=356) for script in scripts]
    assert all(isinstance(command, Command) for turn in commands for command in turn)
    assert [turn[0].raw for turn in commands] == ["click 42 54", "click 28 151"]


@pytest.mark.parametrize(("output", "returncode"), [(b"", 1), (b"not coords", 0), (b"11 23", 1)])
def test_calibration_does_not_act_without_valid_lookup(monkeypatch, tmp_path, output, returncode):
    calls = []

    async def subprocess(_binary, subcommand, *_args, **_kwargs):
        calls.append(subcommand)
        return StubProcess(output, returncode)

    monkeypatch.setattr(bench_live.asyncio, "create_subprocess_exec", subprocess)
    monkeypatch.setattr(bench_live.asyncio, "sleep", AsyncMock())
    bench = make_bench(tmp_path)
    monkeypatch.setattr(bench, "fixture_up", AsyncMock())

    with pytest.raises(RuntimeError, match="calibration failed"):
        asyncio.run(bench.calibrate())
    assert "act" not in calls


def test_calibration_reports_failed_fixture_preparation(monkeypatch, tmp_path):
    calls = []

    async def subprocess(_binary, subcommand, *_args, **_kwargs):
        calls.append(subcommand)
        return StubProcess(b"1000 565") if subcommand == "locate" else StubProcess(returncode=1)

    monkeypatch.setattr(bench_live.asyncio, "create_subprocess_exec", subprocess)
    monkeypatch.setattr(bench_live.asyncio, "sleep", AsyncMock())
    bench = make_bench(tmp_path)
    monkeypatch.setattr(bench, "fixture_up", AsyncMock())

    with pytest.raises(RuntimeError, match="could not prepare FixtureApp"):
        asyncio.run(bench.calibrate())
    assert calls == ["locate", "act"]


def test_calibration_requires_fixture_readback_even_after_zero_exit(monkeypatch, tmp_path):
    calls = []

    async def subprocess(_binary, subcommand, *args, **_kwargs):
        calls.append((subcommand, *args))
        if subcommand == "locate":
            return StubProcess(b"1000 565")
        if subcommand == "act":
            # The native act prints individual command failures but exits zero.
            return StubProcess(b"  FAIL press enter  via=ax error=not handled")
        return StubProcess(b"No search yet")

    monkeypatch.setattr(bench_live.asyncio, "create_subprocess_exec", subprocess)
    monkeypatch.setattr(bench_live.asyncio, "sleep", AsyncMock())
    bench = make_bench(tmp_path)
    monkeypatch.setattr(bench, "fixture_up", AsyncMock())

    with pytest.raises(RuntimeError, match="FixtureApp did not show"):
        asyncio.run(bench.calibrate())
    assert [call[0] for call in calls] == ["locate", "act", "read"]


@pytest.mark.parametrize("override", [False, True])
def test_bench_picks_bundled_native_client_or_override(monkeypatch, tmp_path, override):
    from freefall.cli import build_parser

    root = tmp_path / "repo"
    monkeypatch.setattr(bench_live, "__file__", str(root / "src/freefall/bench_live.py"))
    build = root / "app/build"
    build.mkdir(parents=True)
    (build / "FixtureApp.app").mkdir()
    # Spelled as one path so the public export renames it with the default.
    expected = tmp_path / "chosen-client" if override else root / "app/build/stardive-client"
    expected.touch()
    argv = ["bench", "live", "--wav", "synthetic.wav", "--out-dir", str(tmp_path)]
    if override:
        argv.extend(["--freefall", str(expected)])
    args = build_parser().parse_args(argv)
    monkeypatch.setattr(bench_live, "read_wav", lambda _path: (b"\x00\x00" * 480, 24000))

    class NativeClientSelected(Exception):
        pass

    def bench(_cfg, *, freefall: Path, fixture, out_dir):
        assert freefall == expected
        assert fixture == build / "FixtureApp.app"
        raise NativeClientSelected

    monkeypatch.setattr(bench_live, "Bench", bench)
    with pytest.raises(NativeClientSelected):
        asyncio.run(bench_live.bench_live(args, Config()))


@pytest.mark.parametrize(
    "search_s, open_s, trip_on, reads, ok",
    [
        (0, 0.9996, None, 2, True),  # rounds to 1000 ms in the report
        (1, 0, None, 1, False),
        (1.225, 0, None, 1, False),
        (0.25, 0.75, None, 2, False),
        (0, 1.0004, None, 2, False),  # also rounds to 1000 ms
        (0.9496, None, None, 3, False),  # still closed after a full poll and a 0.4 ms remainder
        (0, 0, "result-label", 1, False),
        (0, 0, "opened-label", 2, False),
    ],
)
def test_only_timely_labels_from_an_uninterrupted_run_count(
    monkeypatch, tmp_path, search_s, open_s, trip_on, reads, ok
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from freefall.privacy import FrameGuard

    now = 0.0
    clock = SimpleNamespace(now=lambda: now, monotonic=lambda: now)
    monkeypatch.setattr(bench_live, "time", clock)  # Leave asyncio's clock alone.
    bench = make_bench(tmp_path)
    guard = FrameGuard()
    session = Mock(clock=clock, live=None, job=None, acted=[], action_times=[], receive=AsyncMock(), stop=AsyncMock())
    session.ring.newest.return_value.jpeg = b"fixture"
    proc = Mock(returncode=None, wait=AsyncMock())
    monkeypatch.setattr(bench, "fixture_up", AsyncMock())
    monkeypatch.setattr(bench, "client_up", AsyncMock(return_value=(proc, session, Mock())))
    monkeypatch.setattr(bench_live, "assert_private", AsyncMock(return_value=guard))
    labels = []
    waits = []

    async def sleep(delay):
        nonlocal now
        assert 0 < delay <= 0.05 and len(waits) < 2
        waits.append(delay)
        now += delay

    if open_s is None:
        # Only the polling task should advance the clock.
        monkeypatch.setattr(bench_live, "guard_watchdog", AsyncMock())
        monkeypatch.setattr(bench_live.asyncio, "sleep", sleep)

    async def read(ident):
        nonlocal now
        labels.append(ident)
        if ident == "opened-label" and open_s is None:
            return "Nothing opened"
        now += search_s if ident == "result-label" else open_s
        if ident == trip_on:
            guard.tripped = "fixture changed"
        return bench_live.EXPECT_SEARCH if ident == "result-label" else bench_live.EXPECT_OPEN

    monkeypatch.setattr(bench, "read_label", read)
    try:
        result = asyncio.run(
            bench.run_one("planner", 7, b"", 24000, (0, 0), live_provider="fake", planner="fake", timeout_s=1)
        )
    finally:
        session.telemetry.close()  # The mock session has no disconnect cleanup.

    row = bench_live.summary([result])[0]
    assert labels == ["result-label"] + ["opened-label"] * (reads - 1)
    if open_s is None:
        assert waits == pytest.approx([0.05, 0.0004])
    assert result.search_done == (search_s if reads > 1 else None)
    assert result.guard_tripped == ("fixture changed" if trip_on else None)
    assert result.ok is ok and result.verified == (now if ok else None)
    assert row["runs"] == 1 and row["verified"] == int(ok)
    assert row["failed_runs"] == ([] if ok else [7])
    assert row["end_to_verified_ms"]["n"] == int(ok)
    assert result.end_to_verified_ms == (1000 if ok else None)


# ------------------------------------------------------- latency reporting (#72)
def run(mode="planner", i=1, client="headless", ok=True, **ms):
    r = bench_live.RunResult(mode, i, client, ok=ok)
    for k, v in ms.items():
        setattr(r, k, v)
    return r


def test_p95_is_nearest_rank_and_skips_missing_values():
    assert bench_live.p95([]) is None
    assert bench_live.p95([None, 7]) == 7
    assert bench_live.p95(range(1, 21)) == 19  # 20 runs: the 19th
    assert bench_live.p95(range(1, 11)) == 10  # under 20 runs: the slowest
    assert bench_live.spread([-120, 300, None, 80]) == "80 / 300 (3)"  # negative: acted before speech ended


def test_first_action_marks_split_where_the_time_went():
    r = run()
    bench_live.first_marks(
        r,
        [
            dict(line="click 1 2", frame_t=10.0, decided_t=11.25, posted_t=11.3, acked_t=11.32),
            dict(line="press enter", frame_t=12.0, decided_t=13.0, posted_t=13.1, acked_t=13.2),
        ],
    )
    assert (r.first_frame, r.first_decided, r.first_posted, r.first_acked) == (10.0, 11.25, 11.3, 11.32)
    assert (r.frame_to_decided_ms, r.decided_to_posted_ms, r.posted_to_acked_ms) == (1250, 50, 20)
    r = run()
    bench_live.first_marks(r, [dict(line="click 1 2", frame_t=10.0, decided_t=11.0, posted_t=None, acked_t=11.5)])
    assert r.frame_to_decided_ms == 1000 and r.decided_to_posted_ms is None and r.posted_to_acked_ms is None


@pytest.mark.parametrize("posted", [10.9999, 11.0341, 11.05])
def test_inconsistent_first_post_keeps_the_run_but_neither_split(posted):
    r = run(i=2, ok=False, end_to_first_ms=-120)
    bench_live.first_marks(r, [dict(frame_t=10.0, decided_t=11.0, posted_t=posted, acked_t=11.034)])
    assert r.first_posted == posted and r.frame_to_decided_ms == 1000
    assert r.decided_to_posted_ms is None and r.posted_to_acked_ms is None
    assert r.notes
    valid = run(i=1, decided_to_posted_ms=30, posted_to_acked_ms=4)
    row = bench_live.summary([valid, r])[0]
    assert row["failed_runs"] == [2] and row["end_to_first_ms"]["median"] == -120
    assert row["decided_to_posted_ms"] == {"n": 1, "median": 30, "p95": 30}
    assert row["posted_to_acked_ms"] == {"n": 1, "median": 4, "p95": 4}


def test_first_post_tied_with_ack_after_clock_conversion():
    # Subtracting two client-clock readings can put an exact tie a fraction of a nanosecond past the ack.
    r = run()
    posted = 10.630 + (0.104 - 10.100)
    bench_live.first_marks(r, [dict(frame_t=0.104, decided_t=0.6, posted_t=posted, acked_t=0.634)])
    assert (r.decided_to_posted_ms, r.posted_to_acked_ms) == (34, 0)
    assert not r.notes


def test_first_action_round_trip_uses_the_session_clock_even_without_a_usable_post_time():
    results = []
    for i, posted in enumerate((11.031, 11.048, 11.095, None), 1):
        r = run(i=i)
        bench_live.first_marks(r, [dict(frame_t=10.0, decided_t=11.0, posted_t=posted, acked_t=11.079)])
        results.append(r)
    row = bench_live.summary(results)[0]
    assert row["decided_to_acked_ms"] == {"n": 4, "median": 79, "p95": 79}
    assert row["posted_to_acked_ms"]["n"] == 2
    table = bench_live.table(results)
    assert "| First action decision to acknowledgement (ms) | 79 / 79 (4) |" in table
    assert table.count("(estimated ms)") == 2
    raw = bench_live.asdict(results[0])
    assert "decided_to_acked_ms" not in raw
    assert bench_live.RunResult(**raw).decided_to_acked_ms == 79


def test_summary_and_table_report_runs_success_rate_median_p95_and_failures():
    results = [
        run(i=1, end_to_first_ms=-200, end_to_verified_ms=4000, decided_to_posted_ms=40),
        run(i=2, end_to_first_ms=300, end_to_verified_ms=5000, decided_to_posted_ms=60),
        run(i=3, ok=False, end_to_first_ms=900),
        run(i=1, client="overlay", end_to_first_ms=500, decided_to_posted_ms=650),
    ]
    results[2].notes.append("TimeoutError: no result")
    rows = {(row["mode"], row["client"]): row for row in bench_live.summary(results)}
    head = rows[("planner", "headless")]
    assert head["runs"] == 3 and head["verified"] == 2 and head["success_rate"] == 0.667
    assert head["failed_runs"] == [3]
    assert head["end_to_first_ms"] == {"n": 3, "median": 300, "p95": 900}
    assert head["decided_to_posted_ms"] == {"n": 2, "median": 50.0, "p95": 60}
    assert rows[("planner", "overlay")]["decided_to_posted_ms"]["median"] == 650

    text = bench_live.table(results)
    assert "| planner | planner (overlay) |" in text
    assert "| Runs verified (success rate) | 2/3 (67%) | 1/1 (100%) |" in text
    assert "| Speech end -> first action (ms), median / p95 (n) | 300 / 900 (3) | 500 / 500 (1) |" in text
    assert "model response -> input posted" in text
    assert "planner run 3: TimeoutError: no result" in text  # failures stay visible


def test_overlay_client_runs_the_same_client_with_the_companion():
    bench = bench_live.Bench(Config(), freefall=Path("/x/freefall"), fixture=Path("/x/F.app"), out_dir=Path("/x"))
    bench.port = 9
    headless = bench.client_args()
    assert "--overlay" not in headless
    assert headless[:4] == [str(Path("/x/freefall")), "connect", "--brain", "ws://127.0.0.1:9"]
    assert bench.client_args("overlay") == headless + ["--overlay"]
    with pytest.raises(ValueError, match="unknown client"):
        bench.client_args("app")


def test_bench_runs_each_client_and_writes_the_summary(monkeypatch, tmp_path):
    import json

    from freefall.cli import build_parser

    monkeypatch.setattr(bench_live, "__file__", str(tmp_path / "src/freefall/bench_live.py"))
    (tmp_path / "app/build/FixtureApp.app").mkdir(parents=True)
    (tmp_path / "app/build/stardive-client").touch()
    monkeypatch.setattr(bench_live, "read_wav", lambda _path: (b"\x00\x00" * 480, 24000))
    monkeypatch.setattr(bench_live.subprocess, "run", lambda *a, **kw: pytest.fail("blocking FixtureApp command"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=StubProcess()))
    seen = []

    class FakeBench(bench_live.Bench):
        async def start_brain(self):
            self.server = type("S", (), {"close": lambda self: None})()

        async def run_one(self, mode, i, *_a, client="headless", **_k):
            seen.append((mode, client, i))
            return run(mode, i, client, ok=client == "headless", end_to_first_ms=100 * i)

    monkeypatch.setattr(bench_live, "Bench", FakeBench)
    args = build_parser().parse_args(
        [
            "bench",
            "live",
            "--wav",
            "x.wav",
            "--out-dir",
            str(tmp_path),
            "--runs",
            "2",
            "--modes",
            "planner",
            "--planner",
            "fake:other",
            "--clients",
            "headless,overlay",
            "--pause",
            "0",
        ]
    )
    assert asyncio.run(bench_live.bench_live(args, Config())) == 1  # an overlay run failed
    assert seen == [
        ("planner", "headless", 1),
        ("planner", "overlay", 1),
        ("planner", "headless", 2),
        ("planner", "overlay", 2),
    ]
    data = json.loads((tmp_path / "results.json").read_text())
    assert [(row["client"], row["runs"], row["verified"]) for row in data["summary"]] == [
        ("headless", 2, 2),
        ("overlay", 2, 0),
    ]
    assert len(data["runs"]) == 4 and {r["client"] for r in data["runs"]} == {"headless", "overlay"}


def test_bench_refuses_an_unknown_client_before_any_run(monkeypatch, tmp_path):
    from freefall.cli import build_parser

    monkeypatch.setattr(bench_live, "__file__", str(tmp_path / "src/freefall/bench_live.py"))
    (tmp_path / "app/build/FixtureApp.app").mkdir(parents=True)
    (tmp_path / "app/build/stardive-client").touch()
    monkeypatch.setattr(bench_live, "read_wav", lambda _path: (b"\x00\x00" * 480, 24000))

    class FakeBench(bench_live.Bench):
        async def start_brain(self):
            raise AssertionError("started a brain for a bad --clients")

    monkeypatch.setattr(bench_live, "Bench", FakeBench)
    args = build_parser().parse_args(
        [
            "bench",
            "live",
            "--wav",
            "x.wav",
            "--out-dir",
            str(tmp_path),
            "--planner",
            "fake:other",
            "--clients",
            "headless,app",
        ]
    )
    assert asyncio.run(bench_live.bench_live(args, Config())) == 2


@pytest.mark.parametrize("command", ["pkill", "open"])
@pytest.mark.parametrize("repeat", [False, True])
def test_cancelled_fixture_command_is_reaped(monkeypatch, tmp_path, command, repeat):
    calls = []
    waiting, reaping, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    killed, reaped = [], []

    class Child:
        def kill(self):
            killed.append(command)

        async def wait(self):
            if not killed:
                waiting.set()
                await asyncio.Event().wait()
            reaping.set()
            await finish.wait()
            reaped.append(command)
            return -9

    async def launch(*argv):
        calls.append(argv)
        return Child() if argv[0] == command else StubProcess(returncode=1)

    tick = asyncio.sleep
    monkeypatch.setattr(bench_live.subprocess, "run", lambda *a, **kw: pytest.fail("blocking FixtureApp command"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    async def run():
        task = asyncio.create_task(make_bench(tmp_path).fixture_up())
        ready = asyncio.create_task(waiting.wait())
        try:
            async with asyncio.timeout(3):
                await asyncio.wait([task, ready], return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    await task
                task.cancel()
                if repeat:
                    await reaping.wait()
                    task.cancel()
                    await tick(0)
                    assert not task.done()
                finish.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
        finally:
            finish.set()
            task.cancel()
            ready.cancel()
            await asyncio.gather(task, ready, return_exceptions=True)

    asyncio.run(run())
    assert killed == reaped == [command]
    expected = [("pkill", "-x", "FixtureApp")]
    if command == "open":
        expected.append(("open", "-g", "-n", str(tmp_path / "fixture")))
    assert calls == expected


def test_fixture_open_failure_is_still_reported(monkeypatch, tmp_path):
    launch = AsyncMock(side_effect=[StubProcess(returncode=1), StubProcess(returncode=2)])
    monkeypatch.setattr(bench_live.subprocess, "run", lambda *a, **kw: pytest.fail("blocking FixtureApp command"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    with pytest.raises(bench_live.subprocess.CalledProcessError) as error:
        asyncio.run(make_bench(tmp_path).fixture_up())
    assert error.value.returncode == 2
    assert list(error.value.cmd) == ["open", "-g", "-n", str(tmp_path / "fixture")]


@pytest.mark.parametrize("cancel", [False, True])
def test_failed_fixture_cleanup_closes_the_listener_and_preserves_cancellation(monkeypatch, tmp_path, cancel):
    from unittest.mock import Mock

    from freefall.cli import build_parser

    fixture = tmp_path / "fixture"
    fixture.mkdir()
    client = tmp_path / "client"
    client.touch()
    args = build_parser().parse_args(
        [
            "bench",
            "live",
            "--fixture",
            str(fixture),
            "--freefall",
            str(client),
            "--out-dir",
            str(tmp_path),
            "--wav",
            "fake.wav",
            "--planner",
            "fake:other",
            "--runs",
            "1",
            "--modes",
            "planner",
            "--pause",
            "0",
        ]
    )
    listener = Mock()

    async def start(self):
        self.server = listener

    async def trial(*args, **kwargs):
        if cancel:
            raise asyncio.CancelledError("interrupted")
        return run()

    monkeypatch.setattr(bench_live.Bench, "start_brain", start)
    monkeypatch.setattr(bench_live.Bench, "run_one", trial)
    monkeypatch.setattr(bench_live, "read_wav", lambda p: (bytes(960), 24000))
    monkeypatch.setattr(bench_live.subprocess, "run", Mock(side_effect=OSError("fixture cleanup")))
    launch = AsyncMock(side_effect=OSError("fixture cleanup"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(asyncio.CancelledError if cancel else OSError):
        asyncio.run(bench_live.bench_live(args, Config()))
    listener.close.assert_called_once_with()
    launch.assert_awaited_once_with("pkill", "-x", "FixtureApp")


@pytest.mark.parametrize("failure", [asyncio.CancelledError("second"), OSError("late cleanup")])
def test_the_first_cancellation_survives_final_cleanup(monkeypatch, tmp_path, failure):
    from unittest.mock import Mock

    from freefall.cli import build_parser

    client = tmp_path / "client"
    client.touch()
    args = build_parser().parse_args(
        [
            "bench",
            "live",
            "--fixture",
            str(tmp_path),
            "--freefall",
            str(client),
            "--out-dir",
            str(tmp_path),
            "--wav",
            "synthetic.wav",
            "--planner",
            "fake:other",
            "--runs",
            "1",
            "--modes",
            "planner",
            "--pause",
            "0",
        ]
    )
    first = asyncio.CancelledError("first")
    listener = Mock()

    async def start(self):
        self.server = listener

    monkeypatch.setattr(bench_live.Bench, "start_brain", start)
    monkeypatch.setattr(bench_live.Bench, "run_one", AsyncMock(side_effect=first))
    monkeypatch.setattr(bench_live, "read_wav", lambda p: (bytes(960), 24000))
    monkeypatch.setattr(bench_live.subprocess, "run", Mock(side_effect=failure))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=failure))
    with pytest.raises(asyncio.CancelledError) as error:
        asyncio.run(bench_live.bench_live(args, Config()))
    assert error.value is first
    listener.close.assert_called_once_with()
