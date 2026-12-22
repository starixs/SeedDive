import CoreGraphics
import Foundation
import FreefallClient
import FreefallCore
import Testing

@Suite("LocalAXGuard ClickPacing & QwenDirect LiveProvider")
struct LocalAXGuardTests {
    @Test("safe controls pass immediately without ClickPacing prompt")
    func safeControlsProceed() {
        var prompted = false
        let guardCheck = LocalAXGuard(
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "保存草稿", label: "Save draft") },
            prompt: { _ in
                prompted = true
                return .cancelled("should_not_prompt")
            }
        )
        #expect(guardCheck.review(point: CGPoint(x: 400, y: 300), verb: "click") == .proceed)
        #expect(!prompted)
    }

    @Test("destructive Chinese and English targets trigger ClickPacing prompt and honor cancel/proceed")
    func highRiskControlsPrompt() {
        var captured: ClickPacingRequest?
        let cancelGuard = LocalAXGuard(
            countdownSeconds: 2.5,
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "立即支付 ¥4280", label: "Confirm Payment") },
            prompt: { req in
                captured = req
                return .cancelled("user_rejected")
            }
        )
        let decision = cancelGuard.review(point: CGPoint(x: 620, y: 510), verb: "click")
        #expect(decision == .cancelled("user_rejected"))
        #expect(captured?.matchedKeyword == "支付")
        #expect(captured?.countdownSeconds == 2.5)

        let allowGuard = LocalAXGuard(
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "Delete file") },
            prompt: { _ in .proceed }
        )
        #expect(allowGuard.review(point: CGPoint(x: 100, y: 100), verb: "click") == .proceed)
    }

    @Test("word boundary protects safe English substrings like display")
    func englishWordBoundary() {
        let g = LocalAXGuard(
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "Display settings") },
            prompt: { _ in .cancelled("false_positive") }
        )
        #expect(g.review(point: CGPoint(x: 20, y: 20), verb: "click") == .proceed)
    }

    @Test("LiveProviders accepts qwen-direct while rejecting legacy qwen stub")
    func qwenDirectLiveProviderAllowed() {
        #expect(LiveProviders.forApp(LiveProviders.qwenDirect) == LiveProviders.qwenDirect)
        #expect(LiveProviders.forApp("qwen:qwen3.8-omni-flash-realtime") == LiveProviders.appDefault)
    }
}
