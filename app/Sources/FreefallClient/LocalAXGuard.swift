import AppKit
import ApplicationServices
import Foundation
import FreefallCore

/// Lightweight snapshot of the native macOS Accessibility element under a click point or keyboard focus.
public struct AXTargetSnapshot: Equatable, Sendable {
    // A replacement control can have exactly the same visible text.
    struct Identity: Equatable, @unchecked Sendable {
        let pid: pid_t
        let element: AXUIElement
        static func == (lhs: Self, rhs: Self) -> Bool {
            lhs.pid == rhs.pid && CFEqual(lhs.element, rhs.element)
        }
    }
    var identity: Identity?
    public let role: String
    public let title: String
    public let label: String
    public let value: String
    public let dialog: String
    /// Title/label of the enclosing dialog/sheet/window default button (`AXDefaultButton`),
    /// activated when the user or agent presses Return/Enter.
    public let defaultButton: String

    public init(role: String = "", title: String = "", label: String = "", value: String = "",
                dialog: String = "", defaultButton: String = "") {
        self.role = role
        self.title = title
        self.label = label
        self.value = value
        self.dialog = dialog
        self.defaultButton = defaultButton
    }

    public var combinedText: String {
        [title, label, value].filter { !$0.isEmpty }.joined(separator: " ")
    }

    public var nameText: String {
        [title, label].filter { !$0.isEmpty }.joined(separator: " ")
    }
}

/// Structured result of an Accessibility inspection within the strict 50 ms IPC budget.
/// Distinguishes clean empty/canvas surfaces (`.empty`) from IPC timeouts (`.timedOut`)
/// and disabled/failing AX IPC (`.unavailable`), enabling fail-closed behavior on timeout.
public enum AXReadOutcome: Equatable, Sendable {
    case resolved(AXTargetSnapshot)
    case empty
    case timedOut
    case unavailable(Int32)

    public var snapshot: AXTargetSnapshot? {
        if case .resolved(let snap) = self { return snap }
        return nil
    }

    public var isFailure: Bool {
        switch self {
        case .timedOut, .unavailable: return true
        case .resolved, .empty: return false
        }
    }
}

/// Decision returned by a client-side `ClickPacing` countdown confirmation prompt.
public enum ClickPacingDecision: Equatable, Sendable {
    case proceed
    case cancelled(String)
    case timedOut
}

/// Request delivered to the client UI when `LocalAXGuard` spots a high-risk target.
public struct ClickPacingRequest: Equatable, Sendable {
    public let point: CGPoint
    public let verb: String
    public let matchedKeyword: String
    public let targetText: String
    public let countdownSeconds: Double

    public init(point: CGPoint, verb: String, matchedKeyword: String, targetText: String, countdownSeconds: Double) {
        self.point = point
        self.verb = verb
        self.matchedKeyword = matchedKeyword
        self.targetText = targetText
        self.countdownSeconds = countdownSeconds
    }
}

/// Client-side pre-action final-review guard (zero server-side interception).
///
/// Right before posting a mutating click or key action in `qwen-direct` / zero-server-gate mode,
/// glances at the target point or focused control via macOS AX with a 50 ms timeout.
/// Only irreversible spending/payment and deletion actions require manual confirmation;
/// ordinary clicks and sending messages proceed with zero prompt.
public final class LocalAXGuard {
    public static let defaultCountdown = 3.0
    private static let exactNames = ["pay"]
    public static let defaultRiskKeywords: [String] = [
        // Spending / payment
        "付款", "支付", "扣款", "扣费", "扣費", "购买", "購買", "下单", "下單",
        "结账", "结算", "結帳", "結算", "充值", "充钱", "充錢", "续费", "續費",
        "转账", "轉帳", "汇款", "匯款", "打款", "发红包", "發紅包", "发送红包", "發送紅包",
        "开通会员", "付费", "付費", "消费", "消費", "提交订单", "提交訂單",
        "确认支付", "確認支付", "确认转账", "確認轉帳", "立即付款", "立即支付",
        "pay now", "checkout", "confirm payment", "purchase", "buy", "charge",
        "renew", "place order", "order now", "transfer money", "send money",
        "subscribe and pay", "payment",
        // Financial trading, funds transfer, lending, FX, and transaction signing
        "买入", "買入", "买进", "買進", "卖出", "賣出", "卖掉", "賣掉",
        "建仓", "建倉", "加仓", "加倉", "减仓", "減倉", "平仓", "平倉",
        "清仓", "清倉", "补仓", "補倉", "调仓", "調倉", "开仓", "開倉",
        "撤单", "撤單", "确认委托", "確認委託", "提交委托", "提交委託", "下单委托", "下單委託",
        "发起委托", "發起委託", "立即委托", "立即委託", "市价委托", "市價委託", "限价委托", "限價委託",
        "买入委托", "買入委託", "卖出委托", "賣出委託", "委托买入", "委託買入", "委托卖出", "委託賣出",
        "委托下单", "委託下單",
        "申购", "申購", "认购", "認購", "赎回", "贖回",
        "开通定投", "开启定投", "确认定投", "立即定投", "新增定投",
        "提现", "提現", "提取现金", "提取現金", "转出", "轉出", "转入", "轉入",
        "借款", "贷款", "貸款", "放款", "还款", "還款", "借钱", "借錢", "还钱", "還錢",
        "换汇", "換匯", "结汇", "結匯", "购汇", "購匯", "兑换", "兌換",
        "授权扣款", "授权支付", "授权转账", "授权交易", "授权代扣",
        "授權扣款", "授權支付", "授權轉帳", "授權交易",
        "开通免密", "开通自动续费", "开通自动扣款", "开通代扣",
        "開通免密", "開通自動續費", "開通自動扣款",
        "确认签名", "確認簽名", "授权签名", "授權簽名", "交易签名", "交易簽名",
        "合约签名", "合約簽名", "转账签名", "轉帳簽名", "钱包签名", "錢包簽名",
        "签名交易", "簽名交易", "签名确认", "簽名確認", "签名授权", "簽名授權",
        "sell", "withdraw", "withdrawal", "redeem", "cash out",
        "wire transfer", "bank transfer", "transfer funds", "send funds",
        "repay", "borrow", "liquidate", "close position", "short sell",
        "place buy order", "place sell order", "place limit order", "place market order",
        "submit order", "confirm order", "cancel order",
        "token swap", "swap token", "swap tokens", "confirm swap",
        "sign transaction", "sign tx", "sign order", "sign transfer", "sign contract", "confirm signature",
        "approve transaction", "approve tx", "approve spending", "approve allowance", "approve transfer",
        // Destructive / deletion
        "删除", "刪除", "永久删除", "永久刪除", "删掉", "刪掉", "移除",
        "清空", "抹掉", "永久清除", "格式化", "卸载", "卸載", "注销账号", "註銷帳號",
        "清除", "重置", "解散", "作废", "作廢", "注销", "註銷",
        "移到废纸篓", "移至废纸篓", "移到回收站", "移至回收站", "🗑",
        "delete", "permanently delete", "remove", "erase", "trash", "uninstall",
        "wipe", "empty trash", "discard changes", "format disk", "format drive", "format volume",
        // Outbound send actions (buttons/menu items; editable inputs only prompt on Return submit)
        "发送", "發送", "立即发送", "立即發送", "确认发送", "確認發送",
        "发送消息", "發送消息", "发送邮件", "發送郵件", "发出", "發出",
        "传送", "傳送", "传送消息", "傳送訊息",
        "send", "resend", "send now", "send message", "send email", "send mail", "send reply", "post reply",
    ] + exactNames

