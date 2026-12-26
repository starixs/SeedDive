"""Checks with a temporary home, synthetic image and no network beyond loopback."""

import json
import os
from pathlib import Path
import secrets
import socket
import subprocess as sp
import sys
import tempfile
import time
from unittest.mock import patch

stage = Path(sys.executable).parents[2]
os.chdir(stage)
sys.path.insert(0, str(stage))
expected_edition = os.environ.get("STARDIVE_EDITION")
for key in list(os.environ):
    if key.startswith(("STARDIVE_", "FREEFALL_", "RAIXIS_", "SEEDDIVE_")) or key.endswith(("_BASE_URL", "_API_KEY")):
        del os.environ[key]
import bridge  # noqa: E402 - scrub inherited provider credentials before loading the packaged bridge

TRACE = "a13f" * 8
FAKE_KEY = "synthetic-ark-only"
DS_KEY = "synthetic-ds-only"


def fake_http(port, provider):
    import httpx
    from freefall.cli import main

    async def respond(self, request, **options):
        if provider == "deepseek":
            assert str(request.url) == "https://api.deepseek.com/chat/completions"
            assert request.headers["Authorization"] == "Bearer " + DS_KEY
            payload = json.loads(request.content)
            assert payload["model"] == "deepseek-flash" and payload["stream"]
            assert payload["thinking"] == {"type": "disabled"}
            assert "data:image/jpeg;base64," in str(payload["messages"])
            assert "describe the test image" in str(payload["messages"])
            print("fixture-request", flush=True)
            if os.environ.get("FIXTURE_SUCCESS") == "1":
                answer = 'say "sample-vision-ok"\ndone "sample-vision-ok"\n'
                event = {"choices": [{"delta": {"content": answer}, "finish_reason": "stop"}]}
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=("data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n").encode(),
                    request=request,
                )
            return httpx.Response(401, json={"error": {"message": "private-fixture " + DS_KEY}}, request=request)
        if provider == "ark":
            assert str(request.url) == "https://ark.cn-beijing.volces.com/api/v3/responses"
            assert request.headers["Authorization"] == "Bearer " + FAKE_KEY
            payload = json.loads(request.content)
            assert payload["model"] == "coze-2-2-turbo-261215"
            assert "input_image" in str(payload["input"]) and "describe the test image" in str(payload["input"])
            if os.environ.get("FIXTURE_MEMORY"):
                prompt = str(payload)
                assert "sample-pref" in prompt
                assert ("sample-vision-ok" in prompt) == (os.environ["FIXTURE_MEMORY"] == "followup")
                print("fixture-memory-ok", flush=True)
            print("fixture-request", flush=True)
            if os.environ.get("FIXTURE_SUCCESS") == "1":
                answer = 'say "sample-vision-ok"\ndone "sample-vision-ok"\n'
                events = [
                    {"type": "response.output_text.delta", "delta": answer},
                    {"type": "response.output_text.done", "text": answer},
                    {"type": "response.completed", "response": {"status": "completed"}},
                ]
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content="".join("data: " + json.dumps(e) + "\n\n" for e in events).encode(),
                    request=request,
                )
            return httpx.Response(401, text="private-fixture", request=request)
        assert request.url.host == "api.raixis.com" and request.url.path.endswith("/responses")
        payload = json.loads(request.content)
        if os.environ.get("FIXTURE_MEMORY"):
            prompt = str(payload)
            assert "sample-pref" in prompt
            assert ("sample-vision-ok" in prompt) == (os.environ["FIXTURE_MEMORY"] == "followup")
            print("fixture-memory-ok", flush=True)
        print("fixture-request", flush=True)
        if os.environ.get("FIXTURE_SUCCESS") == "1":
            answer = 'say "sample-vision-ok"\ndone "sample-vision-ok"\n'
            events = [
                {"type": "response.output_text.delta", "delta": answer},
                {"type": "response.output_text.done", "text": answer},
                {"type": "response.completed", "response": {"status": "completed"}},
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join("data: " + json.dumps(e) + "\n\n" for e in events).encode(),
                request=request,
            )
        return httpx.Response(
            502,
            headers={"x-trace-id": TRACE},
            json={"error": {"code": "upstream_model_error", "message": "模型服务暂不可用（HTTP 401）private-fixture"}},
            request=request,
        )

    httpx.AsyncClient.send = respond
    spec = {"ark": bridge.ARK_SEED, "raixis": bridge.RAIXIS_SEED, "deepseek": bridge.DEEPSEEK_FLASH}[provider]
    return main(
        [
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            port,
            "--config",
            "desktop.toml",
            "--stt",
            "off",
            "--only-named-hosted",
            "--provider",
            spec,
        ]
    )


