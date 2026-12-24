import asyncio
import time
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest
from brain_host import as_brain_host
from test_hosted_tasks import hosted
from test_control_choices import table, row
from freefall.commands import parse_line
from freefall.server.dispatch import WireGate


@pytest.mark.parametrize(
    "role,title,expected",
    [
        ("AXTab", "概览", "allow"),
        ("AXDisclosureTriangle", "详情", "allow"),
        ("AXButton", "发送", "allow"),
        ("AXButton", "删除", "confirm"),
        ("AXLink", "付款", "confirm"),
        ("AXLink", "网站", "allow"),
        ("AXButton", "详情", "allow"),
    ],
)
def test_user_controls_are_classified_without_remote_scoring(monkeypatch, role, title, expected):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode="drive") as (s, _, messages):
            s.platform = None
            s.capabilities = set(s.capabilities) | {"ax.controls"}
            s.current = 3
            s.user_tasks.add(3)
            s.consent = True

            async def slow(*args, **kw):
                await asyncio.sleep(1.2)
                raise ValueError("fixture")

            decider = SimpleNamespace(name="structured:ark:fixture", decide=AsyncMock(side_effect=slow))
            gate = WireGate(s, decider)
            gate.control_table = table(row(1, title, role))
            cmd = parse_line("press #1", elements=gate.control_table)
            gate.control_command = cmd.raw
            t = time.monotonic()
            v = await gate.assess(cmd)
            assert time.monotonic() - t < 0.5
            assert v.action == expected
            decider.decide.assert_not_awaited()
            assert not v.fast
            gate.control_command = "press #9"
            assert not gate.verified_control(cmd, ())
            assert not gate.verified_control(cmd, ("cmd",))

    asyncio.run(run())


def test_no_remote_check_or_late_decision_when_local_target_is_stale(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode="drive") as (s, _, messages):
            s.platform = None
            s.capabilities = set(s.capabilities) | {"ax.controls"}
            s.current = 1
            s.user_tasks.add(1)
            s.consent = True
            decider = SimpleNamespace(name="fixture", decide=AsyncMock())
            gate = WireGate(s, decider)
            cmd = parse_line("press #1", elements=table(row(1, "详情")))
            gate.unverified_target = cmd
            assert (await gate.assess(cmd)).action == "deny"
            decider.decide.assert_not_awaited()

    asyncio.run(run())
