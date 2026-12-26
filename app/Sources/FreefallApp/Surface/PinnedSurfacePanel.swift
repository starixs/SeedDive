import AppKit
import Combine
import FreefallClient
import FreefallCore
import SwiftUI

/// Non-activating, screen-capture-excluded floating panel hosting pinned micro-surfaces
/// (such as locally ticking countdowns) stacked in the top-right corner of the active screen.
/// Users may drag it anywhere on screen; closing all pinned surfaces resets the custom anchor.
final class PinnedSurfacePanel: NSPanel {
    override var canBecomeMain: Bool { false }
    override var canBecomeKey: Bool { false }

    var onFrameChanged: ((NSRect) -> Void)?

    init(rootView: AnyView) {
        let host = FirstMouseHostingView(rootView: rootView)
        host.sizingOptions = [.intrinsicContentSize]
        super.init(
            contentRect: NSRect(origin: .zero, size: CGSize(width: 300, height: 64)),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        title = "StarDive Pinned Widgets"
        level = .floating
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        isMovableByWindowBackground = true
        sharingType = .none
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        animationBehavior = .none
        contentView = host
    }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .keyDown, .keyUp, .flagsChanged, .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp:
            if InjectedInput.isOurs(event.cgEvent) { return }
        default: break
        }
        super.sendEvent(event)
    }

    override func setFrame(_ frameRect: NSRect, display flag: Bool) {
        super.setFrame(frameRect, display: flag)
        if isVisible {
            onFrameChanged?(frameRect)
        }
    }
}

/// Hosts up to 3 pinned micro-surfaces stacked vertically in the top-right corner.
final class PinnedSurfaceController {
    private let store: SurfaceStore
    private var panel: PinnedSurfacePanel?
    private var cancellable: AnyCancellable?
    private var screenObserver: NSObjectProtocol?
    private var userDraggedOrigin: NSPoint?
    private var isProgrammaticMove = false

    static let panelWidth: CGFloat = 304
    static let marginRight: CGFloat = 16
    static let marginTop: CGFloat = 14

    /// SwiftUI updates progress independently. Only remeasure when the card's
    /// content, controls, or monospaced clock width might change.
    static func samePanelLayout(_ old: [SurfaceStore.Entry], _ new: [SurfaceStore.Entry]) -> Bool {
        old.elementsEqual(new) { before, after in
            guard before.surface == after.surface, before.checklistChecked == after.checklistChecked else { return false }
            for (id, countdown) in before.countdowns {
                guard let current = after.countdowns[id],
                      current.isPaused == countdown.isPaused, current.isFinished == countdown.isFinished,
                      current.displaySeconds / 3600 == countdown.displaySeconds / 3600 else { return false }
            }
            for (id, stopwatch) in before.stopwatches {
                guard let current = after.stopwatches[id], current.isPaused == stopwatch.isPaused,
                      floor(current.elapsed / 3600) == floor(stopwatch.elapsed / 3600) else { return false }
            }
            return true
        }
    }

    init(store: SurfaceStore) {
        self.store = store
        self.cancellable = store.$pinnedSurfaces
            .removeDuplicates(by: Self.samePanelLayout)
            .receive(on: DispatchQueue.main)
            .sink { [weak self] entries in
                self?.sync(entries: entries)
            }
        self.screenObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            guard let self, !self.store.pinnedSurfaces.isEmpty else { return }
            self.reposition()
        }
    }

    deinit {
        if let screenObserver { NotificationCenter.default.removeObserver(screenObserver) }
        OwnWindows.setTakingClicks([], source: "pinned_surfaces")
    }

    static func topRightFrame(size: CGSize, visible: NSRect) -> NSRect {
        let x = (visible.maxX - marginRight - size.width).rounded()
        let y = (visible.maxY - marginTop - size.height).rounded()
        return CommandBox.clamped(NSRect(x: x, y: y, width: size.width, height: size.height), to: visible)
    }

    private func sync(entries: [SurfaceStore.Entry]) {
        if entries.isEmpty {
            panel?.orderOut(nil)
            userDraggedOrigin = nil
            OwnWindows.setTakingClicks([], source: "pinned_surfaces")
            return
        }
        let panel = ensurePanel()
        reposition(panel: panel)
        if !panel.isVisible {
            panel.orderFrontRegardless()
        }
        OwnWindows.setTakingClicks([Displays.toQuartz(panel.frame)], source: "pinned_surfaces")
    }

    private func ensurePanel() -> PinnedSurfacePanel {
        if let panel { return panel }
        let view = PinnedSurfaceStackView(store: store)
        let created = PinnedSurfacePanel(rootView: AnyView(view))
        created.onFrameChanged = { [weak self] rect in
            guard let self else { return }
            if !self.isProgrammaticMove {
                self.userDraggedOrigin = rect.origin
            }
            OwnWindows.setTakingClicks([Displays.toQuartz(rect)], source: "pinned_surfaces")
        }
        panel = created
        return created
    }

    private func reposition(panel targetPanel: PinnedSurfacePanel? = nil) {
        guard let panel = targetPanel ?? self.panel else { return }
        let atPointer = NSScreen.screens.first { $0.frame.contains(NSEvent.mouseLocation) }
        guard let display = (panel.isVisible ? panel.screen : atPointer) ?? NSScreen.main else { return }
        panel.contentView?.layoutSubtreeIfNeeded()
        let fitting = panel.contentView?.fittingSize ?? CGSize(width: Self.panelWidth, height: 68)
        let size = CGSize(width: Self.panelWidth, height: max(56, min(420, ceil(fitting.height))))
        let frame: NSRect
        if let customOrigin = userDraggedOrigin {
            // Preserve the user's dragged top edge as cards stack or unstack.
            let oldTop = panel.frame.maxY > 0 ? panel.frame.maxY : (customOrigin.y + size.height)
            frame = CommandBox.clamped(
                NSRect(x: customOrigin.x, y: (oldTop - size.height).rounded(), width: size.width, height: size.height),
                to: display.visibleFrame
            )
        } else {
            frame = Self.topRightFrame(size: size, visible: display.visibleFrame)
        }
        isProgrammaticMove = true
        panel.setFrame(frame, display: true)
        isProgrammaticMove = false
    }
}

struct PinnedSurfaceStackView: View {
    @ObservedObject var store: SurfaceStore

    var body: some View {
        VStack(alignment: .trailing, spacing: 10) {
            ForEach(store.pinnedSurfaces) { entry in
                let finished = entry.countdowns.values.contains { $0.isFinished }
                SurfaceView(entry: entry, store: store, compact: true)
                    .padding(.horizontal, 14)
                    .padding(.vertical, 11)
                    .frame(width: PinnedSurfaceController.panelWidth)
                    .background(finished ? P.warning : P.surface, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
                    .overlay(
                        RoundedRectangle(cornerRadius: 16, style: .continuous)
                            .strokeBorder(finished ? P.hold.opacity(0.85) : P.hairlineStrong, lineWidth: finished ? 1.25 : 0.75)
                            .allowsHitTesting(false)
                    )
                    .shadow(color: P.shadowFloat, radius: 12, y: 4)
            }
        }
        .padding(4)
        .fixedSize(horizontal: true, vertical: true)
    }
}
