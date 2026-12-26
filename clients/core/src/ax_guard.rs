//! Shared OS-neutral Gate 4 local high-risk semantic review rules (`LocalAXGuard`).
//!
//! Ported from macOS `app/Sources/FreefallClient/LocalAXGuard.swift` so Windows and
//! macOS share the same high-risk keywords (spending/payment, trading, deletion,
//! quit/shutdown), safe compound exclusions, generic/empty button detection, and
//! destructive key-chord rules. Native UIA/AX probes stay strictly local and are
//! never serialized or uploaded to any model.

use crate::lines::Line;

/// Default manual confirmation countdown (seconds) when a high-risk target matches.
pub const DEFAULT_COUNTDOWN_SECS: f64 = 3.0;
/// Strict local UIA/AX single-point query budget (50 ms).
pub const QUERY_BUDGET_MS: u64 = 50;

/// Lightweight local snapshot of the native accessibility control under a click point
/// or keyboard focus. Never serialized or transmitted over the wire.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct AxTargetSnapshot {
    pub role: String,
    pub title: String,
    pub label: String,
    pub value: String,
    pub dialog: String,
    /// Title/label of the enclosing dialog/window default button activated on Enter/Return.
    pub default_button: String,
}

impl AxTargetSnapshot {
    pub fn name_text(&self) -> String {
        join_non_empty(&[&self.title, &self.label])
    }

    pub fn combined_text(&self) -> String {
        join_non_empty(&[&self.title, &self.label, &self.value])
    }

    pub fn is_text_role(&self) -> bool {
        matches!(
            self.role.as_str(),
            "AXTextField"
                | "AXTextArea"
                | "AXSecureTextField"
                | "AXComboBox"
                | "AXSearchField"
                | "Edit"
                | "Document"
                | "ComboBox"
        )
    }

    pub fn is_multiline_text_role(&self) -> bool {
        matches!(self.role.as_str(), "AXTextArea" | "Document")
    }
}

/// Structured result of a single-point native UIA/AX probe within the 50 ms budget.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AxReadOutcome {
    Resolved(AxTargetSnapshot),
    Empty,
    TimedOut,
    Unavailable(i32),
}

impl AxReadOutcome {
    pub fn snapshot(&self) -> Option<&AxTargetSnapshot> {
        match self {
            Self::Resolved(snap) => Some(snap),
            _ => None,
        }
    }

    pub fn is_failure(&self) -> bool {
        matches!(self, Self::TimedOut | Self::Unavailable(_))
    }
}

/// Result of evaluating an action against Gate 4 local semantic rules.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LocalRiskDecision {
    /// Safe to proceed immediately without confirmation.
    Allow,
    /// High-risk target, destructive chord, or fail-closed timeout on sensitive intent.
    RequireReview {
        /// Standard protocol error code if denied or headless (`local_ax_guard_cancelled` / `local_ax_guard_timeout`).
        refusal_error: &'static str,
        /// Short local human-readable summary for a confirmation card.
        summary: String,
        /// Matched keyword, chord label, or timeout tag (local diagnostics only).
        matched: String,
    },
}

const EXACT_NAMES: &[&str] = &["pay"];

