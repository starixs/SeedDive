import AppKit
import Combine
import FreefallClient
import FreefallCore
import OSLog
import SwiftUI

extension InputMode {
    var arkTitle: String {
        switch self {
        case .guide: return tr("指导", "Guide")
        case .dryRun: return tr("预演", "Dry run")
        case .drive: return tr("前台", "Drive")
        case .background: return tr("后台", "Background")
        }
    }

    var arkHint: String {
        switch self {
        case .guide: return tr("指给你看，由你操作。", "Shows where to go. You do the clicking.")
        case .dryRun: return tr("模拟操作，不实际点击。移动鼠标可接管。", "Previews steps without clicking. Move the pointer to take over.")
        case .drive: return tr("实际操作你的键鼠，移动鼠标可接管。", "Uses real input. Move the pointer to take over.")
        case .background: return tr("实际操作目标应用，鼠标保持原位。", "Acts inside the shared app while your pointer stays put.")
        }
    }
}

struct StopControl: View {
    var action: () -> Void
    var body: some View {
        Button(action: action) {
            HStack(spacing: 5) {
                RoundedRectangle(cornerRadius: 2).frame(width: 8, height: 8)
                Text(tr("停止", "Stop")).font(T.label)
            }
            .padding(.horizontal, 10).frame(height: 28).foregroundStyle(P.danger)
            .background(P.negative, in: RoundedRectangle(cornerRadius: 6))
        }
        .buttonStyle(.plain).help(tr("停止当前任务。连按两次 Esc 可同时暂停聆听", "Stop this task. Press Esc twice to also pause listening."))
        .accessibilityLabel(tr("停止任务", "Stop task"))
    }
}

/// Persists per-display island drag offsets (anchored to top edge and horizontal center)
/// and always clamps frames inside the current display's visible bounds.
final class IslandPlacement {
    struct Offset: Equatable {
        var centerX: CGFloat
        var topInset: CGFloat
    }

    static let defaultTopInset: CGFloat = 10
    static let snapThreshold: CGFloat = 8
    private static let storageKey = "islandDisplayOffsets"

    private let store: UserDefaults
    private var offsets: [String: Offset] = [:]

    init(store: UserDefaults) {
        self.store = store
        load()
    }

    static func displayKey(for screen: NSScreen) -> String {
        if let num = screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber {
            let id = CGDirectDisplayID(num.uint32Value)
            let vendor = CGDisplayVendorNumber(id)
            let model = CGDisplayModelNumber(id)
            let serial = CGDisplaySerialNumber(id)
            if serial != 0 {
                return "edid:\(vendor):\(model):\(serial)"
            }
            return "edid:\(vendor):\(model):\(Int(screen.frame.minX)),\(Int(screen.frame.minY))"
        }
        return "name:\(screen.localizedName):\(Int(screen.frame.width))x\(Int(screen.frame.height))"
    }

    func offset(for displayKey: String) -> Offset? {
        offsets[displayKey]
    }

    func hasCustomOffset(for displayKey: String) -> Bool {
        offsets[displayKey] != nil
    }

    func frame(size: CGSize, visible: NSRect, displayKey: String) -> NSRect {
        let offset = offsets[displayKey] ?? Offset(centerX: 0, topInset: Self.defaultTopInset)
        let raw = NSRect(
            x: (visible.midX + offset.centerX - size.width / 2).rounded(),
            y: (visible.maxY - offset.topInset - size.height).rounded(),
            width: size.width,
            height: size.height
        )
        return CommandBox.clamped(raw, to: visible)
    }

    func save(frame: NSRect, visible: NSRect, displayKey: String) {
        let clamped = CommandBox.clamped(frame, to: visible)
        let centerX = (clamped.midX - visible.midX).rounded()
        let topInset = (visible.maxY - clamped.maxY).rounded()
        if abs(centerX) <= Self.snapThreshold && abs(topInset - Self.defaultTopInset) <= Self.snapThreshold {
            offsets.removeValue(forKey: displayKey)
        } else {
            offsets[displayKey] = Offset(centerX: centerX, topInset: topInset)
        }
        persist()
    }

    func reset(for displayKey: String) {
        guard offsets.removeValue(forKey: displayKey) != nil else { return }
        persist()
    }

