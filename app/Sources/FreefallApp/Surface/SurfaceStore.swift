import AppKit
import Combine
import Foundation
import FreefallCore

/// Runtime state and lifecycle manager for declarative micro-surfaces:
/// - At most 1 `ephemeral` surface hosted in the expanded Agent Island.
/// - At most 3 `pinned` surfaces hosted in top-right non-activating corner panels.
/// - Locally drives `Countdown`, `Stopwatch`, and `Checklist` states with zero model calls.
final class SurfaceStore: ObservableObject {
    struct Entry: Identifiable, Equatable {
        var id: String { surface.surfaceID }
        let instanceID = UUID()
        var surface: ParsedSurface
        var countdowns: [String: CountdownState]
        var stopwatches: [String: StopwatchState]
        var checklistChecked: [String: [String: Bool]]
        var createdAt: Double
    }

    @Published private(set) var ephemeralSurface: Entry?
    @Published private(set) var pinnedSurfaces: [Entry] = []

    /// Emitted when a user clicks an action button, selects a choice, or an un-invalidated countdown finishes.
    var onAction: ((UIAction) -> Void)?
    /// Emitted when the user clicks "Insert" on a KeyValue row (routes through existing `answer.insert` safety gate).
    var onInsertText: ((String) -> Void)?

    private let monotonicNow: () -> Double
    private let wallNow: () -> Double
    private let playChime: () -> Void
    private let copyToClipboard: (String) -> Void
    private var tickTimer: Timer?
    private var ttlWorkItems: [String: DispatchWorkItem] = [:]

    init(
        monotonicNow: @escaping () -> Double = { ProcessInfo.processInfo.systemUptime },
        wallNow: @escaping () -> Double = { Date().timeIntervalSince1970 },
        playChime: @escaping () -> Void = SurfaceStore.defaultChime,
        copyToClipboard: @escaping (String) -> Void = SurfaceStore.defaultCopy
    ) {
        self.monotonicNow = monotonicNow
        self.wallNow = wallNow
        self.playChime = playChime
        self.copyToClipboard = copyToClipboard
    }

    deinit {
        tickTimer?.invalidate()
        for item in ttlWorkItems.values { item.cancel() }
    }

    static func defaultChime() {
        if let sound = NSSound(named: NSSound.Name("Glass")) {
            sound.play()
        } else {
            NSSound.beep()
        }
    }

    static func defaultCopy(_ text: String) {
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(text, forType: .string)
    }

    var hasActiveTickingTimer: Bool {
        let all = (ephemeralSurface.map { [$0] } ?? []) + pinnedSurfaces
        return all.contains { entry in
            entry.countdowns.values.contains { !$0.isPaused && !$0.isFinished }
                || entry.stopwatches.values.contains { !$0.isPaused }
        }
    }

    // MARK: - Protocol Event Ingestion

    func apply(_ wire: UISurface) {
        guard let op = SurfaceOp(rawValue: wire.op) else { return }
        switch op {
        case .patchData:
            applyDataPatch(surfaceID: wire.surface_id, patch: wire.data)
        case .upsert:
            guard let parsed = ParsedSurface.parse(wire) else { return }
            upsert(parsed)
        }
    }

    func close(_ wire: UISurfaceClose) {
        if wire.surface_id == "*" {
            if let eph = ephemeralSurface {
                cancelTTL(for: eph.id)
                ephemeralSurface = nil
            }
            if wire.include_pinned == true {
                for p in pinnedSurfaces { cancelTTL(for: p.id) }
                pinnedSurfaces.removeAll()
            }
        } else {
            dismiss(surfaceID: wire.surface_id)
        }
        updateTickTimer()
    }

    /// Double-Esc emergency stop: dismisses ephemeral island cards, keeps pinned
    /// visual widgets on screen, and invalidates any deferred `on_finish` brain callbacks.
    func handleEscapeStop() {
        if let eph = ephemeralSurface {
            cancelTTL(for: eph.id)
            ephemeralSurface = nil
        }
        invalidatePinnedFinishCallbacks()
        updateTickTimer()
    }

    /// Sharing scope change or reconnect clears ephemeral cards and invalidates
    /// deferred desktop-action callbacks on pinned widgets.
    func handleScopeChange() {
        handleEscapeStop()
    }

    func dismissEphemeral() {
        guard let eph = ephemeralSurface else { return }
        cancelTTL(for: eph.id)
        ephemeralSurface = nil
        updateTickTimer()
    }

    func dismiss(surfaceID: String) {
        cancelTTL(for: surfaceID)
        if ephemeralSurface?.id == surfaceID {
            ephemeralSurface = nil
        }
        pinnedSurfaces.removeAll { $0.id == surfaceID }
        updateTickTimer()
    }