pub const DEFAULT_RISK_KEYWORDS: &[&str] = &[
    // Spending / payment
    "付款",
    "支付",
    "扣款",
    "扣费",
    "扣費",
    "购买",
    "購買",
    "下单",
    "下單",
    "结账",
    "结算",
    "結帳",
    "結算",
    "充值",
    "充钱",
    "充錢",
    "续费",
    "續費",
    "转账",
    "轉帳",
    "汇款",
    "匯款",
    "打款",
    "发红包",
    "發紅包",
    "发送红包",
    "發送紅包",
    "开通会员",
    "付费",
    "付費",
    "消费",
    "消費",
    "提交订单",
    "提交訂單",
    "确认支付",
    "確認支付",
    "确认转账",
    "確認轉帳",
    "立即付款",
    "立即支付",
    "pay now",
    "checkout",
    "confirm payment",
    "purchase",
    "buy",
    "charge",
    "renew",
    "place order",
    "order now",
    "transfer money",
    "send money",
    "subscribe and pay",
    "payment",
    // Financial trading, funds transfer, lending, FX, and transaction signing
    "买入",
    "買入",
    "买进",
    "買進",
    "卖出",
    "賣出",
    "卖掉",
    "賣掉",
    "建仓",
    "建倉",
    "加仓",
    "加倉",
    "减仓",
    "減倉",
    "平仓",
    "平倉",
    "清仓",
    "清倉",
    "补仓",
    "補倉",
    "调仓",
    "調倉",
    "开仓",
    "開倉",
    "撤单",
    "撤單",
    "确认委托",
    "確認委託",
    "提交委托",
    "提交委託",
    "下单委托",
    "下單委託",
    "发起委托",
    "發起委託",
    "立即委托",
    "立即委託",
    "市价委托",
    "市價委託",
    "限价委托",
    "限價委託",
    "买入委托",
    "買入委託",
    "卖出委托",
    "賣出委託",
    "委托买入",
    "委託買入",
    "委托卖出",
    "委託賣出",
    "委托下单",
    "委託下單",
    "申购",
    "申購",
    "认购",
    "認購",
    "赎回",
    "贖回",
    "开通定投",
    "开启定投",
    "确认定投",
    "立即定投",
    "新增定投",
    "提现",
    "提現",
    "提取现金",
    "提取現金",
    "转出",
    "轉出",
    "转入",
    "轉入",
    "借款",
    "贷款",
    "貸款",
    "放款",
    "还款",
    "還款",
    "借钱",
    "借錢",
    "还钱",
    "還錢",
    "换汇",
    "換匯",
    "结汇",
    "結匯",
    "购汇",
    "購匯",
    "兑换",
    "兌換",
    "授权扣款",
    "授权支付",
    "授权转账",
    "授权交易",
    "授权代扣",
    "授權扣款",
    "授權支付",
    "授權轉帳",
    "授權交易",
    "开通免密",
    "开通自动续费",
    "开通自动扣款",
    "开通代扣",
    "開通免密",
    "開通自動續費",
    "開通自動扣款",
    "确认签名",
    "確認簽名",
    "授权签名",
    "授權簽名",
    "交易签名",
    "交易簽名",
    "合约签名",
    "合約簽名",
    "转账签名",
    "轉帳簽名",
    "钱包签名",
    "錢包簽名",
    "签名交易",
    "簽名交易",
    "签名确认",
    "簽名確認",
    "签名授权",
    "簽名授權",
    "sell",
    "withdraw",
    "withdrawal",
    "redeem",
    "cash out",
    "wire transfer",
    "bank transfer",
    "transfer funds",
    "send funds",
    "repay",
    "borrow",
    "liquidate",
    "close position",
    "short sell",
    "place buy order",
    "place sell order",
    "place limit order",
    "place market order",
    "submit order",
    "confirm order",
    "cancel order",
    "token swap",
    "swap token",
    "swap tokens",
    "confirm swap",
    "sign transaction",
    "sign tx",
    "sign order",
    "sign transfer",
    "sign contract",
    "confirm signature",
    "approve transaction",
    "approve tx",
    "approve spending",
    "approve allowance",
    "approve transfer",
    // Destructive / deletion / account & power exit
    "删除",
    "刪除",
    "永久删除",
    "永久刪除",
    "删掉",
    "刪掉",
    "移除",
    "清空",
    "抹掉",
    "永久清除",
    "格式化",
    "卸载",
    "卸載",
    "注销账号",
    "註銷帳號",
    "移到废纸篓",
    "移至废纸篓",
    "移到回收站",
    "移至回收站",
    "🗑",
    "退出登录",
    "退出登錄",
    "关机",
    "關機",
    "重启",
    "重啟",
    "delete",
    "permanently delete",
    "remove",
    "erase",
    "trash",
    "uninstall",
    "wipe",
    "empty trash",
    "discard changes",
    "format disk",
    "format drive",
    "format volume",
    "shut down",
    "shutdown",
    "sign out",
    "log out",
    // Exact-name tokens
    "pay",
];

