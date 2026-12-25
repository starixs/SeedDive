"""Local confirmation policy for user-initiated Mac desktop commands.

Use the action and the actual target first. A generic OK or a pixel-only
command needs the current intent too. Never scan history or a typed draft.
"""

import re

from ..commands import element_dialog, element_name, element_names
from ..decide.local import BACKS_OUT, normalize

_SPEND = re.compile(
    r"付款|支付(?!设置|方式|记录|寶|宝)|扣[款费費]|[购購][买買]|下[单單]|结[账算]|結[帳算]|"
    r"充[值錢钱]|[续續][费費]|[转轉][账帳]|汇款|匯款|打款|[发發](?:送|个|個)?[红紅]包|开通会员|付费|付費|"
    r"消费|消費|花费|花費|\b(?:pay|payment|buy|purchase|checkout|charge|renew|"
    r"place (?:the |an )?order|order now|transfer money|send money|subscribe and pay)\b|"
    r"購入|支払|결제|구매|\b(?:pagar|comprar|payer|acheter|bezahlen|kaufen)\b"
)
_DELETE = re.compile(
    r"[删刪](?:除|掉|去|空|了|一下|这个|掉它|$)|移除|清空(?!搜索|筛选|过滤)|抹掉|永久清除|格式化|卸载|注销账号|"
    r"(?:移到|移至|放入|移入)(?:废纸篓|回收站)|🗑|"
    r"\b(?:delet(?:e|es|ing|ion)|remove|erase|trash|uninstall|wipe|empty trash|discard changes|"
    r"format\s+(?:disk|drive|volume))\b|"
    r"削除|삭제|\b(?:eliminar|borrar|supprimer|löschen)\b"
)
_GENERIC = re.compile(r"确定|確定|确认|確認|继续|繼續|是|好|提交|ok|yes|confirm|continue|submit|proceed", re.I)
_NOTIFICATION_SUBJECT = re.compile(r"(?:发送|转发|发出)(?:付款|支付|扣款|删除)(?:通知|提醒|消息)")


def sensitive(text):
    label = normalize(text).replace("_", " ")
    return bool(_SPEND.search(label) or _DELETE.search(label))


def sensitive_intent(text):
    if not text:
        return False
    # A notification about a charge/deletion isn't the charge/deletion.
    # Only remove the subject of the message, not later instructions.
    cleaned = _NOTIFICATION_SUBJECT.sub("", text)
    return sensitive(cleaned)


def sensitive_control(el):
    if any(sensitive(n) for n in element_names(el)):
        return True
    return not BACKS_OUT.fullmatch(element_name(el)) and sensitive(element_dialog(el))


def needs_approval(cmd, context, under, elements, keys, *, intent_sensitive=None):
    if keys & {"delete", "forwarddelete"}:
        return True
    if cmd.verb in ("type", "el_type"):
        # Typing a description of a purchase is not purchasing. A line
        # break, however, can activate the current dialog.
        if not any(c in cmd.args["text"] for c in "\r\n"):
            return False
    elif cmd.verb == "open":
        text = cmd.args["text"]
        return text.startswith(("https://", "http://")) and sensitive(text)
    elif cmd.verb in ("press", "hold", "release"):
        if not keys & {"return", "space"} and cmd.args.get("key") != "mouse":
            return False
    elif cmd.verb not in ("click", "double", "drag", "el_press"):
        return False
    if sensitive(under) or any(sensitive_control(el) for el in elements):
        return True
    names = [element_name(el) for el in elements]
    if names and all(n and not _GENERIC.fullmatch(n) for n in names):
        return False
    if intent_sensitive is not None:
        return bool(intent_sensitive)
    task = context.partition("\nRecent:")[0].removeprefix("Task: ").strip()
    return sensitive_intent(task)