def test_denial():
    import base64

    with patch.object(bridge, "confirm") as prompt:
        try:
            bridge.run(dict(op="voice", speech="raixis", pcm=base64.b64encode(bytes(48000))))
        except bridge.Failure as error:
            assert "声音太轻" in str(error) and not prompt.called
        else:
            raise AssertionError("silence accepted")
    req = dict(
        op="task", scope="screen", target="pointer", text="Sample", mode="background", tolerance="standard", pace=1
    )
    with (
        patch.object(bridge, "screens", return_value=[dict(key="1,0,0,10,10", label="fixture", pointer=True)]),
        patch.object(bridge, "allowed_account"),
        patch.object(bridge.Task, "commands"),
        patch.object(bridge, "confirm", return_value=False) as deny,
    ):
        t = bridge.Task()
        try:
            t.run(req)
        except bridge.Failure as error:
            assert "未共享" in str(error), error
        else:
            raise AssertionError("denial was ignored")
        assert deny.call_count == 1 and t.client is None and t.service.poll() is not None
        print("PASS real probe, simulated No, no capture client")
    for switch in ("--desktop-background", "--desktop-drive"):
        result = sp.run([bridge.CLIENT, switch, "--text", "fixture", "--yes"], capture_output=True, timeout=5)
        assert result.returncode == 2 and "未授权" in result.stderr.decode()
    print("PASS unauthorized desktop flags denied by native client")
    assert not bridge.verified(
        "brain verified: it is the brain this launch started\nconnected, no screen sent\n"
        + bridge.RECIPIENT
        + "\nhosted services extra"
    )
    with patch.object(bridge, "apps", return_value=[dict(key="12,34", label="fixture")]):
        try:
            bridge.scope(dict(scope="app", target="12,33"))
        except bridge.Failure:
            pass
        else:
            raise AssertionError("stale PID accepted")
    print("PASS changed recipient and stale instance denied")


def test_raixis_only_surface():
    req = dict(
        op="task",
        provider="ark",
        scope="screen",
        target="pointer",
        text="Sample",
        mode="background",
        tolerance="standard",
        pace=1,
    )
    with (
        patch.object(bridge, "screens", return_value=[dict(key="1,0,0,10,10", label="fixture", pointer=True)]),
        patch.object(bridge.Task, "commands"),
        patch.object(bridge, "allowed_account") as account,
        patch.object(bridge, "confirm", return_value=False) as deny,
    ):
        for provider in ("ark", "deepseek", "ollama", "not-a-provider"):
            task = bridge.Task()
            try:
                task.run(dict(req, provider=provider))
            except bridge.Failure as exc:
                assert "锐识账号" in str(exc)
                assert task.service is None and not deny.called
            else:
                raise AssertionError(f"non-raixis provider accepted: {provider}")
        for op in (
            "ark_status",
            "ark_save",
            "ark_verify",
            "ark_remove",
            "deepseek_status",
            "deepseek_save",
            "deepseek_verify",
            "deepseek_remove",
            "seed_status",
            "seed_save",
            "seed_remove",
        ):
            try:
                bridge.run(dict(op=op, key=FAKE_KEY))
            except bridge.Failure as exc:
                assert "不支持" in str(exc)
            else:
                raise AssertionError(f"removed key op accepted: {op}")
        try:
            bridge.run(dict(op="memory", provider="ark", action="read"))
        except bridge.Failure as exc:
            assert "锐识账号" in str(exc)
        else:
            raise AssertionError("non-raixis memory accepted")
        try:
            bridge.Task().run(dict(req, op="live", provider="raixis", route="ark"))
        except bridge.Failure as exc:
            assert "锐识" in str(exc)
        else:
            raise AssertionError("non-raixis live route accepted")
        assert not account.called
        print("PASS Raixis-only surface rejects Ark/DeepSeek/Seed ops and non-Raixis providers")


