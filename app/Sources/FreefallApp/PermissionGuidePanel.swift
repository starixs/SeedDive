import AppKit
import AVFoundation
import FreefallClient
import FreefallCore
import SwiftUI

/// Live view model for the slim UU-style floating drag bar docked beneath macOS System Settings.
@MainActor
final class PermissionGuideViewModel: ObservableObject {
    @Published var guide: PermissionGuideState
    @Published var isDraggingApp = false
    let dragBundleURL: URL
    let onDragStarted: () -> Void
    let onDragEnded: (Bool) -> Void
    let onOpenNext: (PermissionKind) -> Void
    let onReturnToApp: () -> Void
    let onClose: () -> Void

    init(
        guide: PermissionGuideState,
        dragBundleURL: URL = PermissionGuideBundle.resolveDragURL(bundleURL: Bundle.main.bundleURL),
        onDragStarted: @escaping () -> Void = {},
        onDragEnded: @escaping (Bool) -> Void = { _ in },
        onOpenNext: @escaping (PermissionKind) -> Void = { _ in },
        onReturnToApp: @escaping () -> Void = {},
        onClose: @escaping () -> Void = {}
    ) {
        self.guide = guide
        self.dragBundleURL = dragBundleURL
        self.onDragStarted = onDragStarted
        self.onDragEnded = onDragEnded
        self.onOpenNext = onOpenNext
        self.onReturnToApp = onReturnToApp
        self.onClose = onClose
    }
}

/// Non-activating slim floating bar panel that rides directly underneath macOS System Settings.
private final class AppPermissionFloatingBarPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .keyDown, .keyUp, .flagsChanged, .scrollWheel,
             .leftMouseDown, .leftMouseUp, .leftMouseDragged,
             .rightMouseDown, .rightMouseUp, .rightMouseDragged:
            if InjectedInput.isOurs(event.cgEvent) { return }
        default: break
        }
        super.sendEvent(event)
    }
}

/// Manages the single reusable floating drag bar, tracking System Settings' live window
/// position and auto-dismissing when System Settings closes or the grant takes effect.
@MainActor
final class PermissionGuideController {
    static let panelSize = CGSize(width: 520, height: 64)
    private static let accessibilityChangedNotification = Notification.Name("com.apple.accessibility.api")

    private weak var state: AppState?
    private var panel: AppPermissionFloatingBarPanel?
    private var model: PermissionGuideViewModel?
    private var tracker: SystemSettingsTracker?
    private var trackTimer: Timer?
    private var autoDismissWork: DispatchWorkItem?
    private var postDropCheckWork: DispatchWorkItem?
    private var accessibilityFollowUp: DispatchWorkItem?
    private var distributedObserver: NSObjectProtocol?
    private var napActivity: NSObjectProtocol?
    private var lastGrants: InputReadiness.Permissions?
    private var fromSetup = false

    init(state: AppState) {
        self.state = state
    }

    var isVisible: Bool { panel?.isVisible == true }

    func present(focus: PermissionKind?, fromSetup: Bool) {
        guard let state else { return }
        let target = focus ?? .accessibility
        guard target.supportsAppDrag else {
            dismiss()
            return
        }
        self.fromSetup = fromSetup
        autoDismissWork?.cancel()
        autoDismissWork = nil
        postDropCheckWork?.cancel()
        postDropCheckWork = nil

        let grants = state.currentPermissions()
        lastGrants = grants
        let nextState = PermissionGuideState(focus: target, grants: grants, screenCaptureRefused: state.screenCaptureRefused)
        if let model {
            model.guide = nextState
            model.isDraggingApp = false
        } else {
            model = PermissionGuideViewModel(
                guide: nextState,
                onDragStarted: { [weak self] in self?.ensureSettingsVisibleDuringDrag() },
                onDragEnded: { [weak self] droppedOutside in self?.handleDragEnded(droppedOutside: droppedOutside) },
                onOpenNext: { [weak self] next in self?.switchToNextPermission(next) },
                onReturnToApp: { [weak self] in self?.returnToApp() },
                onClose: { [weak self] in self?.dismiss() }
            )
        }

        ensurePanel()
        tracker = SystemSettingsTracker(startedAt: Date().timeIntervalSinceReferenceDate)
        if let frame = Self.systemSettingsFrame(), Self.isSystemSettingsOrAuthFrontmost() {
            repositionPanel(relativeTo: frame)
            panel?.orderFrontRegardless()
        }
        startTracking()
    }

