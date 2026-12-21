import CoreGraphics
import Testing

@testable import FreefallCore

@Suite struct DisplayTopologyTests {
  func device(_ id: UInt32, _ parent: UInt32? = nil, nap: Bool = false) -> ScreenEndpoint {
    ScreenEndpoint(
      id: id, parent: parent, active: parent == nil, sleeping: nap,
      rect: CGRect(x: 0, y: 0, width: 1200, height: 820), scale: 1.0)
  }
  @Test func mirrorTreeOrCoincidentScreens() {
    let t = DisplayTopology([device(3, 2), device(4), device(2, 1), device(1)], main: 1)
    #expect(t?.roots == [1: 1, 2: 1, 3: 1, 4: 4])
    #expect(t?.sources == [1, 4])
    #expect(DisplayTopology([device(1, 2), device(2, 1)], main: 1) == nil)
    #expect(DisplayTopology([device(1), device(2, 3)], main: 1) == nil)
    #expect(DisplayTopology([device(1), device(1)], main: 1) == nil)
  }
  @Test func allBackwardMirrorForestsThroughSevenPanels() {
    let names: [UInt32] = [310, 8, 19, 401, 12, 55, 6]
    var count = 0
    var misses = 0
    func extend(_ panels: [ScreenEndpoint], _ roots: [UInt32: UInt32]) {
      let i = panels.count
      if !panels.isEmpty {
        let layout = DisplayTopology(Array(panels.reversed()), main: panels.last!.id)
        if layout?.roots != roots || layout?.sources.count != Set(roots.values).count ||
          layout?.sources.first != roots[panels.last!.id] {
          misses += 1
        }
        count += 1
      }
      guard i < names.count else { return }
      let name = names[i]
      for parent in 0...i {
        var next = roots
        next[name] = parent == i ? name : roots[names[parent]]
        extend(panels + [device(name, parent == i ? nil : names[parent])], next)
      }
    }
    extend([], [:])
    #expect(count == 5913 && misses == 0)
  }

  @Test func invalidGeometryAndSleepingSourcesAreNotCapturable() {
    let malformed = ScreenEndpoint(id: 1, rect: CGRect(x: 0, y: 0, width: -1, height: 480), scale: 1)
    #expect(DisplayTopology([malformed], main: 1) == nil)
    #expect(DisplayTopology([device(1, nap: true), device(2, 1)], main: 2) == nil)
    let layout = DisplayTopology([device(1), device(2, nap: true), device(3)], main: 1)
    #expect(layout?.sources == [1, 3] && layout?.roots[2] == nil)
  }
  @Test func suppressStaleJobsAfterRegrantAndMirror() {
    let a = DisplayTopology([device(1), device(2), device(10)], main: 1)
    let b = DisplayTopology([device(1), device(2, 1), device(10)], main: 1)
    var state = CaptureEpochs()
    let granted: [UInt32: String] = [1: "app", 2: "app", 10: "app"]
    state.update(a, grants: granted)
    let prior = state.issue(1)!
    let recycled = state.issue(2)!
    let other = state.issue(10)!
    state.update(b, grants: granted)
    #expect(!state.admits(prior) && !state.admits(recycled) && state.admits(other))
    #expect(state.issue(2) == nil)
    state.update(a, grants: granted)
    #expect(!state.admits(recycled) && !state.admits(prior))
    state.update(a, grants: [:])
    state.update(a, grants: granted)
    #expect(!state.admits(other))
    state.update(nil, grants: granted)
    #expect(state.issue(1) == nil)
  }
}
