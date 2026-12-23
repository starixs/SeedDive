import AppKit
import AVFoundation
import FreefallClient
import FreefallCore
import SwiftUI

/// Live view model backing the UU-style floating permission guide panel.
@MainActor
final class PermissionGuideViewModel: ObservableObject {
    @Published var guide: PermissionGuideState
    @Published var isDraggingApp = false
    @Published var requestingMic = false
    let dragBundleURL: URL
    let onSelectStep: (PermissionKind) -> Void
    let onOpenActivePane: () -> Void
    let onRequestMicrophone: () -> Void
    let onRevealInFinder: () -> Void
    let onReturnToApp: () -> Void
    let onClose: () -> Void

    init(
        guide: PermissionGuideState,
        dragBundleURL: URL = PermissionGuideBundle.resolveDragURL(bundleURL: Bundle.main.bundleURL),
        onSelectStep: @escaping (PermissionKind) -> Void = { _ in },
        onOpenActivePane: @escaping () -> Void = {},
        onRequestMicrophone: @escaping () -> Void = {},
        onRevealInFinder: @escaping () -> Void = {},
        onReturnToApp: @escaping () -> Void = {},
        onClose: @escaping () -> Void = {}
    ) {
        self.guide = guide
        self.dragBundleURL = dragBundleURL
        self.onSelectStep = onSelectStep
        self.onOpenActivePane = onOpenActivePane
        self.onRequestMicrophone = onRequestMicrophone
        self.onRevealInFinder = onRevealInFinder
        self.onReturnToApp = onReturnToApp
        self.onClose = onClose
    }
}

/// Non-activating floating panel that hovers beneath macOS System Settings
/// while the user drags StarDive into Accessibility / Screen Recording lists.
private final class PermissionGuideWindow: NSPanel {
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

/// Manages one reusable floating permission guide window anchored beneath
/// macOS System Settings, polling live grants without prompting.
@MainActor
final class PermissionGuideController {
    static let panelSize = CGSize(width: 576, height: 274)

    private weak var state: AppState?
    private var panel: PermissionGuideWindow?
    private var model: PermissionGuideViewModel?
    private var pollTimer: Timer?
    private var moveObserver: NSObjectProtocol?
    private var activeObserver: NSObjectProtocol?
    private var userMovedPanel = false
    private var repositioningProgrammatically = false
    private var fromSetup = false

    init(state: AppState) {
        self.state = state
    }

    var isVisible: Bool { panel?.isVisible == true }

    func present(focus: PermissionKind?, fromSetup: Bool) {
        guard let state else { return }
        self.fromSetup = fromSetup
        let grants = state.currentPermissions()
        let nextState = PermissionGuideState(focus: focus, grants: grants, screenCaptureRefused: state.screenCaptureRefused)

        if let model {
            model.guide = nextState
        } else {
            let vm = PermissionGuideViewModel(
                guide: nextState,
                onSelectStep: { [weak self] kind in self?.selectStep(kind, openPane: true) },
                onOpenActivePane: { [weak self] in self?.openCurrentStepSettings() },
                onRequestMicrophone: { [weak self] in self?.requestMicrophone() },
                onRevealInFinder: { PermissionActions.revealAppInFinder() },
                onReturnToApp: { [weak self] in self?.returnToApp() },
                onClose: { [weak self] in self?.dismiss() }
            )
            self.model = vm
        }

        ensurePanel()
        userMovedPanel = false
        repositionPanel()
        panel?.orderFrontRegardless()
        startPolling()

        // System Settings often finishes opening/laying out 300-900 ms after NSWorkspace.open.
        for delay in [0.45, 1.0] {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                guard let self, self.isVisible, !self.userMovedPanel else { return }
                self.repositionPanel()
            }
        }
    }

    func dismiss() {
        pollTimer?.invalidate()
        pollTimer = nil
        if let activeObserver {
            NotificationCenter.default.removeObserver(activeObserver)
            self.activeObserver = nil
        }
        panel?.orderOut(nil)
    }