    func dismiss() {
        autoDismissWork?.cancel()
        autoDismissWork = nil
        postDropCheckWork?.cancel()
        postDropCheckWork = nil
        accessibilityFollowUp?.cancel()
        accessibilityFollowUp = nil
        trackTimer?.invalidate()
        trackTimer = nil
        if let distributedObserver {
            DistributedNotificationCenter.default().removeObserver(distributedObserver)
            self.distributedObserver = nil
        }
        if let napActivity {
            ProcessInfo.processInfo.endActivity(napActivity)
            self.napActivity = nil
        }
        tracker = nil
        panel?.orderOut(nil)
    }

    private func ensurePanel() {
        guard panel == nil, let model else { return }
        let p = AppPermissionFloatingBarPanel(
            contentRect: NSRect(origin: .zero, size: Self.panelSize),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.title = "StarDive"
        p.level = .floating
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.isReleasedWhenClosed = false
        p.hidesOnDeactivate = false
        p.animationBehavior = .none
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]

        let host = FirstMouseHostingView(rootView: PermissionGuideView(model: model))
        host.sizingOptions = []
        host.autoresizingMask = [.width, .height]
        host.frame = NSRect(origin: .zero, size: Self.panelSize)
        p.contentView = host
        panel = p
    }

    private func startTracking() {
        trackTimer?.invalidate()
        if let distributedObserver {
            DistributedNotificationCenter.default().removeObserver(distributedObserver)
            self.distributedObserver = nil
        }
        if napActivity == nil {
            napActivity = ProcessInfo.processInfo.beginActivity(
                options: [.userInitiatedAllowingIdleSystemSleep, .latencyCritical],
                reason: "Track System Settings window and live permissions"
            )
        }
        let timer = Timer(timeInterval: 0.18, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.tick()
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        trackTimer = timer

        distributedObserver = DistributedNotificationCenter.default().addObserver(
            forName: Self.accessibilityChangedNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.tick()
                self.accessibilityFollowUp?.cancel()
                let followUp = DispatchWorkItem { [weak self] in
                    Task { @MainActor [weak self] in self?.tick() }
                }
                self.accessibilityFollowUp = followUp
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.2, execute: followUp)
            }
        }
    }

    private func tick() {
        guard let state, let model, var tracker else { return }

        // 1. Live non-prompting permission check synced immediately with Onboarding / Settings.
        let grants = state.currentPermissions()
        state.clearScreenCaptureRefusalIfPreflightCleared(grants)
        if grants != lastGrants {
            lastGrants = grants
            NotificationCenter.default.post(name: PermissionsModel.didChangeNotification, object: nil)
        }
        if grants.screenRecording && !state.screenCaptureRefused { state.finishPermissionRepair(.screenRecording) }
        if grants.accessibility { state.finishPermissionRepair(.accessibility) }
        let transition = model.guide.update(grants: grants, screenCaptureRefused: state.screenCaptureRefused)
        if case .completed(_, let nextMissing) = transition {
            postDropCheckWork?.cancel()
            postDropCheckWork = nil
            if nextMissing == nil {
                state.clearPermissionFlowResume()
                scheduleAutoDismiss(after: 2.2)
            }
        }

        // 2. Track System Settings window position & frontmost visibility.
        let settingsFrame = Self.systemSettingsFrame()
        let action = tracker.poll(
            settingsFrame: settingsFrame,
            settingsActive: Self.isSystemSettingsOrAuthFrontmost(),
            now: Date().timeIntervalSinceReferenceDate,
            isDragging: model.isDraggingApp
        )
        self.tracker = tracker

        switch action {
        case .attach(let frame):
            repositionPanel(relativeTo: frame)
            if panel?.isVisible != true {
                panel?.orderFrontRegardless()
            }
        case .hideTemporarily:
            panel?.orderOut(nil)
        case .wait:
            break
        case .dismiss:
            dismiss()
        }
    }

    private func ensureSettingsVisibleDuringDrag() {
        guard let state, let model else { return }
        guard Self.systemSettingsFrame() == nil else { return }
        openSettingsPane(for: model.guide.active, state: state)
    }

    private func handleDragEnded(droppedOutside: Bool) {
        tick()
        guard droppedOutside else { return }
        postDropCheckWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            Task { @MainActor [weak self] in
                guard let self, let model = self.model else { return }
                self.tick()
                if !model.guide.isActiveGranted {
                    model.guide.noteDropCompleted()
                }
            }
        }
        postDropCheckWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.75, execute: work)
    }

    private func switchToNextPermission(_ kind: PermissionKind) {
        guard let state, let model else { return }
        autoDismissWork?.cancel()
        autoDismissWork = nil
        postDropCheckWork?.cancel()
        postDropCheckWork = nil
        if kind.supportsAppDrag {
            state.rememberPermissionFlowResume(surface: fromSetup ? .onboarding : .settings, kind: kind)
            model.guide.focus(kind)
            tracker = SystemSettingsTracker(startedAt: Date().timeIntervalSinceReferenceDate)
            openSettingsPane(for: kind, state: state)
            return
        }
        // Step 3: Microphone uses the native macOS consent sheet or Privacy > Microphone.
        dismiss()
        if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
            NSApp.activate(ignoringOtherApps: true)
            AVCaptureDevice.requestAccess(for: .audio) { _ in
                DispatchQueue.main.async {
                    NotificationCenter.default.post(name: PermissionsModel.didChangeNotification, object: nil)
                }
            }
        } else {
            PermissionsModel.open(kind.settingsPane)
        }
    }

    private func returnToApp() {
        dismiss()
        NSApp.activate(ignoringOtherApps: true)
    }

    private func openSettingsPane(for kind: PermissionKind, state: AppState) {
        switch kind {
        case .accessibility:
            PermissionsModel.open(kind.settingsPane)
        case .screenRecording:
            state.openScreenRecordingSettings(fromSetup: fromSetup)
        case .microphone:
            PermissionsModel.open(kind.settingsPane)
        }
    }

    private func scheduleAutoDismiss(after seconds: TimeInterval) {
        autoDismissWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            Task { @MainActor [weak self] in
                self?.dismiss()
            }
        }
        autoDismissWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + seconds, execute: work)
    }

    private func repositionPanel(relativeTo settingsFrame: CGRect?) {
        guard let panel else { return }
        let targetScreen: NSScreen? = {
            if let settingsFrame {
                let center = CGPoint(x: settingsFrame.midX, y: settingsFrame.midY)
                if let matched = NSScreen.screens.first(where: { $0.frame.contains(center) }) {
                    return matched
                }
            }
            return NSScreen.main ?? NSScreen.screens.first
        }()
        let visible = targetScreen?.visibleFrame ?? CGRect(x: 0, y: 0, width: 1440, height: 900)
        let target = PermissionGuidePlacement.frame(
            panelSize: Self.panelSize,
            settingsWindowFrame: settingsFrame,
            visibleScreen: visible
        )
        if abs(target.minX - panel.frame.minX) > 1 || abs(target.minY - panel.frame.minY) > 1
            || abs(target.width - panel.frame.width) > 1 || abs(target.height - panel.frame.height) > 1 {
            panel.setFrame(target, display: true)
        }
    }

    /// True while macOS System Settings, its auth prompt, or its Quit & Reopen sheet is frontmost.
    private static func isSystemSettingsOrAuthFrontmost() -> Bool {
        guard let id = NSWorkspace.shared.frontmostApplication?.bundleIdentifier else { return false }
        return id == "com.apple.systempreferences"
            || id == "com.apple.SecurityAgent"
            || id == "com.apple.LocalAuthentication.UIAgent"
            || id == "com.apple.UserNotificationCenter"
            || id == "com.apple.CoreServicesUIAgent"
            || id == "com.apple.TCC.UserNotificationCenter"
    }

    /// Reads macOS System Settings' visible main window bounds (AppKit global coordinates).
    /// Queries only owner PID + layer + bounds (works without Screen Recording permission).
    private static func systemSettingsFrame() -> CGRect? {
        let pids = Set(
            NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.systempreferences")
                .map(\.processIdentifier)
        )
        guard !pids.isEmpty,
              let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }
        let mainHeight = CGDisplayBounds(CGMainDisplayID()).height
        var best: CGRect?
        for entry in list {
            guard let pid = entry[kCGWindowOwnerPID as String] as? pid_t, pids.contains(pid),
                  let layer = entry[kCGWindowLayer as String] as? Int, layer == 0,
                  let dict = entry[kCGWindowBounds as String] as? [String: Any],
                  let rect = CGRect(dictionaryRepresentation: dict as CFDictionary),
                  rect.width >= 320, rect.height >= 260 else { continue }
            if best == nil || rect.width * rect.height > best!.width * best!.height {
                best = rect
            }
        }
        guard let quartz = best else { return nil }
        return PermissionGuidePlacement.appKitRect(fromQuartz: quartz, mainScreenHeight: mainHeight)
    }
}

