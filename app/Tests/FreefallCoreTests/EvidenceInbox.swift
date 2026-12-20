import FreefallCore
import CryptoKit
import Foundation

/// Receiver for the optional local segmented transport. Register an expected
/// digest and its source before accepting any payload bytes. The control plane
/// is trusted; a digest alone does not authenticate any sender or capability.
public struct EvidenceInbox: Sendable {
  public struct Delivery: Sendable {
    public let id: UInt64
    public let lease: ScreenLease?
    public let kind: EvidenceQueue.Priority
    public let bytes: Data
  }
  private struct Pending: Sendable {
    let kind: EvidenceQueue.Priority
    let lease: ScreenLease?
    let deadline: Double
    let length: Int
    let hash: SHA256.Digest
    var data = Data()
  }
  private var waiting = [UInt64: Pending]()
  private let limit: Int
  private var highWater: UInt64?
  private var clock = 0.0
  private var audioAllowed: Bool
  public private(set) var stopped = false
  public private(set) var reserved = 0
  public var count: Int { waiting.count }
  public init(audioAllowed: Bool = false, capacity: Int = 32_000_000) {
    limit = max(1, min(capacity, 128_000_000))
    self.audioAllowed = audioAllowed
  }
  public mutating func stop() {
    stopped = true
    reserved = 0
    audioAllowed = false
    waiting.removeAll()
  }
  public mutating func cancel(_ id: UInt64) {
    if let row = waiting.removeValue(forKey: id) { reserved -= row.length }
  }
  public mutating func revokeAudio() {
    audioAllowed = false
    for id in waiting.keys where waiting[id]?.kind == .speech { cancel(id) }
  }
  /// Revoke undecoded partial frames immediately when the grant changes.
  @discardableResult public mutating func purge(at t: Double, grants: CaptureEpochs) -> Bool {
    guard !stopped, t.isFinite, t >= clock else { return false }
    clock = t
    for (id, job) in waiting {
      if job.deadline < t || job.lease.map({ !grants.admits($0) }) == true { cancel(id) }
    }
    return true
  }
  /// The sender emits manifests in enqueue order, even when the body will
  /// be preempted or delivered out of order. Reserve the full size up front.
  @discardableResult public mutating func expect(
    _ item: EvidenceQueue.Item,
    at t: Double, grants: CaptureEpochs
  ) -> Bool {
    guard purge(at: t, grants: grants), item.deadline.isFinite, item.deadline > t,
      item.ready.isFinite, item.ready >= 0, item.ready <= t,
      highWater.map({ item.id > $0 }) ?? true, !item.bytes.isEmpty
    else { return false }
    switch item.kind {
    case .stop:
      guard item.lease == nil, item.bytes.count <= 128 else { return false }
      stop()
      return true
    case .handCamera: return false
    case .speech: guard audioAllowed, item.lease == nil else { return false }
    default: guard let l = item.lease, grants.admits(l) else { return false }
    }
    let n = item.bytes.count
    guard n <= limit - reserved, waiting.count < 512 else { return false }
    waiting[item.id] = Pending(
      kind: item.kind, lease: item.lease, deadline: item.deadline,
      length: n, hash: SHA256.hash(data: item.bytes))
    reserved += n
    highWater = item.id
    return true
  }
  public mutating func consume(
    _ packet: EvidenceQueue.Segment, at t: Double,
    grants: CaptureEpochs
  ) -> Delivery? {
    guard purge(at: t, grants: grants), var job = waiting.removeValue(forKey: packet.id) else {
      cancel(packet.id)
      return nil
    }
    reserved -= job.length
    guard packet.offset == job.data.count, packet.length == job.length, packet.kind == job.kind,
      packet.lease == job.lease, packet.deadline == job.deadline, !packet.bytes.isEmpty,
      packet.bytes.count <= job.length - job.data.count
    else { return nil }
    job.data.append(packet.bytes)
    guard job.data.count == job.length else {
      waiting[packet.id] = job
      reserved += job.length
      return nil
    }
    guard SHA256.hash(data: job.data) == job.hash else { return nil }
    return Delivery(id: packet.id, lease: job.lease, kind: job.kind, bytes: job.data)
  }
}
