"""Pure read-only intent routing for Skydive utterances."""

from __future__ import annotations

import re

from ..audio.utterance import clean_transcript

# A bare 别 starts a request or follows a request prefix. It can also end a noun such as 类别.
_DONT = r"(?:不要|不用|不需要|无需|请勿|(?<!\w)(?:请|你|先|千万|暂时|也|就|可){0,3}别)"
_NO_TOUCH = re.compile(
    r"(?:只看不[动点]|只看不操作|只看别动|光看不动|只读|只标注|仅标注|"
    rf"{_DONT}(?:动手|动|操作|(?:替我|帮我)(?:点击?|操作|输入|按|打开|动))|"
    r"\bread[- ]?only\b|\b(?:just|only)\s+(?:look|annotate|show)\b|"
    r"\b(?:don'?t|do\s+not)\s+(?:click|touch|type|act|operate)\b)",
    re.I,
)

# Strip only the forbidden action including a possible button label. Keep the replacement
# in "不要点取消，点确定" or "Don't click Send, select Cancel" for the positive check.
_CLICK = r"(?:点击?|单击|双击|右击|按下?|触?碰)"
_EN_CLICK = r"(?:click|double[- ]?click|right[- ]?click|press)"
_NEGATED_OR_HOWTO = re.compile(
    rf"(?:{_DONT}|怎么|如何)(?:再)?(?:帮我|替我)?"
    rf"(?:{_CLICK}(?:一下)?(?:这个|那个)?\s*[“\"‘']?)?"
    rf"(?:{_CLICK}|打开|启动|切换|输入|写[进入到]|填[写进入到]|复制|导出|粘贴|滚动|拖[动拽]|移动|发送|发给|"
    r"提交|保存|删除|删掉|关闭|关掉|新建|操作|换成|改成|改一下|选择?)"
    r"|\b(?:don'?t|do\s+not|how\s+(?:to|do\s+i|can\s+i))\s+"
    rf"(?:{_EN_CLICK}\s+(?:the\s+)?[“\"‘']?)?"
    rf"(?:{_EN_CLICK}|open|launch|switch|type|write|fill|paste|scroll|drag|move|send|submit|delete|close|select)\b",
    re.I,
)

# An action conditional on the speaker's consent is not authorized yet.
_WAIT_FOR_USER = re.compile(
    rf"(?P<skip>{_DONT}再?|已经?)?(?:"
    r"先问我|(?:^|[先前])[向跟和]我(?:再)?确认(?!过)|"
    r"[向跟和]我(?:再)?确认(?:一下)?(?:[，, ]*(?:然后)?(?:再|才)|后)|"
    r"(?:等(?:待|到)?|收到|得到|取得|征得)(?:我|本人)(?:的)?(?:确认|同意|许可|授权)|"
    r"(?<![帮替给为])我(?:确认|同意|授权)(?:之后|以后|后)[，, ]*(?:再|才))"
)

# Positive desktop action verbs, excluding UI nouns and error descriptions (输入框, 保存按钮, 提交失败).
_UI_OR_ERR = (
    r"(?:确认)?(?:按钮|键|框|法|栏|区|项|窗|弹窗|对话框|提示|菜单|图标|选项|状态|失败|错误|无效|不了|没反应|记录|日志)"
)
_EN_UI_OR_ERR = (
    r"(?:confirmation\s+)?(?:button|icon|box|field|input|dialog|modal|popup|menu|option|error|fail(?:ed|ure)?)"
)
# Sender fields are nouns. Keep the action in 发送人员名单 and 发送人事通知.
_SENDER_LABEL = r"人(?:$|\W|列表|头像|昵称|姓名|名称|分[别开]|逐[个项条])"
_WRITE_INTENT = re.compile(
    rf"(?:点击(?!{_UI_OR_ERR})|单击|双击|右击|点一下|点两下|点开|点进|点选|"
    rf"(?:帮我|替我|直接|然后|再去?)点(?!评|赞)|"
    rf"点(?:这个|那个|这里|那里|左边|右边|中间|第|确定|确认|取消|保存|发送|提交|登录|下一步|继续|重试|关闭|按钮)|"
    rf"打开(?!{_UI_OR_ERR})|启动|切换到?|写[进入到]|填[写进入到]|打[进到字]|粘贴|输入(?!{_UI_OR_ERR})|"
    rf"(?:复制|导出|选择)(?!{_UI_OR_ERR})|换成|改成|改一下|删掉|选(?:第|这个|那个)|按\s*[a-z]|"
    rf"按下|按回车|按一下|滚动|拖[动拽]|移动鼠标|发给|发送(?!{_UI_OR_ERR}|{_SENDER_LABEL})|"
    rf"(?:保存|提交|删除|关闭)(?!{_UI_OR_ERR})|关掉|新建|"
    rf"\b(?:click|double[- ]?click|right[- ]?click|open|launch|switch\s+to|type|write\s+(?:in|into|to)|"
    rf"fill(?:\s+in)?|paste|press|scroll|drag|move\s+(?:the\s+)?(?:mouse|cursor)|"
    rf"send|submit|delete|close|select)\b(?!\s+{_EN_UI_OR_ERR}\b))",
    re.I,
)

