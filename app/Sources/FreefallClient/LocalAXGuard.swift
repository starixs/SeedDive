import AppKit
import ApplicationServices
import Foundation

/// Lightweight snapshot of the native macOS Accessibility element under a click point.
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

    public init(role: String = "", title: String = "", label: String = "", value: String = "") {
        self.role = role
        self.title = title
        self.label = label
        self.value = value
    }

    public var combinedText: String {
        [title, label, value].filter { !$0.isEmpty }.joined(separator: " ")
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

/// Client-side pre-click final-review guard (zero server-side interception).
///
/// Right before posting a mutating click in `qwen-direct` / zero-server-gate mode,
/// glances at the target point via macOS AX (`AXUIElementCopyElementAtPosition`).
/// If the target control's label/title matches a destructive or irreversible action
/// (delete / send / pay / confirm / checkout), invokes the local `ClickPacing`
/// countdown prompt so the user stays in control without server-side latency.
public final class LocalAXGuard {
    public static let defaultCountdown = 3.0
    private static let exactNames = ["确认", "confirm", "pay"]
    public static let defaultRiskKeywords: [String] = [
        "删除", "永久删除", "清空", "发送", "立即发送", "支付", "付款", "立即付款",
        "提交订单", "确认支付", "确认转账", "转账", "格式化",
        "delete", "permanently delete", "erase", "send", "pay now", "checkout",
        "confirm payment", "transfer", "format",
    ] + exactNames

    public static let defaultSafePhrases: [String] = [
        "保存草稿", "存草稿", "save draft", "取消", "cancel", "关闭", "close",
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

    static func matchRiskKeyword(in snap: AXTargetSnapshot, riskKeywords: [String] = defaultRiskKeywords,
                                 safePhrases: [String] = defaultSafePhrases) -> String? {
        let lower = snap.combinedText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return nil }
        for safe in safePhrases where lower == safe.lowercased() {
            return nil
        }
        for kw in riskKeywords {
            let k = kw.lowercased()
            // Limit generic verbs to whole control names so "确认时间" stays a normal click.
            if exactNames.contains(k) {
                if [snap.title, snap.label].contains(where: { name in
                    name.split(separator: "&").contains {
                        $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == k
                    }
                }) { return kw }
            } else if k.allSatisfy(\.isASCII) {
                // Word-boundary check for ASCII keywords so "resend" or "display" do not false-trigger.
                let pattern = "\\b" + NSRegularExpression.escapedPattern(for: k) + "\\b"
                if lower.range(of: pattern, options: .regularExpression) != nil {
                    return kw
                }
            } else if lower.contains(k) {
                return kw
            }
        }
        return nil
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

    private static func snapshot(_ node: AXNode) -> AXTargetSnapshot? {
        let el = node.element
        AXUIElementSetMessagingTimeout(el, 0.05)
        let pid = node.pid
        guard pid > 0 else { return nil }
        var snapshot = AXTargetSnapshot(
            role: node.role,
            title: node.title,
            label: node.label,
            value: node.isSecure ? "" : node.value ?? ""
        )
        snapshot.identity = .init(pid: pid, element: el)
        return snapshot
    }
}
