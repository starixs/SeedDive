import Foundation

/// Local sender decision over encoded representations. The budget limits
/// optional upgrades only. Callers must retain full fidelity for any source
/// whose current pixels are required to judge or execute an operation.
public struct ScreenBudget: Sendable {
  public struct Sizes: Sendable {
    public let full: Int
    public let preview: Int
    public init(full: Int, preview: Int) {
      self.full = full
      self.preview = preview
    }
  }
  public struct Allocation: Equatable, Sendable {
    public let fullSources: Set<ScreenLease>
    public let reservedBytes: Int
    public let budgetBytes: Int
    public var feasible: Bool { reservedBytes <= budgetBytes }
  }

  public static func assign(
    _ views: [ObservationPlan.View], sizes: [ScreenLease: Sizes],
    bitsPerSecond: Double, grants: CaptureEpochs, round: Int, audio: Bool = true,
    seconds: Double = 1.6, maxOverestimate: Double = 0
  ) -> Allocation? {
    guard (1...64).contains(views.count), views.first?.detail == .foreground,
      views.filter({ $0.detail == .foreground }).count == 1, round >= 0,
      bitsPerSecond.isFinite, (0...1_000_000_000_000).contains(bitsPerSecond),
      maxOverestimate.isFinite, (0...10.0).contains(maxOverestimate),
      (0.04...30.0).contains(seconds), Set(views.map(\.lease)).count == views.count
    else { return nil }
    // If estimate <= capacity * (1 + u), reserve against the lower bound.
    // This cannot protect the required frames when even the lower budget
    // is infeasible. The caller must separately check deadlines.
    let floorRate = bitsPerSecond / (1 + maxOverestimate)
    let room = Int((floorRate * seconds * 0.90 / 8).rounded(.down))
    let packet = 1920
    let audioBytes = Int((48000 * seconds).rounded(.up))
    var required = audio ? audioBytes + 32 * ((audioBytes + packet - 1) / packet) : 0
    var full = Set<ScreenLease>()
    var optional = [(ScreenLease, Int)]()
    func cost(_ bytes: Int) -> Int { bytes + 32 * ((bytes + 8191) / 8192) }
    for view in views {
      guard grants.admits(view.lease), let z = sizes[view.lease], z.preview > 0,
        z.preview <= z.full,
        z.full <= 128_000_000
      else { return nil }
      if view.detail == .preview {
        required += cost(z.preview)
        optional.append((view.lease, cost(z.full) - cost(z.preview)))
      } else {
        full.insert(view.lease)
        required += cost(z.full)
      }
    }
    if !optional.isEmpty {
      let start = round % optional.count
      for offset in optional.indices {
        let (lease, delta) = optional[(start + offset) % optional.count]
        guard required + delta <= room else { continue }
        required += delta
        full.insert(lease)
      }
    }
    return Allocation(fullSources: full, reservedBytes: required, budgetBytes: room)
  }
}