# A standalone comment on how something looks or sounds is not permission to act.
# Keep the subject narrow. In 那就用看起来比较亮的, 那 starts an instruction.
_OBSERVATION = re.compile(
    r"(?:（[^（）]{1,24}）)?[嗯哦啊哎，,、…\s]*"
    r"(?:(?:它|[这那][里边个张段行条页首块句幅栏列项]?"
    r"(?:图片|截图|画面|屏幕|页面|窗口|文字|字体|标题|内容|数字|数据|价格|报价|"
    r"表格|列表|按钮|图标|颜色|配色|背景|声音|音频|音乐|视频|选项|[图字歌])?)[，, ]*)?"
    r"(?:看着|[看听](?:起来|上去))"
    r"(?:有(?:一)?点儿?|有些|比较|挺|不?太|很)[\u4e00-\u9fff]{1,2}[了的啊呀哦呢吧。！？…!?.\s]*"
)

# Anchor summaries to the visible scene. A generic request to summarize a document may need navigation.
_SCENE = r"(?:屏幕|画面|页面|当前窗口)"
_READONLY_INTENT = re.compile(
    r"(?:翻译|译成|译为|翻成(?:中文|英文|日文|韩文|汉语|英语|白话)|"
    rf"{_SCENE}.{{0,10}}(?:(?:看[到见]了?|有)些?(?:什么|啥)|总结|概括)|"
    rf"(?:总结|概括|描述).{{0,8}}{_SCENE}|"
    r"告诉我.{0,6}看.{0,5}(?:什么|啥).{0,8}(?:总结|概括)|"
    r"\bwhat\s+(?:can|do)\s+you\s+see\s+on\s+(?:my|the|this)\s+screen\b|"
    r"提词|提个词|怎么回[复答]|怎么回(?:他|她|这句|这条|消息)|帮我想(?:怎么说|怎么回|个回复|句话)|"
    r"解释|解读|说明一下|什么意思|啥意思|为什么(?:会|.{0,6}(?:报错|失败|无效|没反应|不能|显示|弹))|"
    r"(?:怎么|如何)(?:做|操作|弄|用|设置|配置|关|关闭|开|打开|改|修改|删|删除|导出|提交|保存|点|点击|按|输入|使用)|"
    r"(?:教我|告诉我)(?:怎么|如何)|"
    r"指出|指一下|指出来|标出来|标一下|圈出来|圈一下|"
    r"(?<!弹)(?<!对话|输入|搜索|确认|文本|密码|选择|提示|下拉)框出|框一下|"
    r"(?:位置|按钮|图标|菜单|选项|输入框)在哪(?:里|儿)?|"
    r"\b(?:translat(?:e|ion)|telepromp(?:t|ter)|what\s+should\s+i\s+say|how\s+should\s+i\s+reply|"
    r"explain|what\s+does|why\s+(?:is|does|did)|how\s+(?:to|do\s+i|can\s+i)|"
    r"show\s+me\s+(?:how|where)|point\s+(?:out|to)|where\s+(?:is|are))\b)",
    re.I,
)


def is_readonly_intent(text: str | None) -> bool:
    """Keep observation and requests awaiting user consent free of desktop input."""
    cleaned = clean_transcript(text or "")
    if not cleaned:
        return False
    # A waived or already satisfied condition says nothing about other clauses.
    if any(not wait["skip"] for wait in _WAIT_FOR_USER.finditer(cleaned)):
        return True
    remaining, excluded = _NEGATED_OR_HOWTO.subn(" ", cleaned)
    if _WRITE_INTENT.search(remaining):
        return False
    return bool(
        excluded or _NO_TOUCH.search(cleaned) or _OBSERVATION.fullmatch(cleaned) or _READONLY_INTENT.search(cleaned)
    )
