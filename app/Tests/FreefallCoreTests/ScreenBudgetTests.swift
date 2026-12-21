import Foundation
import Testing

@testable import FreefallCore

@Suite struct ScreenBudgetTests {
  @Test func strictPriorityWithRotationAndRevocation() {
    let d = DisplayTopologyTests()
    let top = DisplayTopology(
      [d.device(1), d.device(2), d.device(3), d.device(4), d.device(5, 2)], main: 1)!
    var grants = CaptureEpochs()
    let tokens: [UInt32: String] = [1: "a", 2: "b", 3: "c", 4: "d"]
    grants.update(top, grants: tokens)
    let v = ObservationPlan(topology: top, grants: grants).views(
      foreground: 1, references: [5], includeStatus: true, grants: grants)!
    let sizes = Dictionary(
      uniqueKeysWithValues: v.map { ($0.lease, ScreenBudget.Sizes(full: 100000, preview: 10000)) })
    let critical = Set(v.prefix(2).map(\.lease))
    let scarce = ScreenBudget.assign(
      v, sizes: sizes, bitsPerSecond: 500000, grants: grants, round: 0)!
    #expect(!scarce.feasible && scarce.fullSources == critical)
    let r0 = ScreenBudget.assign(
      v, sizes: sizes, bitsPerSecond: 2_200_000, grants: grants, round: 0)!
    let r1 = ScreenBudget.assign(
      v, sizes: sizes, bitsPerSecond: 2_200_000, grants: grants, round: 1)!
    #expect(r0.feasible && r1.feasible && r0.fullSources == critical.union([v[2].lease]))
    #expect(r1.fullSources == critical.union([v[3].lease]))
    let plentiful = ScreenBudget.assign(
      v, sizes: sizes, bitsPerSecond: 3_000_000, grants: grants, round: 1)!
    #expect(plentiful.fullSources.count == 4)
    for rate in [Double.nan, .infinity, -1] {
      #expect(
        ScreenBudget.assign(v, sizes: sizes, bitsPerSecond: rate, grants: grants, round: 0) == nil)
    }
    #expect(
      ScreenBudget.assign(v + v, sizes: sizes, bitsPerSecond: 10000, grants: grants, round: 0)
        == nil)
    grants.update(top, grants: [1: "a", 2: "b"])
    #expect(
      ScreenBudget.assign(v, sizes: sizes, bitsPerSecond: 2_500_000, grants: grants, round: 1)
        == nil)
  }
}

extension ScreenBudgetTests {
  @Test func advertisedUpperErrorBoundOnlyLimitsOptionalUpgrades() {
    let t = DisplayTopologyTests()
    let layout = DisplayTopology([t.device(1), t.device(2), t.device(3)], main: 1)!
    var g = CaptureEpochs()
    g.update(layout, grants: [1: "a", 2: "b", 3: "c"])
    let views = ObservationPlan(topology: layout, grants: g).views(
      foreground: 2, references: [1], includeStatus: true, grants: g)!
    let sz = Dictionary(
      uniqueKeysWithValues: views.map {
        ($0.lease, ScreenBudget.Sizes(full: 128000, preview: 8000))
      })
    let standard = ScreenBudget.assign(
      views, sizes: sz, bitsPerSecond: 2_000_000, grants: g, round: 0)
    let protected = ScreenBudget.assign(
      views, sizes: sz, bitsPerSecond: 2_500_000, grants: g, round: 0, maxOverestimate: 0.25)
    #expect(protected == standard && standard?.fullSources.count == 2 && standard?.feasible == true)
    for u in [Double.nan, .infinity, -0.1] {
      #expect(
        ScreenBudget.assign(
          views, sizes: sz, bitsPerSecond: 3_000_000, grants: g, round: 0, maxOverestimate: u)
          == nil)
    }
  }
}
