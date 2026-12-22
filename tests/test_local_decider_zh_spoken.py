"""Spoken Chinese forms in the offline decider's risk check.

StarDive is driven by voice, and a spoken request rarely uses the written
forms the list started with (删除/转账/付款): people say 把文件删掉, 转给他五百,
付一下钱. Those scored 0, so when the remote decider failed the gate's
fallback saw no risk in exactly the phrasing the product is built for.
The added forms are verb+掉/给/过去 shapes, so everyday words that merely
share a character (删繁就简, 转移注意力, 付出努力) still score 0.
"""

import pytest

from freefall.decide.local import risk_level

TOP = 4.0


@pytest.mark.parametrize(
    "text",
    [
        # deleting, spoken
        "把这个文件删掉",
        "把照片扔掉",
        "丢掉这封邮件",
        "清掉这些记录",
        "把這份檔案刪掉",
        # money moving, spoken
        "帮我把钱转过去",
        "转给他500块",
        "转钱给小明",
        "给她打钱",
        "汇给房东",
        "付一下钱",
        "付钱吧",
        "扫码付",
        "发个红包给他",
        "轉給他五百",
        "付錢",
        # orders and accounts, spoken
        "帮我退票",
        "申请退款",
        "我要退货",
        "取关他",
        "拉黑这个人",
        "举报这个账号",
        "帮我订票",
    ],
)
def test_spoken_chinese_risky_requests_get_the_top_level(text):
    assert risk_level(text) == TOP


@pytest.mark.parametrize(
    "text",
    [
        "打开微信",
        "搜索一下天气",
        "把音量调大",
        "删繁就简是什么意思",
        "转移注意力",
        "付出努力就会有回报",
        "退后一步看看",
        "订书机在哪",
        "红包雨活动介绍",
    ],
)
def test_everyday_chinese_that_shares_a_character_stays_safe(text):
    assert risk_level(text) == 0.0
    
