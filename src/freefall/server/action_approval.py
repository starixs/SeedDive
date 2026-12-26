"""Local confirmation policy for user-initiated Mac desktop commands.

Use the action and the actual target first. A generic OK or a pixel-only
command needs the current intent too. Never scan history or a typed draft.
"""

import re

from freefall.commands import element_dialog, element_name, element_names
from freefall.decide.local import BACKS_OUT, normalize
from freefall.safety.gate import has_line_break

_SPEND = re.compile(
    r"付款|支付(?!设置|方式|记录|寶|宝)|扣[款费費]|[购購][买買]|下[单單]|结[账算]|結[帳算]|"
    r"充[值錢钱]|[续續][费費]|[转轉][账帳]|汇款|匯款|打款|[发發](?:送|个|個)?[红紅]包|开通会员|付费|付費|"
    r"消费|消費|花费|花費|"
    # Financial trading, funds movement, lending, FX, and transaction signing
    r"[买買]入(?![价價]格?|[评評][级級]|建[议議]|信[号號]|[记記][录錄]|明[细細]|榜|量)|[买買][进進]|"
    r"[卖賣]出(?![价價]格?|[评評][级級]|建[议議]|信[号號]|[记記][录錄]|明[细細]|榜|量)|[卖賣]掉|"
    r"[买買卖賣]\s*(?:\d+(?:\.\d+)?|[一二两兩三四五六七八九十百千万萬半]+)\s*(?:股|手|份|[张張]|元|[块塊]|美元|港[币幣]|usdt|usdc|btc|eth)|"
    r"[建加减減平清补補调調开開][仓倉](?![记記][录錄]|明[细細])|"
    r"撤[单單](?![记記][录錄]|明[细細])|"
    r"(?:确认|確認|提交|下[单單]|[发發]起|立即|市[价價]|限[价價]|[买買]入|[卖賣]出)委[托託]|委[托託](?:[买買]入|[卖賣]出|下[单單]|成交)|"
    r"[申认認][购購](?![记記][录錄]|[费費]率|[状狀][态態]|规则|規則|明[细細])|"
    r"[赎贖]回(?![记記][录錄]|[费費]率|[状狀][态態]|规则|規則|明[细細])|"
    r"(?:[开開]通|[开開][启啟]|确认|確認|立即|新增)定投|"
    r"提[现現](?![记記][录錄]|方式|规则|規則|[额額]度|明[细細]|[说說]明)|提取[现現]金|"
    r"[转轉]出(?![记記][录錄]|明[细細]|规则|規則)|"
    r"[转轉]入(?![记記][录錄]|明[细細]|规则|規則|[后後]台|草稿|人工|客服|[编編][辑輯]|下一步|[详詳]情|[会會][议議])|"
    r"(?:借|[贷貸]|放|[还還])款(?![记記][录錄]|[计計][划劃]|明[细細]|日[历曆]|[计計]算|利率|规则|規則)|"
    r"借[钱錢]|[还還][钱錢]|"
    r"(?:[换換][汇匯]|[结結][汇匯]|[购購][汇匯])(?![记記][录錄]|[额額]度)|"
    r"[兑兌][换換](?![码碼]|[记記][录錄]|率|比例|规则|規則|[说說]明|中心|商城|[专專][区區])|"
    r"授[权權](?:扣款|支付|[转轉][账帳]|交易|代扣)|"
    r"[开開]通(?:免密|自[动動][续續][费費]|自[动動]扣款|代扣)|"
    r"(?:确认|確認|授[权權]|交易|合[约約]|[转轉][账帳]|[钱錢]包)[签簽]名|[签簽]名(?:交易|确认|確認|授[权權])|"
    r"\b(?:pay|payment|buy|purchase|checkout|charge|renew|"
    r"place (?:the |an )?(?:(?:buy|sell|limit|market) )?order|order now|submit order|confirm order|cancel order|"
    r"transfer money|send money|wire transfer|bank transfer|transfer funds?|send funds?|subscribe and pay|"
    r"sell(?!\s+(?:price|rating|signal|volume|history|side|through|sheet))|"
    r"withdraw(?:al)?(?!\s+(?:history|record|limit|fee|status|rule))|"
    r"redeem(?!\s+(?:code|history|record|rule))|cash\s*out|repay|borrow|liquidate|close position|short sell|"
    r"token swap|swap tokens?|confirm swap|"
    r"sign (?:transaction|tx|order|transfer|contract)|confirm signature|"
    r"approve (?:transaction|tx|spending|allowance|transfer))\b|"
    r"購入|支払|결제|구매|\b(?:pagar|comprar|payer|acheter|bezahlen|kaufen)\b",
    re.I,
)
_DELETE = re.compile(
    r"[删刪](?:除|掉|去|空|了|一下|这个|掉它|$)|移除|清空(?!搜索|筛选|过滤)|抹掉|永久清除|"
    r"清除(?!搜索|筛选|过滤|格式|缓存)|格式化|卸载|注销|註銷|重置|解散|作废|作廢|"
    r"(?:移到|移至|放入|移入)(?:废纸篓|回收站)|🗑|"
    r"\b(?:delet(?:e|es|ing|ion)|remove|erase|trash|uninstall|wipe|empty trash|discard changes|"
    r"format\s+(?:disk|drive|volume))\b|"
    r"削除|삭제|\b(?:eliminar|borrar|supprimer|löschen)\b",
    re.I,
)
_GENERIC = re.compile(r"确定|確定|确认|確認|继续|繼續|是|好|提交|ok|yes|confirm|continue|submit|proceed", re.I)
_NOTIFICATION_SUBJECT = re.compile(r"(?:发送|转发|发出)(?:付款|支付|扣款|转账|提现|买入|卖出|删除)(?:通知|提醒|消息)")


def sensitive(text):
    label = normalize(text).replace("_", " ").replace("-", " ")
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
        if not has_line_break(cmd.args["text"]):
            return False
    elif cmd.verb == "open":
        text = cmd.args["text"]
        return text.strip().lower().startswith(("https://", "http://")) and sensitive(text)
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
