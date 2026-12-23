"""A recovered capture cannot establish the effect of a pre-hold click."""

import asyncio

import pytest

from freefall.live.qwen_direct import QwenDirectLiveAgent
from test_qwen_direct_session import _StubAdapter
from test_qwen_live_control import Client


@pytest.mark.parametrize("scope_changed", [True, False])
def test_click_receipt_requires_same_capture_generation(scope_changed, monkeypatch):
    async def run():
        client = Client("frozen")
        s = client.session
        adapter = _StubAdapter(["click 500 500\n", "type next\n", "done checked\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        wait_change = s.ring.wait_change_after

        async def after_ack(*args):
            if scope_changed and len(client.commands) == 1:
                s.note_frames_held("scope_changed")
                s.note_frames_held(None)
            client.frame(len(client.commands) + 1)
            return await wait_change(*args)

        monkeypatch.setattr(s.ring, "wait_change_after", after_ack)
        await agent.start()
        try:
            client.frame(1)
            await agent._run_utterance(bytes(640))
            assert s.frame_hold() is None
            if scope_changed:
                assert client.commands == ["click 320 200"]
                assert agent._unconfirmed == "click->effect_unknown"
                assert agent._unknown_lines == {"click 320 200"}
                assert len(adapter.turn_texts) == 1
            else:
                assert client.commands == ["click 320 200", 'type "next"']
                assert client.answers == ["未能核实文字是否写入目标输入框。\n模型回复「checked」"]
                assert agent._unknown_lines == {'type "next"'}
        finally:
            await agent.close()

    asyncio.run(run())