    // MARK: - User Interactions

    /// Reject interactions from replaced views without blocking ordinary clock ticks.
    func isCurrent(_ snapshot: Entry) -> Bool {
        guard let current = findEntry(surfaceID: snapshot.id) else { return false }
        return current.instanceID == snapshot.instanceID && current.surface.data == snapshot.surface.data
    }

    func performLocalOp(_ localOp: SurfaceLocalOp, surfaceID: String) {
        switch localOp.op {
        case .dismiss:
            dismiss(surfaceID: surfaceID)
        case .togglePause:
            let now = monotonicNow()
            // A pause can arrive after the deadline but before the next timer tick.
            // Consume the finish through the normal callback and sound path.
            if var timer = findEntry(surfaceID: surfaceID)?.countdowns[localOp.target], timer.tick(now: now) {
                tickNow()
                return
            }
            mutateEntry(surfaceID: surfaceID) { entry in
                entry.countdowns[localOp.target]?.togglePause(now: now)
                entry.stopwatches[localOp.target]?.togglePause(now: now)
            }
            updateTickTimer()
        case .reset:
            let now = monotonicNow()
            mutateEntry(surfaceID: surfaceID) { entry in
                entry.countdowns[localOp.target]?.reset(now: now)
                entry.stopwatches[localOp.target]?.reset(now: now)
            }
            updateTickTimer()
        }
    }

    func toggleChecklistItem(surfaceID: String, componentID: String, itemID: String) {
        mutateEntry(surfaceID: surfaceID) { entry in
            var map = entry.checklistChecked[componentID] ?? [:]
            map[itemID] = !(map[itemID] ?? false)
            entry.checklistChecked[componentID] = map
        }
    }

    func copyValue(_ text: String) {
        guard !text.isEmpty else { return }
        copyToClipboard(text)
    }

    func insertValue(_ text: String) {
        guard !text.isEmpty else { return }
        onInsertText?(text)
    }

    func selectChoice(surfaceID: String, action: String, item: SurfaceChoiceItem, index: Int) {
        guard let entry = findEntry(surfaceID: surfaceID) else { return }
        let uiAction = UIAction(
            surfaceID: surfaceID,
            action: action,
            epoch: entry.surface.epoch,
            context: .object([
                "id": .string(item.id),
                "index": .number(Double(index)),
                "title": .string(item.title),
            ])
        )
        if entry.surface.lifecycle == .ephemeral {
            dismiss(surfaceID: surfaceID)
        }
        onAction?(uiAction)
    }

    func triggerAction(_ spec: SurfaceActionSpec, surfaceID: String) {
        guard let entry = findEntry(surfaceID: surfaceID) else { return }
        let resolved = spec.resolvedContext(data: entry.surface.data)
        let action = UIAction(
            surfaceID: surfaceID,
            action: spec.name,
            epoch: entry.surface.epoch,
            context: resolved
        )
        if entry.surface.lifecycle == .ephemeral {
            dismiss(surfaceID: surfaceID)
        }
        onAction?(action)
    }

    /// Exposed for deterministic unit tests and internal timer ticks.
    func tickNow() {
        let now = monotonicNow()
        var newlyFinished: [(surfaceID: String, sound: Bool, action: UIAction?)] = []

        func tickEntry(_ entry: inout Entry) -> Bool {
            var changed = false
            for (cid, var state) in entry.countdowns where !state.isPaused && !state.isFinished {
                changed = true
                let finished = state.tick(now: now)
                entry.countdowns[cid] = state
                if finished {
                    if case .countdown(_, _, _, _, let soundOnEnd, let onFinish)? = entry.surface.nodes[cid] {
                        let callback: UIAction?
                        if let onFinish, !state.finishCallbackInvalidated {
                            callback = UIAction(
                                surfaceID: entry.id,
                                action: onFinish.name,
                                epoch: entry.surface.epoch,
                                context: onFinish.resolvedContext(data: entry.surface.data)
                            )
                        } else {
                            callback = nil
                        }
                        newlyFinished.append((entry.id, soundOnEnd, callback))
                    }
                }
            }
            for (cid, var sw) in entry.stopwatches where !sw.isPaused {
                changed = true
                sw.tick(now: now)
                entry.stopwatches[cid] = sw
            }
            return changed
        }

        if var eph = ephemeralSurface, tickEntry(&eph) {
            ephemeralSurface = eph
        }
        var pinned = pinnedSurfaces
        var changed = false
        for i in pinned.indices {
            var entry = pinned[i]
            if tickEntry(&entry) {
                pinned[i] = entry
                changed = true
            }
        }
        if changed { pinnedSurfaces = pinned }

        for item in newlyFinished {
            if item.sound { playChime() }
            if let action = item.action { onAction?(action) }
        }
        updateTickTimer()
    }

