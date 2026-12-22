import AppKit
import ApplicationServices
import Foundation

/// Lightweight snapshot of the native macOS Accessibility element under a click point.
public struct AXTargetSnapshot: Equatable, Sendable {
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
    public static let defaultRiskKeywords: [String] = [
        "删除", "永久删除", "清空", "发送", "立即发送", "支付", "付款", "立即付款",
        "提交订单", "确认支付", "确认转账", "转账", "格式化",
        "delete", "permanently delete", "erase", "send", "pay now", "checkout",
        "confirm payment", "transfer", "format",
    ]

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
        countdownSeconds: Double = 3.0,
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
        let lower = snap.combinedText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return nil }
        for safe in safePhrases where lower.contains(safe.lowercased()) {
            return nil
        }
        for kw in riskKeywords {
            let k = kw.lowercased()
            if k.allSatisfy(\.isASCII) {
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
        AXUIElementSetMessagingTimeout(el, 0.05)
        let node = AXNode(el)
        return AXTargetSnapshot(
            role: node.role,
            title: node.title,
            label: node.label,
            value: node.value ?? ""
        )
    }
}
