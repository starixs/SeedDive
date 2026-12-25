"""Isolated Windows island routing. No desktop, model, credentials or real child process."""

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from uuid import uuid4

if sys.platform == "win32":
    sys.path.insert(0, str(Path(sys.executable).parents[2]))
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.modules["native"] = Mock()
import bridge  # noqa: E402

req = dict(
    mode="drive",
    scope="screen",
    target="pointer",
    pace=1,
    tolerance="standard",
    provider="raixis",
    speech="raixis-live",
    speechLanguage="zh",
    op="live",
    stream=str(uuid4()),
)
probe = NS(
    returncode=0,
    stdout=(
        "brain verified: it is the brain this launch started\nconnected, no screen sent\n" + bridge.RECIPIENT
    ).encode(),
)
service, client = Mock(), Mock()
service.poll.return_value = None
client.poll.return_value = client.wait.return_value = 0
client.stdout = [b"SD verified\n", b"SD terminal done\n"]
task = bridge.Task()
task.record = Mock()
with (
    tempfile.TemporaryDirectory() as home,
    patch.dict(os.environ, HOME=home, USERPROFILE=home, STARDIVE_ISLAND_INPUT="1", STARDIVE_DESKTOP_UI="1"),
    patch.object(bridge.sp, "CREATE_NO_WINDOW", 0, create=True),
    patch.object(bridge, "screens", return_value=[dict(key="7,-1200,0,0,900", label="Sample", pointer=True)]),
    patch.object(bridge, "allowed_account") as account,
    patch.object(bridge, "saved_key", side_effect=AssertionError("direct credential access")),
    patch.object(bridge.threading, "Thread"),
    patch.object(bridge.threading, "Timer"),
    patch.object(bridge.socket, "socket") as sock,
    patch.object(bridge.socket, "create_connection"),
    patch.object(bridge.sp, "run", return_value=probe),
    patch.object(bridge.sp, "Popen", side_effect=[service, client]) as spawn,
    patch.object(bridge, "emit") as emit,
):
    sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 1234)
    model = "qwen3.8-omni-flash-realtime"
    account.return_value = bridge._profile({"credits": 30})
    task.run(
        dict(
            req,
            realtime_models=[model],
            realtime_available=True,
            qwenRealtime=True,
            text="Raixis-Qwen",
            speak=True,
            record_replay=True,
        )
    )
    emit.assert_any_call("live", stream=req["stream"], kind="route", hosted=False)
    account.assert_called_once_with()
    assert spawn.call_args_list[0].args[0][-2:] == ["--provider", bridge.RAIXIS_SEED]
    assert spawn.call_args.kwargs["env"]["STARDIVE_LIVE"] == "1"
    assert spawn.call_args_list[0].kwargs["env"]["STARDIVE_SPEECH_LANGUAGE"] == "zh"
    assert spawn.call_args_list[0].kwargs["env"]["STARDIVE_SPEAKER"] == "session"
    client.stdin.write.assert_called_once_with(b"drive\tRaixis-Live\n")
    service.stdout = [
        b'SDUI {"event":"speech_stage","stage":"preview","text":"draft only"}\n',
        b'SDUI {"event":"speech_stage","stage":"preview_error"}\n',
        b'SDUI {"event":"speech_stage","stage":"unknown","text":"secret"}\n',
        b'SDUI {"event":"status","label":"Working"}\n',
        b'SDUI {"event":"live","kind":"transcript","role":"user","final":true,"acting":true,"text":"open browser"}\n',
        b'SDUI {"event":"say","text":"blue"}\n',
        b'SDUI {"event":"live","kind":"transcript","role":"user","final":true,"after_reply":true,"text":"late"}\n',
        b'SDUI {"event":"status","label":"Listening"}\n',
        b'SDUI {"event":"live","kind":"turn","state":"done"}\n',
    ]
    task.events()
    emit.assert_any_call("live", stream=req["stream"], kind="speech", stage="preview", text="draft only")
    emit.assert_any_call("live", stream=req["stream"], kind="status", label="Working")
    emit.assert_any_call("live", stream=req["stream"], kind="status", label="Listening")
    emit.assert_any_call(
        "live", stream=req["stream"], kind="transcript", role="user", final=True, acting=True, text="open browser"
    )
    emit.assert_any_call(
        "live", stream=req["stream"], kind="transcript", role="user", final=True, after_reply=True, text="late"
    )
    task.record.assert_any_call("speech_preview")
    task.record.assert_any_call("speech_preview_error")
    assert "draft only" not in str(task.record.call_args_list)
    assert "secret" not in str(emit.call_args_list) and "preview_error" not in str(emit.call_args_list)
    emit.assert_any_call("live", stream=req["stream"], kind="transcript", role="agent", final=True, text="blue")
    emit.assert_any_call("live", stream=req["stream"], kind="turn", state="done")
    for changes in [dict(provider="ark"), dict(speech="seed"), dict(mode="guide"), dict(mode="dry-run")]:
        os.environ["STARDIVE_ISLAND_INPUT"] = "1"
        invalid = bridge.Task()
        invalid.record = Mock()
        try:
            invalid.run({**req, **changes})
        except bridge.Failure:
            continue
        raise AssertionError("invalid route accepted")
    assert spawn.call_count == 2
    assert "STARDIVE_WINDOWS_ASR" not in spawn.call_args_list[0].kwargs["env"]
    for capabilities, expected in [
        ({"realtime_available": True}, b"Raixis-Realtime"),
        ({"realtime_available": True, "realtime_models": [model]}, b"Raixis-Qwen"),
    ]:
        os.environ["STARDIVE_ISLAND_INPUT"] = "1"
        account.return_value = bridge._profile(capabilities)
        spawn.side_effect = [service, client]
        client.stdin.write.reset_mock()
        emit.reset_mock()
        live = bridge.Task()
        live.record = Mock()
        live.run(dict(req, speak=True, read=True, record_replay=True))
        client.stdin.write.assert_called_once_with(b"drive\t" + expected + b"\n")
        emit.assert_any_call("live", stream=req["stream"], kind="route", hosted=True)
        assert not live.reply_voice
        env = spawn.call_args_list[-2].kwargs["env"]
        assert env["STARDIVE_GATEWAY_MIC"] == env["STARDIVE_FILTER_MIC"] == "1"
        assert "STARDIVE_WINDOWS_ASR" not in env
    for spec in ("sensevoice:small", "qwen3-asr:0.6b", "qwen3-asr:1.7b"):
        os.environ["STARDIVE_ISLAND_INPUT"] = "1"
        spawn.side_effect = [service, client]
        client.stdin.write.reset_mock()
        local = bridge.Task()
        local.record = Mock()
        with patch("freefall.audio.windows_asr.installed", return_value=True):
            local.run({**req, "speech": "local-live", "asrModel": spec})
        client.stdin.write.assert_called_once_with(b"drive\tRaixis-Live\n")
        assert spawn.call_args_list[-2].kwargs["env"]["STARDIVE_WINDOWS_ASR"] == spec
    with patch("freefall.audio.windows_asr.installed", return_value=False):
        try:
            bridge.local_model({"asrModel": "qwen3-asr:1.7b"})
        except bridge.Failure as exc:
            assert "下载" in str(exc)
        else:
            raise AssertionError("missing local model silently accepted")
    assert spawn.call_count == 12
