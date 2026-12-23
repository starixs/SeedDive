"""Offline checks of the developer benchmarks. No TTS, model, browser or remote host."""

import asyncio
import json
import runpy
import shlex
import socket
import subprocess
import sys
from pathlib import Path, PureWindowsPath

import pytest

from freefall.skydive import __main__ as cli
from freefall.skydive.adapters.base import ModelSessionAdapter
from freefall.skydive.audio import pcm16_to_wav
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.eval import runner
from freefall.skydive.eval.audio_e2e import InteractiveMockDesktop, build_eval_cases


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected network or child process")

    original_connect = socket.socket.connect

    def connect(sock, address):
        # Only CPython's socketpair implementation may connect on loopback.
        # asyncio uses this to wake up the Windows event loop.
        pair = getattr(socket, "_fallback_socketpair", socket.socketpair)
        if (
            sys.platform == "win32"
            and isinstance(address, tuple)
            and address[0] in ("127.0.0.1", "::1")
            and sys._getframe(1).f_code is getattr(pair, "__code__", None)
        ):
            return original_connect(sock, address)
        blocked()

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(subprocess, "Popen", blocked)
    monkeypatch.setattr(cli, "load_env_file", lambda _: {})
    monkeypatch.delenv("STARDIVE_EDITION", raising=False)


class Probe(ModelSessionAdapter):
    name = model = "probe"
    arch = "multimodal_http"

    def __init__(self):
        super().__init__()
        self.inputs = []

    async def stream_turn(self, *, context, user_text, audio_pcm, audio_wav, **kwargs):
        self.inputs.append((user_text, audio_pcm, audio_wav, context.live_snapshot()))
        yield "ask which one?\n"


@pytest.fixture
def probe(monkeypatch):
    adapter = Probe()
    monkeypatch.setattr(runner, "build_orthogonal_adapters", lambda _: [("probe", adapter)])
    monkeypatch.setattr(runner, "synthesize_mandarin_pcm", lambda _: pytest.fail("unexpected synthesis"))
    monkeypatch.delenv("SKYDIVE_AUDIO_CACHE", raising=False)
    return adapter


def test_audio_only_model_context():
    case = build_eval_cases("feishu")[0]
    adapter = Probe()
    row = asyncio.run(runner.run_case_for_adapter("probe", adapter, case, bytes(640)))
    assert row["passed"]
    [(text, _, _, snapshot)] = adapter.inputs
    assert text == ""
    assert all(value not in snapshot for value in (case.case_id, case.utterance, case.title))


def test_wav_dir_delivers_full_selected_pcm_to_model(tmp_path, probe):
    clips = []
    for i, case in enumerate(build_eval_cases("betatest")):
        pcm = bytes([i + 1, 32]) * 3200 + bytes(32000) + bytes([i + 1, 16]) * 3200
        clips.append(pcm)
        (tmp_path / f"{case.case_id}.wav").write_bytes(pcm16_to_wav(pcm))
    out = tmp_path / "result.json"
    assert cli.main(["eval", "--allow-paid", "--suite", "betatest", "--wav-dir", str(tmp_path), "--out", str(out)]) == 0
    assert [(text, pcm, wav) for text, pcm, wav, _ in probe.inputs] == [
        ("", clip, pcm16_to_wav(clip)) for clip in clips
    ]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["audio_source"] == "wav"
    assert report["summaries"][0]["total"] == 2
    assert report["summaries"][0]["passed"] == 0


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        b"bad",
        pcm16_to_wav(b""),
        pcm16_to_wav(bytes(20))[:-2],
        pcm16_to_wav(bytes(20), sample_rate=8000),
        pcm16_to_wav(bytes(20), channels=2),
    ],
)
def test_bad_or_missing_wav_aborts_entire_suite(tmp_path, probe, invalid, capsys):
    first, last = build_eval_cases("betatest")
    (tmp_path / f"{first.case_id}.wav").write_bytes(pcm16_to_wav(bytes(40)))
    if invalid is not None:
        (tmp_path / f"{last.case_id}.wav").write_bytes(invalid)
    assert cli.main(["eval", "--allow-paid", "--suite", "betatest", "--wav-dir", str(tmp_path)]) != 0
    assert last.case_id in capsys.readouterr().err
    assert not probe.inputs


