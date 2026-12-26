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


@pytest.mark.parametrize("mode", ["drive", "background"])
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


def windows_desktop_gate(mode="drive", *, live_step=None, **changes):
    session = dict(
        owner=True,
        desktop=SimpleNamespace(),
        private_capture=False,
        mode=mode,
        current=1,
        user_tasks={1},
        consent=True,
        capabilities=set(),
        platform="windows",
        cfg=Config(),
        state={},
        held=set(),
        typed_line=TypedLine(),
        stopping=False,
        _closed=False,
    )
    session.update(changes)
    decider = SimpleNamespace(name="structured:ark:test", decide=AsyncMock(return_value=[]))
    return WireGate(SimpleNamespace(**session), decider, live_step=live_step)


@pytest.mark.parametrize("edit", ["press home", "press tab", "press shift+tab"])
def test_windows_return_after_edit_explains_the_line_check(monkeypatch, edit):
    as_brain_host(monkeypatch, "windows")
    notices = []
    gate = windows_desktop_gate(
        desktop=SimpleNamespace(send=lambda kind, **fields: notices.append((kind, fields))),
        ring=SimpleNamespace(newest=lambda: None),
        emit=AsyncMock(),
        label=AsyncMock(),
        request=AsyncMock(return_value=False),
    )

    async def run():
        for i, line in enumerate(('type "周计划"', edit, 'type "本"', "press return"), 1):
            gate.s.cmd_id = i
            cmd = parse_line(line)
            result = await gate.finalize(cmd, await gate.assess(cmd, context="Task: 编辑标题"))
            assert result.action == ("deny" if i == 4 else "allow")

    asyncio.run(run())
    gate.s.request.assert_awaited_once()
    request = gate.s.request.await_args
    assert request.args[1:] == ("confirm.request", 60) and request.kwargs["countdown_s"] == 60
    assert request.kwargs["cmd_id"] == 4 and notices == [("approval_pending", {"verb": "press"})]
    summary = request.kwargs["summary"]
    assert "无法核对当前行" in summary and "按回车" in summary and summary.endswith("\npress return")
    assert all(word not in summary for word in ("周计划", "消费", "删除"))


@pytest.mark.parametrize(
    "line,task,targets",
    [
        ("click 20 30", "把消息发给小王", [dict(role="button", title="发送")]),
        ("click 20 30", "把消息发给小王", []),
        ('type "你好"', "给小王发消息", []),
        ("press return", "把消息发给小王", []),
        ("press ctrl+return", "发送消息", []),
        ("press alt+s", "发送邮件", []),
        ("press ctrl+w", "关闭标签页", []),
        ("click 20 30", "先搜索再删除旧文件", [dict(role="button", title="搜索")]),
    ],
)
def test_windows_desktop_non_spending_non_deletion_never_asks(monkeypatch, line, task, targets):
    as_brain_host(monkeypatch, "windows")
    gate = windows_desktop_gate()
    verdict = asyncio.run(gate.assess(parse_line(line), context="Task: " + task, targets=targets))
    assert verdict.action == "allow"
    gate.decider.decide.assert_not_awaited()


@pytest.mark.parametrize(
    "line,task,targets",
    [
        ("click 20 30", "打开详情", [dict(role="button", title="立即支付")]),
        ("click 20 30", "点击这里", [dict(role="button", title="删除")]),
        ("click 20 30", "点击这里", [dict(role="button", title="确定", dialog="确认删除文件")]),
        ("click 20 30", "把这份文件删掉", []),
        ("click 20 30", "把这份文件删掉", [dict(role="button", title="")]),
        ("click 20 30", "购买这个商品", [dict(role="button", title="确定")]),
        ("press shift+forwarddelete", "移除文件", []),
        ("press delete", "删除", []),
    ],
)
def test_windows_desktop_high_risk_and_icon_only_semantic_fallback_confirm(monkeypatch, line, task, targets):
    as_brain_host(monkeypatch, "windows")
    gate = windows_desktop_gate()
    verdict = asyncio.run(gate.assess(parse_line(line), context="Task: " + task, targets=targets))
    assert verdict.action == "confirm"
    gate.decider.decide.assert_not_awaited()