pub const DEFAULT_SAFE_PHRASES: &[&str] = &[
    "保存草稿",
    "存草稿",
    "save draft",
    "取消",
    "cancel",
    "关闭",
    "close",
    "不了",
    "暂不",
    "返回",
    "back",
    "no",
    "dismiss",
    "退出全屏",
    "exit full screen",
];

const GENERIC_NAMES: &[&str] = &[
    "确定", "確定", "确认", "確認", "继续", "繼續", "是", "好", "提交", "ok", "yes", "confirm", "continue", "submit",
    "proceed",
];

fn safe_compound_exclusions(keyword: &str) -> &'static [&'static str] {
    match keyword {
        "支付" => &["支付设置", "支付方式", "支付记录", "支付宝", "支付寶"],
        "清空" => &["清空搜索", "清空筛选", "清空过滤"],
        "payment" => &[
            "payment details",
            "payment method",
            "payment methods",
            "payment settings",
            "payment history",
            "payment info",
        ],
        "买入" => &[
            "买入价",
            "买入价格",
            "买入评级",
            "买入建议",
            "买入信号",
            "买入记录",
            "买入明细",
            "买入榜",
            "买入量",
        ],
        "買入" => &[
            "買入價",
            "買入價格",
            "買入評級",
            "買入建議",
            "買入信號",
            "買入記錄",
            "買入明細",
            "買入榜",
            "買入量",
        ],
        "卖出" => &[
            "卖出价",
            "卖出价格",
            "卖出评级",
            "卖出建议",
            "卖出信号",
            "卖出记录",
            "卖出明细",
            "卖出榜",
            "卖出量",
        ],
        "賣出" => &[
            "賣出價",
            "賣出價格",
            "賣出評級",
            "賣出建議",
            "賣出信號",
            "賣出記錄",
            "賣出明細",
            "賣出榜",
            "賣出量",
        ],
        "建仓" => &["建仓记录", "建仓明细"],
        "建倉" => &["建倉記錄", "建倉明細"],
        "加仓" => &["加仓记录", "加仓明细"],
        "加倉" => &["加倉記錄", "加倉明細"],
        "减仓" => &["减仓记录", "减仓明细"],
        "減倉" => &["減倉記錄", "減倉明細"],
        "平仓" => &["平仓记录", "平仓明细"],
        "平倉" => &["平倉記錄", "平倉明細"],
        "清仓" => &["清仓记录", "清仓明细"],
        "清倉" => &["清倉記錄", "清倉明細"],
        "补仓" => &["补仓记录", "补仓明细"],
        "補倉" => &["補倉記錄", "補倉明細"],
        "调仓" => &["调仓记录", "调仓明细"],
        "調倉" => &["調倉記錄", "調倉明細"],
        "开仓" => &["开仓记录", "开仓明细"],
        "開倉" => &["開倉記錄", "開倉明細"],
        "撤单" => &["撤单记录", "撤单明细"],
        "撤單" => &["撤單記錄", "撤單明細"],
        "申购" => &["申购记录", "申购费率", "申购状态", "申购规则", "申购明细"],
        "申購" => &["申購記錄", "申購費率", "申購狀態", "申購規則", "申購明細"],
        "认购" => &["认购记录", "认购费率", "认购规则", "认购明细"],
        "認購" => &["認購記錄", "認購費率", "認購規則", "認購明細"],
        "赎回" => &["赎回记录", "赎回费率", "赎回状态", "赎回规则", "赎回明细"],
        "贖回" => &["贖回記錄", "贖回費率", "贖回狀態", "贖回規則", "贖回明細"],
        "提现" => &["提现记录", "提现方式", "提现规则", "提现额度", "提现明细", "提现说明"],
        "提現" => &["提現記錄", "提現方式", "提現規則", "提現額度", "提現明細", "提現說明"],
        "转出" => &["转出记录", "转出明细", "转出规则"],
        "轉出" => &["轉出記錄", "轉出明細", "轉出規則"],
        "转入" => &[
            "转入记录",
            "转入明细",
            "转入规则",
            "转入后台",
            "转入草稿",
            "转入人工",
            "转入客服",
            "转入编辑",
            "转入下一步",
            "转入详情",
            "转入会议",
        ],
        "轉入" => &[
            "轉入記錄",
            "轉入明細",
            "轉入規則",
            "轉入後台",
            "轉入草稿",
            "轉入人工",
            "轉入客服",
            "轉入編輯",
            "轉入下一步",
            "轉入詳情",
            "轉入會議",
        ],
        "借款" => &["借款记录", "借款明细", "借款利率", "借款规则"],
        "贷款" => &["贷款记录", "贷款明细", "贷款利率", "贷款计算", "贷款规则"],
        "貸款" => &["貸款記錄", "貸款明細", "貸款利率", "貸款計算", "貸款規則"],
        "还款" => &["还款记录", "还款计划", "还款日历", "还款明细"],
        "還款" => &["還款記錄", "還款計劃", "還款日曆", "還款明細"],
        "换汇" => &["换汇记录", "换汇额度"],
        "換匯" => &["換匯記錄", "換匯額度"],
        "结汇" => &["结汇记录", "结汇额度"],
        "結匯" => &["結匯記錄", "結匯額度"],
        "购汇" => &["购汇记录", "购汇额度"],
        "購匯" => &["購匯記錄", "購匯額度"],
        "兑换" => &[
            "兑换码",
            "兑换记录",
            "兑换率",
            "兑换比例",
            "兑换规则",
            "兑换说明",
            "兑换中心",
            "兑换商城",
            "兑换专区",
        ],
        "兌換" => &[
            "兌換碼",
            "兌換記錄",
            "兌換率",
            "兌換比例",
            "兌換規則",
            "兌換說明",
            "兌換中心",
            "兌換商城",
            "兌換專區",
        ],
        "sell" => &[
            "sell price",
            "sell rating",
            "sell signal",
            "sell volume",
            "sell history",
            "sell side",
            "sell through",
            "sell sheet",
        ],
        "withdraw" => &[
            "withdraw history",
            "withdraw record",
            "withdraw limit",
            "withdraw fee",
            "withdraw status",
            "withdraw rule",
        ],
        "withdrawal" => &[
            "withdrawal history",
            "withdrawal record",
            "withdrawal limit",
            "withdrawal fee",
            "withdrawal status",
            "withdrawal rule",
        ],
        "redeem" => &["redeem code", "redeem history", "redeem record", "redeem rules"],
        _ => &[],
    }
}