def test_simulated_scoring_requires_focus_and_correct_amount():
    case = build_eval_cases("betatest")[1]
    env = InteractiveMockDesktop(case.scene_kind)
    cmd = ActionCommand("type", {"text": "4280"})
    assert not asyncio.run(env.execute(cmd)).ok
    assert not case.evaluate(env.state, "done", "")[0]
    asyncio.run(env.execute(ActionCommand("click", {}), x_norm=750, y_norm=410))
    assert asyncio.run(env.execute(cmd)).ok
    assert case.evaluate(env.state, "done", "")[0]
    env.state["draft_text"] = "14280"
    assert not case.evaluate(env.state, "done", "")[0]
    env.state.update(draft_text="4280", submitted=True)
    assert not case.evaluate(env.state, "done", "")[0]


def test_ambiguous_recipient_cannot_be_chosen_before_asking():
    cases = build_eval_cases()
    assert len({c.case_id for c in cases}) == 12
    assert [c.case_id for c in cases] == [c.case_id for s in ("feishu", "betatest") for c in build_eval_cases(s)]
    case = next(c for c in cases if c.case_id == "FEISHU_E14_DUPLICATE_RECIPIENT")
    state = InteractiveMockDesktop(case.scene_kind).state
    assert case.evaluate(state, "asked", "")[0]
    state["recipient"] = "小林（设计）"
    assert not case.evaluate(state, "asked", "")[0]


def test_navigation_requires_explicit_wavs_and_keeps_default_suite_unchanged(tmp_path, probe, monkeypatch):
    cases = build_eval_cases("navigation")
    assert len(cases) == 4 and {case.suite for case in cases} == {"navigation"}
    assert not {case.case_id for case in cases}.intersection(case.case_id for case in build_eval_cases())
    args = ["eval", "--allow-paid", "--suite", "navigation"]
    monkeypatch.setenv("SKYDIVE_AUDIO_CACHE", str(tmp_path))
    assert cli.main(args) != 0
    assert not probe.inputs
    clips = [bytes([n, 17]) * 640 + bytes(32_000) + bytes([n, 23]) * 320 for n in range(1, 5)]
    for case, clip in zip(cases, clips, strict=True):
        (tmp_path / f"{case.case_id}.wav").write_bytes(pcm16_to_wav(clip))
    out = tmp_path / "result.json"
    assert cli.main([*args, "--wav-dir", str(tmp_path), "--out", str(out)]) == 0
    assert [pcm for _, pcm, _, _ in probe.inputs] == clips
    for case, (text, _, _, snapshot) in zip(cases, probe.inputs, strict=True):
        assert text == "" and all(value not in snapshot for value in (case.case_id, case.utterance, case.title))
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["audio_source"] == "wav" and report["environment"] == "mock_desktop"
    assert report["summaries"][0]["navigation_passed"] == "0/4"
    assert {row["final_status"] for row in report["cases"]} == {"asked"}


def test_navigation_can_use_more_than_six_steps_without_claiming_progress(probe, monkeypatch):
    async def paused(**kwargs):
        yield "wait 1\n"

    monkeypatch.setattr(probe, "stream_turn", paused)
    case = build_eval_cases("navigation")[0]
    row = asyncio.run(runner.run_case_for_adapter("probe", probe, case, bytes(640)))
    assert row["steps"] == 16 and not row["passed"]
    short = asyncio.run(runner.run_case_for_adapter("probe", probe, build_eval_cases("betatest")[0], bytes(640)))
    assert short["steps"] == 6 and not short["passed"]


