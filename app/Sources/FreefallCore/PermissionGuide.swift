import CoreGraphics
import Foundation

public extension PermissionKind {
    /// Fixed three-step permission sequence in onboarding and settings.
    static let guideOrder: [PermissionKind] = [.accessibility, .screenRecording, .microphone]

    /// Permissions whose macOS System Settings list natively accepts dragging `StarDive.app`.
    static let dragGuideOrder: [PermissionKind] = [.accessibility, .screenRecording]

    /// True when macOS System Settings accepts dragging `StarDive.app` directly onto the list.
    var supportsAppDrag: Bool {
        switch self {
        case .accessibility, .screenRecording: return true
        case .microphone: return false
        }
    }

    /// Whether this permission is effectively granted right now.
    func isGranted(in grants: InputReadiness.Permissions, screenCaptureRefused: Bool = false) -> Bool {
        switch self {
        case .accessibility: return grants.accessibility
        case .screenRecording: return grants.screenRecording && !screenCaptureRefused
        case .microphone: return grants.microphone == .allowed
        }
    }
}

/// Persisted across macOS "Quit & Reopen" (e.g. after granting Screen Recording) so
/// StarDive automatically reopens the exact permissions surface and keeps the 3-step flow intact.
public struct PermissionFlowResume: Equatable, Sendable {
    public enum Surface: String, Equatable, Sendable {
        case onboarding
        case settings
    }

    public static let storageKey = "permissionFlowResume"
    public static let maxAgeSeconds: TimeInterval = 600

    public let surface: Surface
    public let pendingKind: PermissionKind
    public let savedAt: TimeInterval

    public init(surface: Surface, pendingKind: PermissionKind, savedAt: TimeInterval) {
        self.surface = surface
        self.pendingKind = pendingKind
        self.savedAt = savedAt
    }

    public func encoded() -> [String: Any] {
        [
            "surface": surface.rawValue,
            "kind": pendingKind.rawValue,
            "savedAt": savedAt,
        ]
    }

    public static func decode(from dictionary: [String: Any]?, now: TimeInterval) -> PermissionFlowResume? {
        guard let dictionary,
              let rawSurface = dictionary["surface"] as? String,
              let surface = Surface(rawValue: rawSurface),
              let rawKind = dictionary["kind"] as? String,
              let kind = PermissionKind(rawValue: rawKind),
              let savedAt = dictionary["savedAt"] as? Double else {
            return nil
        }
        let age = now - savedAt
        guard age >= -5, age <= maxAgeSeconds else { return nil }
        return PermissionFlowResume(surface: surface, pendingKind: kind, savedAt: savedAt)
    }

    /// Next missing permission in the 3-step sequence after relaunch, if any.
    public func nextMissing(in grants: InputReadiness.Permissions, screenCaptureRefused: Bool = false) -> PermissionKind? {
        PermissionKind.guideOrder.first { !$0.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused) }
    }

    /// True when StarDive relaunched from System Settings ("Quit & Reopen") and the
    /// permission the user was trying to grant is still inactive — the signature
    /// symptom of a stale TCC entry left behind by a replaced older install.
    public func stillMissingAfterRelaunch(in grants: InputReadiness.Permissions,
                                          screenCaptureRefused: Bool = false) -> Bool {
        !pendingKind.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused)
    }
}

/// Pure state for the slim UU-style floating drag bar attached below macOS System Settings.
public struct PermissionGuideState: Equatable, Sendable {
    public enum Transition: Equatable, Sendable {
        case unchanged
        case completed(PermissionKind, nextMissing: PermissionKind?)
    }

    public private(set) var active: PermissionKind
    public private(set) var grants: InputReadiness.Permissions
    public private(set) var screenCaptureRefused: Bool
    public private(set) var completedKind: PermissionKind?
    /// True once the user finished a drag gesture onto System Settings for the active step
    /// and macOS has not yet flipped the live trust check.
    public var droppedAwaitingEffect = false

    public init(focus: PermissionKind? = nil,
                grants: InputReadiness.Permissions,
                screenCaptureRefused: Bool = false) {
        self.grants = grants
        self.screenCaptureRefused = screenCaptureRefused
        self.completedKind = nil
        if let focus, focus.supportsAppDrag {
            self.active = focus
        } else {
            self.active = PermissionKind.dragGuideOrder.first { !$0.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused) }
                ?? .accessibility
        }
    }

    public var isActiveGranted: Bool {
        active.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused)
    }

    /// Next ungranted step across all 3 permissions (Accessibility -> Screen Recording -> Microphone).
    public var nextMissingPermission: PermissionKind? {
        PermissionKind.guideOrder.first {
            $0 != active && !$0.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused)
        }
    }

    public mutating func focus(_ kind: PermissionKind) {
        guard kind.supportsAppDrag else { return }
        active = kind
        completedKind = nil
        droppedAwaitingEffect = false
    }

    public mutating func noteDropCompleted() {
        if !isActiveGranted {
            droppedAwaitingEffect = true
        }
    }

    @discardableResult
    public mutating func update(grants nextGrants: InputReadiness.Permissions,
                                screenCaptureRefused nextRefused: Bool = false) -> Transition {
        let wasGranted = active.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused)
        grants = nextGrants
        screenCaptureRefused = nextRefused
        let nowGranted = active.isGranted(in: nextGrants, screenCaptureRefused: nextRefused)
        guard !wasGranted && nowGranted else { return .unchanged }
        completedKind = active
        droppedAwaitingEffect = false
        return .completed(active, nextMissing: nextMissingPermission)
    }
}