    private func load() {
        guard let raw = store.dictionary(forKey: Self.storageKey) as? [String: [String: Double]] else { return }
        for (key, pair) in raw {
            guard let cx = pair["cx"], let top = pair["top"], cx.isFinite, top.isFinite else { continue }
            offsets[key] = Offset(centerX: CGFloat(cx), topInset: CGFloat(top))
        }
    }

    private func persist() {
        if offsets.isEmpty {
            store.removeObject(forKey: Self.storageKey)
            return
        }
        var raw: [String: [String: Double]] = [:]
        for (key, value) in offsets {
            raw[key] = ["cx": Double(value.centerX), "top": Double(value.topInset)]
        }
        store.set(raw, forKey: Self.storageKey)
    }
}

/// One nonactivating surface for every provider, on the display where the
/// person invoked it. Only editing should take focus from the target app.
final class IslandPanel: NSPanel {
    private static let log = Logger(subsystem: "com.starixs.StarDive", category: "Island")
    let session: IslandSession
    let placement: IslandPlacement
    private var transitionID = 0
    private var screenObserver: NSObjectProtocol?
    private var dragStartMouse: CGPoint?
    private var dragStartOrigin: CGPoint?

    override var canBecomeMain: Bool { false }
    override var canBecomeKey: Bool { session.phase == .typing || session.phase == .approval }

