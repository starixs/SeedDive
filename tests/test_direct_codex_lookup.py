"""Commands already supplied by Live, MCP or Insert never need a Codex planner."""

import asyncio

import pytest
from test_live import local_session

from freefall.live.agent import LiveAgent
from freefall.live.fake import FakeLiveBackend
from freefall.providers import chatgpt
from freefall.server import session as session_module


@pytest.mark.parametrize("spec", ["chatgpt:", "codex:default"])
def test_direct_commands_do_not_look_for_codex(monkeypatch, spec):
    lookups = []
    monkeypatch.setattr(chatgpt, "find_codex", lambda cfg: lookups.append(cfg.codex_bin))

    async def run():
        session, _ = local_session()
        session.cfg.provider = spec
        session.local = False  # in-memory dry-run client
        sent = []

        async def emit(kind, **data):
            if kind == "computer.commands":
                for cmd in data["cmds"]:
                    assert cmd["mode"] == "drive"
                    sent.append(cmd["line"])
                    session.resolve(cmd["cmd_id"], {"ok": True, "at": 1})

        session.emit = emit
        agent = LiveAgent(session, FakeLiveBackend(), None, None)
        try:
            assert (await agent.tool_act(["press tab", "press right"]))["ok"]
            assert await session.call("act", lines=["press down"]) == ["press down (ok)"]
            await (await session.insert_answer("hello"))
            assert sent == ["press tab", "press right", "press down", 'type "hello"']
            assert not lookups
            # A real planning task still resolves the configured executable.
            planner = session.brain(planning=True).provider
            assert planner.codex_bin is None and lookups == [session.cfg.codex_bin]
        finally:
            await agent.close()
            await session.close()

    asyncio.run(run())


def test_direct_commands_still_require_the_configured_decider(monkeypatch):
    def unavailable(*args):
        raise ValueError("decider unavailable")

    monkeypatch.setattr(session_module, "get_decider", unavailable)

    async def run():
        session, _ = local_session()
        session.cfg.provider = "chatgpt:"
        try:
            with pytest.raises(ValueError, match="decider unavailable"):
                await session.live_act(["press tab"])
            assert not session.acting
        finally:
            await session.close()

    asyncio.run(run())