fn join_non_empty(parts: &[&str]) -> String {
    let mut out = String::new();
    for p in parts {
        let t = p.trim();
        if t.is_empty() {
            continue;
        }
        if !out.is_empty() {
            out.push(' ');
        }
        out.push_str(t);
    }
    out
}

pub fn is_backs_out(snap: &AxTargetSnapshot) -> bool {
    let primary = snap.name_text().trim().to_lowercase();
    let candidate = if primary.is_empty() {
        snap.combined_text().trim().to_lowercase()
    } else {
        primary
    };
    if candidate.is_empty() {
        return false;
    }
    DEFAULT_SAFE_PHRASES.iter().any(|p| candidate == p.to_lowercase())
}

pub fn is_generic_or_empty(snap: Option<&AxTargetSnapshot>, for_return_submit: bool) -> bool {
    let Some(snap) = snap else {
        return true;
    };
    if for_return_submit
        && !snap.default_button.is_empty()
        && (!snap.is_multiline_text_role() || !snap.dialog.is_empty())
    {
        let btn = AxTargetSnapshot {
            role: "Button".into(),
            title: snap.default_button.clone(),
            ..Default::default()
        };
        return is_generic_or_empty(Some(&btn), false);
    }
    if is_backs_out(snap) {
        return false;
    }
    let val = if snap.is_text_role() { "" } else { snap.value.as_str() };
    [snap.title.as_str(), snap.label.as_str(), val].iter().all(|f| {
        let n = f.trim().to_lowercase();
        n.is_empty() || GENERIC_NAMES.iter().any(|g| n == *g)
    })
}