/// Pure visibility lifecycle for tracking macOS System Settings so the floating bar
/// appears only alongside System Settings, hides when the user switches to another app,
/// and disappears automatically when System Settings closes.
public struct SystemSettingsTracker: Equatable, Sendable {
    public enum Action: Equatable, Sendable {
        case wait
        case attach(CGRect)
        case hideTemporarily
        case dismiss
    }

    public private(set) var hasSeenSettings = false
    public let startedAt: TimeInterval
    public let launchGraceSeconds: TimeInterval

    public init(startedAt: TimeInterval, launchGraceSeconds: TimeInterval = 3.5) {
        self.startedAt = startedAt
        self.launchGraceSeconds = launchGraceSeconds
    }

    public mutating func poll(
        settingsFrame: CGRect?,
        settingsActive: Bool,
        now: TimeInterval,
        isDragging: Bool
    ) -> Action {
        if let frame = settingsFrame, !frame.isEmpty {
            hasSeenSettings = true
            if isDragging || settingsActive {
                return .attach(frame)
            }
            return .hideTemporarily
        }
        if isDragging {
            return .wait
        }
        if hasSeenSettings {
            return .dismiss
        }
        return (now - startedAt) >= launchGraceSeconds ? .dismiss : .wait
    }
}

/// Concise single-line guidance copy for the slim floating drag bar.
public enum PermissionGuideCopy {
    public static func instruction(appName: String = "StarDive", chinese: Bool = SeedLanguage.chinese) -> String {
        chinese
            ? "将「\(appName)」拖到上面的列表中以完成授权"
            : "Drag “\(appName)” into the list above to grant access"
    }

    public static func draggingInstruction(chinese: Bool = SeedLanguage.chinese) -> String {
        chinese
            ? "松手放入上方列表，并打开右侧开关"
            : "Drop onto the list above, then turn its switch on"
    }

    public static func postDropInstruction(for kind: PermissionKind, chinese: Bool = SeedLanguage.chinese) -> String {
        switch kind {
        case .screenRecording:
            return chinese
                ? "若已有旧项先点「−」移除再拖；开启后点「退出并重新打开」"
                : "Remove old entry with − first if present, then Quit & Reopen"
        case .accessibility:
            return chinese
                ? "请打开右侧开关；若已有旧项，先点「−」移除再拖"
                : "Turn on switch; if an old entry stays off, remove − first"
        case .microphone:
            return instruction(chinese: chinese)
        }
    }
}

/// Pure geometry helpers for docking the slim floating bar directly beneath macOS System Settings.
public enum PermissionGuidePlacement {
    public static func appKitRect(fromQuartz quartzRect: CGRect, mainScreenHeight: CGFloat) -> CGRect {
        CGRect(
            x: quartzRect.minX,
            y: mainScreenHeight - quartzRect.maxY,
            width: quartzRect.width,
            height: quartzRect.height
        )
    }

    /// Places the bar centered directly below `settingsWindowFrame` (clamped inside `visibleScreen`).
    public static func frame(
        panelSize: CGSize,
        settingsWindowFrame: CGRect?,
        visibleScreen: CGRect,
        gap: CGFloat = 10,
        margin: CGFloat = 14
    ) -> CGRect {
        let width = min(panelSize.width, max(320, visibleScreen.width - margin * 2))
        let height = min(panelSize.height, max(56, visibleScreen.height - margin * 2))

        let desiredX: CGFloat
        let desiredY: CGFloat
        if let settings = settingsWindowFrame, !settings.isEmpty {
            desiredX = settings.midX - width / 2
            desiredY = settings.minY - gap - height
        } else {
            desiredX = visibleScreen.midX - width / 2
            desiredY = visibleScreen.minY + max(margin, 44)
        }

        let minX = visibleScreen.minX + margin
        let maxX = max(minX, visibleScreen.maxX - margin - width)
        let minY = visibleScreen.minY + margin
        let maxY = max(minY, visibleScreen.maxY - margin - height)

        let clampedX = min(max(desiredX, minX), maxX).rounded()
        let clampedY = min(max(desiredY, minY), maxY).rounded()
        return CGRect(x: clampedX, y: clampedY, width: width.rounded(), height: height.rounded())
    }
}

/// Resolves the `.app` URL dragged from the floating bar into System Settings.
public enum PermissionGuideBundle {
    public static func resolveDragURL(
        bundleURL: URL,
        fallbackAppPath: String = "/Applications/StarDive.app",
        exists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }
    ) -> URL {
        if bundleURL.pathExtension.lowercased() == "app" {
            return bundleURL
        }
        if exists(fallbackAppPath) {
            return URL(fileURLWithPath: fallbackAppPath)
        }
        return bundleURL
    }
}