def test_source_surface():
    """Use the real DPAPI store and the real recipient probe, with no capture or inference."""
    req = dict(
        op="task", scope="screen", target="pointer", text="Sample", mode="background", tolerance="standard", pace=1
    )
    with (
        patch.dict(os.environ),
        patch.object(bridge, "screens", return_value=[dict(key="1,0,0,10,10", label="fixture", pointer=True)]),
        patch.object(bridge.Task, "commands"),
        patch.object(bridge, "allowed_account", side_effect=AssertionError("unexpected account lookup")),
        patch.object(bridge, "confirm", return_value=False) as deny,
    ):
        os.environ.pop("RAIXIS_ACCESS_TOKEN", None)
        for provider, key in (("ark", FAKE_KEY), ("deepseek", DS_KEY), ("ollama", None)):
            if key:
                assert bridge.run(dict(op=provider + "_save", key=key)) == {"saved": True}
                assert key.encode() not in bridge.key_path(provider).read_bytes()
                assert bridge.saved_key(provider) == key
            task = bridge.Task()
            try:
                task.run(dict(req, provider=provider, ollamaModel="qwen3-vl:4b-instruct"))
            except bridge.Failure as exc:
                assert "未共享" in str(exc), exc
            else:
                raise AssertionError("denial ignored")
            assert task.client is None and task.service.poll() is not None
            assert FAKE_KEY not in str(deny.call_args) and DS_KEY not in str(deny.call_args)
        assert deny.call_count == 3
        with patch.object(bridge, "confirm", return_value=True):
            for provider in ("ark", "deepseek"):
                assert bridge.run(dict(op=provider + "_remove")) == {"saved": False}
                assert bridge.saved_key(provider) is None
        print("PASS source DPAPI and direct / local model probes without Raixis login")


def test_note_versions():
    from freefall.app_notes import AppNotes, notes_version

    with (
        tempfile.TemporaryDirectory() as home,
        patch.object(Path, "home", return_value=Path(home)),
        patch.object(bridge, "apps", return_value=[{"label": "Sample"}]),
    ):
        req = dict(op="notes", app="Sample")
        other = AppNotes.in_data_dir(Path(home) / ".stardive")
        bridge.run(dict(req, action="add", text="first"))
        page = bridge.run(dict(req, action="add", text="second"))
        version = page["versions"]["Sample"]
        assert version == notes_version(["first", "second"])
        other.remove_line("Sample", 0)
        edit = dict(req, action="update", index=0, text="draft", ifVersion=version)
        assert bridge.run(edit) == {"conflict": True}
        assert other.all() == {"Sample": ["second"]}

        version = bridge.run(dict(req, action="read"))["versions"]["Sample"]
        other.add("Sample", "new")
        delete = dict(req, action="remove_line", index=0, ifVersion=version)
        assert bridge.run(delete) == {"conflict": True}
        assert bridge.run(dict(req, action="remove", ifVersion=version)) == {"conflict": True}
        assert other.all() == {"Sample": ["second", "new"]}

        version = bridge.run(dict(req, action="read"))["versions"]["Sample"]
        other.add("Other", "unrelated")
        result = bridge.run(dict(delete, ifVersion=version))
        assert result["notes"] == {"Sample": ["new"], "Other": ["unrelated"]}


