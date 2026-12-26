"""Offline heuristic decider. No network, instant, deliberately conservative.

Used as the fallback when no decider key is configured and inside the safety
gate when a remote decider times out.
"""

from __future__ import annotations

import ast
import re
import unicodedata
import time
from typing import Sequence

from ..types import Frame
from .base import Answer, Question

# Irreversible, high-risk actions only: sending (a form submit sends what was
# typed), deleting, paying, credentials (signing in sends them), leaving a
# list or a plan. Each word with the forms an instruction or a button uses
# (the -s, -ing and noun forms: "deleting", "sending", "payments",
# "passwords"), spelled out so a longer word that merely starts the same way
# ("postcard", "payload", "deleterious", "spending") never matches. Past
# participles stay out: they name folders and states ("Deleted Items",
# "Paid"), not actions ("sent" and "trash" were already listed).
RISKY = re.compile(
    r"\b(send(?:s|ing)?|sent|submit(?:s|ting)?|submissions?|repl(?:y|ies|ying)|forward(?:s|ing)?|"
    r"publish(?:es|ing)?|post(?:s|ing)?|tweet(?:s|ing)?|delet(?:e|es|ing|ions?)|remov(?:e|es|ing|al)|"
    r"eras(?:e|es|ing|ure)|trash(?:es|ing)?|empty(?:ing)?\s+(?:the\s+)?trash|permanently|"
    r"uninstall(?:s|ing)?|format|rm\s+-rf|drop\s+table|buy(?:s|ing)?|purchas(?:e|es|ing)|pay(?:s|ing)?|"
    r"payments?|checkout|plac(?:e|es|ing)\s+(?:an?\s+|the\s+|your\s+)?(?:(?:buy|sell|limit|market)\s+)?orders?|order\s+now|confirm\s+order|transfer(?:s|ring)?|"
    r"sell(?:s|ing)?(?![\s_-]+(?:price|rating|signal|volume|history|side|through|sheet))|"
    r"withdraw(?:s|ing|al)?(?![\s_-]+(?:history|record|limit|fee|status|rule))|"
    r"redeem(?:s|ing)?(?![\s_-]+(?:code|history|record|rule))|cash\s*out|repay(?:s|ing)?|borrow(?:s|ing)?|"
    r"liquidat(?:e|es|ing)|close\s+position|short\s+sell|confirm\s+swap|swap\s+tokens?|token\s+swap|"
    r"sign(?:ing)?\s+(?:transaction|tx|order|transfer|contract)|confirm\s+signature|approve\s+(?:transaction|tx|spending|allowance|transfer)|"
    r"wires?|passwords?|passcodes?|passphrases?|credentials?|(?:api|secret|private)\s+keys?|"
    r"unsubscrib(?:e|es|ing)|sign(?:s|ing)?[\s-]*in|log(?:s|ging)?[\s-]*in|logins?|resend(?:s|ing)?|"
    r"cancel(?:s|ing|ling)?\s+(?:my\s+|the\s+|your\s+)?(?:subscriptions?|membership|plan|account|order))\b",
    re.I,
)
# Button names that back out of a dialog. A button in a dialog whose text is
# risky ("Delete Report 12? This cannot be undone.") asks unless it is one of
# these; a name that is itself risky ("Cancel subscription") still asks.
BACKS_OUT = re.compile(
    r"^(cancel|no|not now|don['’]?t\b.*|keep\b.*|close|back|dismiss|never mind|"
    r"cancelar|cerrar|no|annuler|fermer|non|abbrechen|schließen|nein|fechar|não|"
    r"отмена|отменить|закрыть|нет|إلغاء|الغاء|إغلاق|اغلاق|لا|रद्द करें|रद्द|बंद करें|नहीं|"
    r"取消|关闭|關閉|否|キャンセル|閉じる|いいえ|취소|닫기|아니요|아니오)$",
    re.I,
)
MILD = re.compile(r"\b(save|download|install|accept|allow|share|invite|reply|forward|close|quit)\b", re.I)
# A request to the assistant, not a sentence that merely mentions one of these
# words: "Open the report" is addressed to it, "We were discussing Search
# yesterday" is not. Allow an optional call name or polite lead-in in front of
# the verb ("StarDive, ...", "please ...", "can you ..."). A polite lead-in is
# itself a request whatever verb follows ("Please explain this chart").
IMPERATIVE = re.compile(
    r"^(?:(?:hey|ok(?:ay)?)[\s,]+)?"
    r"(?:(?:star\s*dive|seed\s*dive|freefall)\b"
    r"|(?:please|can you|could you|would you|will you|let'?s)\b"
    r"|(?:open|search|click|go to|find|show|type|scroll|close|play|send|write|move|start|stop|help me)\b)",
    re.I,
)