    private func ensurePanel() {
        guard panel == nil, let model else { return }
        let p = PermissionGuideWindow(
            contentRect: NSRect(origin: .zero, size: Self.panelSize),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.title = tr("StarDive 权限授权引导", "StarDive Permission Guide")
        p.level = .floating
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.isReleasedWhenClosed = false
        p.hidesOnDeactivate = false
        p.animationBehavior = .utilityWindow
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]

        let host = FirstMouseHostingView(rootView: PermissionGuideView(model: model))
        host.sizingOptions = []
        host.autoresizingMask = [.width, .height]
        host.frame = NSRect(origin: .zero, size: Self.panelSize)
        p.contentView = host

        moveObserver = NotificationCenter.default.addObserver(
            forName: NSWindow.didMoveNotification,
            object: p,
            queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, !self.repositioningProgrammatically else { return }
                self.userMovedPanel = true
            }
        }
        panel = p
    }

    private func startPolling() {
        pollTimer?.invalidate()
        pollTimer = Timer.scheduledTimer(withTimeInterval: 0.6, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.refresh()
            }
        }
        if activeObserver == nil {
            activeObserver = NotificationCenter.default.addObserver(
                forName: NSApplication.didBecomeActiveNotification,
                object: NSApp,
                queue: .main
            ) { [weak self] _ in
                Task { @MainActor [weak self] in
                    guard let self, self.isVisible else { return }
                    self.refresh()
                    if self.model?.guide.allGranted == true {
                        self.dismiss()
                    }
                }
            }
        }
    }

    private func refresh() {
        guard let state, let model else { return }
        let grants = state.currentPermissions()
        if grants.screenRecording && !state.screenCaptureRefused { state.finishPermissionRepair(.screenRecording) }
        if grants.accessibility { state.finishPermissionRepair(.accessibility) }
        _ = model.guide.update(grants: grants, screenCaptureRefused: state.screenCaptureRefused)
        if !userMovedPanel {
            repositionPanel()
        }
    }

    private func selectStep(_ kind: PermissionKind, openPane: Bool) {
        guard let model else { return }
        model.guide.focus(kind)
        guard openPane else { return }
        openSettings(for: kind)
    }

    private func openCurrentStepSettings() {
        guard let model else { return }
        openSettings(for: model.guide.active)
    }

    private func openSettings(for kind: PermissionKind) {
        guard let state else { return }
        switch kind {
        case .accessibility:
            PermissionsModel.open(kind.settingsPane)
        case .screenRecording:
            state.openScreenRecordingSettings(fromSetup: fromSetup)
        case .microphone:
            if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
                requestMicrophone()
            } else {
                PermissionsModel.open(kind.settingsPane)
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.45) { [weak self] in
            guard let self, self.isVisible, !self.userMovedPanel else { return }
            self.repositionPanel()
        }
    }

    private func requestMicrophone() {
        guard let model, !model.requestingMic else { return }
        let status = AVCaptureDevice.authorizationStatus(for: .audio)
        guard status == .notDetermined else {
            PermissionsModel.open(PermissionKind.microphone.settingsPane)
            return
        }
        model.requestingMic = true
        AVCaptureDevice.requestAccess(for: .audio) { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.model?.requestingMic = false
                self?.refresh()
            }
        }
    }

    private func returnToApp() {
        dismiss()
        NSApp.activate(ignoringOtherApps: true)
    }

    private func repositionPanel() {
        guard let panel else { return }
        let settingsFrame = Self.systemSettingsFrame()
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
            repositioningProgrammatically = true
            panel.setFrame(target, display: true)
            repositioningProgrammatically = false
        }
    }

    /// Reads the visible macOS System Settings window bounds in AppKit screen coordinates.
    /// Uses only owner PID + bounds (works without Screen Recording permission).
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

    deinit {
        if let moveObserver { NotificationCenter.default.removeObserver(moveObserver) }
        if let activeObserver { NotificationCenter.default.removeObserver(activeObserver) }
    }
}

// MARK: - Window Drag Handle (Header Background)

private struct WindowMoveHandle: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView { WindowMoveNSView() }
    func updateNSView(_ nsView: NSView, context: Context) {}

    private final class WindowMoveNSView: NSView {
        override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
        override func mouseDown(with event: NSEvent) {
            window?.performDrag(with: event)
        }
    }
}

// MARK: - AppKit NSDraggingSource for Dragging StarDive.app into System Settings

private struct AppBundleDragSource: NSViewRepresentable {
    let fileURL: URL
    let onDraggingChanged: (Bool) -> Void

    func makeNSView(context: Context) -> DragSourceNSView {
        let view = DragSourceNSView()
        view.fileURL = fileURL
        view.onDraggingChanged = onDraggingChanged
        return view
    }

    func updateNSView(_ nsView: DragSourceNSView, context: Context) {
        nsView.fileURL = fileURL
        nsView.onDraggingChanged = onDraggingChanged
    }

