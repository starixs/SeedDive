import Foundation
import Testing

@testable import FreefallCore

@Suite struct EvidenceQueueTests {
  let panel = ScreenEndpoint(id: 1, rect: CGRect(x: 0, y: 0, width: 1500, height: 990), scale: 2)
  func packet(
    _ i: UInt64, _ kind: EvidenceQueue.Priority, _ lease: ScreenLease? = nil, _ size: Int = 10
  ) -> EvidenceQueue.Item {
    .init(
      id: i, kind: kind, lease: lease, ready: 0, deadline: 1, bytes: Data(repeating: 1, count: size)
    )
  }
  @Test func promotedReferencePreemptsAnAlreadyStartedPreviewOfTheSameSource() {
    var grants = CaptureEpochs()
    grants.update(DisplayTopology([panel], main: 1), grants: [1: "view"])
    let source = grants.issue(1)
    var q = EvidenceQueue()
    q.put(packet(1, .background, source, 64_000), at: 0, leases: grants)
    let preview = q.next(at: 0, leases: grants)
    #expect(preview?.id == 1 && preview?.last == false)
    q.put(packet(2, .reference, source), at: 0.01, leases: grants)
    let promoted = q.next(at: 0.02, leases: grants)
    #expect(promoted?.id == 2 && promoted?.offset == 0)
    #expect(q.count == 0 && q.superseded == 1)
  }

  @Test func aMarkedImageAndTextOfTheSameSourceAreBothNecessary() {
    var grants = CaptureEpochs()
    grants.update(DisplayTopology([panel], main: 1), grants: [1: "view"])
    var q = EvidenceQueue()
    q.put(packet(1, .active, grants.issue(1), 9000), at: 0, leases: grants)
    q.put(packet(2, .active, grants.issue(1)), at: 0, leases: grants)
    #expect(q.count == 2)
    let sent = (0..<3).compactMap { _ in q.next(at: 0.1, leases: grants)?.id }
    #expect(sent == [1, 1, 2] && q.count == 0)
  }
  @Test func speechAndStopInterruptVisualSegments() {
    var grants = CaptureEpochs()
    grants.update(DisplayTopology([panel], main: 1), grants: [1: "store"])
    var q = EvidenceQueue(audioAllowed: true)
    let accepted18 = q.put(packet(1, .reference, grants.issue(1), 50_000), at: 0, leases: grants)
    #expect(accepted18)
    let first = q.next(at: 0, leases: grants)
    #expect(first?.last == false && first?.bytes.count == 8192)
    let accepted21 = q.put(packet(2, .speech), at: 0.03, leases: grants)
    #expect(accepted21)
    #expect(q.next(at: 0.045, leases: grants)?.kind == .speech)
    let accepted23 = q.put(packet(3, .stop), at: 0.05, leases: grants)
    #expect(accepted23)
    #expect(q.next(at: 0.07, leases: grants)?.kind == .stop)
    #expect(q.next(at: 0.09, leases: grants) == nil)
    let accepted26 = q.put(packet(3, .speech), at: 0.1, leases: grants)
    #expect(!accepted26)
  }
  @Test func noCameraOrStaleTailAfterReplug() {
    var grants = CaptureEpochs()
    let map = DisplayTopology([panel], main: 1)
    grants.update(map, grants: [1: "first"])
    let before = grants.issue(1)
    var q = EvidenceQueue()
    let accepted34 = q.put(packet(1, .handCamera, before), at: 0, leases: grants)
    #expect(!accepted34)
    let accepted35 = q.put(packet(2, .speech), at: 0, leases: grants)
    #expect(!accepted35)
    let accepted36 = q.put(packet(3, .active), at: 0, leases: grants)
    #expect(!accepted36)
    let accepted37 = q.put(packet(4, .active, before, 10000), at: 0, leases: grants)
    #expect(accepted37)
    _ = q.next(at: 0, leases: grants)
    grants.update(nil, grants: [:])
    grants.update(map, grants: [1: "first"])
    #expect(q.next(at: 0.1, leases: grants) == nil)
    let accepted42 = q.put(packet(5, .reference, before), at: 0.12, leases: grants)
    #expect(!accepted42)
    let accepted43 = q.put(packet(6, .active, grants.issue(1)), at: 1, leases: grants)
    #expect(!accepted43)
  }
  @Test func markedDoesNotLoseTheOriginalReferentAndAudioRevocationWorks() {
    var grants = CaptureEpochs()
    grants.update(DisplayTopology([panel], main: 1), grants: [1: "store"])
    var q = EvidenceQueue(audioAllowed: true, capacity: 24)
    let accepted49 = q.put(packet(1, .active, grants.issue(1)), at: 0, leases: grants)
    #expect(accepted49)
    let accepted50 = q.put(packet(2, .background, grants.issue(1)), at: 0.02, leases: grants)
    #expect(accepted50)
    let accepted51 = q.put(packet(3, .speech), at: 0.03, leases: grants)
    #expect(accepted51)
    #expect(q.superseded == 1)
    q.revokeAudio()
    #expect(q.next(at: 0.04, leases: grants)?.id == 1)
    let accepted55 = q.put(packet(4, .speech), at: 0.05, leases: grants)
    #expect(!accepted55)
    #expect(q.next(at: 0.06, leases: grants) == nil)
  }
}