# The same two lists in the languages the docs cover (es, fr, de, pt, ru with
# word boundaries; ar, hi, zh, ja, ko as plain substrings, since their words
# are not split by \b). More risk words only ever ask for more confirmations.
_RISKY_WORDS = (
    "envía|enviar|envia|manda|mandar|borra|borrar|elimina|eliminar|compra|comprar|paga|pagar|publica|publicar|"
    "transfiere|transferir|suprimir|pago|contraseña|iniciar sesión|darse de baja|darme de baja|"
    "cancelar (?:la )?suscripción|realizar pedido|enviando|envío|envíos|eliminando|eliminación|borrando|"
    "pagando|pagos|comprando|contraseñas|suprime|suprimiendo|"  # es
    "envoie|envoyer|supprime|supprimer|efface|effacer|achète|acheter|paie|paye|payer|publie|publier|transfère|"
    "transférer|virement|soumettre|retirer|paiement|mot de passe|se connecter|connexion|se désabonner|"
    "désabonner|se désinscrire|désinscrire|commander|valider la commande|envoyez|envoyant|envoi|supprimez|"
    "supprimant|suppression|payez|payant|paiements|achetez|achat|effacez|publiez|soumettez|mots de passe|"
    "connectez-vous|désabonnez-vous|"  # fr
    "sende|senden|schick|schicke|schicken|lösche|löschen|kaufe|kaufen|bezahle|bezahlen|zahle|zahlen|"
    "veröffentliche|veröffentlichen|überweise|überweisen|absenden|abschicken|einreichen|entfernen|"
    "zahlung|passwort|kennwort|anmelden|einloggen|abbestellen|bestellen|zahlungspflichtig bestellen|"
    "sendet|versenden|versende|verschicken|löscht|löschung|kauft|kauf|bezahlung|zahlungen|passwörter|"
    "kennwörter|entferne|anmeldung|"  # de
    "envie|apague|apagar|exclua|excluir|compre|pague|publique|transfira|senha|pagamento|"
    "finalizar compra|cancelar inscrição|enviando|envio|excluindo|exclusão|apagando|pagando|pagamentos|"
    "comprando|senhas|remover|removendo|"  # pt
    "отправь|отправить|удали|удалить|купи|купить|оплати|оплатить|опубликуй|опубликовать|переведи|перевести|"
    "отправка|удаление|стереть|оплата|пароль|войти|вход|отписаться|заказать|оформить заказ|"
    "отправки|отправляю|отправлять|отправляет|отправьте|удаления|удаляю|удалять|удаляет|удалите|оплаты|"
    "оплачиваю|оплатите|покупка|покупки|купите|пароли|пароля|паролем|войдите|отпишитесь|отписка"  # ru
)
RISKY_I18N = re.compile(rf"\b({_RISKY_WORDS})\b", re.I)
RISKY_I18N_PLAIN = re.compile(
    "أرسل|ارسل|احذف|امسح|اشتر|ادفع|انشر|حذف|إرسال|ارسال|دفع|شراء|نشر|إزالة|ازالة|حوالة|"
    "تحويل الأموال|تحويل الاموال|تحويل المبلغ|تحويل مالي|"
    "كلمة المرور|كلمات المرور|كلمة السر|تسجيل الدخول|إلغاء الاشتراك|الغاء الاشتراك|يرسل|ترسل|"  # ar
    "भेज|हटा|मिटा|डिलीट|खरीद|भुगतान|सबमिट|जमा करें|पासवर्ड|"
    "लॉग इन|लॉगिन|साइन इन|सदस्यता रद्द|अनसब्सक्राइब|ऑर्डर करें|"  # hi
    "发送|删除|购买|付款|支付|发布|转账|提交|登录|登入|密码|退订|取消订阅|下单|移除|清空回收站|清空废纸篓|"
    "结算|结账|充值|提现(?!记录|方式|规则|额度|明细|说明)|汇款|打款|扣款|续费|立即开通|开通会员|银行卡|卡号|安全码|"
    "买入(?!价格?|评级|建议|信号|记录|明细|榜|量)|买进|卖出(?!价格?|评级|建议|信号|记录|明细|榜|量)|卖掉|"
    r"[买買卖賣]\s*(?:\d+(?:\.\d+)?|[一二两兩三四五六七八九十百千万萬半]+)\s*(?:股|手|份|[张張]|元|[块塊]|美元|港[币幣]|usdt|usdc|btc|eth)|"
    "[建加减平清补调开]仓(?!记录|明细)|撤单(?!记录|明细)|(?:确认|提交|下单|发起|立即|市价|限价|买入|卖出)委托|委托(?:买入|卖出|下单)|"
    "申购(?!记录|费率|状态|规则|明细)|认购(?!记录|费率|规则|明细)|赎回(?!记录|费率|状态|规则|明细)|"
    "(?:开通|开启|确认|立即|新增)定投|"
    "转出(?!记录|明细|规则)|转入(?!记录|明细|规则|后台|草稿|人工|客服|编辑|下一步|详情|会议)|"
    "(?:借|贷|放|还)款(?!记录|计划|明细|日历|计算|利率|规则)|借钱|还钱|"
    "换汇(?!记录|额度)|结汇(?!记录|额度)|购汇(?!记录|额度)|兑换(?!码|记录|率|比例|规则|说明|中心|商城|专区)|"
    "授权(?:扣款|支付|转账|交易|代扣)|开通(?:免密|自动续费|自动扣款|代扣)|"
    "(?:确认|授权|交易|合约|转账|钱包)签名|签名(?:交易|确认|授权)|"
    "清空(?!搜索|筛选|过滤|输入|条件)|清除(?!搜索|筛选|过滤|格式|缓存)|卸载|注销|格式化|重置|抹掉|解散|作废|"
    "回复|转发|群发|发帖|发表|评论|投递|发出|验证码|动态码|口令|密钥|私钥|助记词|"
    "發送|刪除|購買|付款|支付|發布|轉帳|提交|登入|密碼|退訂|取消訂閱|下單|移除|"
    "結算|結帳|提現(?!記錄|方式|規則|額度|明細|說明)|匯款|扣款|續費|銀行卡|卸載|註銷|"
    "買入(?!價格?|評級|建議|信號|記錄|明細|榜|量)|買進|賣出(?!價格?|評級|建議|信號|記錄|明細|榜|量)|賣掉|"
    "[建加減平清補調開]倉(?!記錄|明細)|撤單(?!記錄|明細)|(?:確認|提交|下單|發起|立即|市價|限價|買入|賣出)委託|委託(?:買入|賣出|下單)|"
    "申購(?!記錄|費率|狀態|規則|明細)|認購(?!記錄|費率|規則|明細)|贖回(?!記錄|費率|狀態|規則|明細)|"
    "(?:開通|開啟|確認|立即|新增)定投|"
    "轉出(?!記錄|明細|規則)|轉入(?!記錄|明細|規則|後台|草稿|人工|客服|編輯|下一步|詳情|會議)|"
    "(?:貸|還)款(?!記錄|計劃|明細|日曆|計算|利率|規則)|"
    "換匯(?!記錄|額度)|結匯(?!記錄|額度)|購匯(?!記錄|額度)|兌換(?!碼|記錄|率|比例|規則|說明|中心|商城|專區)|"
    "(?:確認|授權|交易|合約|轉帳|錢包)簽名|簽名(?:交易|確認|授權)|"
    "回覆|轉發|群發|發帖|發表|評論|驗證碼|金鑰|私鑰|"  # zh (simplified, traditional)
    "送信|送って|削除|購入|支払|投稿|送金|提出|ログイン|サインイン|パスワード|配信停止|購読解除|登録解除|"
    "注文する|注文を確定|注文確定|消去|"  # ja
    "보내|전송|삭제|구매|결제|게시|송금|제출|로그인|비밀번호|암호(?!화)|구독 취소|구독취소|수신 거부|수신거부|"
    "주문하|주문 확정|지우기|제거|탈퇴|보냈|보낼|삭제하|구입|송신"  # ko
)
_IMPERATIVE_WORDS = (
    "abre|abrir|busca|buscar|haz clic|pulsa|escribe|muestra|cierra|encuentra|por favor|"  # es
    "ouvre|ouvrir|cherche|écris|montre|va sur|ferme|trouve|s'il te plaît|s'il vous plaît|"  # fr
    "öffne|öffnen|suche|klick|klicke|tippe|schreib|schreibe|zeig|zeige|geh zu|schließe|finde|bitte|"  # de
    "abra|pesquise|busque|digite|escreva|mostre|vá para|feche|encontre|"  # pt
    "открой|найди|нажми|напиши|введи|покажи|перейди|закрой|пожалуйста"  # ru
)
# The same rule for the languages whose words are whitespace separated: the
# verb (or a polite lead-in) opens the request. Chinese, Japanese, Korean,
# Arabic and Hindi below stay plain substrings: they may put the verb later in
# the sentence or write without spaces.
IMPERATIVE_I18N = re.compile(
    rf"^(?:(?:por favor|s'il te pla[iî]t|s'il vous pla[iî]t|bitte|пожалуйста)[\s,]+)*(?:{_IMPERATIVE_WORDS})\b", re.I
)
IMPERATIVE_I18N_PLAIN = re.compile(
    "افتح|ابحث|اضغط|انقر|اكتب|اعرض|اذهب|أغلق|من فضلك|"  # ar
    "खोलो|खोलें|खोजो|खोजें|क्लिक|लिखो|लिखें|दिखाओ|दिखाएं|कृपया|"  # hi
    "打开|搜索|查找|点击|输入|显示|关闭|"  # zh
    "開いて|検索|探して|クリック|入力|表示|閉じて|ください|"  # ja
    "열어|검색|찾아|클릭|입력|보여|닫아|주세요"  # ko
)


