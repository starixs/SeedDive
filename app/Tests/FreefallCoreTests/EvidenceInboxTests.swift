import Foundation
import Testing

@testable import FreefallCore

@Suite struct EvidenceInboxTests {
  let layout = DisplayTopology(
    [ScreenEndpoint(id: 1, rect: CGRect(x: 0, y: 0, width: 900, height: 720), scale: 2)], main: 1)!
  func leases() -> CaptureEpochs {
    var perms = CaptureEpochs()
    perms.update(layout, grants: [1: "app1"])
    return perms
  }
  func sample(_ leases: CaptureEpochs, id: UInt64 = 3, kind: EvidenceQueue.Priority = .active)
    -> EvidenceQueue.Item
  {
    .init(
      id: id, kind: kind, lease: kind == .speech ? nil : leases.issue(1), ready: 0, deadline: 1,
      bytes: Data((0..<12_000).map { UInt8($0 % 251) }))
  }
  @Test func rejectOldGenerationEvenIfIdAndNumericEpochRecur() {
    let previous = leases()
    let fresh = leases()
    #expect(!fresh.admits(previous.issue(1)!))
    var q = EvidenceQueue()
    let got = q.put(sample(previous), at: 0.1, leases: fresh)
    #expect(!got)
  }
  @Test func frameCompletesOnceOnlyUnderTheOriginalGrant() {
    let g = leases()
    var q = EvidenceQueue()
    var sink = EvidenceInbox()
    let it = sample(g)
    let enqueued = q.put(it, at: 0, leases: g)
    let registered = sink.expect(it, at: 0, grants: g)
    #expect(enqueued && registered)
    let a = q.next(at: 0.1, leases: g)!
    let b = q.next(at: 0.2, leases: g)!
    let first = sink.consume(a, at: 0.18, grants: g)
    let second = sink.consume(b, at: 0.25, grants: g)
    #expect(first == nil && second?.bytes == it.bytes && second?.lease == it.lease)
    let repeatFragment = sink.consume(b, at: 0.3, grants: g)
    let repeatOffer = sink.expect(it, at: 0.32, grants: g)
    #expect(repeatFragment == nil && !repeatOffer && sink.reserved == 0)
  }
  @Test func rejectRevokedCorruptMissingDuplicateOrDelayedRemainders() {
    for scenario in 0..<12 {
      var g = leases()
      var q = EvidenceQueue()
      var sink = EvidenceInbox()
      let it = sample(g)
      q.put(it, at: 0, leases: g)
      sink.expect(it, at: 0, grants: g)
      let a = q.next(at: 0.1, leases: g)!
      let b = q.next(at: 0.2, leases: g)!
      if scenario != 4 { _ = sink.consume(a, at: 0.2, grants: g) }
      switch scenario {
      case 0: g.update(nil, grants: [:])
      case 1: g.update(layout, grants: [1: "changed"])
      case 2: g.update(layout, grants: [1: "app1"], invalidateAll: true)
      case 3: _ = sink.consume(a, at: 0.21, grants: g)
      case 5: sink.stop()
      case 6: sink.cancel(b.id)
      default: break
      }
      let p = EvidenceQueue.Segment(
        id: b.id, offset: b.offset, length: b.length + (scenario == 7 ? 1 : 0),
        bytes: scenario == 8 ? Data(repeating: 8, count: b.bytes.count) : b.bytes,
        kind: scenario == 9 ? .reference : b.kind, lease: b.lease, deadline: b.deadline)
      let final = sink.consume(
        p, at: scenario == 10 ? 1.1 : (scenario == 11 ? 0.15 : 0.4), grants: g)
      #expect(final == nil && sink.reserved == 0)
      let retry = sink.consume(b, at: 1.2, grants: g)
      #expect(retry == nil)
    }
  }
  @Test func protectAudioCapacityAndNeverAdmitRawHandFrames() {
    let g = leases()
    var receiver = EvidenceInbox(audioAllowed: true, capacity: 12_000)
    let cam = receiver.expect(sample(g, kind: .handCamera), at: 0, grants: g)
    let mic = receiver.expect(sample(g, id: 4, kind: .speech), at: 0, grants: g)
    let full = receiver.expect(sample(g, id: 5), at: 0, grants: g)
    #expect(!cam && mic && !full && receiver.reserved == 12_000)
    receiver.revokeAudio()
    let held = receiver.expect(sample(g, id: 6, kind: .speech), at: 0, grants: g)
    let frame = receiver.expect(sample(g, id: 7), at: 0, grants: g)
    #expect(!held && frame)
    receiver.stop()
    let delayed = receiver.expect(sample(g, id: 8), at: 0.3, grants: g)
    #expect(!delayed && receiver.count == 0)
  }
}
