import CoreGraphics
import Foundation

public struct ScreenEndpoint: Equatable, Sendable {
  public let id: UInt32
  public let parent: UInt32?
  public let active: Bool
  public let sleeping: Bool
  public let rect: CGRect
  public let scale: Double
  /// Local only. Quartz can reuse an ID for a different physical display.
  public let identity: [UInt32]
  public let rotation: Double
  public init(
    id: UInt32, parent: UInt32? = nil, active: Bool = true, sleeping: Bool = false, rect: CGRect,
    scale: Double, identity: [UInt32] = [], rotation: Double = 0
  ) {
    self.id = id
    self.parent = parent
    self.active = active
    self.sleeping = sleeping
    self.rect = rect
    self.scale = scale
    self.identity = identity
    self.rotation = rotation
  }

  public var geometry: DisplayGeometry {
    DisplayGeometry(id: id, x: rect.origin.x, y: rect.origin.y, widthPt: rect.width, heightPt: rect.height, scale: scale)
  }
}

/// Active source groups follow the operating system's clone relationships.
/// Equality of pixel data and display geometry does not establish identity.
public struct DisplayTopology: Equatable, Sendable {
  public let members: [UInt32: ScreenEndpoint]
  public let roots: [UInt32: UInt32]
  public let sources: [UInt32]
  public let main: UInt32
  /// A brief detach and reattach can leave the same IDs and geometry.
  public let generation: UInt64?
  public init?(_ endpoints: [ScreenEndpoint], main: UInt32, generation: UInt64? = nil) {
    var all: [UInt32: ScreenEndpoint] = [:]
    guard !endpoints.isEmpty else { return nil }
    for e in endpoints {
      guard e.id != 0, all[e.id] == nil, e.scale.isFinite, e.scale > 0, e.rotation.isFinite else { return nil }
      all[e.id] = e
    }
    var assigned: [UInt32: UInt32] = [:]
    for e in endpoints where !e.sleeping {
      var chain = Set<UInt32>()
      var node = e
      while let parent = node.parent {
        guard chain.insert(node.id).inserted, let next = all[parent], !next.sleeping else {
          return nil
        }
        node = next
      }
      guard node.active else { continue }
      guard !node.rect.isEmpty, !node.rect.isInfinite, node.rect.size.width > 0, node.rect.size.height > 0,
        [node.rect.minX, node.rect.minY, node.rect.maxX, node.rect.maxY].allSatisfy(\.isFinite)
      else { return nil }
      assigned[e.id] = node.id
    }
    guard let primary = assigned[main] else { return nil }
    self.members = all
    self.roots = assigned
    self.main = primary
    self.generation = generation
    self.sources = [primary] + Set(assigned.values).filter { $0 != primary }.sorted()
  }

  public var geometries: [DisplayGeometry] { sources.compactMap { members[$0]?.geometry } }

  /// A newly mirrored copy must not silently turn into a second capture grant.
  public func group(_ root: UInt32) -> [UInt32: ScreenEndpoint] {
    members.filter { roots[$0.key] == root }
  }
}

public struct ScreenLease: Hashable, Sendable {
  public let source: UInt32
  public let epoch: UInt64
  // A numeric sequence may restart on a fresh controller or diverge across
  // copies. Never admit a callback solely by matching its display and counter.
  public let issuance = UUID()
  fileprivate init(source: UInt32, epoch: UInt64) {
    self.source = source
    self.epoch = epoch
  }
}

/// A producer takes its lease at capture. Reject it again at dispatch (and at
/// each fragment boundary). Notification loss requires retiring all leases.
public struct CaptureEpochs: Sendable {
  private var counter: UInt64 = 0
  private var live: [UInt32: ScreenLease] = [:]
  private var topology: DisplayTopology?
  private var grants: [UInt32: String] = [:]
  public init() {}
  public mutating func update(
    _ next: DisplayTopology?, grants requested: [UInt32: String], invalidateAll: Bool = false
  ) {
    var fresh: [UInt32: ScreenLease] = [:]
    for id in next?.sources ?? [] {
      guard let token = requested[id], !token.isEmpty else { continue }
      let same =
        token == grants[id] && next?.generation == topology?.generation &&
        next?.group(id) == topology?.group(id)
      if !invalidateAll, same, let old = live[id] {
        fresh[id] = old
      } else {
        counter &+= 1
        fresh[id] = ScreenLease(source: id, epoch: counter)
      }
    }
    topology = next
    grants = requested
    live = fresh
  }
  public func matches(_ layout: DisplayTopology) -> Bool { topology == layout }
  public func issue(_ source: UInt32) -> ScreenLease? { live[source] }
  public func admits(_ job: ScreenLease) -> Bool { live[job.source] == job }
}
