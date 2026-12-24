from types import SimpleNamespace

import pytest

from freefall.server.controls import read_controls


def row(n, name, role="AXButton", **kw):
    return dict(n=n, role=role, title=name, id=f"c{n}", x=20 + n * 100, y=80, w=70, h=30, **kw)


def table(*rows):
    return read_controls(
        dict(frame=[800, 600], elements=list(rows), controls_table="ui_fixture"),
        SimpleNamespace(width=800, height=600, seq=8),
    )


def test_scoped_control_proof():
    assert table(row(1, "设置")).frame_seq == 8
    assert not table(row(1, "设置", secure=True))
    assert not read_controls(
        dict(frame=[800, 600], controls_table="other", elements=[row(1, "设置")]),
        SimpleNamespace(width=800, height=600, seq=8),
    )
    assert not read_controls(
        dict(frame=[800, 600], controls_table="ui_a", elements=[row(1, "设置")]),
        SimpleNamespace(width=801, height=600, seq=8),
    )


@pytest.mark.parametrize(
    "words,expected",
    [
        ("点击右边的下载按钮", "press #2"),
        ("点击左边的下载", "press #1"),
        ("点击设置", "press #3"),
        ("在搜索框里输入苹果", 'type #4 "苹果"'),
        ("点击帮助链接", "press #5"),
    ],
)
def test_direct(words, expected):
    from freefall.server.controls import Request, resolve

    items = table(
        row(1, "下载"), row(2, "下载"), row(3, "设置"), row(4, "搜索", "AXSearchField"), row(5, "帮助", "AXLink")
    )
    assert resolve(Request.parse(words), items).line(False) == expected


@pytest.mark.parametrize(
    "words,expected",
    [
        ("在对话框里输入你好", 'type #2 "你好"'),
        ("在聊天框输入你好", 'type #2 "你好"'),
        ("在消息框中输入你好", 'type #2 "你好"'),
        ("在文本框里输入你好", 'type #2 "你好"'),
        ("在搜索框里输入你好", 'type #1 "你好"'),
    ],
)
def test_dialog_and_textarea_controls_do_not_collide_with_search_field(words, expected):
    from freefall.server.controls import Request, resolve

    items = table(
        row(1, "搜索", "AXSearchField"),
        row(2, "发消息", "AXTextArea"),
        row(3, "发送", "AXButton"),
    )
    assert resolve(Request.parse(words), items).line(False) == expected
    untypable = table(row(1, "搜索", "AXSearchField"), row(2, "发消息", "AXTextArea", can_type=False))
    if expected == 'type #2 "你好"':
        assert not resolve(Request.parse(words), untypable).options


@pytest.mark.parametrize(
    "words",
    [
        "不要点击下载",
        "点击下载然后提交",
        "如何点击下载",
        "点击下载吗？",
        "跟他说点击下载",
        "打开归档文件夹",
        "点击删除并发送",
    ],
)
def test_leave_complex_requests_to_planner(words):
    from freefall.server.controls import Request

    assert Request.parse(words) is None


def test_choices_use_stable_identity_not_position():
    from freefall.server.controls import Request, resolve

    request = Request.parse("点击下载")
    proposal = resolve(request, table(row(1, "下载"), row(2, "下载", "AXLink")))
    assert not proposal.line(False)
    assert proposal.choose("对") is None
    chosen = proposal.choose("第二个")
    assert chosen and chosen.role == "AXLink"
    assert proposal.choose("第一个还是第二个") is None
    assert resolve(Request.parse("点击设置页"), table(row(1, "设置"))).choose("对").name == "设置"
    assert (
        not resolve(request, table(row(1, "下载"), row(2, "下载", "AXLink")), chosen=chosen)
        .line(True)
        .startswith("press")
    )
    assert not resolve(request, table(row(2, "下载")), chosen=chosen).line(False)


def test_model_proposes_only_real_compatible_controls():
    from freefall.server.controls import Request, proposal_from_model

    req = Request.parse("在搜索框里输入苹果")
    controls = table(row(1, "发送"), row(2, "网站搜索", "AXSearchField"))
    for bad in ["候选 #1", "候选 #3", "候选 #2 #2", "候选 #2 提交"]:
        assert not proposal_from_model(req, controls, bad)
    assert proposal_from_model(req, controls, "候选 #2").choose("对").name == "网站搜索"


def test_choice_expires_and_does_not_cross_scope():
    from freefall.server.controls import Request, ask, resolve

    s = SimpleNamespace(
        owner=True,
        user_tasks={1},
        asked={1},
        mode="drive",
        current=1,
        clock=SimpleNamespace(now=lambda: 1),
        voice_context=SimpleNamespace(owner="alice"),
        target_app=None,
        capture_mode="screen",
        _frame_generation=9,
        state={},
        _closed=False,
        stopping=False,
        guard_tripped=lambda: False,
    )
    ask(s, resolve(Request.parse("点击帮助页"), table(row(1, "帮助"))))
    assert s.control_question.valid(s)
    s.mode = "guide"
    assert not s.control_question.valid(s)
    s.mode = "drive"
    s.clock.now = lambda: 60
    assert not s.control_question.valid(s)


def test_ephemeral_number_is_not_a_field_name_and_real_sensitive_names_remain():
    from freefall.safety.gate import SafetyGate

    def control(identifier):
        entry = row(1, "Search", "AXSearchField")
        entry["id"] = "42fd52fb-11a0-471e-9979-24fbbcb7ab03|" + identifier
        return table(entry).get(1)

    assert SafetyGate.fast_field(control(""))
    assert not SafetyGate.fast_field(control("verification-code"))
    assert not SafetyGate.fast_field(control("OTP1"))


@pytest.mark.parametrize(
    "words", ["点击不了设置", "点这个可以吗", "点击设置，再打开隐私", "点击左边还是右边", "点击后不用发送"]
)
def test_ambiguous_or_multistep_is_not_a_direct_command(words):
    from freefall.server.controls import Request

    assert Request.parse(words) is None


def test_directory_options_only_echo_current_opaque_choice():
    from freefall.server.controls import folder_options

    proposal = folder_options(["pick_01", "pick_02"])
    assert proposal.choose("第二个").uid == "pick_02"
    assert not proposal.choose("对")
    assert folder_options(["pick_03"]).choose("对").role == "folder"
    for bad in [["../archive"], ["pick_01", "pick_01"], ["pick_01"] * 4, None]:
        assert not folder_options(bad)