    final class DragSourceNSView: NSView, NSDraggingSource {
        var fileURL: URL = Bundle.main.bundleURL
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
            let dx = current.x - mouseDownPoint.x
            let dy = current.y - mouseDownPoint.y
            guard hypot(dx, dy) >= 3 else { return }

            let item = NSDraggingItem(pasteboardWriter: fileURL as NSURL)
            let icon = NSWorkspace.shared.icon(forFile: fileURL.path)
            icon.size = NSSize(width: 56, height: 56)
            let origin = NSPoint(x: current.x - 28, y: current.y - 28)
            item.setDraggingFrame(NSRect(origin: origin, size: NSSize(width: 56, height: 56)), contents: icon)

            dragging = true
            onDraggingChanged?(true)
            window?.invalidateCursorRects(for: self)
            beginDraggingSession(with: [item], event: mouseDownEvent ?? event, source: self)
        }

        override func mouseUp(with event: NSEvent) {
            mouseDownEvent = nil
        }

        func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation {
            .copy
        }

        func draggingSession(_ session: NSDraggingSession, endedAt screenPoint: NSPoint, operation: NSDragOperation) {
            dragging = false
            mouseDownEvent = nil
            onDraggingChanged?(false)
            window?.invalidateCursorRects(for: self)
        }
    }
}

// MARK: - SwiftUI View

struct PermissionGuideView: View {
    @ObservedObject var model: PermissionGuideViewModel
    @Environment(\.onboardingStatic) private var isStatic
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @ViewState private var hoverDragTile = false