    private static let sendRiskKeywords: Set<String> = [
        "发送", "發送", "立即发送", "立即發送", "确认发送", "確認發送",
        "发送消息", "發送消息", "发送邮件", "發送郵件", "发出", "發出",
        "传送", "傳送", "传送消息", "傳送訊息",
        "send", "resend", "send now", "send message", "send email", "send mail", "send reply", "post reply",
    ]

    private static let searchOrAddressHints: [String] = [
        "搜索", "查找", "筛选", "过滤", "地址", "百度搜索", "百度一下",
        "search", "find", "filter", "address", "url", "location",
    ]

    private static let chatOrMailComposerHints: [String] = [
        "消息", "聊天", "回复", "回覆", "评论", "評論", "私信", "发给", "發給",
        "发送", "發送", "传送", "傳送", "邮件", "郵件", "写信", "寫信", "群聊",
        "chat", "message", "reply", "comment", "composer", "send", "mail", "imessage", "dm",
    ]

    private static let documentFileExtensions: [String] = [
        ".md", ".txt", ".doc", ".docx", ".rtf", ".pages", ".tex", ".csv",
        ".py", ".swift", ".rs", ".js", ".ts", ".tsx", ".jsx", ".json", ".yaml", ".yml", ".html", ".css",
    ]

    private static let safeExactSendLabels: Set<String> = [
        "已发送", "已發送", "已发出", "已發出", "已传送", "已傳送",
        "发件箱", "發件箱", "发送箱", "發送箱", "发送人", "發送人", "发送者", "發送者", "发送方", "發送方",
        "send history", "send settings", "send status", "send log", "send logs", "auto send settings",
    ]

    private static let safeSendNavigationSuffixes: [String] = [
        "记录", "記錄", "历史", "歷史", "设置", "設置", "状态", "狀態",
        "时间", "時間", "方式", "失败", "失敗", "成功", "明细", "明細", "列表", "偏好",
        "history", "settings", "preferences", "status",
    ]

    public static let defaultSafePhrases: [String] = [
        "保存草稿", "存草稿", "save draft", "取消", "cancel", "关闭", "close",
        "不了", "暂不", "返回", "back", "no", "dismiss",
    ]

    private static let genericNames: Set<String> = [
        "确定", "確定", "确认", "確認", "继续", "繼續", "是", "好", "提交",
        "ok", "yes", "confirm", "continue", "submit", "proceed",
    ]

