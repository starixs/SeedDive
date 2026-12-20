import Foundation

/// A local, non-persisted selection. Choosing a panel grants its current
/// logical image only. The foreground is the sole target for desktop input.
public struct LinkedDisplays: Equatable, Sendable {
    public let layout: DisplayTopology
    public let foreground: UInt32
    public let sources: [UInt32]

    public init?(layout: DisplayTopology, foreground: UInt32, references: [UInt32]) {
        guard let active = layout.roots[foreground] else { return nil }
        var selected = Set<UInt32>()
        for panel in references {
            guard let id = layout.roots[panel] else { return nil }
            if id != active { selected.insert(id) }
        }
        guard !selected.isEmpty, selected.count < 64 else { return nil }
        self.layout = layout
        self.foreground = active
        self.sources = [active] + layout.sources.filter(selected.contains)
    }

    public var geometries: [DisplayGeometry] { sources.compactMap { layout.members[$0]?.geometry } }

    public func grants() -> CaptureEpochs {
        var grants = CaptureEpochs()
        grants.update(layout, grants: Dictionary(uniqueKeysWithValues: sources.map {
            ($0, $0 == foreground ? "foreground" : "reference")
        }))
        return grants
    }
}
