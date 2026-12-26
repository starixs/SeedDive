"""One approval belongs to one displayed prompt and one completed model reply."""

import asyncio

import pytest

import brain_host
from freefall.live.qwen_direct import QwenDirectLiveAgent
from test_skydive_gate_convergence import _FakeMacWS, _ScriptedAdapter, _jpeg, _make_mac_session, _push_frame


@pytest.fixture(autouse=True)
def _pin_host(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")


def _scenario(adapter):
    holder = [None]

    def respond(ws, session, item):
        now = session.clock.now()
        if item.get("confirm_token") is None:
            result = {
                "ok": False,
                "error": "local_ax_guard_confirm",
                "observed": {
                    "via": "none",
                    "posted": "0",
                    "confirm_token": "cfm_fixture",
                    "confirm_summary": "确认删除项目？",
                },
            }
        else:
            result = {"ok": True, "observed": {"via": "hid-events"}}
        session.resolve(item["cmd_id"], dict(result, cmd_id=item["cmd_id"], at=now))
        if result["ok"]:
            ws.seq += 1
            _push_frame(session, ws.seq, 640, 400, _jpeg(640, 400, (180, 180, 180)), ts=now + 0.02)

    client = _FakeMacWS(holder, on_command=respond)
    session = holder[0] = _make_mac_session(client)
    agent = session.live = QwenDirectLiveAgent(
        session, adapter=adapter, max_steps=4, heartbeat_s=0.06, db_path=":memory:"
    )
    _push_frame(session, 1, 640, 400, _jpeg(640, 400, (30, 30, 30)))
    return agent, client


async def _ask(agent, client):
    await agent.start()
    await agent._run_utterance(bytes(640))
    assert len(client.commands) == 1 and client.commands[0].get("confirm_handoff") is True
    assert client.answers[-1]["kind"] == "question"
    assert agent._pending_confirm is not None
    return agent._pending_confirm


@pytest.mark.parametrize(
    "completion",
    [
        "valid",
        "late_cancel",
        "error",
        "deny",
        "duplicate",
        "other_action",
        "extra_text",
        "transcript_cancel",
        "wrong_action",
    ],
)
def test_audio_approval_is_one_complete_undisputed_reply(completion):
    async def run():
        class Decisions(_ScriptedAdapter):
            async def stream_turn(self, **kwargs):
                if self.idx != 1:
                    async for delta in super().stream_turn(**kwargs):
                        yield delta
                    return
                self.idx += 1
                yield "confirm_"
                yield "allow\n"
                # A complete line can precede the final status or a correction.
                arrived.extend(client.commands)
                if completion == "late_cancel":
                    self.last_telemetry.cancelled = True
                elif completion == "error":
                    self.last_telemetry.error = "InvalidParameter"
                elif completion == "deny":
                    yield "confirm_deny\n"
                elif completion == "duplicate":
                    yield "confirm_allow\n"
                elif completion == "other_action":
                    yield "click 100 200\n"
                elif completion == "extra_text":
                    yield "this was only an example\n"
                elif completion == "transcript_cancel":
                    self.last_telemetry.transcript = "请不要删除"
                elif completion == "wrong_action":
                    self.last_telemetry.transcript = "确认支付"

        arrived = []
        adapter = Decisions(["click 500 500", "", "done 已完成"])
        agent, client = _scenario(adapter)
        try:
            await _ask(agent, client)
            await agent._run_utterance(bytes(640))
            assert len(arrived) == 1 and "confirm_token" not in arrived[0]
            tokens = [item["confirm_token"] for item in client.commands if item.get("confirm_token")]
            assert tokens == (["cfm_fixture"] if completion == "valid" else [])
            assert len(client.commands) == (2 if completion == "valid" else 1)
            if completion == "valid":
                assert client.answers[-1]["text"] == "已完成"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["generation", "display", "age", "clock_rollback", "during_reply", "new_prompt"])
