import Foundation

/// Routing metadata is computed locally. A result names authorized logical
/// sources only. It is neither an AX target nor permission to act on one.
public struct ObservationPlan: Sendable {
  public struct Hint: Sendable {
    public let lease: ScreenLease
    public let label: String
    public init(_ label: String, lease: ScreenLease) {
      self.lease = lease
      self.label = label
    }
  }
  public enum Route: Equatable, Sendable {
    case exact(ScreenLease)
    case ask([ScreenLease])
    case unavailable
  }
  public struct AudioInput: Sendable {
    public let deviceUID: String
    public let allowed: Bool
    public init(_ deviceUID: String, allowed: Bool) {
      self.deviceUID = deviceUID
      self.allowed = allowed
    }
  }
  /// One physical or virtual audio input may be reported by multiple sources.
  /// A conflicting grant disables it until the application reconciles the list.
  public static func uniqueAudio(_ declarations: [AudioInput]) -> [String] {
    let groups = Dictionary(grouping: declarations, by: \.deviceUID)
    return groups.compactMap { key, rows in
      guard !key.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
        rows.allSatisfy(\.allowed)
      else { return nil }
      return key
    }.sorted()
  }
  public enum Detail: Equatable, Sendable { case foreground, reference, preview }
  public struct View: Equatable, Sendable {
    public let lease: ScreenLease
    public let detail: Detail
  }
  private let layout: DisplayTopology
  private let sources: [ScreenLease]
  public init(topology: DisplayTopology, grants: CaptureEpochs) {
    layout = topology
    sources = topology.sources.compactMap { grants.issue($0) }
  }
  private func current(_ grants: CaptureEpochs) -> Bool {
    grants.matches(layout) && sources == layout.sources.compactMap { grants.issue($0) }
  }
  private func source(for panel: UInt32) -> ScreenLease? {
    guard let root = layout.roots[panel] else { return nil }
    return sources.first { $0.source == root }
  }
  /// A label must come from an admitted observation. Focus orders a tie; it
  /// cannot authorize a choice among multiple indistinguishable windows.
  public func route(
    _ label: String, hints: [Hint], panel: UInt32? = nil, focus: UInt32? = nil,
    grants: CaptureEpochs
  ) -> Route {
    guard current(grants) else { return .unavailable }
    let asked = label.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !asked.isEmpty else { return .unavailable }
    let eligible = Set(hints.filter { $0.label == asked && grants.admits($0.lease) }.map(\.lease))
    if let panel {
      guard let fixed = source(for: panel), eligible.contains(fixed) else { return .unavailable }
      return .exact(fixed)
    }
    var hits = sources.filter(eligible.contains)
    if hits.count == 1 { return .exact(hits[0]) }
    if hits.isEmpty { return .unavailable }
    if let focus, let active = source(for: focus), let i = hits.firstIndex(of: active) {
      hits.insert(hits.remove(at: i), at: 0)
    }
    return .ask(hits)
  }
  /// Return a single capture request per authorized source. A marked reference
  /// can never be silently replaced with a status preview.
  public func views(
    foreground: UInt32, references: [UInt32], includeStatus: Bool,
    grants: CaptureEpochs
  ) -> [View]? {
    guard current(grants), let primary = source(for: foreground) else { return nil }
    var seen: Set<ScreenLease> = [primary]
    var result = [View(lease: primary, detail: .foreground)]
    for id in references {
      guard let ref = source(for: id) else { return nil }
      if seen.insert(ref).inserted { result.append(View(lease: ref, detail: .reference)) }
    }
    if includeStatus {
      for lease in sources where !seen.contains(lease) {
        result.append(View(lease: lease, detail: .preview))
      }
    }
    return result
  }
}
