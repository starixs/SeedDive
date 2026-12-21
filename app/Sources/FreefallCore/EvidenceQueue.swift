import Foundation

/// Local sender for clients that explicitly negotiate segmented evidence.
/// An ordinary MediaFrame remains an indivisible message on older transports.
public struct EvidenceQueue: Sendable {
  public enum Policy: String, CaseIterable, Sendable { case fifo, latest, marked, segmented }
  public enum Priority: Int, Codable, Sendable {
    case stop, speech, active, reference, background, handCamera
  }
  public struct Item: Sendable {
    public let id: UInt64
    public let kind: Priority
    public let lease: ScreenLease?
    public let ready, deadline: Double
    public let bytes: Data
    /// Only continuous refreshes can replace one another. An image and
    /// its text evidence can share a source and priority but both matter.
    public let replaceable: Bool
    public init(
      id: UInt64, kind: Priority, lease: ScreenLease?, ready: Double, deadline: Double, bytes: Data,
      replaceable: Bool = false
    ) {
      self.id = id
      self.kind = kind
      self.lease = lease
      self.ready = ready
      self.deadline = deadline
      self.bytes = bytes
      self.replaceable = replaceable
    }
  }
  public struct Segment: Sendable {
    public let id: UInt64
    public let offset, length: Int
    public let bytes: Data
    public let kind: Priority
    public let lease: ScreenLease?
    public let deadline: Double
    public var last: Bool { offset + bytes.count == length }
  }
  private struct Job: Sendable {
    let item: Item
    var offset = 0
  }
  private var jobs = [Job]()
  private var highWater: UInt64?
  private var time: Double = 0
  private var audioAllowed: Bool
  /// A stop ends this sender generation. New work needs a fresh queue.
  public private(set) var stopped = false
  private var buffered = 0
  private let capacity: Int
  public private(set) var expired = 0
  public private(set) var superseded = 0
  public private(set) var revoked = 0
  public private(set) var rejected = 0
  public let policy: Policy
  public init(_ policy: Policy = .segmented, audioAllowed: Bool = false, capacity: Int = 32_000_000)
  {
    self.policy = policy
    self.audioAllowed = audioAllowed
    self.capacity = max(1, min(capacity, 128_000_000))
  }
  public var count: Int { jobs.count }
  public var pendingIDs: Set<UInt64> { Set(jobs.map { $0.item.id }) }

  public mutating func revokeAudio() {
    audioAllowed = false
    remove { $0.item.kind == .speech }
  }
  private mutating func remove(_ f: (Job) -> Bool) {
    var freed = 0
    jobs.removeAll { j in
      guard f(j) else { return false }
      freed += j.item.bytes.count
      return true
    }
    buffered -= freed
  }
  private func eligible(_ item: Item, leases: CaptureEpochs) -> Bool {
    switch item.kind {
    case .handCamera: return false
    case .speech: return audioAllowed && item.lease == nil
    case .stop: return item.lease == nil && item.bytes.count <= 128
    default: return item.lease.map(leases.admits) ?? false
    }
  }
  public mutating func purge(at t: Double, leases: CaptureEpochs) {
    guard t.isFinite && t >= time else { return }
    time = t
    let before = jobs.count
    let s = self
    remove { !s.eligible($0.item, leases: leases) }
    revoked += before - jobs.count
    let live = jobs.count
    remove { $0.item.deadline <= t }
    expired += live - jobs.count
  }
  @discardableResult public mutating func put(_ item: Item, at t: Double, leases: CaptureEpochs)
    -> Bool
  {
    guard !stopped, item.ready.isFinite, t.isFinite, t >= time, item.ready >= 0, item.ready <= t,
      item.deadline.isFinite,
      item.deadline > t, highWater.map({ item.id > $0 }) ?? true,
      !item.bytes.isEmpty, item.bytes.count <= capacity, eligible(item, leases: leases)
    else {
      rejected += 1
      return false
    }
    purge(at: t, leases: leases)
    let before = jobs.count
    let latest = policy == .latest
    if let src = item.lease, policy != .fifo {
      remove { j in
        guard j.item.lease == src else { return false }
        // A promoted source starts a new image at offset zero. Abandon
        // even a partial preview so it cannot delay the marked evidence.
        if j.item.kind == .background && item.kind != .background { return true }
        return j.offset == 0 &&
          (latest || j.item.kind == .background || (j.item.replaceable && j.item.kind == item.kind))
      }
    }
    superseded += before - jobs.count
    // At capacity, sacrifice an unsent background job before speech or a marked request.
    if item.kind != .background && item.kind != .handCamera {
      while buffered + item.bytes.count > capacity || jobs.count >= 512 {
        guard let idx = jobs.firstIndex(where: { $0.item.kind == .background && $0.offset == 0 })
        else { break }
        buffered -= jobs.remove(at: idx).item.bytes.count
        superseded += 1
      }
    }
    if item.kind == .stop {
      stopped = true
      audioAllowed = false
      revoked += jobs.count
      jobs.removeAll()
      buffered = 0
    }
    guard buffered + item.bytes.count <= capacity && jobs.count < 512 else {
      rejected += 1
      return false
    }
    highWater = item.id
    buffered += item.bytes.count
    jobs.append(Job(item: item))
    return true
  }
  public mutating func next(at t: Double, leases: CaptureEpochs) -> Segment? {
    guard t.isFinite, t >= time else { return nil }
    purge(at: t, leases: leases)
    guard !jobs.isEmpty else { return nil }
    let plan = policy
    func score(_ i: Item) -> (Int, Double, Int, UInt64) {
      if i.kind == .stop { return (-1, i.ready, 0, i.id) }
      if plan == .fifo { return (0, i.ready, 0, i.id) }
      if i.kind == .speech { return (1, i.deadline, 0, i.id) }
      if plan == .latest { return (2, i.ready, 0, i.id) }
      return (i.kind == .background ? 3 : 2, i.deadline, i.kind.rawValue, i.id)
    }
    // A reference promotion must not interleave two JPEGs from the same
    // display. Other sources and speech may still preempt a partial frame.
    let partial = Set(jobs.compactMap { $0.offset > 0 ? $0.item.lease : nil })
    guard let idx = jobs.indices.filter({ i in
      jobs[i].offset > 0 || !(jobs[i].item.lease.map(partial.contains) ?? false)
    }).min(by: { score(jobs[$0].item) < score(jobs[$1].item) }) else {
      return nil
    }
    let work = jobs[idx]
    let item = work.item
    let end = min(item.bytes.count, work.offset + (policy == .segmented ? 8192 : item.bytes.count))
    let base = item.bytes.startIndex
    let result = Segment(
      id: item.id, offset: work.offset, length: item.bytes.count,
      bytes: item.bytes[base + work.offset..<base + end], kind: item.kind, lease: item.lease,
      deadline: item.deadline)
    if result.last {
      buffered -= item.bytes.count
      jobs.remove(at: idx)
    } else {
      jobs[idx].offset = end
    }
    return result
  }
}