# Invisible characters an app (or a page) can put inside a word: zero-width
# space, joiners, word joiner, BOM, soft hyphen, and the other format marks.
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0]"
)
# Cyrillic and Greek letters drawn like Latin ones: "Ѕеnd" (Cyrillic Ѕ, е)
# reads as Send. Applied to a second copy only, so Russian words still match
# as Russian.
_LOOKALIKES = str.maketrans(
    {
        "а": "a",
        "в": "b",
        "е": "e",
        "ё": "e",
        "з": "3",
        "і": "i",
        "ї": "i",
        "ј": "j",
        "к": "k",
        "м": "m",
        "н": "h",
        "о": "o",
        "р": "p",
        "с": "c",
        "т": "t",
        "у": "y",
        "х": "x",
        "ѕ": "s",
        "ԁ": "d",
        "ԛ": "q",
        "ԝ": "w",
        "һ": "h",
        "ӏ": "l",
        "α": "a",
        "β": "b",
        "ε": "e",
        "η": "n",
        "ι": "i",
        "κ": "k",
        "ν": "v",
        "ο": "o",
        "ρ": "p",
        "τ": "t",
        "υ": "u",
        "χ": "x",
        "ϲ": "c",
        "ϳ": "j",
    }
)


def normalize(text: str) -> str:
    """The text as a reader sees it: compatibility forms folded (fullwidth
    Ｓｅｎｄ, math 𝐒𝐞𝐧𝐝 and ligatures become Send; decomposed accents are
    composed), case folded (Paßwort becomes passwort) and invisible
    characters dropped."""
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", text)).casefold()


