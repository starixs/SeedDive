"""Isolated Windows island routing. No desktop, model, credentials or real child process."""

import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(sys.executable).parents[2]))
import bridge

req = dict(
    mode="dry-run",
    scope="screen",
    target="pointer",
    pace=1,
    tolerance="standard",
    provider="raixis",
    speech="raixis-live",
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
client.stdout.read.return_value = b"SD verified\nSD terminal done\n"
task = bridge.Task()
task.record = Mock()
with (
    patch.dict(os.environ, STARDIVE_ISLAND_INPUT="1", STARDIVE_DESKTOP_UI="1"),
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
    task.run(req)
    account.assert_called_once_with()
    assert spawn.call_args_list[0].args[0][-2:] == ["--provider", bridge.RAIXIS_SEED]
    assert spawn.call_args.kwargs["env"]["STARDIVE_LIVE"] == "1"
    assert spawn.call_args_list[0].kwargs["env"]["STARDIVE_SPEAKER"] == "session"
    client.stdin.write.assert_called_once_with(b"dry-run\tRaixis-Live\n")
    service.stdout = [
        b'SDUI {"event":"speech_stage","stage":"preview","text":"draft only"}\n',
        b'SDUI {"event":"speech_stage","stage":"preview_error"}\n',
        b'SDUI {"event":"speech_stage","stage":"unknown","text":"secret"}\n',
        b'SDUI {"event":"say","text":"blue"}\n',
        b'SDUI {"event":"live","kind":"turn","state":"done"}\n',
    ]
    task.events()
    emit.assert_any_call("live", stream=req["stream"], kind="speech", stage="preview", text="draft only")
    task.record.assert_any_call("speech_preview")
    task.record.assert_any_call("speech_preview_error")
    assert "draft only" not in str(task.record.call_args_list)
    assert "secret" not in str(emit.call_args_list) and "preview_error" not in str(emit.call_args_list)
    emit.assert_any_call("live", stream=req["stream"], kind="transcript", role="agent", final=True, text="blue")
    emit.assert_any_call("live", stream=req["stream"], kind="turn", state="done")
    for changes in [dict(provider="ark"), dict(speech="seed"), dict(mode="background")]:
        os.environ["STARDIVE_ISLAND_INPUT"] = "1"
        invalid = bridge.Task()
        invalid.record = Mock()
        try:
            invalid.run({**req, **changes})
        except bridge.Failure:
            continue
        raise AssertionError("invalid route accepted")
    assert spawn.call_count == 2
print("PASS account-only service, Windows live marker, answer, completion, mismatched routes blocked")

assert "画面" in bridge.live_problem("stopped", "command failed", "no_frame_mapping")
assert "本机" in bridge.live_problem("stopped", "command failed", "other")
assert "前台" in bridge.live_problem("stopped", "command failed", "off_target_app")
assert "502" in bridge.live_problem("model", "Raixis HTTP 502 (upstream HTTP 401)")
assert "429" in bridge.live_problem("model", "Raixis HTTP 429")
with patch.object(bridge, "saved_key", side_effect=AssertionError("unexpected key read")):
    task.speak_reply("disabled", task.reply_generation)
    task.reply_voice = task.live_ready = True
    task.speak_reply("interrupted", task.reply_generation - 1)
print("PASS local refusal vs upstream status, voice opt-in and cancellation")