def test_reply_does_not_transfer_to_a_new_surface_or_expired_prompt(change):
    async def run():
        def on_turn(index):
            if index == 1:
                if change == "during_reply":
                    original.created_at -= 301
                elif change == "new_prompt":
                    from dataclasses import replace

                    agent._pending_confirm = replace(original, token="cfm_new")

        agent, client = _scenario(_ScriptedAdapter(["click 500 500", "confirm_allow", "done ok"], on_turn))
        try:
            original = await _ask(agent, client)
            if change == "generation":
                agent.s._frame_generation += 1
                _push_frame(agent.s, 2, 640, 400, _jpeg(640, 400, (20, 20, 20)))
            elif change == "display":
                agent.s.display = 2
                _push_frame(agent.s, 2, 640, 400, _jpeg(640, 400, (20, 20, 20)), display=2)
            elif change == "age":
                original.created_at -= 301
            elif change == "clock_rollback":
                original.created_at += 60
            if change in ("during_reply", "new_prompt"):
                await agent._run_utterance(bytes(640))
            else:
                await agent._run_utterance(None, "允许本次", text_input=True)
            assert len(client.commands) == 1 and not client.commands[0].get("confirm_token")
            if change == "new_prompt":
                assert agent._pending_confirm and agent._pending_confirm.token == "cfm_new"
            else:
                assert agent._pending_confirm is None
            assert not agent._busy
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "changed", [{"posted": "1"}, {"via": "hid-events"}, {"posted": None}, {"confirm_summary": " "}]
)
def test_only_a_definite_zero_delivery_can_request_approval(changed):
    async def run():
        agent, client = _scenario(_ScriptedAdapter(["click 500 500", "done ok"]))

        def uncertain(_ws, session, item):
            observed = {"via": "none", "posted": "0", "confirm_token": "cfm_one", "confirm_summary": "删除？"}
            observed.update(changed)
            session.resolve(item["cmd_id"], {"ok": False, "error": "local_ax_guard_confirm", "observed": observed})

        client.on_command = uncertain
        try:
            await agent.start()
            await agent._run_utterance(bytes(640))
            assert len(client.commands) == 1
            assert agent._pending_confirm is None
            assert not any(row.get("options") for row in client.answers)
        finally:
            await agent.close()

    asyncio.run(run())


def test_approval_queued_while_prompt_is_being_delivered_is_not_fresh():
    async def run():
        agent, client = _scenario(_ScriptedAdapter(["click 500 500", "done ok"]))
        emit = client.send
        early = []

        async def watch(raw):
            if agent._pending_confirm is not None and not early:
                early.append(agent._capture_authority())
            await emit(raw)

        client.send = watch
        try:
            original = await _ask(agent, client)
            assert len(early) == 1
            await agent._run_utterance(None, "允许本次", text_input=True, authority=early[0])
            assert len(client.commands) == 1 and agent._pending_confirm is original
            await agent._run_utterance(None, "允许本次", text_input=True)
            assert [cmd.get("confirm_token") for cmd in client.commands] == [None, "cfm_fixture"]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("reply", ["确认支付", "确认发送", "发吧", "send it", "确认删除"])
def test_action_specific_reply_must_agree_with_the_prompt(reply):
    async def run():
        agent, client = _scenario(_ScriptedAdapter(["click 500 500", "done ok"]))
        try:
            await _ask(agent, client)
            await agent._run_utterance(None, reply, text_input=True)
            if reply != "确认删除":
                assert len(client.commands) == 1
                assert client.answers[-1].get("kind") == "question"
                assert agent._pending_confirm is not None
                await agent._run_utterance(None, "允许本次", text_input=True)
            assert [cmd.get("confirm_token") for cmd in client.commands] == [None, "cfm_fixture"]
            assert agent._pending_confirm is None
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "response",
    [
        "click 200 300\nconfirm_deny",
        "click 200 300\nconfirm_allow",
        "confirm_deny\nconfirm_allow",
        "confirm_deny",
        "confirm_allow extra\nclick 200 300",
        ">confirm_deny\nclick 200 300",
        "click 200 300\nCONFIRM_ALLOW!!!",
        "confirm_deny now\nclick 200 300",
        "confirm_allow.\nclick 200 300",
        "confirm_allow\\nfoo\nclick 200 300",
    ],
)
def test_no_line_in_a_mixed_confirmation_can_act(response):
    async def run():
        agent, client = _scenario(_ScriptedAdapter(["click 500 500", response, "done ok"]))
        try:
            await _ask(agent, client)
            await agent._run_utterance(bytes(640))
            assert len(client.commands) == 1
            assert agent._pending_confirm is None
            if response == "confirm_deny":
                assert client.answers[-1]["text"] == "已取消该操作。"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["before_dispatch", "on_wire", "delivery_error"])
