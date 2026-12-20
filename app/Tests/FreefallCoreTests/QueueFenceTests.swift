import Foundation
import Testing

@testable import FreefallCore

@Suite struct QueueFenceTests {
  @Test func stopAlsoBlocksLaterCallbacksFromAnEarlierCapture() {
    let p = ScreenEndpoint(
      id: 7, rect: CGRect(x: -1920, y: 30, width: 1920, height: 1080), scale: 1)
    var grants = CaptureEpochs()
    grants.update(DisplayTopology([p], main: 7), grants: [7: "app"])
    let lease = grants.issue(7)!
    var q = EvidenceQueue(audioAllowed: true)
    let sent = q.put(
      .init(id: 3, kind: .stop, lease: nil, ready: 0.10, deadline: 1, bytes: Data([1])),
      at: 0.10, leases: grants)
    #expect(sent)
    #expect(q.next(at: 0.11, leases: grants)?.kind == .stop)
    let accepted = q.put(
      .init(id: 4, kind: .active, lease: lease, ready: 0.2, deadline: 1, bytes: Data([2])),
      at: 0.2, leases: grants)
    let audible = q.put(
      .init(id: 5, kind: .speech, lease: nil, ready: 0.3, deadline: 1, bytes: Data([3])),
      at: 0.30, leases: grants)
    #expect(!accepted && !audible)
    #expect(q.next(at: 0.4, leases: grants) == nil)
  }
}
