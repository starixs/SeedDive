"""Compile a bounded sequence of literal CUA calls. Never evaluate model code."""

import json
import re

from ..commands import quote
from ..types import ToolSpec
from .agent import ACT_LINE_LIMIT

RUN = "cua_run_code"
SPEC = ToolSpec(
    RUN,
    '按顺序执行最多 12 条语句，用分号分隔。例 await cua.click("搜索"); await cua.type("关键词"); '
    '支持 open("应用名"), click("控件名"), click(x,y), double(x,y), move(x,y), drag(x,y,x2,y2), '
    'scroll(x,y,dx,dy), press("cmd+f"), type("文字"), wait(ms)。参数只用 JSON 字符串和整数。',
    {
        "type": "object",
        "properties": {
            "view": {
                "type": "integer",
                "description": "操作画面 frame_id 的数字部分，缺失时先用 inspect 获取 latest_view，禁止猜号",
            },
            "code": {"type": "string", "maxLength": 16384},
            "description": {
                "type": "string",
                "maxLength": 240,
                "description": "本批完成后应看见的结果。不要包含键入正文。",
            },
        },
        "required": ["view", "code"],
        "additionalProperties": False,
    },
)

_CALL = re.compile(r"\s*(?:await\s+)?cua\.([a-z]+)\s*\(\s*")
_SEP = re.compile(r"\s*([,)])\s*")
_NUMERIC = {"click": 2, "double": 2, "move": 2, "drag": 4, "scroll": 4, "wait": 1}


def compile_calls(code: str) -> list[str]:
    if not isinstance(code, str) or len(code) > 16384:
        raise ValueError
    src = code.strip()
    decoder = json.JSONDecoder()
    pos = 0
    lines = []
    while pos < len(src):
        call = _CALL.match(src, pos)
        if not call or len(lines) >= ACT_LINE_LIMIT:
            raise ValueError
        verb = call[1]
        pos = call.end()
        args = []
        while True:
            if len(args) == 4 or pos == len(src) or src[pos] not in '"-0123456789':
                raise ValueError
            arg, pos = decoder.raw_decode(src, pos)
            args.append(arg)
            sep = _SEP.match(src, pos)
            if not sep:
                raise ValueError
            pos = sep.end()
            if sep[1] == ")":
                break
        if pos < len(src):
            if src[pos] != ";":
                raise ValueError
            pos += 1
        if len(args) == 1 and isinstance(args[0], str):
            value = args[0]
            value.encode("utf-8")
            if not value or "\x00" in value or "\r" in value:
                raise ValueError
            if verb in {"type", "open"}:
                lines.append(f"{verb} {quote(value)}")
            elif verb == "click" and not re.search(r'["\\\n]', value):
                lines.append(f'click @"{value}"')
            elif verb == "press" and re.fullmatch(r"[a-zA-Z0-9_+./,=\[\]-]+", value):
                lines.append("press " + value)
            else:
                raise ValueError
        elif len(args) == _NUMERIC.get(verb) and all(type(x) is int for x in args):
            lines.append(" ".join((verb, *map(str, args))))
        else:
            raise ValueError
    if not lines or (len(lines) > 1 and any(line.startswith("open ") for line in lines)):
        raise ValueError
    return lines