    private var guide: PermissionGuideState { model.guide }
    private var copy: PermissionGuideCopy {
        PermissionGuideCopy.make(for: guide.active, microphone: guide.grants.microphone)
    }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: Theme.Radius.window, style: .continuous)
        VStack(spacing: 0) {
            headerBar
            Rectangle().fill(P.hairline).frame(height: 1)
            mainStage
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            Rectangle().fill(P.hairline).frame(height: 1)
            footerBar
        }
        .frame(width: PermissionGuideController.panelSize.width, height: PermissionGuideController.panelSize.height)
        .background(P.surface, in: shape)
        .overlay(shape.stroke(Theme.Accessibility.increaseContrast ? P.ink.opacity(0.45) : P.hairlineStrong,
                              lineWidth: Theme.Accessibility.increaseContrast ? 1.2 : 0.85).allowsHitTesting(false))
        .clipShape(shape)
        .font(T.body)
        .foregroundStyle(P.ink)
    }

    private var headerBar: some View {
        ZStack {
            if !isStatic {
                WindowMoveHandle()
            }
            HStack(spacing: 10) {
                HStack(spacing: 7) {
                    SeedMark(size: 18)
                    Text(tr("权限引导", "Permission Guide"))
                        .font(T.headline)
                        .foregroundStyle(P.ink)
                    Text("\(guide.grantedCount)/3")
                        .font(T.monoStrong)
                        .foregroundStyle(guide.allGranted ? P.success : P.accent)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background((guide.allGranted ? P.positive : P.tint), in: Capsule())
                }

                Spacer(minLength: 6)

                HStack(spacing: 5) {
                    ForEach(Array(PermissionKind.guideOrder.enumerated()), id: \.element) { index, kind in
                        stepPill(index: index + 1, kind: kind)
                    }
                }

                Button(action: model.onClose) {
                    Image(systemName: "xmark")
                        .font(.system(size: 11, weight: .semibold))
                }
                .buttonStyle(SeedIconButton(size: 24))
                .accessibilityLabel(tr("关闭权限引导", "Close permission guide"))
                .help(tr("关闭引导浮窗", "Close guide"))
            }
            .padding(.horizontal, 14)
        }
        .frame(height: 44)
        .background(P.surfaceSunken)
    }

    private func stepPill(index: Int, kind: PermissionKind) -> some View {
        let granted = kind.isGranted(in: guide.grants, screenCaptureRefused: guide.screenCaptureRefused)
        let active = !guide.allGranted && guide.active == kind
        let shortName: String = {
            switch kind {
            case .accessibility: return kind.displayName()
            case .screenRecording: return tr("屏幕录制", "Screen")
            case .microphone: return tr("麦克风", "Mic")
            }
        }()
        return Button {
            model.onSelectStep(kind)
        } label: {
            HStack(spacing: 4) {
                if granted {
                    Image(systemName: "checkmark")
                        .font(.system(size: 9.5, weight: .bold))
                } else {
                    Text("\(index)")
                        .font(.system(size: 10, weight: .bold, design: .rounded))
                }
                Text(shortName)
                    .font(.system(size: 11.5, weight: active ? .semibold : .medium))
                    .lineLimit(1)
            }
            .padding(.horizontal, 8)
            .frame(height: 24)
            .foregroundStyle(granted ? P.success : active ? P.accent : P.ink2)
            .background(granted ? P.positive : active ? P.tint : P.surface, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 7, style: .continuous)
                .stroke(active ? P.accent : P.hairline, lineWidth: active ? 1.1 : 0.7))
        }
        .buttonStyle(.plain)
        .accessibilityLabel(tr("第 \(index) 步：\(kind.displayName())", "Step \(index): \(kind.displayName())"))
        .accessibilityValue(granted ? tr("已授权", "Allowed") : active ? tr("当前步骤", "Current step") : tr("待授权", "Pending"))
    }

    @ViewBuilder private var mainStage: some View {
        if guide.allGranted {
            allGrantedStage
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .center)
        } else {
            HStack(alignment: .center, spacing: 16) {
                if guide.active.supportsAppDrag {
                    draggableAppCard
                } else {
                    microphoneVisualCard
                }
                stepsColumn
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        }
    }

    private var allGrantedStage: some View {
        HStack(spacing: 16) {
            ZStack {
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .fill(P.positive)
                    .frame(width: 72, height: 72)
                Image(systemName: "checkmark.seal.fill")
                    .font(.system(size: 34, weight: .medium))
                    .foregroundStyle(P.success)
            }
            VStack(alignment: .leading, spacing: 6) {
                Text(tr("全部 3 项系统权限已就绪", "All 3 macOS permissions are ready"))
                    .font(T.title)
                    .foregroundStyle(P.ink)
                Text(tr("StarDive 现在可以查看共享画面、操作控件并接收语音指令。你可以回到 StarDive 继续使用。",
                        "StarDive can now see your shared screen, act on controls, and hear voice commands."))
                    .font(T.callout)
                    .foregroundStyle(P.ink2)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 8)
            Button(tr("返回 StarDive", "Return to StarDive"), action: model.onReturnToApp)
                .buttonStyle(SeedPrimaryButton())
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 24)
    }

    private var draggableAppCard: some View {
        let shape = RoundedRectangle(cornerRadius: 12, style: .continuous)
        let activeBorder = model.isDraggingApp || hoverDragTile
        return ZStack {
            VStack(spacing: 8) {
                HStack(spacing: 4) {
                    Image(systemName: "arrow.up")
                        .font(.system(size: 10, weight: .bold))
                    Text(model.isDraggingApp
                         ? tr("拖到上方列表松手", "Drop onto the list above")
                         : (copy.dragBadge ?? tr("按住拖进上方列表", "Drag into list above")))
                        .font(.system(size: 11, weight: .semibold))
                        .lineLimit(1)
                }
                .foregroundStyle(P.accent)
                .padding(.horizontal, 8)
                .padding(.vertical, 3)
                .background(P.tint, in: Capsule())

                ZStack {
                    RoundedRectangle(cornerRadius: 12, style: .continuous)
                        .fill(P.surface)
                        .frame(width: 56, height: 56)
                        .shadow(color: P.shadow, radius: 4, y: 2)
                        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(P.hairline, lineWidth: 0.8))
                    SeedMark(size: 36)
                }
                .scaleEffect(model.isDraggingApp && !reduceMotion ? 0.94 : hoverDragTile && !reduceMotion ? 1.03 : 1)
                .animation(Theme.Motion.snappy, value: activeBorder)

                VStack(spacing: 2) {
                    Text(verbatim: model.dragBundleURL.lastPathComponent)
                        .font(T.headline)
                        .foregroundStyle(P.ink)
                        .lineLimit(1)
                    Text(tr("按住我向上拖", "Grab & drag up"))
                        .font(T.caption)
                        .foregroundStyle(P.ink2)
                }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 12)
            .frame(width: 158, height: 156)
            .background(activeBorder ? P.tint.opacity(0.65) : P.surfaceSunken, in: shape)
            .overlay(
                shape.stroke(
                    activeBorder ? P.accent : P.accent.opacity(0.55),
                    style: StrokeStyle(lineWidth: activeBorder ? 1.6 : 1.2, dash: [5, 4])
                )
            )

            if !isStatic {
                AppBundleDragSource(fileURL: model.dragBundleURL) { dragging in
                    model.isDraggingApp = dragging
                }
            }
        }
        .frame(width: 158, height: 156)
        .onHover { hoverDragTile = $0 }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(tr("可拖拽的 StarDive 应用图标", "Draggable StarDive app icon"))
        .accessibilityHint(tr("按住并拖到上方系统设置隐私列表中以添加 StarDive。", "Drag into the macOS System Settings privacy list above to add StarDive."))
    }

    private var microphoneVisualCard: some View {
        let shape = RoundedRectangle(cornerRadius: 12, style: .continuous)
        return VStack(spacing: 10) {
            ZStack {
                Circle()
                    .fill(P.tint)
                    .frame(width: 56, height: 56)
                Image(systemName: "mic.fill")
                    .font(.system(size: 24, weight: .semibold))
                    .foregroundStyle(P.accent)
            }
            Text(tr("麦克风权限", "Microphone"))
                .font(T.headline)
                .foregroundStyle(P.ink)
            if guide.grants.microphone == .notAsked {
                Button(model.requestingMic ? tr("请求中…", "Requesting…") : tr("允许麦克风", "Allow Mic"),
                       action: model.onRequestMicrophone)
                    .buttonStyle(SeedPrimaryButton())
                    .disabled(model.requestingMic)
            } else {
                Text(tr("在上方列表打开开关", "Toggle on in list above"))
                    .font(T.caption)
                    .foregroundStyle(P.ink2)
            }
        }
        .padding(12)
        .frame(width: 158, height: 156)
        .background(P.surfaceSunken, in: shape)
        .overlay(shape.stroke(P.hairline, lineWidth: 0.8))
    }

    private var stepsColumn: some View {
        VStack(alignment: .leading, spacing: 9) {
            if let done = guide.lastCompleted, done != guide.active {
                HStack(spacing: 6) {
                    Image(systemName: "checkmark.circle.fill")
                        .font(.system(size: 11, weight: .semibold))
                    Text(tr("「\(done.displayName())」已开启，继续下一步：", "\(done.displayName()) allowed — next step:"))
                        .font(T.caption)
                }
                .foregroundStyle(P.success)
            }

            Text(copy.headline)
                .font(T.title)
                .foregroundStyle(P.ink)
                .fixedSize(horizontal: false, vertical: true)

            VStack(alignment: .leading, spacing: 7) {
                ForEach(Array(copy.steps.enumerated()), id: \.offset) { index, text in
                    HStack(alignment: .top, spacing: 8) {
                        Text("\(index + 1)")
                            .font(.system(size: 10.5, weight: .bold, design: .rounded))
                            .foregroundStyle(P.accent)
                            .frame(width: 18, height: 18)
                            .background(P.tint, in: Circle())
                            .padding(.top, 1)
                        Text(text)
                            .font(T.callout)
                            .foregroundStyle(P.ink2)
                            .lineSpacing(2)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var footerBar: some View {
        HStack(spacing: 10) {
            HStack(spacing: 6) {
                Circle()
                    .fill(guide.allGranted || guide.isActiveGranted ? P.success : P.hold)
                    .frame(width: 7, height: 7)
                Text(footerStatusText)
                    .font(T.caption)
                    .foregroundStyle(P.ink2)
                    .lineLimit(1)
            }
            Spacer(minLength: 6)
            if !guide.allGranted {
                if guide.active.supportsAppDrag {
                    Button(tr("访达中显示", "Reveal in Finder"), action: model.onRevealInFinder)
                        .buttonStyle(SeedActionLink())
                }
                Button(tr("打开「\(guide.active.displayName())」设置", "Open \(guide.active.displayName())"),
                       action: model.onOpenActivePane)
                    .buttonStyle(SeedSecondaryButton())
            } else {
                Button(tr("关闭", "Close"), action: model.onClose)
                    .buttonStyle(SeedSecondaryButton())
            }
        }
        .padding(.horizontal, 14)
        .frame(height: 44)
        .background(P.surfaceSunken)
    }

    private var footerStatusText: String {
        if guide.allGranted {
            return tr("已检测到全部权限生效", "All permissions confirmed")
        }
        if guide.isActiveGranted {
            return tr("「\(guide.active.displayName())」已生效", "\(guide.active.displayName()) is active")
        }
        return tr("正在实时监听授权状态，开启后自动切换下一步", "Listening for permission change — advances automatically")
    }
}