print("PASS account-only service, Windows live marker, answer, completion, mismatched routes blocked")

with (
    patch("freefall.audio.windows_asr.install") as install,
    patch("freefall.audio.windows_asr.installed", return_value=False),
):
    for spec in ("qwen3-asr:0.6b", "qwen3-asr:1.7b"):
        query = {"op": "asr_model", "asrModel": spec}
        assert bridge.run({**query, "action": "status"}) == {"installed": False}
        install.assert_not_called()
        bridge.run({**query, "action": "install"})
        install.assert_called_once()
        assert install.call_args.args[0] == spec
        install.reset_mock()

with patch.object(bridge, "emit") as send, patch.dict(os.environ, STARDIVE_JOURNAL="1"):
    bridge.conversation("user", "private phrase")
    bridge.conversation("agent", "private reply")
    assert [call.kwargs["row"]["role"] for call in send.call_args_list] == ["user", "agent"]
    assert "private" not in str(send.call_args_list)
print("PASS opt-in model install and content-free journal")

assert "画面" in bridge.live_problem("stopped", "command failed", "no_frame_mapping")
assert "本机" in bridge.live_problem("stopped", "command failed", "other")
assert "前台" in bridge.live_problem("stopped", "command failed", "off_target_app")
assert "找不到" in bridge.live_problem("instant", "private title", "open_not_found")
assert "不支持" in bridge.live_problem("instant", "private title", "unsupported_app")
assert "private" not in bridge.live_problem("instant", "private title")
assert "未提交" in bridge.live_problem("voice_task", "private title")
assert "还不确定" in bridge.live_problem("voice_task", "上一步的操作结果还不确定，请先确认画面。")
assert "502" in bridge.live_problem("model", "Raixis HTTP 502 (upstream HTTP 401)")
assert "429" in bridge.live_problem("model", "Raixis HTTP 429")
with patch.object(bridge, "saved_key", side_effect=AssertionError("unexpected key read")):
    task.speak_reply("disabled", task.reply_generation)
    task.reply_voice = task.live_ready = True
    task.speak_reply("interrupted", task.reply_generation - 1)
