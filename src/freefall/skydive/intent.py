"""Pure read-only intent routing for Skydive utterances."""

from __future__ import annotations

import re

from ..audio.utterance import clean_transcript

_NO_TOUCH = re.compile(
    r"(?:只看不[动点]|只看不操作|只看别动|光看不动|只读|只标注|仅标注|"
    r"(?:不要|别|不用)(?:动手|操作)|(?:不要|别)(?:替我|帮我)(?:点击?|操作|输入|按|打开|动)|"
    r"\bread[- ]?only\b|\b(?:just|only)\s+(?:look|annotate|show)\b|"
    r"\b(?:don'?t|do\s+not)\s+(?:click|touch|type|act|operate)\b)",
    re.I,
)

# Strip negated actions ("不要点确定") and how-to questions ("怎么打开设置") before checking positive writes.
_NEGATED_OR_HOWTO = re.compile(
    r"(?:不要|别|不用|不需要|无需|怎么|如何)(?:帮我|替我)?(?:点击?|单击|双击|右击|打开|启动|切换|输入|写[进入到]|填[写进入到]|粘贴|按[下]?|滚动|拖[动拽]|移动|发送|发给|提交|保存|删除|关闭|关掉|新建|操作)"
    r"|\b(?:don'?t|do\s+not|how\s+(?:to|do\s+i|can\s+i))\s+(?:click|double[- ]?click|right[- ]?click|open|launch|switch|type|write|fill|paste|press|scroll|drag|move|send|submit|delete|close)\b",
    re.I,
)

# Positive desktop action verbs, excluding UI nouns and error descriptions (输入框, 保存按钮, 提交失败).
_UI_OR_ERR = (
    r"(?:确认)?(?:按钮|键|框|法|栏|区|项|窗|弹窗|对话框|提示|菜单|图标|选项|状态|失败|错误|无效|不了|没反应|记录|日志)"
)
_EN_UI_OR_ERR = (
    r"(?:confirmation\s+)?(?:button|icon|box|field|input|dialog|modal|popup|menu|option|error|fail(?:ed|ure)?)"
)
_WRITE_INTENT = re.compile(
    rf"(?:点击(?!{_UI_OR_ERR})|单击|双击|右击|点一下|点两下|点开|点进|点选|"
    rf"(?:帮我|替我|直接|然后|再去?)点(?!评|赞)|"
    rf"点(?:这个|那个|这里|那里|左边|右边|确定|确认|取消|保存|发送|提交|登录|下一步|继续|重试|关闭|按钮)|"
    rf"打开(?!{_UI_OR_ERR})|启动|切换到?|写[进入到]|填[写进入到]|打[进到字]|粘贴|输入(?!{_UI_OR_ERR})|"
    rf"按下|按回车|按一下|滚动|拖[动拽]|移动鼠标|发给|发送(?!{_UI_OR_ERR})|"
    rf"(?:保存|提交|删除|关闭)(?!{_UI_OR_ERR})|关掉|新建|"
    rf"\b(?:click|double[- ]?click|right[- ]?click|open|launch|switch\s+to|type|write\s+(?:in|into|to)|"
    rf"fill(?:\s+in)?|paste|press|scroll|drag|move\s+(?:the\s+)?(?:mouse|cursor)|"
    rf"send|submit|delete|close)\b(?!\s+{_EN_UI_OR_ERR}\b))",
    re.I,
)

# Clear read-only categories: translation, teleprompter, screen explanation / how-to, locating.
_READONLY_INTENT = re.compile(
    r"(?:翻译|译成|译为|翻成(?:中文|英文|日文|韩文|汉语|英语|白话)|"
    r"提词|提个词|怎么回[复答]|怎么回(?:他|她|这句|这条|消息)|帮我想(?:怎么说|怎么回|个回复|句话)|"
    r"解释|解读|说明一下|什么意思|啥意思|为什么(?:会|.{0,6}(?:报错|失败|无效|没反应|不能|显示|弹))|"
    r"(?:怎么|如何)(?:做|操作|弄|用|设置|配置|关|关闭|开|打开|改|修改|删|删除|导出|提交|保存|点|点击|按|输入|使用)|"
    r"(?:教我|告诉我)(?:怎么|如何)|"
    r"指出|指一下|指出来|标出来|标一下|圈出来|圈一下|框出来|框一下|(?:位置|按钮|图标|菜单|选项|输入框)在哪(?:里|儿)?|"
    r"\b(?:translat(?:e|ion)|telepromp(?:t|ter)|what\s+should\s+i\s+say|how\s+should\s+i\s+reply|"
    r"explain|what\s+does|why\s+(?:is|does|did)|how\s+(?:to|do\s+i|can\s+i)|"
    r"show\s+me\s+(?:how|where)|point\s+(?:out|to)|where\s+(?:is|are))\b)",
    re.I,
)


def is_readonly_intent(text: str | None) -> bool:
    """Return True only for clear read-only requests without positive desktop-action intent."""
    cleaned = clean_transcript(text or "")
    if not cleaned:
        return False
    if _WRITE_INTENT.search(_NEGATED_OR_HOWTO.sub(" ", cleaned)):
        return False
    return bool(_NO_TOUCH.search(cleaned) or _READONLY_INTENT.search(cleaned))
