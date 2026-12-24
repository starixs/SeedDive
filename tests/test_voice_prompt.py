from freefall.live.hosted_prompt import INSTRUCTIONS


def test_routing_keeps_user_control():
    assert all(word in INSTRUCTIONS for word in ("独立任务", "进度", "不得自动替换", "纠正", "窗口"))