    init(session: IslandSession) {
        self.session = session
        self.placement = IslandPlacement(store: session.state.defaults)
        let host = FirstMouseHostingView(rootView: AgentIsland(session: session))
        host.sizingOptions = []
        super.init(contentRect: .init(origin: .zero, size: IslandPhase.invitation.size),
                   styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        title = "StarDive"
        level = .floating
        isOpaque = false
        backgroundColor = .clear
        contentView = host
        hasShadow = true
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        Self.log.debug("created phase=\(session.phase.rawValue, privacy: .public) readOnly=\(self.sharingType == .readOnly, privacy: .public)")
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        animationBehavior = .none
        session.overIsland = { [weak self] location in
            guard let self, isVisible else { return false }
            return frame.contains(Displays.toAppKit(location))
        }
        session.didChange = { [weak self] next in self?.transition(to: next) }
        session.finishEditing = { [weak self] in self?.finishEditing() }
        session.focusDecision = { [weak self] in self?.makeKeyAndOrderFront(nil) }
        session.dragBegin = { [weak self] in self?.beginPanelDrag() }
        session.dragMove = { [weak self] mouse in self?.movePanelDrag(to: mouse) }
        session.dragEnd = { [weak self] in self?.endPanelDrag() }
        session.resetPosition = { [weak self] in self?.resetPanelPosition() }
        screenObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, self.isVisible, !self.session.isPanelDragging else { return }
                self.transition(to: self.session.phase)
            }
        }
    }

    deinit {
        if let screenObserver { NotificationCenter.default.removeObserver(screenObserver) }
    }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .keyDown, .keyUp, .flagsChanged, .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp:
            if InjectedInput.isOurs(event.cgEvent) { return }
        default: break
        }
        super.sendEvent(event)
    }

    func finishEditing() {
        endEditing(for: nil)
        makeFirstResponder(nil)
        if isKeyWindow { resignKey() }
    }

    static func position(size: CGSize, visible: NSRect) -> NSRect {
        CommandBox.clamped(NSRect(x: (visible.midX - size.width / 2).rounded(),
                                 y: visible.maxY - IslandPlacement.defaultTopInset - size.height,
                                 width: size.width, height: size.height), to: visible)
    }

    private func displayForPoint(_ point: CGPoint) -> NSScreen? {
        NSScreen.screens.first { $0.frame.contains(point) } ?? screen ?? NSScreen.main
    }

    private func beginPanelDrag() {
        guard isVisible else { return }
        dragStartMouse = NSEvent.mouseLocation
        dragStartOrigin = frame.origin
        session.setPanelDragging(true)
    }

    private func movePanelDrag(to mouse: CGPoint) {
        guard let startMouse = dragStartMouse, let startOrigin = dragStartOrigin else { return }
        let raw = NSRect(
            x: (startOrigin.x + mouse.x - startMouse.x).rounded(),
            y: (startOrigin.y + mouse.y - startMouse.y).rounded(),
            width: frame.width,
            height: frame.height
        )
        guard let display = displayForPoint(mouse) else { return }
        let clamped = CommandBox.clamped(raw, to: display.visibleFrame)
        setFrameOrigin(clamped.origin)
    }

    private func endPanelDrag() {
        guard dragStartMouse != nil else { return }
        dragStartMouse = nil
        dragStartOrigin = nil
        session.setPanelDragging(false)
        let center = CGPoint(x: frame.midX, y: frame.midY)
        guard let display = displayForPoint(center) else { return }
        let key = IslandPlacement.displayKey(for: display)
        placement.save(frame: frame, visible: display.visibleFrame, displayKey: key)
        let target = placement.frame(size: session.size, visible: display.visibleFrame, displayKey: key)
        session.updateCustomPosition(placement.hasCustomOffset(for: key))
        if target != frame {
            let reduce = Theme.Motion.reduce
            NSAnimationContext.runAnimationGroup { context in
                context.duration = reduce ? 0 : 0.18
                context.timingFunction = CAMediaTimingFunction(controlPoints: 0.19, 0.94, 0.28, 1.0)
                animator().setFrame(target, display: true)
            }
        }
    }

    private func resetPanelPosition() {
        guard let display = screen ?? NSScreen.main else { return }
        let key = IslandPlacement.displayKey(for: display)
        placement.reset(for: key)
        session.updateCustomPosition(false)
        let target = placement.frame(size: session.size, visible: display.visibleFrame, displayKey: key)
        let reduce = Theme.Motion.reduce
        NSAnimationContext.runAnimationGroup { context in
            context.duration = reduce ? 0 : 0.22
            context.timingFunction = CAMediaTimingFunction(controlPoints: 0.19, 0.94, 0.28, 1.0)
            animator().setFrame(target, display: true)
        }
    }

    private func transition(to next: IslandPhase) {
        Self.log.debug("transition phase=\(next.rawValue, privacy: .public)")
        if session.isPanelDragging && next != .hidden { return }
        transitionID += 1
        let request = transitionID
        let reduce = Theme.Motion.reduce
        if next == .hidden {
            dragStartMouse = nil
            dragStartOrigin = nil
            session.setPanelDragging(false)
            finishEditing()
            ignoresMouseEvents = true
            NSAnimationContext.runAnimationGroup { context in
                context.duration = reduce ? 0 : 0.14
                animator().alphaValue = 0
            } completionHandler: { [weak self] in
                guard let self, transitionID == request, session.phase == .hidden else { return }
                orderOut(nil)
            }
            return
        }
        let atPointer = NSScreen.screens.first { $0.frame.contains(NSEvent.mouseLocation) }
        guard let display = (isVisible ? screen : atPointer) ?? NSScreen.main else { return }
        let key = IslandPlacement.displayKey(for: display)
        let target = placement.frame(size: session.size, visible: display.visibleFrame, displayKey: key)
        session.updateCustomPosition(placement.hasCustomOffset(for: key))
        let entering = !isVisible
        ignoresMouseEvents = false
        if entering {
            alphaValue = reduce ? 1 : 0
            let startWidth: CGFloat = next == .invitation ? 118 : 104
            let start = CommandBox.clamped(
                NSRect(x: (target.midX - startWidth / 2).rounded(),
                       y: target.maxY - 28,
                       width: startWidth, height: 28),
                to: display.visibleFrame)
            setFrame(reduce ? target : start, display: false)
            orderFrontRegardless()
        }
        NSAnimationContext.runAnimationGroup { context in
            let firstReveal = entering && next == .invitation
            context.duration = reduce ? 0 : firstReveal ? 0.42 : (entering ? 0.30 : 0.22)
            context.timingFunction = firstReveal
                ? CAMediaTimingFunction(controlPoints: 0.16, 1.06, 0.28, 1.0)
                : CAMediaTimingFunction(controlPoints: 0.19, 0.94, 0.28, 1.0)
            animator().setFrame(target, display: true)
            animator().alphaValue = 1
        }
        if next == .typing { makeKey() }
        else if isKeyWindow { finishEditing() }
    }
}
