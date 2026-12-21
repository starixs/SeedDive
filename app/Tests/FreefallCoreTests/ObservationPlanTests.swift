import Foundation
import Testing

@testable import FreefallCore

@Suite struct ObservationPlanTests {
  @Test func topologyAndScope() {
    typealias P = ObservationPlan
    let screens = DisplayTopologyTests()
    let layout = DisplayTopology(
      [screens.device(3, 1), screens.device(2), screens.device(1), screens.device(4)], main: 1)!
    var g = CaptureEpochs()
    g.update(layout, grants: [1: "rss", 2: "reader"])
    let plan = P(topology: layout, grants: g)
    let a = g.issue(1)!
    let b = g.issue(2)!
    let hints = [P.Hint("复核", lease: a), P.Hint("复核", lease: b), P.Hint("阅读", lease: b)]
    #expect(plan.route("阅读", hints: hints, focus: 1, grants: g) == .exact(b))
    #expect(plan.route("复核", hints: hints, focus: 2, grants: g) == .ask([b, a]))
    #expect(plan.route("复核", hints: hints, panel: 3, focus: 2, grants: g) == .exact(a))
    #expect(plan.route("阅读", hints: hints, panel: 4, grants: g) == .unavailable)
    #expect(
      plan.views(foreground: 1, references: [3, 1, 2], includeStatus: true, grants: g)?.map(\.lease)
        == [a, b])
    #expect(plan.views(foreground: 3, references: [4], includeStatus: true, grants: g) == nil)
    g.update(layout, grants: [1: "rss", 2: "otherApp"])
    #expect(plan.route("阅读", hints: hints, grants: g) == .unavailable)
    #expect(plan.views(foreground: 1, references: [2], includeStatus: true, grants: g) == nil)
  }
  @Test func conflictingAudioDeclarationsDoNotDuplicateCapture() {
    typealias Source = ObservationPlan.AudioInput
    let entries = [
      Source("mic", allowed: true), Source("mic", allowed: true), Source("mic-2", allowed: false),
      Source("mic-2", allowed: true), Source("mix", allowed: true), Source(" ", allowed: true),
    ]
    #expect(ObservationPlan.uniqueAudio(entries) == ["mic", "mix"])
    #expect(ObservationPlan.uniqueAudio(entries.reversed()) == ["mic", "mix"])
  }
}
