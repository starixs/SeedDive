"""Owner-initiated actions must never queue a second model call for approval."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from brain_host import as_brain_host

from freefall.commands import parse_line
from freefall.config import Config
from freefall.server.dispatch import WireGate
from freefall.safety.gate import TypedLine


@pytest.fixture(autouse=True)
def mac_host(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def user_gate(mode="drive", **changes):
    session = dict(
        owner=True,
        mode=mode,
        current=1,
        user_tasks={1},
        consent=True,
        capabilities={"ax.controls"},
        platform="macos",
        cfg=Config(),
        state={},
        held=set(),
        typed_line=TypedLine(),
        stopping=False,
        _closed=False,
    )
    session.update(changes)
    decider = SimpleNamespace(name="structured:ark:test", decide=AsyncMock(return_value=[]))
    return WireGate(SimpleNamespace(**session), decider)


@pytest.mark.parametrize("mode", ["drive", "background", "dry-run", "guide"])
@pytest.mark.parametrize(
    "line,task",
    [
        ('open "飞书"', "切到飞书"),
        ("click 20 30", "点一下前台窗口的详情"),
        ("double 20 30", "打开归档文件夹"),
        ('type "苹果"', "在搜索框里输入苹果"),
        ("press cmd+l", "选中地址栏"),
    ],
)
def test_clear_request_has_no_second_model_or_authorization(mode, line, task):
    gate = user_gate(mode)
    verdict = asyncio.run(gate.assess(parse_line(line), context=f"Task: {task}\nRecent: 删除"))
    gate.decider.decide.assert_not_awaited()
    assert verdict.action == "allow"


@pytest.mark.parametrize(
    "line,task,targets",
    [
        ("click 20 30", "打开详情", [dict(role="AXButton", title="支付")]),
        ("click 20 30", "点击这里", [dict(role="AXButton", title="扣费")]),
        ("click 20 30", "确认", [dict(role="AXButton", title="OK", dialog="删除文件")]),
        ("click 20 30", "购买这个商品", []),
        ("click 20 30", "把这份文件删掉", []),
        ("click 20 30", "付款", [dict(role="AXButton", title="确定")]),
        ("press return", "提交", [dict(role="AXButton", title="立即支付")]),
        ("press cmd+delete", "移除文件", []),
        ("press delete", "删除这一行", []),
        ("click 20 30", "点击这里", [dict(role="AXButton", title="Pay now")]),
        ("click 20 30", "点击这里", [dict(role="AXButton", title="清空废纸篓")]),
        ("click 20 30", "点击这里", [dict(role="AXButton", title="立即续费")]),
        ("click 20 30", "点击这里", [dict(role="AXButton", title="Remove", id="btn_delete")]),
    ],
)
def test_high_risk_is_still_confirmed_without_model(line, task, targets):
    gate = user_gate()
    verdict = asyncio.run(gate.assess(parse_line(line), context="Task: " + task, targets=targets))
    gate.decider.decide.assert_not_awaited()
    assert verdict.action == "confirm"


@pytest.mark.parametrize(
    "changes",
    [
        dict(owner=False),
        dict(user_tasks=set()),
        dict(capabilities=set()),
        dict(platform="windows"),
        dict(consent=False),
    ],
)
def test_external_or_unscoped_action_keeps_existing_checks(monkeypatch, changes):
    as_brain_host(monkeypatch, changes.get("platform", "macos"))
    gate = user_gate(**changes)
    v = asyncio.run(gate.assess(parse_line("click 10 20")))
    gate.decider.decide.assert_awaited_once()
    assert v.action == "confirm"


@pytest.mark.parametrize(
    "line,task,targets",
    [
        ("click 20 30", "把消息发给小王", [dict(role="AXButton", title="发送")]),
        ("click 20 30", "提交", [dict(role="AXButton", title="提交")]),
        ("click 20 30", "允许", [dict(role="AXButton", title="允许")]),
        ("click 20 30", "发送付款提醒", [dict(role="AXButton", title="发送")]),
        ("click 20 30", "取消付款", [dict(role="AXButton", title="取消", dialog="确认付款")]),
        ("click 20 30", "打开支付设置", [dict(role="AXButton", title="支付设置")]),
        ("press cmd+w", "关闭前台页面", []),
        ("press cmd+q", "退出", []),
        ("press cmd+return", "发送", []),
        ("press cmd+shift+d", "发送", []),
        ("press return", "发给小王", []),
        ('type "确认付款"', "输入确认付款", []),
        ('type "abc"', "填入", [dict(role="AXSecureTextField", secure=True)]),
        ('open "mailto:test@example.org"', "发邮件", []),
    ],
)
def test_non_spending_non_deletion_never_asks(line, task, targets):
    gate = user_gate()
    cmd = parse_line(line)
    gate.confirm = AsyncMock(return_value=False)

    async def check():
        v = await gate.assess(cmd, context="Task: " + task, targets=targets)
        return await gate.finalize(cmd, v)

    gate.s.emit = AsyncMock()
    gate.s.cmd_id = 1
    assert asyncio.run(check()).action == "allow"
    gate.confirm.assert_not_awaited()
    gate.decider.decide.assert_not_awaited()


def test_denial_and_takeover_still_block():
    gate = user_gate()
    assert asyncio.run(gate.assess(parse_line('type "sudo rm -rf /"'))).action == "deny"
    gate.s.stopping = True
    assert asyncio.run(gate.assess(parse_line("click 10 20"))).action == "deny"
    gate.decider.decide.assert_not_awaited()


@pytest.mark.parametrize(
    "task,expected",
    [
        ("帮我把这个文件删了", "confirm"),
        ("把这个文件删一下", "confirm"),
        ("发个红包", "confirm"),
        ("发送付款提醒", "allow"),
        ("发送删除通知", "allow"),
        ("查看支付记录", "allow"),
        ("点击立即扣款", "confirm"),
        ("点击付款", "confirm"),
    ],
)
def test_pixel_request_uses_current_operation(task, expected):
    gate = user_gate()
    verdict = asyncio.run(gate.assess(parse_line("click 20 30"), context=f"Task: {task}\nRecent: 删除"))
    assert verdict.action == expected
    gate.decider.decide.assert_not_awaited()


@pytest.mark.parametrize("target", ["立即支付", "删除", "发送红包", "Move to Trash"])
def test_sensitive_target_still_asks_when_task_only_mentions_sending(target):
    gate = user_gate()
    cmd = parse_line("click 20 30")
    gate.confirm = AsyncMock(return_value=False)
    gate.s.emit = AsyncMock()
    gate.s.cmd_id = 1

    async def run():
        v = await gate.assess(cmd, context="Task: 发送通知", targets=[dict(role="AXButton", title=target)])
        return await gate.finalize(cmd, v)

    assert asyncio.run(run()).action == "deny"
    gate.confirm.assert_awaited_once()
    gate.decider.decide.assert_not_awaited()