def test_windows_desktop_live_step_sensitive_intent_fallback_and_hard_deny(monkeypatch):
    from freefall.server.dispatch import LiveStep

    as_brain_host(monkeypatch, "windows")
    sensitive_step = LiveStep(SimpleNamespace(seq=1), "drive", sensitive_intent=True)
    gate = windows_desktop_gate(live_step=sensitive_step)
    # Icon-only / unnamed button under sensitive live intent confirms.
    assert (
        asyncio.run(gate.assess(parse_line("click 20 30"), context="Direct commands", targets=[])).action == "confirm"
    )
    # Clearly named ordinary button under sensitive live intent does not false-prompt.
    assert (
        asyncio.run(
            gate.assess(
                parse_line("click 20 30"), context="Direct commands", targets=[dict(role="button", title="搜索")]
            )
        ).action
        == "allow"
    )
    # Hard deny rules still block dangerous Windows shell text.
    assert asyncio.run(gate.assess(parse_line('type "cmd /c del /f /q C:\\\\important"'))).action == "deny"


@pytest.mark.parametrize(
    "task,targets,expected",
    [
        # Financial trading & funds transfer targets must require manual confirmation.
        ("打开股票软件", [dict(role="AXButton", title="立即买入")], "confirm"),
        ("打开股票软件", [dict(role="AXButton", title="一键卖出")], "confirm"),
        ("打开股票软件", [dict(role="AXButton", title="一键清仓")], "confirm"),
        ("打开股票软件", [dict(role="AXButton", title="全部撤单")], "confirm"),
        ("打开股票软件", [dict(role="AXButton", title="确认委托")], "confirm"),
        ("打開券商軟體", [dict(role="AXButton", title="確認委託")], "confirm"),
        ("打开基金软件", [dict(role="AXButton", title="立即申购")], "confirm"),
        ("打开基金软件", [dict(role="AXButton", title="全部赎回")], "confirm"),
        ("打开银行软件", [dict(role="AXButton", title="确认提现")], "confirm"),
        ("打开银行软件", [dict(role="AXButton", title="转出")], "confirm"),
        ("打开钱包", [dict(role="AXButton", title="确认交易签名")], "confirm"),
        ("open broker", [dict(role="AXButton", title="Sell 100 Shares")], "confirm"),
        ("open broker", [dict(role="AXButton", title="Withdraw Funds")], "confirm"),
        ("open wallet", [dict(role="AXButton", title="Sign Transaction")], "confirm"),
        ("open wallet", [dict(role="AXButton", title="Confirm Swap")], "confirm"),
        # Icon-only / unnamed buttons under spoken trading/transfer intent (Arabic & Chinese numerals) must confirm.
        ("帮我买 100 股腾讯", [], "confirm"),
        ("帮我买一百股茅台", [], "confirm"),
        ("卖两手黄金", [], "confirm"),
        ("把这只股票卖掉", [], "confirm"),
        ("把余额提现到银行卡", [], "confirm"),
        ("把这只基金全部赎回", [dict(role="AXButton", title="确定")], "confirm"),
        # Read-only market viewing, history tabs, settings, and non-financial lookalikes stay frictionless.
        ("看看茅台买入价和卖出价", [dict(role="AXButton", title="买入价")], "allow"),
        ("查看当日委托和我的持仓", [dict(role="AXButton", title="当日委托")], "allow"),
        ("查看补仓记录", [dict(role="AXButton", title="补仓记录")], "allow"),
        ("查看提现记录和还款计划", [dict(role="AXButton", title="提现记录")], "allow"),
        ("查看基金申购费率", [dict(role="AXButton", title="申购费率")], "allow"),
        ("点击转入人工客服", [dict(role="AXButton", title="转入人工")], "allow"),
        ("打开兑换中心", [dict(role="AXButton", title="兑换中心")], "allow"),
        ("修改邮件签名", [dict(role="AXButton", title="保存签名")], "allow"),
        ("发送提现通知给财务", [dict(role="AXButton", title="发送")], "allow"),
        ("check sell-price and withdrawal-history", [dict(role="AXButton", title="sell-price")], "allow"),
        ("check sell price and withdrawal history", [dict(role="AXButton", title="Withdrawal History")], "allow"),
        ("open best sellers", [dict(role="AXButton", title="Best Sellers")], "allow"),
        ("swap left and right columns", [dict(role="AXButton", title="Swap Columns")], "allow"),
    ],
)
@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_financial_trading_and_funds_transfer_confirm_without_blocking_readonly_views(
    monkeypatch, platform, task, targets, expected
):
    as_brain_host(monkeypatch, platform)
    gate = user_gate() if platform == "macos" else windows_desktop_gate()
    verdict = asyncio.run(gate.assess(parse_line("click 20 30"), context="Task: " + task, targets=targets))
    assert verdict.action == expected
    gate.decider.decide.assert_not_awaited()
