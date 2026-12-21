import CoreGraphics
import Foundation
import FreefallCore

/// One process-lifetime callback. Never query Quartz in its callback.
private final class DisplayChanges: @unchecked Sendable {
  static let shared = DisplayChanges()
  private let lock = NSLock()
  private var value: UInt64 = 0
  private static let registration = CGDisplayRegisterReconfigurationCallback({ _, flags, _ in
    guard !flags.isEmpty else { return }
    shared.lock.withLock { shared.value &+= 1 }
  }, nil)

  static var generation: UInt64? {
    guard registration == .success else { return nil }
    return shared.lock.withLock { shared.value }
  }
}

extension Displays {
  static var configurationGeneration: UInt64? { DisplayChanges.generation }

  public static func inventory() -> DisplayTopology? {
    let generation = DisplayChanges.generation
    var count: UInt32 = 0
    guard CGGetOnlineDisplayList(0, nil, &count) == .success, count > 0, count <= 256 else { return nil }
    let expected = count
    var slots = [CGDirectDisplayID](repeating: 0, count: Int(expected) + 1)
    guard CGGetOnlineDisplayList(expected + 1, &slots, &count) == .success, count == expected else {
      return nil
    }
    let snapshot = DisplayTopology(
      slots.prefix(Int(count)).map { id in
        let owner = CGDisplayMirrorsDisplay(id)
        let primary = CGDisplayPrimaryDisplay(id)
        let group: CGDirectDisplayID? =
          owner != 0 && owner != id
          ? owner
          : (CGDisplayIsInMirrorSet(id) != 0 && primary != 0 && primary != id ? primary : nil)
        return ScreenEndpoint(
          id: id, parent: group, active: CGDisplayIsActive(id) != 0,
          sleeping: CGDisplayIsAsleep(id) != 0, rect: CGDisplayBounds(id),
          scale: geometry(for: id).scale,
          identity: [CGDisplayVendorNumber(id), CGDisplayModelNumber(id), CGDisplaySerialNumber(id)],
          rotation: CGDisplayRotation(id))
      }, main: CGMainDisplayID(), generation: generation)
    return generation == DisplayChanges.generation ? snapshot : nil
  }
}