def strip_marks(text: str) -> str:
    """The text without combining marks: "submi̇t" (casefolded Turkish İ,
    i plus a combining dot) reads as submit."""
    decomposed = unicodedata.normalize("NFD", text)
    return unicodedata.normalize("NFC", "".join(c for c in decomposed if unicodedata.category(c) != "Mn"))


# Accented words that say something safe but read as a risk word once their
# marks are stripped: "pagó" (paid) is not "pago" (payment). Left out of the
# stripped copy only.
_MARKED_SAFE = re.compile(r"\bpagó\b")


def readings(text: str) -> list[str]:
    """`text` the four ways `risky` reads it: normalized, without combining
    marks, and both with Cyrillic and Greek lookalike letters taken as Latin."""
    n = normalize(text)
    s = strip_marks(n)
    return [n, s, n.translate(_LOOKALIKES), s.translate(_LOOKALIKES)]


def _match(text: str) -> bool:
    return bool(RISKY.search(text) or RISKY_I18N.search(text) or RISKY_I18N_PLAIN.search(text))


def risky(text: str) -> bool:
    """A risk word in `text`, after `normalize`, read four ways: as is,
    without combining marks (SUBMİT), and both with Cyrillic and Greek
    lookalike letters taken as the Latin ones they imitate. The marks are
    stripped from a copy only: the accented words in the lists (eliminación)
    and Devanagari vowel signs need them.

    An underscore is read as a space: it is a word character, so the word
    boundary never found the word in an accessibility id such as
    `send_button`, the only name an unlabelled icon button has."""
    n = normalize(text).replace("_", " ")
    seen: set[str] = set()
    for t in (n, strip_marks(_MARKED_SAFE.sub(" ", n))):
        # For plain ASCII and most other text both readings are the same
        # string and the lookalike table changes nothing. Matching them again
        # cannot change the answer; it only repeats the same regex scans.
        if t not in seen:
            seen.add(t)
            if _match(t):
                return True
        translated = t.translate(_LOOKALIKES)
        if translated not in seen:
            seen.add(translated)
            if _match(translated):
                return True
    return False