    private static let safeCompoundExclusions: [String: [String]] = [
        "支付": ["支付设置", "支付方式", "支付记录", "支付宝", "支付寶"],
        "清空": ["清空搜索", "清空筛选", "清空过滤"],
        "清除": ["清除搜索", "清除筛选", "清除过滤", "清除格式", "清除缓存"],
        "payment": ["payment details", "payment method", "payment methods", "payment settings", "payment history", "payment info"],
        "买入": ["买入价", "买入价格", "买入评级", "买入建议", "买入信号", "买入记录", "买入明细", "买入榜", "买入量"],
        "買入": ["買入價", "買入價格", "買入評級", "買入建議", "買入信號", "買入記錄", "買入明細", "買入榜", "買入量"],
        "卖出": ["卖出价", "卖出价格", "卖出评级", "卖出建议", "卖出信号", "卖出记录", "卖出明细", "卖出榜", "卖出量"],
        "賣出": ["賣出價", "賣出價格", "賣出評級", "賣出建議", "賣出信號", "賣出記錄", "賣出明細", "賣出榜", "賣出量"],
        "建仓": ["建仓记录", "建仓明细"], "建倉": ["建倉記錄", "建倉明細"],
        "加仓": ["加仓记录", "加仓明细"], "加倉": ["加倉記錄", "加倉明細"],
        "减仓": ["减仓记录", "减仓明细"], "減倉": ["減倉記錄", "減倉明細"],
        "平仓": ["平仓记录", "平仓明细"], "平倉": ["平倉記錄", "平倉明細"],
        "清仓": ["清仓记录", "清仓明细"], "清倉": ["清倉記錄", "清倉明細"],
        "补仓": ["补仓记录", "补仓明细"], "補倉": ["補倉記錄", "補倉明細"],
        "调仓": ["调仓记录", "调仓明细"], "調倉": ["調倉記錄", "調倉明細"],
        "开仓": ["开仓记录", "开仓明细"], "開倉": ["開倉記錄", "開倉明細"],
        "撤单": ["撤单记录", "撤单明细"], "撤單": ["撤單記錄", "撤單明細"],
        "申购": ["申购记录", "申购费率", "申购状态", "申购规则", "申购明细"],
        "申購": ["申購記錄", "申購費率", "申購狀態", "申購規則", "申購明細"],
        "认购": ["认购记录", "认购费率", "认购规则", "认购明细"],
        "認購": ["認購記錄", "認購費率", "認購規則", "認購明細"],
        "赎回": ["赎回记录", "赎回费率", "赎回状态", "赎回规则", "赎回明细"],
        "贖回": ["贖回記錄", "贖回費率", "贖回狀態", "贖回規則", "贖回明細"],
        "提现": ["提现记录", "提现方式", "提现规则", "提现额度", "提现明细", "提现说明"],
        "提現": ["提現記錄", "提現方式", "提現規則", "提現額度", "提現明細", "提現說明"],
        "转出": ["转出记录", "转出明细", "转出规则"],
        "轉出": ["轉出記錄", "轉出明細", "轉出規則"],
        "转入": ["转入记录", "转入明细", "转入规则", "转入后台", "转入草稿", "转入人工", "转入客服", "转入编辑", "转入下一步", "转入详情", "转入会议"],
        "轉入": ["轉入記錄", "轉入明細", "轉入規則", "轉入後台", "轉入草稿", "轉入人工", "轉入客服", "轉入編輯", "轉入下一步", "轉入詳情", "轉入會議"],
        "借款": ["借款记录", "借款明细", "借款利率", "借款规则"],
        "贷款": ["贷款记录", "贷款明细", "贷款利率", "贷款计算", "贷款规则"],
        "貸款": ["貸款記錄", "貸款明細", "貸款利率", "貸款計算", "貸款規則"],
        "还款": ["还款记录", "还款计划", "还款日历", "还款明细"],
        "還款": ["還款記錄", "還款計劃", "還款日曆", "還款明細"],
        "换汇": ["换汇记录", "换汇额度"], "換匯": ["換匯記錄", "換匯額度"],
        "结汇": ["结汇记录", "结汇额度"], "結匯": ["結匯記錄", "結匯額度"],
        "购汇": ["购汇记录", "购汇额度"], "購匯": ["購匯記錄", "購匯額度"],
        "兑换": ["兑换码", "兑换记录", "兑换率", "兑换比例", "兑换规则", "兑换说明", "兑换中心", "兑换商城", "兑换专区"],
        "兌換": ["兌換碼", "兌換記錄", "兌換率", "兌換比例", "兌換規則", "兌換說明", "兌換中心", "兌換商城", "兌換專區"],
        "sell": ["sell price", "sell rating", "sell signal", "sell volume", "sell history", "sell side", "sell through", "sell sheet"],
        "withdraw": ["withdraw history", "withdraw record", "withdraw limit", "withdraw fee", "withdraw status", "withdraw rule"],
        "withdrawal": ["withdrawal history", "withdrawal record", "withdrawal limit", "withdrawal fee", "withdrawal status", "withdrawal rule"],
        "redeem": ["redeem code", "redeem history", "redeem record", "redeem rules"],
        "发送": ["已发送", "发送箱", "发件箱", "定时发送设置", "自动发送设置"],
        "發送": ["已發送", "發送箱", "發件箱", "定時發送設置", "自動發送設置"],
        "发出": ["已发出"],
        "發出": ["已發出"],
        "传送": ["已传送"],
        "傳送": ["已傳送"],
    ]

    public let riskKeywords: [String]
    public let safePhrases: [String]
    public let countdownSeconds: Double
    private let reader: (CGPoint) -> AXTargetSnapshot?
    private let prompt: (ClickPacingRequest) -> ClickPacingDecision

    public init(
        riskKeywords: [String] = LocalAXGuard.defaultRiskKeywords,
        safePhrases: [String] = LocalAXGuard.defaultSafePhrases,
        countdownSeconds: Double = LocalAXGuard.defaultCountdown,
        reader: @escaping (CGPoint) -> AXTargetSnapshot? = LocalAXGuard.systemAXRead,
        prompt: @escaping (ClickPacingRequest) -> ClickPacingDecision
    ) {
        self.riskKeywords = riskKeywords
        self.safePhrases = safePhrases
        self.countdownSeconds = countdownSeconds
        self.reader = reader
        self.prompt = prompt
    }

    /// Inspect the target point via AX. Returns `.proceed` immediately for safe/unknown targets;
    /// triggers the `ClickPacing` countdown prompt only when a high-risk keyword matches.
    public func review(point: CGPoint, verb: String) -> ClickPacingDecision {
        guard let snap = reader(point) else { return .proceed }
        return reviewOutcome(.resolved(snap), point: point, verb: verb)
    }

    /// Fail closed on AX IPC timeout/unavailable only when the active intent is
    /// sensitive or a high-risk confirmation dialog is already identified.
    /// Ordinary non-sensitive actions proceed so non-AX or momentarily busy apps
    /// never deadlock on manual prompts.
    public static func shouldFailClosedOnAXFailure(sensitiveIntent: Bool, hasHighRiskDialog: Bool = false) -> Bool {
        sensitiveIntent || hasHighRiskDialog
    }