fn ascii_word_contains(haystack: &str, needle: &str) -> bool {
    if needle.is_empty() || haystack.len() < needle.len() {
        return false;
    }
    let hb = haystack.as_bytes();
    let nb = needle.as_bytes();
    let is_word = |b: u8| b.is_ascii_alphanumeric() || b == b'_';
    let mut pos = 0;
    while let Some(idx) = haystack[pos..].find(needle) {
        let start = pos + idx;
        let end = start + nb.len();
        let left_ok = start == 0 || !is_word(hb[start - 1]);
        let right_ok = end == hb.len() || !is_word(hb[end]);
        if left_ok && right_ok {
            return true;
        }
        pos = start + 1;
    }
    false
}

fn strip_safe_compounds(text: &str, keyword: &str) -> String {
    let exclusions = safe_compound_exclusions(keyword);
    if exclusions.is_empty() {
        return text.to_string();
    }
    let mut out = text.to_string();
    for phrase in exclusions {
        out = out.replace(phrase, "");
    }
    out
}

fn match_keyword_in_text(raw_text: &str, title: &str, label: &str) -> Option<&'static str> {
    let lower = raw_text.trim().to_lowercase();
    if lower.is_empty() {
        return None;
    }
    let ascii_norm = lower.replace(['-', '_'], " ");
    for &kw in DEFAULT_RISK_KEYWORDS {
        let k = kw.to_lowercase();
        let is_ascii = k.is_ascii();
        let base = if is_ascii { ascii_norm.as_str() } else { lower.as_str() };
        let sanitized = strip_safe_compounds(base, &k);
        if sanitized.trim().is_empty() {
            continue;
        }
        if EXACT_NAMES.contains(&k.as_str()) {
            let exact = [title, label]
                .iter()
                .any(|name| name.split('&').any(|seg| seg.trim().to_lowercase() == k));
            if exact {
                return Some(kw);
            }
        } else if is_ascii {
            if ascii_word_contains(&sanitized, &k) {
                return Some(kw);
            }
        } else if sanitized.contains(&k) {
            return Some(kw);
        }
    }
    None
}

/// Match a high-risk keyword in a local accessibility snapshot (1:1 Mac semantics).
pub fn match_risk_keyword(snap: &AxTargetSnapshot, for_return_submit: bool) -> Option<&'static str> {
    let can_trigger_default = for_return_submit
        && !snap.default_button.is_empty()
        && (!snap.is_multiline_text_role() || !snap.dialog.is_empty());
    if can_trigger_default {
        let btn = AxTargetSnapshot {
            role: "Button".into(),
            title: snap.default_button.clone(),
            ..Default::default()
        };
        if !is_backs_out(&btn) {
            if let Some(m) = match_keyword_in_text(&snap.default_button, &snap.default_button, "") {
                return Some(m);
            }
            if is_generic_or_empty(Some(&btn), false)
                && let Some(m) = match_keyword_in_text(&snap.dialog, &snap.dialog, "")
            {
                return Some(m);
            }
        }
    }
    if is_backs_out(snap) {
        return None;
    }
    // Never treat user-typed text inside a text field as a high-risk button caption.
    let own_text = if snap.is_text_role() {
        snap.name_text()
    } else {
        snap.combined_text()
    };
    if let Some(m) = match_keyword_in_text(&own_text, &snap.title, &snap.label) {
        return Some(m);
    }
    if !snap.dialog.is_empty()
        && let Some(m) = match_keyword_in_text(&snap.dialog, &snap.dialog, "")
    {
        return Some(m);
    }
    None
}