def test_terminal():
    done = "SD verified\nSD refused\nSD accepted\nSD terminal done\n"
    for msg in ("say: stopped: example", "log: capture stopped: guard", "c_1 ok=false", "say: ok=false"):
        assert bridge.terminal(msg + "\n" + done, 0) == "done"
    for line, code, expected in (
        ("SD terminal escape", 0, "escape"),
        ("SD stop pipe\nSD terminal escape", 0, "pipe"),
        ("SD stop monitor\nSD terminal escape", 0, "monitor"),
        ("SD terminal denied", 2, "denied"),
        ("SD error capture", 1, "capture"),
        ("SD terminal timeout\nSD error connection", 1, "timeout"),
        ("SD terminal done", 0, "connection"),
        (done, 1, "connection"),
        (done + done, 0, "connection"),
        ("SD verified\nSD refused\nSD terminal done", 0, "refused"),
    ):
        assert bridge.terminal(line, code) == expected
    task = bridge.Task()
    task.failure = "private-fixture"
    task.problem_code = "error"
    task.answers = ["private-fixture stopped: ok=false"]
    assert task.finish(done, 0)["text"] == task.answers[0]
    try:
        task.finish("SD terminal task_stopped\n", 1)
    except bridge.Failure as e:
        assert str(e) == task.failure
    else:
        raise AssertionError("error swallowed")
    log = (Path.home() / ".stardive" / "desktop-last.json").read_text()
    assert "model_error" in log and "private-fixture" not in log
    print("PASS typed terminal, recovery, denial, monitor, EOF, timeout and private log")


