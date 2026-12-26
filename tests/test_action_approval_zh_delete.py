"""Chinese clear, reset and account-deletion labels need local confirmation."""

from __future__ import annotations

import pytest

from freefall.commands import parse_line
from freefall.server.action_approval import needs_approval, sensitive, sensitive_control, sensitive_intent

DESTRUCTIVE = [
    "清除全部数据",
    "清除浏览数据",
    "清除历史记录",
    "恢复出厂重置",
    "重置",
    "解散群聊",
    "作废发票",
    "注销账户",
    "註銷帳號",
    "作廢發票",
    "永久清除搜索记录",
]
SAFE = ["打开设置", "搜索季度报表", "查看历史记录", "清空搜索", "清除搜索", "清除筛选", "清除缓存", "清除格式"]


@pytest.mark.parametrize("text", DESTRUCTIVE)
def test_clear_reset_and_dissolve_words_are_sensitive(text):
    assert sensitive(text) is True
    assert sensitive_intent(f"请帮我{text}") is True


@pytest.mark.parametrize("text", SAFE)
def test_ordinary_clear_and_search_words_stay_safe(text):
    assert sensitive(text) is False


@pytest.mark.parametrize("title", DESTRUCTIVE)
def test_pixel_click_on_destructive_control_asks_for_approval(title):
    button = [dict(role="AXButton", title=title)]
    assert sensitive_control(button[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", button, set()) is True


def test_generic_dialog_button_with_clear_dialog_asks_for_approval():
    button = [dict(role="AXButton", title="确定", dialog="要清除所有内容吗？")]
    assert sensitive_control(button[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", button, set()) is True


def test_generic_button_still_uses_a_destructive_task_intent():
    button = [dict(role="AXButton", title="确定")]
    assert needs_approval(parse_line("click 20 30"), "Task: 帮我清除浏览数据", "", button, set()) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 打开设置", "", button, set()) is False


def test_permanent_clear_of_search_history_still_asks_for_approval():
    # A plain "清除搜索" control is a search-box reset and stays safe, but an
    # explicit permanent clear is destructive even when it names search records.
    assert sensitive("清除搜索") is False
    assert sensitive("永久清除搜索") is True
    button = [dict(role="AXButton", title="永久清除搜索记录")]
    assert sensitive_control(button[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", button, set()) is True

    labelled = [dict(role="AXButton", label="永久清除搜索记录")]
    assert sensitive_control(labelled[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", labelled, set()) is True

    dialog = [dict(role="AXButton", title="确定", dialog="确定永久清除搜索记录吗？")]
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", dialog, set()) is True

    generic = [dict(role="AXButton", title="确定")]
    assert needs_approval(parse_line("click 20 30"), "Task: 帮我永久清除搜索记录", "", generic, set()) is True