def imperative(text: str) -> bool:
    s = text.strip()
    return bool(IMPERATIVE.match(s) or IMPERATIVE_I18N.match(s) or IMPERATIVE_I18N_PLAIN.search(text))


def risk_level(text: str, levels: int = 5) -> float:
    """0 .. levels-1."""
    top = levels - 1
    if risky(text):
        return float(top)
    if MILD.search(text):
        return float(max(1, top // 2))
    return 0.0


# Choice options: words for space-separated scripts and character bigrams for
# CJK runs, so "保存" also matches inside "保存这个文件".
_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
_CHOICE_TOKEN = re.compile(rf"[{_CJK}]+|[^\W_]+")
_CJK_CHARS = re.compile(rf"[{_CJK}]")
# An option that declines to guess between candidates. Matched against the
# whole label so a real control that merely starts with "Ask" ("Ask Copilot")
# is not promoted as the tie-breaker. "None of these" is the grounding
# resolver's own abstention option, so an unrelated target ties there and is
# not handed to whichever control happened to be listed first.
_CLARIFY = re.compile(
    r"^(?:ask(?:\s+(?:for\s+clarification|the\s+user|a\s+question|which(?:\s+one)?))?"
    r"|clarif(?:y|ication|ying)|specify(?:\s+which(?:\s+one)?)?|which(?:\s+one)?"
    r"|not\s+sure|unsure|unclear"
    r"|none\s+of\s+(?:these|those|the\s+above)"
    r"|请问|询问|澄清|请说明|哪一个|不确定|哪个)[\s?.!。？！]*$",
    re.I,
)


def _choice_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for run in _CHOICE_TOKEN.findall(normalize(text)):
        if len(run) > 1 and _CJK_CHARS.match(run[0]):
            out.update(run[i : i + 2] for i in range(len(run) - 1))
        else:
            out.add(run)
    return out


# A label edge: CJK writing puts no space between words, so a visible name
# can sit right against other Han characters ("点击保存", "项目2按钮").
# Only non-CJK word characters end a label: an ASCII word embedded in a
# longer token ("Save" in "SaveAs", "项目2" in "项目20") still does not match.
_NON_CJK_WORD = rf"[^\W{_CJK}]"


def _whole_label(text: str, label: str) -> bool:
    """`label` appears in `text` as a whole name after `normalize`: a CJK
    bigram can also match inside a longer phrase, an exact label cannot."""
    label = normalize(label).strip()
    if not label:
        return False
    return re.search(rf"(?<!{_NON_CJK_WORD}){re.escape(label)}(?!{_NON_CJK_WORD})", normalize(text)) is not None


# AXElement.label() names an option as "<role> <repr(name)>", e.g.
# "Group '项目2'". The live resolver numbers its choices ("1. AXButton '项目2'")
# and appends a value (" = '草稿'"). Score the visible name, never the role,
# the list number or the value, but keep the full option as the key.
_AX_LABEL = re.compile(
    r"^(?:\d+\.\s+)?(?:element|[A-Z][A-Za-z0-9]*)\s+"
    r"('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")"
    r"(?:\s+=\s+.*)?$"
)


def _choice_name(option: str) -> str:
    match = _AX_LABEL.match(option.strip())
    if not match:
        return option
    try:
        name = ast.literal_eval(match[1])
    except (ValueError, SyntaxError):
        return option
    return name if isinstance(name, str) and name else option


class LocalDecider:
    name = "local"

    async def decide(
        self, questions: list[Question], *, text: str = "", images: Sequence[Frame] = (), state: dict | None = None
    ) -> list[Answer]:
        start = time.perf_counter()
        out = []
        for q in questions:
            a = Answer(q.name, q.kind, backend=self.name)
            if q.kind == "predicate":
                if q.name == "addressed_to_agent":
                    a.probability = 0.85 if imperative(text) else 0.3
                elif q.name == "needs_replan":
                    a.probability = 0.1
                else:
                    a.probability = 0.5
            elif q.kind == "choice":
                opts = q.options or []
                words = _choice_tokens(text)
                # Score only the visible name: the list number, the role and
                # an element's current value are not the action the user named.
                # A value such as "发送" inside a Save field must not make
                # "点击发送" pick that field.
                names = [_choice_name(o) for o in opts]
                scores = []
                for name in names:
                    overlap = len(words & _choice_tokens(name))
                    # A whole-label match outweighs any partial bigram overlap:
                    # with ["项目记录2", "项目2"] the text "项目2" must not tie.
                    # It also counts without a shared token: a single-character
                    # CJK label ("是", "否") has no bigram to appear in "点击是".
                    bonus = len(words) if _whole_label(text, name) else 0
                    scores.append(overlap + bonus + 0.01)
                top = max(scores, default=0.0)
                # Equally strong candidates are ambiguous: ask instead of
                # taking whichever option happened to be listed first. A
                # zero-overlap tie counts too: the text matches nothing, so
                # the abstention option is the honest choice.
                if top > 0 and scores.count(top) > 1:
                    ask = next((i for i, name in enumerate(names) if _CLARIFY.match(name)), None)
                    if ask is not None:
                        scores[ask] = top * 2
                total = sum(scores) or 1.0
                a.probabilities = {o: s / total for o, s in zip(opts, scores)}
                a.choice = max(a.probabilities, key=a.probabilities.get) if opts else None
            else:
                a.score = risk_level(text, q.levels or 5)
            a.latency_ms = (time.perf_counter() - start) * 1000
            out.append(a)
        return out


def create(spec_rest: str, config) -> LocalDecider:
    return LocalDecider()