// MARK: - AppKit NSDraggingSource for Dragging StarDive.app Directly into System Settings

private struct AppBundleDragSource: NSViewRepresentable {
    let fileURL: URL
    let onDragStarted: () -> Void
    let onDragEnded: (Bool) -> Void
    let onDraggingChanged: (Bool) -> Void

    func makeNSView(context: Context) -> DragSourceNSView {
        let view = DragSourceNSView()
        view.fileURL = fileURL
        view.onDragStarted = onDragStarted
        view.onDragEnded = onDragEnded
        view.onDraggingChanged = onDraggingChanged
        return view
    }

    func updateNSView(_ nsView: DragSourceNSView, context: Context) {
        nsView.fileURL = fileURL
        nsView.onDragStarted = onDragStarted
        nsView.onDragEnded = onDragEnded
        nsView.onDraggingChanged = onDraggingChanged
    }

    final class DragSourceNSView: NSView, NSDraggingSource {
        var fileURL: URL = Bundle.main.bundleURL
        var onDragStarted: (() -> Void)?
        var onDragEnded: ((Bool) -> Void)?
        var onDraggingChanged: ((Bool) -> Void)?
        private var mouseDownEvent: NSEvent?
        private var mouseDownPoint: NSPoint = .zero
        private var dragging = false