    /// Evaluate a structured `AXReadOutcome`. Fails closed into manual `ClickPacing`
    /// confirmation on AX timeout/unavailable only when `sensitiveIntent` or
    /// `hasHighRiskDialog` is active; resolved high-risk targets always prompt.
    public func reviewOutcome(_ outcome: AXReadOutcome, point: CGPoint, verb: String,
                              forReturnSubmit: Bool = false,
                              sensitiveIntent: Bool = false,
                              hasHighRiskDialog: Bool = false) -> ClickPacingDecision {
        switch outcome {
        case .empty:
            return .proceed
        case .timedOut:
            guard Self.shouldFailClosedOnAXFailure(sensitiveIntent: sensitiveIntent,
                                                   hasHighRiskDialog: hasHighRiskDialog) else {
                return .proceed
            }
            let req = ClickPacingRequest(
                point: point,
                verb: verb,
                matchedKeyword: "ax_timeout",
                targetText: "AX timeout (50ms)",
                countdownSeconds: countdownSeconds
            )
            return prompt(req)
        case .unavailable(let code):
            guard Self.shouldFailClosedOnAXFailure(sensitiveIntent: sensitiveIntent,
                                                   hasHighRiskDialog: hasHighRiskDialog) else {
                return .proceed
            }
            let req = ClickPacingRequest(
                point: point,
                verb: verb,
                matchedKeyword: "ax_unavailable(\(code))",
                targetText: "AX unavailable",
                countdownSeconds: countdownSeconds
            )
            return prompt(req)
        case .resolved(let snap):
            guard let matched = Self.matchRiskKeyword(
                in: snap,
                riskKeywords: riskKeywords,
                safePhrases: safePhrases,
                forReturnSubmit: forReturnSubmit
            ) else { return .proceed }
            let req = ClickPacingRequest(
                point: point,
                verb: verb,
                matchedKeyword: matched,
                targetText: snap.combinedText.isEmpty ? snap.defaultButton : snap.combinedText,
                countdownSeconds: countdownSeconds
            )
            return prompt(req)
        }
    }

    public func matchRiskKeyword(in snap: AXTargetSnapshot, forReturnSubmit: Bool = false) -> String? {
        Self.matchRiskKeyword(in: snap, riskKeywords: riskKeywords, safePhrases: safePhrases,
                              forReturnSubmit: forReturnSubmit)
    }

    public static func isBacksOut(_ snap: AXTargetSnapshot, safePhrases: [String] = defaultSafePhrases) -> Bool {
        let primary = snap.nameText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let candidate = primary.isEmpty ? snap.combinedText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() : primary
        guard !candidate.isEmpty else { return false }
        return safePhrases.contains { candidate == $0.lowercased() }
    }

