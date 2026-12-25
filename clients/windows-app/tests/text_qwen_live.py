"""Isolated Windows typed-text routing to Qwen Live. No desktop, model, credentials or real child process."""

import io
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

if sys.platform == "win32":
    sys.path.insert(0, str(Path(sys.executable).parents[2]))
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.modules["native"] = Mock()
import bridge  # noqa: E402

MODEL = "qwen3.8-omni-flash-realtime"
SPEC = "raixis-realtime:" + MODEL

base_req = dict(
    mode="drive",
    drive=True,
    scope="screen",
    target="pointer",
    pace=1,
    tolerance="standard",
    provider="raixis",
    speech="raixis-live",
    speechLanguage="zh",
    op="task",
    text="帮我点一下发送",
)
probe = NS(
    returncode=0,
    stdout=(
        "brain verified: it is the brain this launch started\nconnected, no screen sent\n" + bridge.RECIPIENT
    ).encode(),
)


def _run_task(req, account_data, *, service_events=None, client_stdout=None, client_code=0):
    service, client = Mock(), Mock()
    service.poll.return_value = None
    service.stdout = service_events or []
    client.poll.return_value = client.wait.return_value = client_code
    client.stdout = client_stdout or [b"SD verified\n", b"SD terminal done\n"]
    task = bridge.Task()
    task.record = Mock()

    def fake_thread(*, target, daemon=True, **_kw):
        t = Mock()
        if target == task.events:
            t.start.side_effect = task.events
        return t

    with (
        tempfile.TemporaryDirectory() as home,
        patch.dict(os.environ, HOME=home, USERPROFILE=home, STARDIVE_ISLAND_INPUT="1", STARDIVE_DESKTOP_UI="1"),
        patch.object(bridge.sp, "CREATE_NO_WINDOW", 0, create=True),
        patch.object(bridge, "screens", return_value=[dict(key="7,-1200,0,0,900", label="Sample", pointer=True)]),
        patch.object(bridge, "allowed_account", return_value=bridge._profile(account_data)),
        patch.object(bridge, "saved_key", side_effect=AssertionError("direct credential access")),
        patch.object(bridge.threading, "Thread", side_effect=fake_thread),
        patch.object(bridge.threading, "Timer"),
        patch.object(bridge.socket, "socket") as sock,
        patch.object(bridge.socket, "create_connection"),
        patch.object(bridge.sp, "run", return_value=probe),
        patch.object(bridge.sp, "Popen", side_effect=[service, client]) as spawn,
        patch.object(bridge, "emit"),
    ):
        sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 1234)
        result = task.run(req)
        return result, task, spawn, client


# 1. Pure routing helper routes only drive/guide for verified Raixis Qwen Live accounts.
assert (
    bridge.text_live_provider("raixis", "drive", bridge._profile({"credits": 10, "realtime_models": [MODEL]})) == SPEC
)
assert (
    bridge.text_live_provider("raixis", "guide", bridge._profile({"credits": 10, "realtime_models": [MODEL]})) == SPEC
)
assert (
    bridge.text_live_provider("raixis", "dry-run", bridge._profile({"credits": 10, "realtime_models": [MODEL]})) is None
)
assert (
    bridge.text_live_provider("raixis", "background", bridge._profile({"credits": 10, "realtime_models": [MODEL]}))
    is None
)
assert (
    bridge.text_live_provider("raixis", "drive", bridge._profile({"credits": 10, "realtime_available": True})) is None
)
assert bridge.text_live_provider("ark", "drive", bridge._profile({"credits": 10, "realtime_models": [MODEL]})) is None

# 2. Eligible Raixis Qwen Live typed task injects STARDIVE_TEXT_LIVE_PROVIDER with mic off,
#    while dry-run stays on the standard DryRunBackend planner without setting the env var.
result, task, spawn, client = _run_task(
    dict(base_req),
    {"credits": 30, "realtime_available": True, "realtime_models": [MODEL]},
    service_events=[b'SDUI {"event":"say","text":"\xe5\xb7\xb2\xe7\x82\xb9\xe5\x87\xbb\xe5\x8f\x91\xe9\x80\x81"}\n'],
)
client_env = spawn.call_args_list[1].kwargs["env"]
assert client_env["STARDIVE_LIVE"] == "0"
assert client_env["STARDIVE_TEXT_LIVE_PROVIDER"] == SPEC
task.record.assert_any_call("text_qwen_live")
assert result["text"] == "已点击发送"

_, task_guide, spawn_guide, _ = _run_task(
    dict(base_req, mode="guide", drive=False),
    {"credits": 30, "realtime_available": True, "realtime_models": [MODEL]},
)
assert spawn_guide.call_args_list[1].kwargs["env"]["STARDIVE_TEXT_LIVE_PROVIDER"] == SPEC
task_guide.record.assert_any_call("text_qwen_live")

_, task_dry_run, spawn_dry_run, _ = _run_task(
    dict(base_req, mode="dry-run", drive=False),
    {"credits": 30, "realtime_available": True, "realtime_models": [MODEL]},
)
client_env_dry_run = spawn_dry_run.call_args_list[1].kwargs["env"]
assert "STARDIVE_TEXT_LIVE_PROVIDER" not in client_env_dry_run
assert not any(call.args == ("text_qwen_live",) for call in task_dry_run.record.call_args_list)