def test_confirm_request_expires_while_awaiting_dispatch_or_delivery(phase, monkeypatch):
    async def run():
        agent, client = _scenario(_ScriptedAdapter(["click 500 500", "done ok"]))
        try:
            if phase == "delivery_error":
                await agent.start()
                emit = agent._emit_reply

                async def broken(*args, **kwargs):
                    if kwargs.get("kind") == "question":
                        raise asyncio.CancelledError
                    return await emit(*args, **kwargs)

                monkeypatch.setattr(agent, "_emit_reply", broken)
                with pytest.raises(asyncio.CancelledError):
                    await agent._run_utterance(bytes(640))
                assert agent._pending_confirm is None and not agent._pending_ask_options
            else:
                original = await _ask(agent, client)
                name = "live_act" if phase == "on_wire" else "_get_latest_frame"
                obj = agent.s if phase == "on_wire" else agent
                previous = getattr(obj, name)

                async def expire(*args, **kwargs):
                    original.created_at -= 301
                    return await previous(*args, **kwargs)

                monkeypatch.setattr(obj, name, expire)
                await agent._run_utterance(None, "允许本次", text_input=True)
                assert agent._pending_confirm is None
            assert len(client.commands) == 1
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "source,reply",
    [
        ("typed", "请不要删除"),
        ("typed", "不用支付了"),
        ("typed", "don't send it"),
        ("local", "先别发了"),
        ("local", "不要提交。"),
        ("remote", "取消"),
        ("remote", "请不要删除"),
        ("remote", "do not delete"),
        ("remote", "允许本次"),
        ("remote", "确认支付"),
    ],
)
def test_a_decision_is_not_a_new_desktop_command(source, reply):
    """A provider's ordinary action must not override the response to a question."""

    async def run():
        class WrongAction(_ScriptedAdapter):
            async def stream_turn(self, **kwargs):
                async for delta in super().stream_turn(**kwargs):
                    if self.idx == 2 and source == "remote":
                        self.last_telemetry.transcript = reply
                    yield delta

        agent, client = _scenario(WrongAction(["click 500 500", "click 300 200", "done ok"]))
        try:
            await _ask(agent, client)
            if source == "typed":
                await agent._run_utterance(None, reply, text_input=True)
            else:
                await agent._run_utterance(bytes(640), local_transcript=reply if source == "local" else "")
            assert len(client.commands) == 1
            assert not agent._pending_confirm and not agent._busy
        finally:
            await agent.close()

    asyncio.run(run())


def test_new_spoken_instruction_can_retire_the_old_prompt_without_replaying_it():
    async def run():
        class NewTask(_ScriptedAdapter):
            async def stream_turn(self, **kwargs):
                async for delta in super().stream_turn(**kwargs):
                    if self.idx == 2:
                        self.last_telemetry.transcript = "改为打开另一个项目"
                    yield delta

        agent, client = _scenario(NewTask(["click 500 500", "click 300 200", "done ok"]))
        try:
            old = await _ask(agent, client)
            await agent._run_utterance(bytes(640))
            assert len(client.commands) == 2
            assert client.commands[0]["line"] != client.commands[1]["line"]
            assert not any(c.get("confirm_token") for c in client.commands)
            assert agent._pending_confirm and agent._pending_confirm.marker is not old.marker
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("consumed", ["approved", "cancelled", "revoked"])
@pytest.mark.parametrize("queued", ["text", "voice"])
def test_already_bound_answer_cannot_become_a_fresh_instruction(consumed, queued):
    async def run():
        adapter = _ScriptedAdapter(["click 500 500", "done ok", "click 300 200"])
        agent, client = _scenario(adapter)
        try:
            await _ask(agent, client)
            # A second response has already acquired the same marker before
            # the first one retires the prompt or the user revokes the task.
            captured = agent._capture_authority()
            if consumed == "revoked":
                agent.revoke_memory()
            else:
                reply = "允许本次" if consumed == "approved" else "取消"
                await agent._run_utterance(None, reply, text_input=True)
            assert agent._pending_confirm is None
            expected_count = 2 if consumed == "approved" else 1
            assert len(client.commands) == expected_count
            observed = len(adapter.seen_texts)
            adapter.replies = ["click 300 200"]
            if queued == "text":
                await agent._run_utterance(None, "允许本次", text_input=True, authority=captured)
            else:
                await agent._run_utterance(bytes(640), authority=captured)
            assert len(adapter.seen_texts) == observed
            assert len(client.commands) == expected_count
            assert not agent._pending_confirm and not agent._busy
        finally:
            await agent.close()

    asyncio.run(run())


def test_overlap_with_undelivered_prompt_is_still_stale_after_prompt_disappears():
    async def run():
        adapter = _ScriptedAdapter(["click 500 500", "click 300 200"])
        agent, client = _scenario(adapter)
        emit = client.send
        captured = []

        async def watch(raw):
            if agent._pending_confirm is not None and not captured:
                captured.append(agent._capture_authority())
            await emit(raw)

        client.send = watch
        try:
            await _ask(agent, client)
            await agent._run_utterance(None, "取消", text_input=True)
            assert len(captured) == 1 and agent._pending_confirm is None
            await agent._run_utterance(None, "允许本次", text_input=True, authority=captured[0])
            assert len(client.commands) == len(adapter.seen_texts) == 1
        finally:
            await agent.close()

    asyncio.run(run())


def test_unrelated_typed_request_can_intentionally_retire_prompt_and_reach_model():
    async def run():
        adapter = _ScriptedAdapter(["click 500 500", "done 看到了"])
        agent, client = _scenario(adapter)
        try:
            await _ask(agent, client)
            await agent.run_text_once("左上角是什么颜色？")
            assert agent._pending_confirm is None and len(client.commands) == 1
            assert len(adapter.seen_texts) == 2 and client.answers[-1]["text"] == "看到了"
        finally:
            await agent.close()

    asyncio.run(run())