def test_transport(provider, success=False, *, memory=False, previous=None):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    url = "ws://127.0.0.1:" + port + "/v1/session"
    env = dict(
        os.environ,
        FREEFALL_OWNER_TOKEN=secrets.token_hex(32),
        FREEFALL_OWNER_BRAIN=url,
        FREEFALL_EXIT_WITH_APP="1",
        STARDIVE_DESKTOP_UI="1",
        RAIXIS_ACCESS_TOKEN="synthetic-only",
    )
    # The child clears inherited variables before loading the test transport.
    if memory:
        env["FIXTURE_MEMORY"] = "followup" if previous else "first"
    env["FIXTURE_PORT"] = port
    env["FIXTURE_OWNER"] = env["FREEFALL_OWNER_TOKEN"]
    env["FIXTURE_PROVIDER"] = provider
    env["FIXTURE_SUCCESS"] = "1" if success else "0"
    with sp.Popen(
        [sys.executable, "-I", "-B", "-X", "utf8", "-u", Path(__file__).resolve(), "serve"],
        env=env,
        stdin=sp.PIPE,
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
    ) as child:
        try:
            if previous:
                child.stdin.write((json.dumps(previous) + "\n").encode())
                child.stdin.flush()
            for _ in range(100):
                assert child.poll() is None
                try:
                    with socket.create_connection(("127.0.0.1", int(port)), 0.1):
                        break
                except OSError:
                    time.sleep(0.1)
            result = sp.run(
                [
                    bridge.CLIENT,
                    "--brain",
                    url,
                    "--fake",
                    "--mode",
                    "drive",
                    "--seconds",
                    "14",
                    "--yes",
                    "--text",
                    "describe the test image",
                ],
                env=env,
                capture_output=True,
                timeout=20,
            )
        finally:
            child.stdin.close()
            try:
                child.wait(5)
            except sp.TimeoutExpired:
                child.kill()
                child.wait()
        lines = child.stdout.read().decode().splitlines()
        events = [json.loads(line[5:]) for line in lines if line.startswith("SDUI ")]
        errors = [bridge.problem(e["text"], provider) for e in events if e["event"] == "problem"]
        print(
            "mock HTTP requests",
            lines.count("fixture-request"),
            "client",
            result.returncode,
            "events",
            [e["event"] for e in events],
            "errors",
            errors,
        )
        assert lines.count("fixture-request") == 1
        assert "private-fixture" not in str(events) and FAKE_KEY not in str(events) and DS_KEY not in str(events)
        if success:
            assert result.returncode == 0 and not errors
            assert any(e["event"] == "say" and e["text"] == "sample-vision-ok" for e in events)
            print("PASS mocked", provider, "SSE response reached desktop")
            if memory:
                assert "fixture-memory-ok" in lines
                return next(e["value"] for e in events if e["event"] == "private_context")
            return
        if provider == "deepseek":
            assert any("DeepSeek" in err and "401" in err for err in errors)
            print("PASS DeepSeek mock visual request, auth denial, no fallback")
            return
        if provider == "ark":
            assert any("方舟" in err and "401" in err and "锐识" not in err for err in errors)
            print("PASS synthetic vision request to mocked Ark Beijing, no fallback or body disclosure")
            return
        assert any("502 / 401" in err and TRACE in err for err in errors)
        for invalid in ("private-fixture", TRACE + "a", TRACE + "\nprivate-fixture"):
            msg = bridge.problem("Raixis HTTP 502 (upstream HTTP 401) trace=" + invalid)
            assert "追踪号" not in msg and "private-fixture" not in msg
        assert "登录" in bridge.problem("Raixis HTTP 401")
        assert "private-fixture" not in str(events)
        print("PASS local Raixis error replay, no retry or body disclosure")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        provider = os.environ["FIXTURE_PROVIDER"]
        os.environ.update(
            STARDIVE_DESKTOP_UI="1", FREEFALL_EXIT_WITH_APP="1", FREEFALL_OWNER_TOKEN=os.environ.pop("FIXTURE_OWNER")
        )
        if os.environ.get("FIXTURE_MEMORY"):
            os.environ["STARDIVE_MEMORY_PROVIDER"] = provider
            if os.environ["FIXTURE_MEMORY"] == "followup":
                os.environ["STARDIVE_CONTEXT_PIPE"] = "1"
        if provider == "ark":
            os.environ["ARK_API_KEY"] = FAKE_KEY
        elif provider == "deepseek":
            os.environ["DEEPSEEK_API_KEY"] = DS_KEY
            os.environ["FREEFALL_DEEPSEEK_BASE_URL"] = "https://fixture.invalid"
        else:
            os.environ["RAIXIS_ACCESS_TOKEN"] = "synthetic-only"
        sys.exit(fake_http(os.environ["FIXTURE_PORT"], provider))
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(USERPROFILE=home, HOME=home, STARDIVE_DESKTOP_UI="1", RAIXIS_ACCESS_TOKEN="synthetic-only")
        test_note_versions()
        test_terminal()
        test_denial()
        test_transport("raixis")
        test_transport("raixis", success=True)
        if expected_edition:
            assert bridge.is_official_build() == (expected_edition == "official")
        if bridge.is_official_build():
            test_raixis_only_surface()
        else:
            test_source_surface()
            for provider in ("ark", "deepseek"):
                test_transport(provider)
                test_transport(provider, success=True)
        memory = dict(op="memory", provider="raixis")
        bridge.run(dict(memory, action="toggle", enabled=True))
        bridge.run(dict(memory, action="add", text="sample-pref"))
        carried = test_transport("raixis", success=True, memory=True)
        assert "sample-vision-ok" in str(carried)
        test_transport("raixis", success=True, memory=True, previous=carried)
        assert bridge.run(dict(memory, action="read"))["tasks"] == ["describe the test image"]
        assert not bridge.run(dict(memory, action="clear"))["tasks"]
        print("PASS packaged memory and follow-up across two fresh services, synthetic screen only")