    // MARK: - Helpers

    private func upsert(_ parsed: ParsedSurface) {
        let now = monotonicNow()
        let wall = wallNow()
        var countdowns: [String: CountdownState] = [:]
        var stopwatches: [String: StopwatchState] = [:]
        var checklistChecked: [String: [String: Bool]] = [:]

        for (cid, node) in parsed.nodes {
            switch node {
            case .countdown(_, let durMs, let endTs, _, _, _):
                if let durMs {
                    countdowns[cid] = CountdownState(durationSeconds: Double(durMs) / 1000.0, now: now)
                } else if let endTs {
                    countdowns[cid] = CountdownState(endTimestamp: endTs, wallNow: wall, monotonicNow: now)
                }
            case .stopwatch(_, _, let autostart):
                stopwatches[cid] = StopwatchState(autostart: autostart, now: now)
            case .checklist(_, _, let items):
                var map: [String: Bool] = [:]
                for item in items { map[item.id] = item.checked }
                checklistChecked[cid] = map
            default:
                break
            }
        }
        let entry = Entry(
            surface: parsed,
            countdowns: countdowns,
            stopwatches: stopwatches,
            checklistChecked: checklistChecked,
            createdAt: now
        )

        switch parsed.lifecycle {
        case .ephemeral:
            if let index = pinnedSurfaces.firstIndex(where: { $0.id == entry.id }) {
                pinnedSurfaces.remove(at: index)
            }
            if let old = ephemeralSurface { cancelTTL(for: old.id) }
            ephemeralSurface = entry
        case .pinned:
            if ephemeralSurface?.id == entry.id { ephemeralSurface = nil }
            if let idx = pinnedSurfaces.firstIndex(where: { $0.id == parsed.surfaceID }) {
                cancelTTL(for: parsed.surfaceID)
                pinnedSurfaces[idx] = entry
            } else {
                while pinnedSurfaces.count >= ParsedSurface.maxPinnedSurfaces {
                    let evicted = pinnedSurfaces.removeFirst()
                    cancelTTL(for: evicted.id)
                }
                pinnedSurfaces.append(entry)
            }
        }

        scheduleTTLIfNeeded(for: entry)
        updateTickTimer()
    }

    private func applyDataPatch(surfaceID: String, patch: JSONValue?) {
        mutateEntry(surfaceID: surfaceID) { entry in
            entry.surface.data = JSONPointer.merge(base: entry.surface.data, patch: patch)
        }
    }

    private func invalidatePinnedFinishCallbacks() {
        for i in pinnedSurfaces.indices {
            var entry = pinnedSurfaces[i]
            for (cid, var state) in entry.countdowns {
                state.invalidateFinishCallback()
                entry.countdowns[cid] = state
            }
            pinnedSurfaces[i] = entry
        }
    }

    private func findEntry(surfaceID: String) -> Entry? {
        if ephemeralSurface?.id == surfaceID { return ephemeralSurface }
        return pinnedSurfaces.first { $0.id == surfaceID }
    }

    private func mutateEntry(surfaceID: String, _ mutate: (inout Entry) -> Void) {
        if var eph = ephemeralSurface, eph.id == surfaceID {
            mutate(&eph)
            ephemeralSurface = eph
            return
        }
        if let idx = pinnedSurfaces.firstIndex(where: { $0.id == surfaceID }) {
            var entry = pinnedSurfaces[idx]
            mutate(&entry)
            pinnedSurfaces[idx] = entry
        }
    }

    private func scheduleTTLIfNeeded(for entry: Entry) {
        cancelTTL(for: entry.id)
        guard let ttlMs = entry.surface.ttlMs, ttlMs > 0 else { return }
        let id = entry.id
        let item = DispatchWorkItem { [weak self] in
            self?.dismiss(surfaceID: id)
        }
        ttlWorkItems[id] = item
        DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(ttlMs), execute: item)
    }

    private func cancelTTL(for surfaceID: String) {
        ttlWorkItems.removeValue(forKey: surfaceID)?.cancel()
    }

    private func updateTickTimer() {
        if hasActiveTickingTimer {
            guard tickTimer == nil else { return }
            let timer = Timer(timeInterval: 0.1, repeats: true) { [weak self] _ in
                self?.tickNow()
            }
            RunLoop.main.add(timer, forMode: .common)
            tickTimer = timer
        } else {
            tickTimer?.invalidate()
            tickTimer = nil
        }
    }
}