        override var mouseDownCanMoveWindow: Bool { false }
        override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

        override func resetCursorRects() {
            addCursorRect(bounds, cursor: dragging ? .closedHand : .openHand)
        }

        override func mouseDown(with event: NSEvent) {
            mouseDownEvent = event
            mouseDownPoint = convert(event.locationInWindow, from: nil)
        }

        override func mouseDragged(with event: NSEvent) {
            guard !dragging else { return }
            let current = convert(event.locationInWindow, from: nil)
            guard hypot(current.x - mouseDownPoint.x, current.y - mouseDownPoint.y) >= 3 else { return }

            let item = NSDraggingItem(pasteboardWriter: fileURL as NSURL)
            let icon = NSWorkspace.shared.icon(forFile: fileURL.path)
            icon.size = NSSize(width: 48, height: 48)
            item.setDraggingFrame(NSRect(x: current.x - 24, y: current.y - 24, width: 48, height: 48), contents: icon)

            dragging = true
            onDraggingChanged?(true)
            window?.invalidateCursorRects(for: self)
            beginDraggingSession(with: [item], event: mouseDownEvent ?? event, source: self)
            onDragStarted?()
        }

        override func mouseUp(with event: NSEvent) {
            mouseDownEvent = nil
        }

        func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation {
            .copy
        }

        func draggingSession(_ session: NSDraggingSession, endedAt screenPoint: NSPoint, operation: NSDragOperation) {
            let droppedOutside = window.map { !$0.frame.contains(screenPoint) } ?? true
            dragging = false
            mouseDownEvent = nil
            onDraggingChanged?(false)
            window?.invalidateCursorRects(for: self)
            onDragEnded?(droppedOutside)
        }
    }
}

// MARK: - Curved Upward Drag Arrow

private struct CurvedDragArrow: View {
    var color: Color

    var body: some View {
        Canvas { context, size in
            let w = size.width
            let h = size.height
            var curve = Path()
            curve.move(to: CGPoint(x: w * 0.14, y: h * 0.84))
            curve.addQuadCurve(
                to: CGPoint(x: w * 0.72, y: h * 0.16),
                control: CGPoint(x: w * 0.16, y: h * 0.24)
            )
            context.stroke(
                curve,
                with: .color(color),
                style: StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round, dash: [3.5, 3])
            )

            var head = Path()
            head.move(to: CGPoint(x: w * 0.48, y: h * 0.14))
            head.addLine(to: CGPoint(x: w * 0.75, y: h * 0.15))
            head.addLine(to: CGPoint(x: w * 0.72, y: h * 0.42))
            context.stroke(
                head,
                with: .color(color),
                style: StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round)
            )
        }
        .frame(width: 26, height: 26)
        .accessibilityHidden(true)
    }
}

// MARK: - Slim Single-Row Floating Drag Bar

struct PermissionGuideView: View {
    @ObservedObject var model: PermissionGuideViewModel
    @Environment(\.onboardingStatic) private var isStatic
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @ViewState private var hoverPill = false