    public static func isSearchOrAddressField(_ snap: AXTargetSnapshot) -> Bool {
        if snap.role == "AXSearchField" { return true }
        let isInput = AXNode.textRoles.contains(snap.role) || snap.role == "AXComboBox"
        guard isInput else { return false }
        let lower = snap.nameText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return false }
        return searchOrAddressHints.contains { hint in
            if hint.allSatisfy(\.isASCII) {
                let pattern = "\\b" + NSRegularExpression.escapedPattern(for: hint) + "\\b"
                return lower.range(of: pattern, options: .regularExpression) != nil
            }
            return lower.contains(hint)
        }
    }

    private static func isSafeSendNavigationLabel(_ raw: String) -> Bool {
        let lower = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
            .replacingOccurrences(of: "-", with: " ")
            .replacingOccurrences(of: "_", with: " ")
        guard !lower.isEmpty else { return false }
        if safeExactSendLabels.contains(lower) { return true }
        return safeSendNavigationSuffixes.contains { suffix in
            if suffix.allSatisfy(\.isASCII) {
                return lower == suffix || lower.hasSuffix(" " + suffix)
            }
            return lower.hasSuffix(suffix)
        }
    }

    /// True when Return/Enter in an editable text control likely sends a chat message,
    /// reply, comment, or email (excluding search/address fields and ordinary document editors).
    public static func isChatOrMailComposer(_ snap: AXTargetSnapshot) -> Bool {
        let isInput = AXNode.textRoles.contains(snap.role) || snap.role == "AXComboBox"
        guard isInput, !isSearchOrAddressField(snap) else { return false }
        let lower = snap.nameText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return false }
        // Exclude ordinary document/code filenames (e.g. "邮件模板.md", "chat_notes.txt").
        if documentFileExtensions.contains(where: { lower.hasSuffix($0) }) { return false }
        return chatOrMailComposerHints.contains { hint in
            if hint.allSatisfy(\.isASCII) {
                let pattern = "\\b" + NSRegularExpression.escapedPattern(for: hint) + "\\b"
                return lower.range(of: pattern, options: .regularExpression) != nil
            }
            return lower.contains(hint)
        }
    }

    static func matchRiskKeyword(in snap: AXTargetSnapshot, riskKeywords: [String] = defaultRiskKeywords,
                                 safePhrases: [String] = defaultSafePhrases,
                                 forReturnSubmit: Bool = false) -> String? {
        // On Return/Enter inside a macOS dialog/sheet, the default button fires even when
        // keyboard focus sits on a non-button control or Cancel button.
        // In a multiline AXTextArea outside a dialog, Return inserts a newline rather than submitting.
        let canTriggerDefaultButton = forReturnSubmit && !snap.defaultButton.isEmpty
            && (snap.role != "AXTextArea" || !snap.dialog.isEmpty)
        if canTriggerDefaultButton {
            let button = AXTargetSnapshot(role: "AXButton", title: snap.defaultButton)
            if !isBacksOut(button, safePhrases: safePhrases) {
                if let match = matchKeyword(in: snap.defaultButton, title: snap.defaultButton,
                                            label: "", riskKeywords: riskKeywords) { return match }
                // Return invokes the default, even with keyboard focus on Cancel.
                if isGenericOrEmpty(button),
                   let match = matchKeyword(in: snap.dialog, title: snap.dialog, label: "", riskKeywords: riskKeywords) {
                    return match
                }
            }
        }
        if isBacksOut(snap, safePhrases: safePhrases) { return nil }
        let isTextInput = AXNode.textRoles.contains(snap.role) || snap.role == "AXSearchField" || snap.role == "AXComboBox"
        let nonSendKeywords = riskKeywords.filter { !sendRiskKeywords.contains($0.lowercased()) }
        if isTextInput {
            if forReturnSubmit {
                if isChatOrMailComposer(snap) && riskKeywords.contains(where: { sendRiskKeywords.contains($0.lowercased()) }) {
                    return "发送"
                }
            }
            // Clicking an editable field only focuses it, and Return in a search/document field does not send:
            // exclude send keywords from both ownText and enclosing dialog title.
            let isDocumentFile = documentFileExtensions.contains {
                snap.nameText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().hasSuffix($0)
            }
            let effectiveKeywords = (forReturnSubmit && !isSearchOrAddressField(snap) && !isDocumentFile)
                ? riskKeywords
                : nonSendKeywords
            if let matched = matchKeyword(in: snap.nameText, title: snap.title, label: snap.label,
                                          riskKeywords: effectiveKeywords) {
                return matched
            }
            if !snap.dialog.isEmpty,
               let dialogMatch = matchKeyword(in: snap.dialog, title: snap.dialog, label: "",
                                              riskKeywords: effectiveKeywords) {
                return dialogMatch
            }
            return nil
        }
        // Non-text controls (buttons, menu items, links) match all risk keywords including explicit Send,
        // while excluding passive send navigation/history/settings entries.
        let controlKeywords = isSafeSendNavigationLabel(snap.combinedText) ? nonSendKeywords : riskKeywords
        if let matched = matchKeyword(in: snap.combinedText, title: snap.title, label: snap.label,
                                      riskKeywords: controlKeywords) {
            return matched
        }
        if !snap.dialog.isEmpty,
           let dialogMatch = matchKeyword(in: snap.dialog, title: snap.dialog, label: "", riskKeywords: riskKeywords) {
            return dialogMatch
        }
        return nil
    }

    private static func matchKeyword(in rawText: String, title: String, label: String, riskKeywords: [String]) -> String? {
        let lower = rawText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return nil }
        for kw in riskKeywords {
            let k = kw.lowercased()
            let isASCII = k.allSatisfy(\.isASCII)
            let base = isASCII ? lower.replacingOccurrences(of: "-", with: " ").replacingOccurrences(of: "_", with: " ") : lower
            let sanitized = stripSafeCompounds(base, keyword: k)
            guard !sanitized.isEmpty else { continue }
            if exactNames.contains(k) {
                if [title, label].contains(where: { name in
                    name.split(separator: "&").contains {
                        $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == k
                    }
                }) { return kw }
            } else if isASCII {
                // Word-boundary check for ASCII keywords so "resend" or "display" do not false-trigger.
                let pattern = "\\b" + NSRegularExpression.escapedPattern(for: k) + "\\b"
                if sanitized.range(of: pattern, options: .regularExpression) != nil {
                    return kw
                }
            } else if sanitized.contains(k) {
                return kw
            }
        }
        return nil
    }

    private static func stripSafeCompounds(_ text: String, keyword: String) -> String {
        guard let exclusions = safeCompoundExclusions[keyword] else { return text }
        var out = text
        for phrase in exclusions {
            out = out.replacingOccurrences(of: phrase, with: "")
        }
        return out
    }

    /// True when the target control has no readable label (e.g., an icon-only web button)
    /// or only a generic confirmation caption ("OK", "确定", "Confirm"). Used as a semantic
    /// fallback when the active user instruction involves payment or deletion.
    public static func isGenericOrEmpty(_ snap: AXTargetSnapshot?, forReturnSubmit: Bool = false) -> Bool {
        guard let snap else { return true }
        if forReturnSubmit, !snap.defaultButton.isEmpty, snap.role != "AXTextArea" || !snap.dialog.isEmpty {
            return isGenericOrEmpty(AXTargetSnapshot(role: "AXButton", title: snap.defaultButton))
        }
        if isBacksOut(snap) { return false }
        let fields = [snap.title, snap.label, AXNode.textRoles.contains(snap.role) ? "" : snap.value]
        return fields.allSatisfy {
            let name = $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            return name.isEmpty || genericNames.contains(name)
        }
    }

    /// Returns a human-readable label when `keys` combined with `held` forms a destructive delete chord.
    public static func matchRiskKeyChord(keys: [String], held: Set<String> = []) -> String? {
        let normalized = Set(keys.map(normalizeKeyName)).union(held.map(normalizeKeyName))
        if normalized.contains("cmd") && (normalized.contains("delete") || normalized.contains("forwarddelete")) {
            if normalized.contains("option") && normalized.contains("shift") { return "⌘⌥⇧Delete" }
            if normalized.contains("shift") { return "⌘⇧Delete" }
            if normalized.contains("option") { return "⌘⌥Delete" }
            return "⌘Delete"
        }
        if normalized.contains("shift") && normalized.contains("forwarddelete") {
            return "⇧ForwardDelete"
        }
        return nil
    }

    /// Returns a human-readable label when `keys` combined with `held` forms an outbound send shortcut
    /// (`⌘Return` or `⌃Return` in chat/mail/web forms), excluding `⌥Return`.
    public static func matchSendKeyChord(keys: [String], held: Set<String> = []) -> String? {
        let normalized = Set(keys.map(normalizeKeyName)).union(held.map(normalizeKeyName))
        guard normalized.contains("return"), !normalized.contains("option") else { return nil }
        if normalized.contains("cmd") { return "⌘Return" }
        if normalized.contains("control") { return "⌃Return" }
        return nil
    }

    /// True when a pointer command presses down or drags on a target control
    /// (`click`, `double`, `drag`, `holdMouse`) and must undergo high-risk AX review.
    public static func needsPointerReview(_ command: Command) -> Bool {
        switch command {
        case .click, .double, .drag, .holdMouse:
            return true
        default:
            return false
        }
    }

    /// True when a keyboard command triggers Return/Enter submission (activating a dialog's
    /// default button, or sending/submitting via Cmd+Return / Ctrl+Return in chat & web forms).
    public static func isReturnSubmit(_ command: Command, held: Set<String> = []) -> Bool {
        switch command {
        case .hold(let key):
            return isReturnSubmit(.press(keys: [key]), held: held)
        case .press(let keys):
            let normalized = Set(keys.map(normalizeKeyName)).union(held.map(normalizeKeyName))
            return normalized.contains("return") && !normalized.contains("option")
        case .type(let text):
            return text.contains("\n") || text.contains("\r")
        default:
            return false
        }
    }

    /// True when a keyboard command can activate the currently focused button or dialog.
    public static func needsFocusReview(_ command: Command, held: Set<String> = []) -> Bool {
        if isReturnSubmit(command, held: held) { return true }
        switch command {
        case .hold(let key):
            return needsFocusReview(.press(keys: [key]), held: held)
        case .press(let keys):
            let normalized = Set(keys.map(normalizeKeyName)).union(held.map(normalizeKeyName))
            let hasShortcutModifier = normalized.contains("cmd") || normalized.contains("control") || normalized.contains("option")
            return normalized.contains("space") && !hasShortcutModifier
        default:
            return false
        }
    }

    private static func normalizeKeyName(_ raw: String) -> String {
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "command", "leftcmd", "rightcmd", "meta", "super", "win": return "cmd"
        case "ctrl", "leftctrl", "rightctrl", "leftcontrol", "rightcontrol": return "control"
        case "alt", "leftalt", "rightalt", "leftoption", "rightoption": return "option"
        case "leftshift", "rightshift": return "shift"
        case "backspace": return "delete"
        case "enter": return "return"
        default: return raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        }
    }

    private static let totalBudgetNanos: UInt64 = 50_000_000
    /// Minimum elapsed wall-clock time before `.cannotComplete` (-25204) is treated
    /// as a genuine 50 ms IPC timeout rather than an instantaneous non-AX / unfocused error.
    static let timeoutThresholdNanos: UInt64 = 35_000_000

    private static func remainingTimeout(until deadline: UInt64) -> Float? {
        let now = DispatchTime.now().uptimeNanoseconds
        guard now < deadline else { return nil }
        return Float(deadline - now) / 1e9
    }

    /// Sets a per-element AX messaging timeout within the remaining budget.
    /// Never mutates `AXUIElementCreateSystemWide()` (which would poison the
    /// process-wide default AX timeout for every other Accessibility call).
    static func prepare(_ node: AXNode, until deadline: UInt64) -> Bool {
        guard !CFEqual(node.element, AXNode.systemWide.element),
              let timeout = remainingTimeout(until: deadline) else { return false }
        return AXUIElementSetMessagingTimeout(node.element, timeout) == .success
    }

    /// Single-slot bounded runner for the rare system-wide hit-test fallback
    /// (e.g., Desktop icons with no owning window PID). Enforces the 50 ms
    /// deadline without calling `AXUIElementSetMessagingTimeout` on
    /// `AXUIElementCreateSystemWide()`.
    final class BoundedProbe: @unchecked Sendable {
        private let queue = DispatchQueue(label: "com.starixs.StarDive.local-ax-probe", qos: .userInitiated)
        private let lock = NSLock()
        private var busy = false

        func run(deadlineNanos: UInt64, work: @escaping () -> AXReadOutcome) -> AXReadOutcome {
            guard DispatchTime.now().uptimeNanoseconds < deadlineNanos else { return .timedOut }
            lock.lock()
            if busy {
                lock.unlock()
                return .timedOut
            }
            busy = true
            lock.unlock()

            final class Box: @unchecked Sendable { var outcome: AXReadOutcome = .timedOut }
            let box = Box()
            let done = DispatchSemaphore(value: 0)
            queue.async { [self] in
                let result = work()
                lock.lock()
                box.outcome = result
                busy = false
                lock.unlock()
                done.signal()
            }
            guard done.wait(timeout: DispatchTime(uptimeNanoseconds: deadlineNanos)) == .success else {
                return .timedOut
            }
            lock.lock()
            defer { lock.unlock() }
            return box.outcome
        }
    }

    private static let systemWideProbe = BoundedProbe()

    private static let hitContainers: Set<String> = [
        "AXApplication", "AXWindow", "AXGroup", "AXScrollArea", "AXSplitGroup", "AXLayoutArea",
        "AXSheet", "AXDialog", "AXPopover", "AXWebArea", "AXToolbar"
    ]

    /// Refine only a coarse hit. Each metadata read counts, including
    /// siblings outside the point and cycles in an application's AX tree.
    static func refineHit<Node>(_ raw: Node, at point: CGPoint, timeLeft: () -> Bool,
                                inspect: (Node) -> (role: String, frame: CGRect?)?,
                                children: (Node, String, Int) -> [Node]) -> Node? {
        let limit = 48
        var stack = [(raw, 0)]
        var inspected = 0
        var best: (node: Node, area: CGFloat)?
        while let (node, depth) = stack.popLast() {
            guard inspected < limit, timeLeft() else { return nil }
            inspected += 1
            guard let info = inspect(node), !info.role.isEmpty else { continue }
            if depth == 0 && !hitContainers.contains(info.role) {
                return info.frame?.contains(point) == false ? nil : node
            }
            if info.role != "AXApplication" {
                guard let bounds = info.frame, bounds.contains(point) else { continue }
                let area = bounds.width * bounds.height
                if best == nil || area <= best!.area { best = (node, area) }
            }
            guard hitContainers.contains(info.role) else { continue }
            guard depth < 6, inspected < limit, timeLeft() else { return nil }
            let remaining = limit - inspected
            let next = children(node, info.role, remaining + 1)
            guard next.count <= remaining else { return nil }
            stack.append(contentsOf: next.reversed().map { ($0, depth + 1) })
        }
        return best?.node
    }

    /// Default macOS system-wide AX hit-test with a strict 50 ms total wall-clock budget.
    public static func systemAXRead(at point: CGPoint) -> AXTargetSnapshot? {
        systemAXReadOutcome(at: point).snapshot
    }

    /// Structured system-wide AX hit-test distinguishing empty canvas from 50 ms timeout / IPC errors.
    /// Resolves the visible window owner at `point` and sets the 50 ms timeout on that
    /// application-level element (`AXNode.application(pid:)`) rather than `AXUIElementCreateSystemWide()`,
    /// avoiding process-wide AX timeout poisoning.
    public static func systemAXReadOutcome(at point: CGPoint) -> AXReadOutcome {
        let deadline = DispatchTime.now().uptimeNanoseconds &+ totalBudgetNanos
        return systemAXReadOutcome(
            at: point,
            deadline: deadline,
            isTrusted: { AXIsProcessTrusted() },
            pidAtPoint: { p in
                Apps.pidAt(p, excluding: [ProcessInfo.processInfo.processIdentifier])
                    ?? Apps.pidAt(p)
            },
            appRead: appAXReadOutcome,
            fallbackSystemRead: boundedSystemWideHitTest
        )
    }

    static func systemAXReadOutcome(
        at point: CGPoint,
        deadline: UInt64,
        isTrusted: () -> Bool = { AXIsProcessTrusted() },
        pidAtPoint: (CGPoint) -> pid_t?,
        appRead: (pid_t, CGPoint) -> AXReadOutcome,
        fallbackSystemRead: (CGPoint, UInt64) -> AXReadOutcome
    ) -> AXReadOutcome {
        guard isTrusted() else { return .unavailable(AXError.apiDisabled.rawValue) }
        if let pid = pidAtPoint(point), pid > 0 {
            return appRead(pid, point)
        }
        return fallbackSystemRead(point, deadline)
    }

    private static func boundedSystemWideHitTest(at point: CGPoint, deadline: UInt64) -> AXReadOutcome {
        systemWideProbe.run(deadlineNanos: deadline) {
            let started = DispatchTime.now().uptimeNanoseconds
            let sys = AXUIElementCreateSystemWide()
            var raw: AXUIElement?
            let err = AXUIElementCopyElementAtPosition(sys, Float(point.x), Float(point.y), &raw)
            let elapsed = DispatchTime.now().uptimeNanoseconds &- started
            if err == .success, let el = raw {
                return snapshotOutcome(AXNode(el), includeDefaultButton: false, deadline: deadline)
            }
            return classifyAXError(err, elapsedNanos: elapsed)
        }
    }

    static func appAXRead(pid: pid_t, at point: CGPoint) -> AXTargetSnapshot? {
        appAXReadOutcome(pid: pid, at: point).snapshot
    }

    static func appAXReadOutcome(pid: pid_t, at point: CGPoint) -> AXReadOutcome {
        let started = DispatchTime.now().uptimeNanoseconds
        let deadline = started &+ totalBudgetNanos
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.05)
        var raw: AXUIElement?
        let err = AXUIElementCopyElementAtPosition(app.element, Float(point.x), Float(point.y), &raw)
        let elapsed = DispatchTime.now().uptimeNanoseconds &- started
        if err == .success, let el = raw {
            let node = refineHit(AXNode(el), at: point, timeLeft: { remainingTimeout(until: deadline) != nil },
                inspect: { node in
                    guard node.pid == pid else { return nil }
                    let attrs = node.attributes([kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute],
                                                beforeRead: { prepare(node, until: deadline) })
                    return (attrs.string(kAXRoleAttribute) ?? "", attrs.frame)
                }, children: { node, role, count in
                    guard prepare(node, until: deadline) else { return [] }
                    var children: CFArray?
                    let key = role == "AXApplication" ? kAXWindowsAttribute : kAXChildrenAttribute
                    guard AXUIElementCopyAttributeValues(node.element, key as CFString, 0, count, &children) == .success,
                          let elements = children as? [AXUIElement] else { return [] }
                    return elements.map(AXNode.init)
                })
            guard let node else {
                return remainingTimeout(until: deadline) == nil ? .timedOut : .unavailable(AXError.noValue.rawValue)
            }
            return snapshotOutcome(node, includeDefaultButton: false, deadline: deadline)
        }
        return classifyAXError(err, elapsedNanos: elapsed)
    }

    /// Read the currently focused system-wide AX element with a 50 ms total budget.
    public static func systemFocusedTarget() -> AXTargetSnapshot? {
        systemFocusedOutcome().snapshot
    }

    /// Structured system-wide focused-element read distinguishing empty focus from 50 ms timeout.
    /// Reads focus through the frontmost application's element (`AXNode.application(pid:)`) with a
    /// per-app 50 ms timeout so `AXUIElementCreateSystemWide()`'s global timeout is never mutated.
    public static func systemFocusedOutcome() -> AXReadOutcome {
        systemFocusedOutcome(
            frontmostPID: { NSWorkspace.shared.frontmostApplication?.processIdentifier },
            appFocused: appFocusedOutcome,
            isTrusted: { AXIsProcessTrusted() }
        )
    }

    static func systemFocusedOutcome(
        frontmostPID: () -> pid_t?,
        appFocused: (pid_t) -> AXReadOutcome,
        isTrusted: () -> Bool = { AXIsProcessTrusted() }
    ) -> AXReadOutcome {
        guard isTrusted() else { return .unavailable(AXError.apiDisabled.rawValue) }
        guard let pid = frontmostPID(), pid > 0 else { return .empty }
        return appFocused(pid)
    }

    /// Read the currently focused AX element of a specific application with a 50 ms total budget.
    static func appFocusedTarget(pid: pid_t) -> AXTargetSnapshot? {
        appFocusedOutcome(pid: pid).snapshot
    }

    static func appFocusedOutcome(pid: pid_t) -> AXReadOutcome {
        let started = DispatchTime.now().uptimeNanoseconds
        let deadline = started &+ totalBudgetNanos
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.05)
        var raw: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(app.element, kAXFocusedUIElementAttribute as CFString, &raw)
        let elapsed = DispatchTime.now().uptimeNanoseconds &- started
        if err == .success, let value = raw, CFGetTypeID(value) == AXUIElementGetTypeID() {
            let node = AXNode(value as! AXUIElement)
            guard node.pid == pid else { return .empty }
            return snapshotOutcome(node, includeDefaultButton: true, deadline: deadline)
        }
        return classifyAXError(err, elapsedNanos: elapsed)
    }

    /// Classify an `AXError` using elapsed IPC time so instantaneous `< 35 ms`
    /// `.cannotComplete` / `.failure` responses (unfocused background windows,
    /// non-AX canvases, newly launched processes) are treated as `.empty`, while
    /// genuine near-50 ms stalls return `.timedOut` and `.apiDisabled` returns `.unavailable`.
    static func classifyAXError(_ err: AXError, elapsedNanos: UInt64 = timeoutThresholdNanos) -> AXReadOutcome {
        switch err {
        case .cannotComplete:
            return elapsedNanos >= timeoutThresholdNanos ? .timedOut : .empty
        case .apiDisabled:
            return .unavailable(err.rawValue)
        case .noValue, .attributeUnsupported, .invalidUIElement, .notImplemented,
             .parameterizedAttributeUnsupported, .failure:
            return .empty
        default:
            return elapsedNanos >= timeoutThresholdNanos ? .timedOut : .empty
        }
    }

    private static func defaultButtonTitle(on container: AXNode, deadline: UInt64) -> String {
        guard prepare(container, until: deadline), let btn = container.node(kAXDefaultButtonAttribute) else { return "" }
        let attrs = btn.attributes([kAXTitleAttribute, kAXDescriptionAttribute],
                                   beforeRead: { prepare(btn, until: deadline) })
        let title = attrs.string(kAXTitleAttribute) ?? ""
        let label = attrs.string(kAXDescriptionAttribute) ?? ""
        let parts = title == label ? [title] : [title, label]
        let text = parts.filter { !$0.isEmpty }.joined(separator: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return String(text.prefix(80))
    }

    private static func enclosingDialogContext(for node: AXNode, includeDefaultButton: Bool,
                                               deadline: UInt64) -> (dialog: String, defaultButton: String) {
        var cursor = prepare(node, until: deadline) ? node.parent : nil
        var dialogText = ""
        var defaultBtn = ""
        for _ in 0..<8 {
            guard let parent = cursor, remainingTimeout(until: deadline) != nil else { break }
            let attrs = parent.attributes([kAXRoleAttribute, kAXSubroleAttribute, kAXTitleAttribute, kAXDescriptionAttribute],
                                          beforeRead: { prepare(parent, until: deadline) })
            let role = attrs.string(kAXRoleAttribute) ?? ""
            let subrole = attrs.string(kAXSubroleAttribute) ?? ""
            let isDialog = role == "AXDialog" || role == "AXSheet" || role == "AXPopover"
                || subrole == "AXDialog" || subrole == "AXSystemDialog"
            if isDialog {
                if includeDefaultButton, defaultBtn.isEmpty {
                    defaultBtn = defaultButtonTitle(on: parent, deadline: deadline)
                }
                if dialogText.isEmpty {
                    var parts: [String] = []
                    if let title = attrs.string(kAXTitleAttribute), !title.isEmpty { parts.append(title) }
                    if let label = attrs.string(kAXDescriptionAttribute), !label.isEmpty { parts.append(label) }
                    if parts.isEmpty, prepare(parent, until: deadline) {
                        for child in parent.children.prefix(8) {
                            guard prepare(child, until: deadline) else { break }
                            guard child.role == kAXStaticTextRole else { continue }
                            let childAttrs = child.attributes([kAXValueAttribute, kAXTitleAttribute],
                                                              beforeRead: { prepare(child, until: deadline) })
                            let raw = childAttrs.string(kAXValueAttribute) ?? childAttrs.string(kAXTitleAttribute) ?? ""
                            let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                            if !text.isEmpty {
                                parts.append(text)
                                if parts.count >= 3 { break }
                            }
                        }
                    }
                    let joined = parts.joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
                    if !joined.isEmpty { dialogText = String(joined.prefix(120)) }
                }
                break
            }
            if role == "AXApplication" || role == "AXWindow" { break }
            cursor = prepare(parent, until: deadline) ? parent.parent : nil
        }
        return (dialogText, defaultBtn)
    }

    static func reviewValue(role: String, subrole: String, read: () -> String?) -> String {
        guard !role.isEmpty, !AXNode.textRoles.contains(role),
              !AXSearch.isSecure(role: role, subrole: subrole) else { return "" }
        return read() ?? ""
    }

    private static func snapshotOutcome(_ node: AXNode, includeDefaultButton: Bool, deadline: UInt64) -> AXReadOutcome {
        guard remainingTimeout(until: deadline) != nil else { return .timedOut }
        let el = node.element
        let pid = node.pid
        guard pid > 0 else { return .empty }
        let attrs = node.attributes([
            kAXRoleAttribute, kAXSubroleAttribute, kAXTitleAttribute, kAXDescriptionAttribute,
        ], beforeRead: { prepare(node, until: deadline) })
        let role = attrs.string(kAXRoleAttribute) ?? ""
        let title = attrs.string(kAXTitleAttribute) ?? ""
        let label = attrs.string(kAXDescriptionAttribute) ?? ""
        // Fail closed when the 50 ms budget expires mid-read and yields an empty snapshot.
        if DispatchTime.now().uptimeNanoseconds >= deadline, role.isEmpty, title.isEmpty, label.isEmpty {
            return .timedOut
        }
        let subrole = attrs.string(kAXSubroleAttribute) ?? ""
        // Do not request user-entered text, even transiently, before
        // determining the role or for secure fields and editable controls.
        let value = reviewValue(role: role, subrole: subrole) {
            prepare(node, until: deadline) ? node.value : nil
        }
        let enclosing = enclosingDialogContext(for: node, includeDefaultButton: includeDefaultButton, deadline: deadline)
        var snapshot = AXTargetSnapshot(
            role: role,
            title: title,
            label: label,
            value: value,
            dialog: enclosing.dialog,
            defaultButton: enclosing.defaultButton
        )
        // If the 50 ms budget expired before enclosing dialog context could be read,
        // fail closed on empty or generic ("OK" / "确定") controls so a hung destructive
        // dialog cannot silently slip through.
        if DispatchTime.now().uptimeNanoseconds >= deadline,
           enclosing.dialog.isEmpty, enclosing.defaultButton.isEmpty,
           Self.isGenericOrEmpty(snapshot) {
            return .timedOut
        }
        snapshot.identity = .init(pid: pid, element: el)
        return .resolved(snapshot)
    }
}