print("PASS local refusal vs upstream status, voice opt-in and cancellation")


def check_local_voice():
    import base64
    import httpx
    from freefall.audio.stt import LocalWhisper

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"text": "测试"})

    with (
        patch.dict(os.environ, FREEFALL_WHISPER_LOCAL_BASE_URL="https://example.invalid/v1"),
        patch("freefall.audio.windows_frontend.Microphone") as microphone,
        patch.object(LocalWhisper, "_client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond))),
        patch.object(bridge, "allowed_account", side_effect=AssertionError("unexpected gateway call")),
    ):
        pcm = b"\x00\x20" * 9600
        microphone.return_value.process.return_value = pcm
        req = {"speech": "whisper-local", "speechLanguage": "zh", "pcm": base64.b64encode(pcm).decode()}
        assert bridge.transcribe_voice(req, Mock())["text"] == "测试"
        assert len(requests) == 1
        assert str(requests[0].url) == "http://127.0.0.1:8178/v1/audio/transcriptions"
        assert "authorization" not in requests[0].headers
        assert b'name="language"' in requests[0].content and b"zh" in requests[0].content
        assert bridge.speech_language({"speechLanguage": "invalid"}) == ""


check_local_voice()
print("PASS Whisper loopback endpoint, no gateway, no credentials and explicit language")


def check_raixis_voice_no_confirm_popup():
    import base64

    async def fake_transcribe(model, audio):
        assert model == bridge.RAIXIS_SEED
        assert len(audio) == 19200
        return "打开计算器"

    with (
        patch("freefall.audio.windows_frontend.Microphone") as microphone,
        patch("freefall.server.windows_ui.transcribe", side_effect=fake_transcribe),
        patch.object(bridge, "allowed_account", return_value={"signed": True}) as acct,
        patch.object(bridge, "confirm", side_effect=AssertionError("unexpected confirm popup")),
    ):
        pcm = b"\x00\x20" * 9600
        microphone.return_value.process.return_value = pcm
        req = {"speech": "raixis", "pcm": base64.b64encode(pcm).decode()}
        assert bridge.transcribe_voice(req, Mock())["text"] == "打开计算器"
        acct.assert_called_once()


check_raixis_voice_no_confirm_popup()
print("PASS Raixis single-utterance voice transcribes without confirm popup")