# 3. Forged webview flag cannot force Qwen Live when server account lacks the model.
_, task_no_qwen, spawn_no_qwen, _ = _run_task(
    dict(base_req, qwenRealtime=True, realtime_models=[MODEL]),
    {"credits": 30, "realtime_available": True},
)
client_env_no_qwen = spawn_no_qwen.call_args_list[1].kwargs["env"]
assert "STARDIVE_TEXT_LIVE_PROVIDER" not in client_env_no_qwen

# 4. Known hosted Qwen Live Chinese errors survive bridge.problem() and Task.finish()
#    under real stardive-windows.exe terminal output (`SD terminal connection`) as well
#    as `SD terminal task_stopped` when stopped/taken over.
for hosted_msg in (
    "锐识登录已过期，请重新登录。",
    "锐识积分不足，请充值后恢复监听。",
    "请确认锐识账号已开通千问实时语音。",
    "锐识实时连接过多，请关闭其他监听后重试。",
    "锐识实时服务暂不可用，请稍后重试。",
    "锐识实时服务拒绝了请求，请检查模型权限。",
):
    assert bridge.problem(hosted_msg, "raixis") == hosted_msg

try:
    _run_task(
        dict(base_req),
        {"credits": 30, "realtime_available": True, "realtime_models": [MODEL]},
        service_events=[
            b'SDUI {"event":"problem","code":"task","text":"\xe9\x94\x90\xe8\xaf\x86\xe7\xa7\xaf\xe5\x88\x86\xe4\xb8\x8d\xe8\xb6\xb3\xef\xbc\x8c\xe8\xaf\xb7\xe5\x85\x85\xe5\x80\xbc\xe5\x90\x8e\xe6\x81\xa2\xe5\xa4\x8d\xe7\x9b\x91\xe5\x90\xac\xe3\x80\x82"}\n'
        ],
        client_stdout=[b"SD verified\n", b"SD terminal connection\n"],
        client_code=1,
    )
    raise AssertionError("expected Failure for task error on SD terminal connection")
except bridge.Failure as exc:
    assert str(exc) == "锐识积分不足，请充值后恢复监听。"

try:
    _run_task(
        dict(base_req),
        {"credits": 30, "realtime_available": True, "realtime_models": [MODEL]},
        client_stdout=[b"SD verified\n", b"SD terminal task_stopped\n"],
        client_code=1,
    )
    raise AssertionError("expected Failure for SD terminal task_stopped")
except bridge.Failure as exc:
    assert str(exc) == bridge.REASONS["task_stopped"]

# 5. Structured disambiguation question (`say` with question+options) propagates options in finish(),
#    and Task.commands forwards island `live_text` payloads only for the matching active live stream.
result_q, _, _, _ = _run_task(
    dict(base_req),
    {"credits": 30, "realtime_available": True, "realtime_models": [MODEL]},
    service_events=[
        (
            'SDUI {"event":"say","text":"要操作哪个页面？","question":true,"options":["微信","浏览器","微信"]}\n'
        ).encode(),
    ],
)
assert result_q["text"] == "要操作哪个页面？"
assert result_q["needs_input"] is True
assert result_q["options"] == ["微信", "浏览器"]

cmd_bytes = (
    '{"stream":"11111111-1111-1111-1111-111111111111","text":"  微信  "}\n'
    '{"stream":"wrong-stream","text":"浏览器"}\n'
    '{"stream":"11111111-1111-1111-1111-111111111111","text":"   "}\n'
    '{"stream":"11111111-1111-1111-1111-111111111111","live_audio":false}\n'
    '{"stream":"wrong-stream","live_audio":true}\n'
    '{"stream":"11111111-1111-1111-1111-111111111111","live_audio":true}\n'
    '{"stop":true}\n'
).encode()
live_task = bridge.Task()
live_task.live_id = "11111111-1111-1111-1111-111111111111"
live_task.live_ready = True
live_task.record = Mock()
live_task.service = Mock()
live_task.service.poll.return_value = None
live_task.service.stdin = io.BytesIO()
with (
    patch.object(bridge.sys, "stdin", NS(buffer=io.BytesIO(cmd_bytes))),
    patch.object(bridge.os, "_exit", side_effect=SystemExit(2)),
):
    try:
        live_task.commands()
    except SystemExit:
        pass
forwarded = [json.loads(line) for line in live_task.service.stdin.getvalue().decode().splitlines()]
assert forwarded == [{"live_text": "微信"}, {"live_audio": False}, {"live_audio": True}], forwarded

# 6. Windows clean muted exit (`kind=ended`) returns muted result instead of raising pipe Failure.
muted_task = bridge.Task()
muted_task.live_id = "22222222-2222-2222-2222-222222222222"
muted_task.live_ended_cleanly = True
muted_task.answers = ["已完成最后一步"]
muted_task.record = Mock()
res_muted = muted_task.finish("SD verified\nSD stop pipe\n", 1)
assert res_muted == {"text": "已完成最后一步", "muted": True}, res_muted

print("PASS Windows typed-text Qwen Live routing, error propagation, disambiguation, live_audio, and muted exit")