fn normalize_key_name(raw: &str) -> String {
    match raw.trim().to_lowercase().as_str() {
        "command" | "leftcmd" | "rightcmd" | "meta" | "super" | "win" => "cmd".into(),
        "ctrl" | "leftctrl" | "rightctrl" | "leftcontrol" | "rightcontrol" => "control".into(),
        "alt" | "leftalt" | "rightalt" | "leftoption" | "rightoption" => "option".into(),
        "leftshift" | "rightshift" => "shift".into(),
        "backspace" => "backspace".into(),
        "delete" | "del" | "forwarddelete" => "forwarddelete".into(),
        "enter" => "return".into(),
        other => other.to_string(),
    }
}

/// Returns a human-readable label when `keys` combined with `held` forms a destructive
/// delete or force-close chord (covers both Windows and macOS conventions).
pub fn match_risk_key_chord(keys: &[String], held: &[String]) -> Option<&'static str> {
    let mut norm: Vec<String> = keys.iter().chain(held.iter()).map(|s| normalize_key_name(s)).collect();
    norm.sort();
    norm.dedup();
    let has = |k: &str| norm.iter().any(|x| x == k);

    if has("cmd") && (has("backspace") || has("forwarddelete")) {
        if has("option") && has("shift") {
            return Some("⌘⌥⇧Delete");
        }
        if has("shift") {
            return Some("⌘⇧Delete");
        }
        if has("option") {
            return Some("⌘⌥Delete");
        }
        return Some("⌘Delete");
    }
    if has("shift") && has("forwarddelete") {
        return Some("Shift+Delete");
    }
    if has("option") && has("f4") {
        return Some("Alt+F4");
    }
    None
}

/// True when a keyboard command triggers Return/Enter submission.
pub fn is_return_submit(line: &Line, held: &[String]) -> bool {
    match line {
        Line::Hold { key } => {
            let k = normalize_key_name(key);
            let has_alt = held.iter().any(|h| normalize_key_name(h) == "option");
            k == "return" && !has_alt
        }
        Line::Press { keys } => {
            let has_ret = keys
                .iter()
                .chain(held.iter())
                .any(|k| normalize_key_name(k) == "return");
            let has_alt = keys
                .iter()
                .chain(held.iter())
                .any(|k| normalize_key_name(k) == "option");
            has_ret && !has_alt
        }
        Line::Type { text } => text.contains('\n') || text.contains('\r'),
        _ => false,
    }
}

/// True when a keyboard command can activate the currently focused button or dialog.
pub fn needs_focus_review(line: &Line, held: &[String]) -> bool {
    if is_return_submit(line, held) {
        return true;
    }
    match line {
        Line::Press { keys } => {
            let all: Vec<String> = keys.iter().chain(held.iter()).map(|s| normalize_key_name(s)).collect();
            let has_mod = all.iter().any(|k| matches!(k.as_str(), "cmd" | "control" | "option"));
            all.iter().any(|k| k == "space") && !has_mod
        }
        _ => false,
    }
}

