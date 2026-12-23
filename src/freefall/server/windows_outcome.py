"""Task boundaries for full-display Windows Drive. Never resolve or launch apps here."""

import re
import unicodedata


def literal(value: str) -> str:
    return unicodedata.normalize("NFC", value.strip()).casefold()


def relative_target(name: str) -> bool:
    """A position in a view is not a literal application name."""
    return bool(
        re.search(
            r"第\s*[0-9零〇一二两三四五六七八九十百千]+\s*(?:个|项|条|张|行|列|幅|页|段|部|款|组|位|篇|份|首|排|$)"
            r"|(?:最左|最右|上面|下面|左边|右边|当前页|列表里|页面上|倒数|最后一|这一|那一)"
            r"|\b(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|last|\d+(?:st|nd|rd|th))\b",
            name,
            re.I,
        )
    )


def activation_goal(task: str) -> str | None:
    """Only a standalone foreground request. Unknown clauses stay multi-step.

    Unlike Instant, this never produces a command or skips the planner/gate.
    The literal target must also be resolved independently by Windows.
    """
    parts = [p.strip() for p in re.split(r"[,，。；;！!\n]+", task.strip().rstrip(".")) if p.strip()]
    if not parts:
        return None
    head = re.sub(r"^(?:(?:请|帮我|麻烦|只要?|please\b|just\b)\s*)+", "", parts[0], flags=re.I)
    match = re.fullmatch(
        r"(?:(?:打开|启动|切换?到|唤起)\s*|(?:open|launch|switch to|activate)\s+|把|将)"
        r"(?:系统自带的?|应用程序|应用|软件|the app )*\s*(.+?)"
        r"(?:调到前台|切换到前台|切到前台|置于前台|带到前台)?",
        head,
        re.I,
    )
    if not match or (head.startswith(("把", "将")) and not head.endswith("前台")):
        return None
    name = match[1].strip()
    if name and (name[0], name[-1]) in {("「", "」"), ("“", "”"), ('"', '"'), ("'", "'")}:
        name = name[1:-1].strip()
    if not re.fullmatch(r"[\w+& -]{1,80}", name) or re.search(
        r"后|并|接着|再|点击|输入|发送|发消息|搜索|文件|网页|网站|目录|路径|按下|帮我|完成|新建|"
        r"\b(?:and|then|after|with|in|folder|file|website|to|using)\b",
        name,
        re.I,
    ):
        return None
    if relative_target(name):
        return None
    target = re.escape(name)
    for clause in parts[1:]:
        # Allow constraints on the activation itself, never discard another positive request.
        if not re.fullmatch(
            r"(?:打开|启动|切换)?(?:成功|完成)?(?:之?后)?(?:就|即|立即|直接)?(?:结束|停止|返回|即可|就好)|"
            r"(?:不要|不用|无需|禁止|不做)(?:再)?(?:点击|输入|操作|其他动作|其他操作|计算)(?:或输入)?|"
            r"(?:保持|让)(?:它|该应用)?在前台|只(?:打开|启动)它|"
            rf'(?:应用|程序|软件)名(?:称)?(?:用(?:中文|英文|原文)|为|是)?[「“"]?{target}[」”"]?|'
            rf'(?:同一轮|本轮)?(?:只|仅)输出\s*open\s+["「]?{target}["」]?(?:\s*(?:和|与)\s*done)?(?:\s*[一两二12]行)?|'
            r"(?:then )?stop|nothing else",
            clause,
            re.I,
        ):
            return None
    return name