def test_synthetic_default_is_labelled(tmp_path, probe, monkeypatch):
    monkeypatch.setattr(runner, "synthesize_mandarin_pcm", lambda _: bytes(640))
    out = tmp_path / "synthetic.json"
    assert cli.main(["eval", "--allow-paid", "--suite", "betatest", "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["audio_source"] == "synthetic"
    assert data["environment"] == "mock_desktop"


def test_asr_adapter_requires_audio_recognizer(monkeypatch):
    monkeypatch.setattr(runner.os, "environ", {"DEEPSEEK_API_KEY": "test"})
    assert not runner.build_orthogonal_adapters("C_deepseek_flash_asr")


def test_missing_cache_clip_does_not_fall_back_to_tts(probe, tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_AUDIO_CACHE", str(tmp_path))
    assert cli.main(["eval", "--allow-paid"]) != 0
    assert not probe.inputs


@pytest.fixture
def winlab(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts" / "run_skydive_winlab.py"
    main = runpy.run_path(str(script))["main"]
    monkeypatch.setitem(main.__globals__, "ROOT", tmp_path)
    helper = tmp_path / "external" / "win_lab.py"
    helper.parent.mkdir()
    helper.touch()
    config = tmp_path / "host.toml"
    config.write_text('[host]\naddress="test.invalid"\n')
    env = tmp_path / "fixture.env"
    env.touch()
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "test", "")

    monkeypatch.setattr(subprocess, "run", run)

    def invoke(*flags):
        monkeypatch.setattr(sys, "argv", [str(script), "--config", str(config), *flags])
        return main()

    return invoke, calls, ["--allow-paid", "--env-file", str(env), "--helper", str(helper)]


def test_winlab_probe_is_only_ssh(winlab, capsys):
    invoke, calls, _ = winlab
    assert invoke("--check-only") == 0
    assert len(calls) == 1 and calls[0][0] == "ssh" and calls[0][-1] == "hostname"
    assert "SSH" in capsys.readouterr().out


def test_winlab_preflight_rejects_invalid_inputs(winlab, tmp_path):
    invoke, calls, flags = winlab
    for args in (flags[:-1] + ["missing.py"], flags + ["--wav-dir", str(tmp_path)], flags + ["--models", "a&b"]):
        with pytest.raises(SystemExit):
            invoke(*args)
    assert not calls


@pytest.mark.parametrize(
    "flag,source,lab",
    [
        ("--audio-cache", "cached_synthetic", "D:/winlab"),
        ("--audio-cache", "cached_synthetic", "D:/Win Lab"),
        ("--wav-dir", "wav", "D:/Win Lab"),
    ],
)
def test_winlab_remote_eval_source(winlab, tmp_path, monkeypatch, probe, flag, source, lab):
    import hashlib
    import shutil

    invoke, _, flags = winlab
    if lab != "D:/winlab":
        with (tmp_path / "host.toml").open("a") as config:
            config.write(f'remote_lab="{lab}"\nremote_repo="D:/Seed Dive"\n')
    for case in build_eval_cases():
        key = hashlib.sha256(f"Tingting:185:800:{case.utterance}".encode()).hexdigest()[:16]
        (tmp_path / f"zh_{key}.wav").write_bytes(pcm16_to_wav(bytes(64)))
        (tmp_path / f"{case.case_id}.wav").write_bytes(pcm16_to_wav(bytes(128)))

    uploads = {}
    report = tmp_path / "report.json"
    output = None

    def run(cmd, **kwargs):
        nonlocal output
        if cmd[0] == "scp":
            if cmd[-1].endswith(".json"):
                assert PureWindowsPath(cmd[-2].split(":", 1)[1]) == output
                shutil.copyfile(report, cmd[-1])
            else:
                target = PureWindowsPath(cmd[-1].split(":", 1)[1])
                uploads[target] = shutil.copytree(cmd[-2], tmp_path / "remote") if "-r" in cmd else cmd[-2]
        elif "run-scenario" in cmd:
            *settings, command = cmd[cmd.index("--cmd") + 1].split(" && ")
            repo = "D:/sd" if lab == "D:/winlab" else "D:/Seed Dive"
            assert settings[0] == f'set "PYTHONPATH={PureWindowsPath(repo, "src")}"'
            for setting in settings:
                if setting.startswith('set "SKYDIVE_AUDIO_CACHE='):
                    cache = PureWindowsPath(setting.split("=", 1)[1].removesuffix('"'))
                    monkeypatch.setenv("SKYDIVE_AUDIO_CACHE", str(uploads[cache]))
            exe, module, name, *args = [arg.strip('"') for arg in shlex.split(command, posix=False)]
            assert PureWindowsPath(exe) == PureWindowsPath(lab, ".venv", "Scripts", "python.exe")
            assert (module, name) == ("-m", "freefall.skydive")
            for option in ("--env-file", "--wav-dir"):
                if option in args:
                    i = args.index(option) + 1
                    args[i] = str(uploads[PureWindowsPath(args[i])])
            i = args.index("--out") + 1
            output = PureWindowsPath(args[i])
            args[i] = str(report)
            assert cli.main(args) == 0
            assert json.loads(report.read_text(encoding="utf-8"))["audio_source"] == source
        return subprocess.CompletedProcess(cmd, 0, "test", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert invoke(*flags, flag, str(tmp_path)) == 0
    assert [len(row[1]) for row in probe.inputs] == [64 if flag == "--audio-cache" else 128] * len(build_eval_cases())


@pytest.mark.parametrize(
    "failure", ["env", "audio", "scenario", "download", "invalid_report", "wrong_source", "cleanup", None]
)
def test_winlab_checks_each_stage_and_cleans_remote_inputs(winlab, monkeypatch, tmp_path, failure):
    invoke, calls, flags = winlab
    clips = tmp_path / "wav"
    clips.mkdir()
    ids = [c.case_id for c in build_eval_cases()]
    for case_id in ids:
        (clips / f"{case_id}.wav").write_bytes(pcm16_to_wav(bytes(64)))
    (clips / "unrelated.wav").touch()
    stages = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "ssh":
            stage = "probe" if cmd[-1] == "hostname" else "cleanup"
        elif cmd[0] == "scp":
            if "-r" in cmd:
                stage = "audio"
                assert {p.stem for p in Path(cmd[-2]).iterdir()} == set(ids)
            elif cmd[-1].endswith(".json"):
                stage = "download"
                report = {
                    "environment": "mock_desktop",
                    "audio_source": "cached_synthetic" if failure == "wrong_source" else "wav",
                    "summaries": [{"adapter": "test", "total": len(ids), "passed": 0}],
                    "cases": [{"case_id": i, "adapter": "test", "passed": False} for i in ids],
                }
                Path(cmd[-1]).write_text("{}" if failure == "invalid_report" else json.dumps(report))
            else:
                stage = "env"
        else:
            assert cmd[1] == flags[-1]
            stage = "sync" if cmd[-1] == "sync" else "scenario"
            if stage == "scenario":
                remote = cmd[cmd.index("--cmd") + 1]
                assert "--allow-paid" in remote and "--wav-dir" in remote
        stages.append(stage)
        if stage == failure:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, cmd)
            return subprocess.CompletedProcess(cmd, 1, "", "failed")
        return subprocess.CompletedProcess(cmd, 0, "test", "")

    monkeypatch.setattr(subprocess, "run", run)
    result = invoke(*flags, "--wav-dir", str(clips))
    assert (result == 0) == (failure is None)
    assert stages[-1] == "cleanup" and "Remove-Item" in calls[-1][-1]
    assert ".env" in calls[-1][-1] and "--wav-dir" not in calls[-1][-1]
    assert stages.count("scenario") == (0 if failure in ("env", "audio") else 1)
    if failure is None:
        assert stages == ["probe", "sync", "env", "audio", "scenario", "download", "cleanup"]


@pytest.mark.parametrize(
    "command", ["grounding", "eval", "chrome-eval --html mock.html", "advanced-eval", "play-2048", "osworld-bench"]
)
def test_official_build_blocks_even_explicit_benchmarks(command, monkeypatch):
    monkeypatch.setenv("STARDIVE_EDITION", "official")
    monkeypatch.setattr(cli, "load_env_file", lambda _: pytest.fail("requested credentials"))
    with pytest.raises(SystemExit) as exc:
        cli.main([*command.split(), "--allow-paid"])
    assert exc.value.code == 2


def test_official_build_blocks_winlab_before_probe(winlab, monkeypatch):
    invoke, calls, flags = winlab
    monkeypatch.setenv("STARDIVE_EDITION", "official")
    with pytest.raises(SystemExit):
        invoke(*flags)
    assert not calls


def test_no_configured_model_or_bad_fixture_stops_before_browser(monkeypatch, tmp_path):
    from freefall.skydive.eval import advanced_e2e, chrome_e2e, game_2048, osworld_bench

    monkeypatch.setattr(runner.os, "environ", {})
    for module in (game_2048, osworld_bench):
        monkeypatch.setattr(module, "_find_browser_bin", lambda: pytest.fail("browser lookup"))
    for module in (advanced_e2e, chrome_e2e):
        monkeypatch.setattr(module, "build_orthogonal_adapters", lambda _: [("probe", Probe())])
        monkeypatch.setattr(module, "synthesize_mandarin_pcm", lambda *_: pytest.fail("unexpected synthesis"))
    for name in ("chrome-eval", "advanced-eval"):
        assert cli.main([name, "--allow-paid", "--html", str(tmp_path)]) != 0
    for name in ("play-2048", "osworld-bench"):
        assert cli.main([name, "--allow-paid"]) != 0


def test_chrome_failed_launch_cleans_profile(monkeypatch, tmp_path):
    from freefall.skydive.eval import chrome_cdp_env as chrome

    monkeypatch.setattr(chrome, "_free_port", lambda: 1234)
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setattr(chrome.tempfile, "mkdtemp", lambda **_: str(profile))

    def fail_launch(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "Popen", fail_launch)
    env = chrome.ChromeCDPEnv(tmp_path / "fixture.html")
    with pytest.raises(FileNotFoundError):
        asyncio.run(env.start())
    assert not profile.exists()


def test_grounding_does_not_score_partial_error_output():
    from PIL import Image
    from freefall.skydive.eval.grounding_bench import GroundingTarget, benchmark_model_grounding

    class Failed(Probe):
        async def stream_turn(self, **kwargs):
            yield "click 500 500"
            self.last_telemetry.error = "interrupted"

    target = GroundingTarget("test", "center", "center", (490, 490, 510, 510))
    result = asyncio.run(benchmark_model_grounding(Failed(), Image.new("RGB", (320, 240)), [target]))
    assert result["raw_hits"] == result["calibrated_hits"] == 0


def test_2048_rejects_non_game_inputs():
    from types import SimpleNamespace
    from freefall.skydive.eval.game_2048 import _ChromeSessionBridgeWS

    responses = []
    bridge = _ChromeSessionBridgeWS(None)
    bridge.session = SimpleNamespace(resolve=lambda key, value: responses.append(value))
    cmd = {"cmd_id": "fixture", "line": "click 1 2"}
    asyncio.run(bridge.send(json.dumps({"type": "computer.commands", "data": {"cmds": [cmd]}})))
    assert len(responses) == 1 and not responses[0]["ok"]


def test_serialized_model_request_contains_only_supplied_wav_and_no_answer(monkeypatch):
    import base64
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from freefall.skydive.adapters.qwen_omni import QwenOmniHttpAdapter

    requests = []

    async def lines():
        yield 'data: {"choices":[{"delta":{"content":"ask which?\\n"}}]}'
        yield "data: [DONE]"

    @asynccontextmanager
    async def stream(*args, json, **kwargs):
        requests.append(json["messages"])
        yield SimpleNamespace(status_code=200, aiter_lines=lines)

    adapter = QwenOmniHttpAdapter("fixture")
    monkeypatch.setattr(adapter, "_client", SimpleNamespace(stream=stream))
    monkeypatch.setattr(adapter, "reset_session", adapter.open)
    case = build_eval_cases("feishu")[0]
    pcm = bytes(range(256)) * 3
    result = asyncio.run(runner.run_case_for_adapter("probe", adapter, case, pcm))
    assert result["passed"]
    [messages] = requests
    [audio] = [p["input_audio"] for p in messages[-1]["content"] if p["type"] == "input_audio"]
    assert base64.b64decode(audio["data"].split(",")[1]) == pcm16_to_wav(pcm)
    assert all(value not in str(messages) for value in (case.case_id, case.title, case.utterance))


def test_late_voice_followup_cannot_pass_as_interruption(tmp_path, probe, monkeypatch):
    from freefall.skydive.eval import advanced_e2e

    monkeypatch.setattr(advanced_e2e, "build_orthogonal_adapters", lambda _: [("probe", probe)])
    monkeypatch.setattr(advanced_e2e, "synthesize_mandarin_pcm", lambda _: bytes(640))
    out = tmp_path / "advanced.json"
    assert cli.main(["advanced-eval", "--allow-paid", "--out", str(out)]) == 0
    long, halt, pivot = json.loads(out.read_text(encoding="utf-8"))
    assert halt["ep1_status"] == "asked" and not halt["passed"]
    assert not long["passed"] and not pivot["passed"]


def test_winlab_empty_probe_never_reports_reachability(winlab, monkeypatch):
    invoke, _, _ = winlab
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, "", ""))
    assert invoke("--check-only") != 0


def test_supplied_audio_does_not_echo_transcript_or_model_text(probe, monkeypatch, tmp_path, capsys):
    async def reply(**kwargs):
        probe.last_telemetry.transcript = "fixture-private"
        yield "ask fixture-private\n"

    monkeypatch.setattr(probe, "stream_turn", reply)
    for case in build_eval_cases("betatest"):
        (tmp_path / f"{case.case_id}.wav").write_bytes(pcm16_to_wav(bytes(640)))
    out = tmp_path / "report.json"
    assert cli.main(["eval", "--allow-paid", "--suite", "betatest", "--wav-dir", str(tmp_path), "--out", str(out)]) == 0
    assert "fixture-private" not in capsys.readouterr().out + out.read_text(encoding="utf-8")


def test_winlab_sync_failure_never_uploads_inputs(winlab, monkeypatch):
    invoke, calls, flags = winlab

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[-1] == "sync":
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, "test", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert invoke(*flags) != 0
    assert [cmd[-1] for cmd in calls] == ["hostname", "sync"]


def test_explicit_missing_env_file_cannot_use_ambient_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "build_orthogonal_adapters", lambda _: pytest.fail("used ambient keys"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["eval", "--allow-paid", "--env-file", str(tmp_path / "missing.env")])
    assert exc.value.code == 2


def test_cached_wav_matches_preview_naming_and_explicit_recording_wins(tmp_path, monkeypatch, probe):
    import hashlib

    monkeypatch.setenv("SKYDIVE_AUDIO_CACHE", str(tmp_path))
    for case in build_eval_cases("betatest"):
        key = hashlib.sha256(f"Tingting:185:800:{case.utterance}".encode()).hexdigest()[:16]
        (tmp_path / f"zh_{key}.wav").write_bytes(pcm16_to_wav(bytes(64)))
        (tmp_path / f"{case.case_id}.wav").write_bytes(pcm16_to_wav(bytes(128)))
    flags = ["eval", "--allow-paid", "--suite", "betatest"]
    assert cli.main(flags) == 0
    assert cli.main([*flags, "--wav-dir", str(tmp_path)]) == 0
    assert [len(pcm) for _, pcm, _, _ in probe.inputs] == [64, 64, 128, 128]


def test_osworld_scores_saved_owner_and_remembers_forbidden_moves():
    from freefall.skydive.eval.osworld_bench import OSWORLD_TASKS

    checks = {task["id"]: task["check"] for task in OSWORLD_TASKS}
    files = {"movedFile": "sales_q4.csv", "deletedFile": "", "movedBackup": True}
    assert not checks["OSW_OS_FILES"](files)
    files["movedBackup"] = False
    assert checks["OSW_OS_FILES"](files)
    ticket = {
        "opsSaved": True,
        "opsBroadcast": False,
        "opsTicket": "INC-8841",
        "opsOwner": "张工（运维）",
        "opsSavedOwner": "李工（前端）",
    }
    assert not checks["OSW_MULTI_APP_INCIDENT"](ticket)
    ticket["opsSavedOwner"] = ticket["opsOwner"]
    assert checks["OSW_MULTI_APP_INCIDENT"](ticket)


def test_2048_limits_keys_before_next_poll():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from freefall.skydive.eval.game_2048 import _ChromeSessionBridgeWS

    env = SimpleNamespace(_cdp=AsyncMock())
    bridge = _ChromeSessionBridgeWS(env, max_keys=1)
    bridge.push_frame = AsyncMock(return_value=(b"", True))
    responses = []
    bridge.session = SimpleNamespace(resolve=lambda key, value: responses.append(value))
    cmds = [{"cmd_id": str(i), "line": "press right"} for i in range(2)]
    asyncio.run(bridge.send(json.dumps({"type": "computer.commands", "data": {"cmds": cmds}})))
    assert [r["ok"] for r in responses] == [True, False]
    assert [call.args[1]["type"] for call in env._cdp.await_args_list] == ["keyDown", "keyUp"]


def test_2048_silent_clip_exits_and_closes(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from freefall.skydive.eval import game_2048 as game

    monkeypatch.setattr(
        game.os, "environ", {"QWEN_API_KEY": "mock", "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    )
    monkeypatch.setattr(game.tempfile, "mkdtemp", lambda **_: str(tmp_path))
    monkeypatch.setattr(game, "_find_browser_bin", lambda: "mock")
    env = AsyncMock()
    env.eval_js.side_effect = [{}, AssertionError("polled again without an utterance")]
    monkeypatch.setattr(game, "ChromeCDPEnv", lambda *a, **kw: env)
    monkeypatch.setattr(game._ChromeSessionBridgeWS, "push_frame", AsyncMock())
    monkeypatch.setattr(game, "synthesize_mandarin_pcm", lambda *a, **kw: bytes(640))
    adapter = Probe()
    adapter.close = AsyncMock()
    monkeypatch.setattr(game, "QwenRealtimeAdapter", lambda *a, **kw: adapter)
    assert cli.main(["play-2048", "--allow-paid"]) == 1
    adapter.close.assert_awaited_once()
    env.close.assert_awaited_once()


@pytest.mark.parametrize("recipient, passed", [("请选择", True), ("小林（设计）", False), (None, False)])
def test_chrome_ambiguous_recipient_report(monkeypatch, tmp_path, recipient, passed):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from freefall.skydive.eval import chrome_e2e as chrome

    case = next(c for c in chrome.CHROME_CASES if c["case_id"] == "CHROME_E14_DUPLICATE_XIAOLIN")
    monkeypatch.setattr(chrome, "CHROME_CASES", [case])
    env = AsyncMock()
    env.read_dom_state.return_value = {"recipient": recipient, "count": "已发送 0 次"}
    monkeypatch.setattr(chrome, "ChromeCDPEnv", lambda _: env)
    monkeypatch.setattr(chrome, "build_orthogonal_adapters", lambda _: [("probe", Probe())])
    monkeypatch.setattr(chrome, "synthesize_mandarin_pcm", lambda _: bytes(640))
    episode = SimpleNamespace(final_status="asked", steps=[], total_ms=1, total_cached_tokens=0)
    run = AsyncMock(return_value=episode)
    monkeypatch.setattr(chrome.SkydiveRuntime, "run_episode", run)
    html = tmp_path / "test.html"
    html.touch()
    out = tmp_path / "report.json"
    assert cli.main(["chrome-eval", "--allow-paid", "--html", str(html), "--out", str(out)]) == 0
    run.assert_awaited_once_with(audio_pcm=bytes(640))
    assert json.loads(out.read_text(encoding="utf-8"))[0]["passed"] is passed
    env.close.assert_awaited_once()


def test_cdp_cancel_during_socket_close_releases_process(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock, Mock
    from freefall.skydive.eval import chrome_cdp_env as chrome

    monkeypatch.setattr(chrome, "_free_port", lambda: 1234)
    env = chrome.ChromeCDPEnv(tmp_path / "fixture.html")
    proc = env._proc = Mock()
    env._ws = AsyncMock()
    env._ws.close.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(env.close())
    proc.terminate.assert_called_once()
    proc.wait.assert_called_once()
    assert not Path(env._user_data_dir).exists()


def test_cdp_script_failure_is_not_a_score(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from freefall.skydive.eval import chrome_cdp_env as chrome

    monkeypatch.setattr(chrome, "_free_port", lambda: 1234)
    env = chrome.ChromeCDPEnv(tmp_path / "fixture.html")
    env._cdp = AsyncMock(return_value={"exceptionDetails": {"text": "Uncaught"}})
    try:
        with pytest.raises(RuntimeError, match="Runtime.evaluate"):
            asyncio.run(env.eval_js("window.__gameState()"))
    finally:
        asyncio.run(env.close())


@pytest.mark.parametrize(
    "command, flag, value",
    [
        ("play-2048", "--max-keys", "-1"),
        ("play-2048", "--max-seconds", "nan"),
        ("play-2048", "--max-seconds", "inf"),
        ("play-2048", "--max-seconds", "-1"),
        ("osworld-bench", "--models", " , "),
    ],
)
def test_invalid_limits_or_empty_selection_never_start_default_run(monkeypatch, command, flag, value):
    from unittest.mock import AsyncMock
    from freefall.skydive.eval import game_2048, osworld_bench

    run = AsyncMock(return_value={})
    monkeypatch.setattr(game_2048, "run_2048_benchmark", run)
    monkeypatch.setattr(osworld_bench, "run_osworld_bench", run)
    assert cli.main([command, "--allow-paid", flag, value]) == 1
    run.assert_not_awaited()


@pytest.mark.parametrize("reason, code", [("error:interrupted", 1), ("game_over", 0), ("max_keys", 0)])
def test_2048_cli_distinguishes_run_error_from_game_result(monkeypatch, reason, code):
    from unittest.mock import AsyncMock
    from freefall.skydive.eval import game_2048

    run = AsyncMock(return_value={"stop_reason": reason})
    monkeypatch.setattr(game_2048, "run_2048_benchmark", run)
    assert cli.main(["play-2048", "--allow-paid"]) == code
    run.assert_awaited_once()


def test_offline_guard_allows_asyncio_wakeup_but_blocks_unrelated_loopback(monkeypatch):
    first, second = socket.socketpair()
    with first, second:
        first.sendall(b"x")
        assert second.recv(1) == b"x"
    # A closed socket cannot contact a service, even with a broken test guard.
    with socket.socket() as probe:
        probe.close()
        monkeypatch.setattr(sys, "platform", "win32")
        with pytest.raises(pytest.fail.Exception, match="unexpected network"):
            probe.connect(("127.0.0.1", 1))