    private var guide: PermissionGuideState { model.guide }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: Theme.Radius.window, style: .continuous)
        HStack(spacing: 12) {
            if let done = guide.completedKind {
                completedRow(done)
            } else {
                dragRow
            }
            Spacer(minLength: 0)
            Button(action: model.onClose) {
                Image(systemName: "xmark")
                    .font(.system(size: 11, weight: .semibold))
            }
            .buttonStyle(SeedIconButton(size: 28))
            .accessibilityLabel(tr("关闭拖拽提示", "Close drag guide"))
            .help(tr("关闭", "Close"))
        }
        .padding(.leading, 12)
        .padding(.trailing, 12)
        .frame(width: PermissionGuideController.panelSize.width, height: PermissionGuideController.panelSize.height)
        .background(P.elevated, in: shape)
        .overlay(
            shape.stroke(
                Theme.Accessibility.increaseContrast ? P.ink.opacity(0.45) : P.hairlineStrong,
                lineWidth: Theme.Accessibility.increaseContrast ? 1.2 : 0.75
            ).allowsHitTesting(false)
        )
        .clipShape(shape)
        .font(T.body)
        .foregroundStyle(P.ink)
    }

    private var dragRow: some View {
        let pillShape = RoundedRectangle(cornerRadius: Theme.Radius.tray, style: .continuous)
        let lit = model.isDraggingApp || hoverPill
        return HStack(spacing: 12) {
            ZStack {
                HStack(spacing: 8) {
                    SeedMark(size: 26)
                    Text("StarDive")
                        .font(T.headline)
                        .foregroundStyle(P.ink)
                        .lineLimit(1)
                }
                .padding(.horizontal, 12)
                .frame(height: 40)
                .background(lit ? P.tint : P.surfaceSunken, in: pillShape)
                .overlay(
                    pillShape.stroke(
                        lit ? P.accent : P.accent.opacity(0.42),
                        style: StrokeStyle(lineWidth: lit ? 1.5 : 1.0, dash: [4, 3])
                    )
                )
                .scaleEffect(model.isDraggingApp && !reduceMotion ? 0.96 : hoverPill && !reduceMotion ? 1.02 : 1)
                .animation(Theme.Motion.snappy, value: lit)

                if !isStatic {
                    AppBundleDragSource(
                        fileURL: model.dragBundleURL,
                        onDragStarted: model.onDragStarted,
                        onDragEnded: model.onDragEnded,
                        onDraggingChanged: { model.isDraggingApp = $0 }
                    )
                }
            }
            .fixedSize()
            .onHover { hoverPill = $0 }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(tr("拖拽 StarDive 图标", "Drag StarDive icon"))
            .accessibilityHint(tr("按住并拖到上方系统设置列表中。", "Drag into the System Settings list above."))

            CurvedDragArrow(color: P.accent)

            Text(dragInstructionText)
                .font(T.body.weight(.medium))
                .foregroundStyle(P.ink)
                .lineLimit(1)
                .minimumScaleFactor(0.9)
        }
    }

    private var dragInstructionText: String {
        if model.isDraggingApp {
            return PermissionGuideCopy.draggingInstruction()
        }
        if guide.droppedAwaitingEffect {
            return PermissionGuideCopy.postDropInstruction(for: guide.active)
        }
        return PermissionGuideCopy.instruction()
    }

    private func completedRow(_ done: PermissionKind) -> some View {
        let next = guide.nextMissingPermission
        return HStack(spacing: 10) {
            Image(systemName: "checkmark.circle.fill")
                .font(.system(size: 20, weight: .semibold))
                .foregroundStyle(P.success)
            Text(next == nil
                 ? tr("全部 3 项权限已就绪", "All 3 permissions ready")
                 : tr("「\(done.displayName())」已授权", "\(done.displayName()) allowed"))
                .font(.system(size: 13.5, weight: .semibold))
                .foregroundStyle(P.ink)
                .lineLimit(1)
            if let next {
                Button {
                    model.onOpenNext(next)
                } label: {
                    HStack(spacing: 4) {
                        Text(next == .microphone
                             ? tr("开启「\(next.displayName())」", "Allow \(next.displayName())")
                             : tr("继续开启「\(next.displayName())」", "Next: \(next.displayName())"))
                        Image(systemName: "arrow.right").font(.system(size: 10.5, weight: .semibold))
                    }
                }
                .buttonStyle(SeedPrimaryButton())
            } else {
                Button(tr("返回 StarDive", "Return to StarDive")) {
                    model.onReturnToApp()
                }
                .buttonStyle(SeedSecondaryButton())
            }
        }
        .padding(.leading, 4)
    }
}
