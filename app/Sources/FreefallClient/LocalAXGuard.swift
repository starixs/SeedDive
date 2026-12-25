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

    public init(role: String = "", title: String = "", label: String = "", value: String = "", dialog: String = "") {
        self.role = role
        self.title = title
        self.label = label
        self.value = value
        self.dialog = dialog
    }

    public var combinedText: String {
        [title, label, value].filter { !$0.isEmpty }.joined(separator: " ")
    }

    public var nameText: String {
        [title, label].filter { !$0.isEmpty }.joined(separator: " ")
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
        // Destructive / deletion
        "删除", "刪除", "永久删除", "永久刪除", "删掉", "刪掉", "移除",
        "清空", "抹掉", "永久清除", "格式化", "卸载", "卸載", "注销账号", "註銷帳號",
        "移到废纸篓", "移至废纸篓", "移到回收站", "移至回收站", "🗑",
        "delete", "permanently delete", "remove", "erase", "trash", "uninstall",
        "wipe", "empty trash", "discard changes", "format disk", "format drive", "format volume",
    ] + exactNames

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
        "payment": ["payment details", "payment method", "payment methods", "payment settings", "payment history", "payment info"],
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
        guard let matched = matchRiskKeyword(in: snap) else { return .proceed }
        let req = ClickPacingRequest(
            point: point,
            verb: verb,
            matchedKeyword: matched,
            targetText: snap.combinedText,
            countdownSeconds: countdownSeconds
        )
        return prompt(req)
    }

    public func matchRiskKeyword(in snap: AXTargetSnapshot) -> String? {
        Self.matchRiskKeyword(in: snap, riskKeywords: riskKeywords, safePhrases: safePhrases)
    }

    public static func isBacksOut(_ snap: AXTargetSnapshot, safePhrases: [String] = defaultSafePhrases) -> Bool {
        let primary = snap.nameText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let candidate = primary.isEmpty ? snap.combinedText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() : primary
        guard !candidate.isEmpty else { return false }
        return safePhrases.contains { candidate == $0.lowercased() }
    }

    static func matchRiskKeyword(in snap: AXTargetSnapshot, riskKeywords: [String] = defaultRiskKeywords,
                                 safePhrases: [String] = defaultSafePhrases) -> String? {
        if isBacksOut(snap, safePhrases: safePhrases) { return nil }
        // Never treat user-typed text inside a text field as a high-risk button caption.
        let ownText = AXNode.textRoles.contains(snap.role) ? snap.nameText : snap.combinedText
        if let matched = matchKeyword(in: ownText, title: snap.title, label: snap.label, riskKeywords: riskKeywords) {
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
            let sanitized = stripSafeCompounds(lower, keyword: k)
            guard !sanitized.isEmpty else { continue }
            if exactNames.contains(k) {
                if [title, label].contains(where: { name in
                    name.split(separator: "&").contains {
                        $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == k
                    }
                }) { return kw }
            } else if k.allSatisfy(\.isASCII) {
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
    public static func isGenericOrEmpty(_ snap: AXTargetSnapshot?) -> Bool {
        guard let snap else { return true }
        if isBacksOut(snap) { return false }
        let raw = AXNode.textRoles.contains(snap.role) ? snap.nameText : snap.combinedText
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if trimmed.isEmpty { return true }
        return genericNames.contains(trimmed)
    }

    /// Returns a human-readable label when `keys` combined with `held` forms a destructive delete chord.
    public static func matchRiskKeyChord(keys: [String], held: Set<String> = []) -> String? {
        let normalized = Set(keys.map(normalizeKeyName)).union(held.map(normalizeKeyName))
        if normalized.contains("cmd") && (normalized.contains("delete") || normalized.contains("forwarddelete")) {
            return normalized.contains("shift") ? "⌘⇧Delete" : (normalized.contains("option") ? "⌘⌥Delete" : "⌘Delete")
        }
        if normalized.contains("shift") && normalized.contains("forwarddelete") {
            return "⇧ForwardDelete"
        }
        return nil
    }

    /// True when a keyboard command can activate the currently focused button or dialog.
    public static func needsFocusReview(_ command: Command, held: Set<String> = []) -> Bool {
        switch command {
        case .press(let keys):
            let normalized = Set(keys.map(normalizeKeyName)).union(held.map(normalizeKeyName))
            let activates = normalized.contains("return") || normalized.contains("space")
            let hasShortcutModifier = normalized.contains("cmd") || normalized.contains("control") || normalized.contains("option")
            return activates && !hasShortcutModifier
        case .type(let text):
            return text.contains("\n") || text.contains("\r")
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

    /// Default macOS system-wide AX hit-test with a strict 50 ms IPC timeout so it never stalls clicks.
    public static func systemAXRead(at point: CGPoint) -> AXTargetSnapshot? {
        let sys = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(sys, 0.05)
        var raw: AXUIElement?
        let err = AXUIElementCopyElementAtPosition(sys, Float(point.x), Float(point.y), &raw)
        guard err == .success, let el = raw else { return nil }
        return snapshot(AXNode(el))
    }

    static func appAXRead(pid: pid_t, at point: CGPoint) -> AXTargetSnapshot? {
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.05)
        guard let node = app.elementOrDeepest(at: point), node.pid == pid else { return nil }
        return snapshot(node)
    }

    /// Read the currently focused system-wide AX element with a 50 ms IPC timeout.
    public static func systemFocusedTarget() -> AXTargetSnapshot? {
        let sys = AXNode.systemWide
        AXUIElementSetMessagingTimeout(sys.element, 0.05)
        guard let node = sys.focused else { return nil }
        return snapshot(node)
    }

    /// Read the currently focused AX element of a specific application with a 50 ms IPC timeout.
    static func appFocusedTarget(pid: pid_t) -> AXTargetSnapshot? {
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.05)
        guard let node = app.focused, node.pid == pid else { return nil }
        return snapshot(node)
    }

    private static func enclosingDialogText(for node: AXNode) -> String {
        var cursor = node.parent
        for _ in 0..<8 {
            guard let parent = cursor else { break }
            AXUIElementSetMessagingTimeout(parent.element, 0.05)
            let role = parent.role
            let subrole = parent.subrole
            if role == "AXDialog" || role == "AXSheet" || role == "AXPopover"
                || subrole == "AXDialog" || subrole == "AXSystemDialog" {
                var parts: [String] = []
                if !parent.title.isEmpty { parts.append(parent.title) }
                if !parent.label.isEmpty { parts.append(parent.label) }
                if parts.isEmpty {
                    for child in parent.children.prefix(8) where child.role == "AXStaticText" {
                        AXUIElementSetMessagingTimeout(child.element, 0.05)
                        let text = (child.value ?? child.title).trimmingCharacters(in: .whitespacesAndNewlines)
                        if !text.isEmpty {
                            parts.append(text)
                            if parts.count >= 3 { break }
                        }
                    }
                }
                let joined = parts.joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
                if !joined.isEmpty { return String(joined.prefix(120)) }
            }
            if role == "AXApplication" || role == "AXWindow" { break }
            cursor = parent.parent
        }
        return ""
    }

    private static func snapshot(_ node: AXNode) -> AXTargetSnapshot? {
        let el = node.element
        AXUIElementSetMessagingTimeout(el, 0.05)
        let pid = node.pid
        guard pid > 0 else { return nil }
        var snapshot = AXTargetSnapshot(
            role: node.role,
            title: node.title,
            label: node.label,
            value: node.isSecure ? "" : node.value ?? "",
            dialog: enclosingDialogText(for: node)
        )
        snapshot.identity = .init(pid: pid, element: el)
        return snapshot
    }
}