/// Evaluate a local accessibility read outcome against Gate 4 rules.
pub fn evaluate_outcome(
    outcome: &AxReadOutcome,
    is_click: bool,
    for_return_submit: bool,
    sensitive_intent: bool,
) -> LocalRiskDecision {
    match outcome {
        AxReadOutcome::TimedOut => {
            if sensitive_intent {
                LocalRiskDecision::RequireReview {
                    refusal_error: "local_ax_guard_timeout",
                    summary: "无法在 50ms 内确认该敏感目标，请手动确认".into(),
                    matched: "ax_timeout".into(),
                }
            } else {
                LocalRiskDecision::Allow
            }
        }
        AxReadOutcome::Unavailable(code) => {
            if sensitive_intent {
                LocalRiskDecision::RequireReview {
                    refusal_error: "local_ax_guard_cancelled",
                    summary: "本地辅助功能查询不可用，敏感操作需手动确认".into(),
                    matched: format!("ax_unavailable({code})"),
                }
            } else {
                LocalRiskDecision::Allow
            }
        }
        AxReadOutcome::Empty => {
            if sensitive_intent {
                LocalRiskDecision::RequireReview {
                    refusal_error: "local_ax_guard_cancelled",
                    summary: if is_click {
                        "该敏感操作目标无明确文字标签，请确认后再点击".into()
                    } else {
                        "当前焦点控件无明确标签，请确认后再执行按键".into()
                    },
                    matched: "generic_or_empty".into(),
                }
            } else {
                LocalRiskDecision::Allow
            }
        }
        AxReadOutcome::Resolved(snap) => {
            if let Some(kw) = match_risk_keyword(snap, for_return_submit) {
                let summary = if is_click {
                    format!("要点击含「{kw}」的控件吗？")
                } else {
                    format!("当前焦点含「{kw}」，确认执行按键操作吗？")
                };
                return LocalRiskDecision::RequireReview {
                    refusal_error: "local_ax_guard_cancelled",
                    summary,
                    matched: kw.into(),
                };
            }
            if sensitive_intent && is_generic_or_empty(Some(snap), for_return_submit) {
                return LocalRiskDecision::RequireReview {
                    refusal_error: "local_ax_guard_cancelled",
                    summary: "敏感指令命中通用确认按钮，请手动确认".into(),
                    matched: "generic_or_empty".into(),
                };
            }
            LocalRiskDecision::Allow
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn high_risk_keywords_and_safe_exclusions_match_mac_semantics() {
        let pay_btn = AxTargetSnapshot {
            role: "Button".into(),
            title: "立即支付 ¥199".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&pay_btn, false), Some("支付"));

        // Safe compound exclusion: 支付宝 / 支付方式 / payment settings must NOT trigger.
        let alipay = AxTargetSnapshot {
            role: "Button".into(),
            title: "支付宝".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&alipay, false), None);

        let pay_settings = AxTargetSnapshot {
            role: "Button".into(),
            title: "Payment Settings".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&pay_settings, false), None);

        // ASCII word boundary: "display" must NOT match exact "pay".
        let display_btn = AxTargetSnapshot {
            role: "Button".into(),
            title: "Display".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&display_btn, false), None);

        // Cancel / back out button inside a delete dialog must be allowed.
        let cancel_btn = AxTargetSnapshot {
            role: "Button".into(),
            title: "取消".into(),
            dialog: "确定永久删除此文件吗？".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&cancel_btn, false), None);

        // Pressing Return inside that same dialog invokes the default button!
        let cancel_with_default = AxTargetSnapshot {
            role: "Button".into(),
            title: "取消".into(),
            dialog: "确定永久删除此文件吗？".into(),
            default_button: "确定".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&cancel_with_default, true), Some("删除"));

        // Text field user content must NOT be mistaken for a high-risk button.
        let edit = AxTargetSnapshot {
            role: "Edit".into(),
            title: "搜索框".into(),
            value: "如何删除缓存".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&edit, false), None);
    }

    #[test]
    fn destructive_chords_and_timeout_fail_closed_on_sensitive_intent() {
        assert_eq!(
            match_risk_key_chord(&["shift".into(), "delete".into()], &[]),
            Some("Shift+Delete")
        );
        assert_eq!(match_risk_key_chord(&["alt".into(), "f4".into()], &[]), Some("Alt+F4"));
        assert_eq!(match_risk_key_chord(&["ctrl".into(), "c".into()], &[]), None);

        // Timeout on non-sensitive click allows; timeout on sensitive click fails closed.
        assert_eq!(
            evaluate_outcome(&AxReadOutcome::TimedOut, true, false, false),
            LocalRiskDecision::Allow
        );
        let sens = evaluate_outcome(&AxReadOutcome::TimedOut, true, false, true);
        assert!(matches!(
            sens,
            LocalRiskDecision::RequireReview {
                refusal_error: "local_ax_guard_timeout",
                ..
            }
        ));
    }
}
