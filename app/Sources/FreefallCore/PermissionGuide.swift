import CoreGraphics
import Foundation

public extension PermissionKind {
    /// Fixed three-step permission sequence shown in onboarding and the floating guide.
    static let guideOrder: [PermissionKind] = [.accessibility, .screenRecording, .microphone]

    /// True when macOS System Settings lets the user drag `StarDive.app` directly
    /// onto the pane's app list (Accessibility and Screen Recording).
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

    /// The exact pane title macOS System Settings displays for this permission.
    func systemPaneTitle(_ version: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion,
                         chinese: Bool = SeedLanguage.chinese) -> String {
        switch self {
        case .accessibility:
            return ControlPermission.displayName(version, chinese: chinese)
        case .screenRecording:
            return chinese ? "录屏与系统录音" : "Screen & System Audio Recording"
        case .microphone:
            return chinese ? "麦克风" : "Microphone"
        }
    }
}

/// Pure state machine for the UU-style floating permission guide.
/// Tracks the active permission step, live grants, and step transitions without UI dependencies.
public struct PermissionGuideState: Equatable, Sendable {
    public enum Transition: Equatable, Sendable {
        case unchanged
        case advanced(completed: PermissionKind, next: PermissionKind)
        case allComplete(completed: PermissionKind)
    }

    public private(set) var active: PermissionKind
    public private(set) var grants: InputReadiness.Permissions
    public private(set) var screenCaptureRefused: Bool
    public private(set) var lastCompleted: PermissionKind?

    public init(focus: PermissionKind? = nil,
                grants: InputReadiness.Permissions,
                screenCaptureRefused: Bool = false) {
        self.grants = grants
        self.screenCaptureRefused = screenCaptureRefused
        self.lastCompleted = nil
        if let focus {
            self.active = focus
        } else {
            self.active = PermissionKind.guideOrder.first { !$0.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused) }
                ?? .accessibility
        }
    }

    public var grantedCount: Int {
        PermissionKind.guideOrder.filter { $0.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused) }.count
    }

    public var allGranted: Bool { grantedCount == PermissionKind.guideOrder.count }

    public var nextMissing: PermissionKind? {
        PermissionKind.guideOrder.first { !$0.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused) }
    }

    public var isActiveGranted: Bool {
        active.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused)
    }

    /// Switches the guide to a specific permission step (e.g. from a row button or step tab).
    public mutating func focus(_ kind: PermissionKind) {
        active = kind
        if !kind.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused) {
            lastCompleted = nil
        }
    }

    /// Applies fresh non-prompting permission readings from macOS and advances
    /// automatically when the active step becomes granted.
    @discardableResult
    public mutating func update(grants nextGrants: InputReadiness.Permissions,
                                screenCaptureRefused nextRefused: Bool = false) -> Transition {
        let wasActiveGranted = active.isGranted(in: grants, screenCaptureRefused: screenCaptureRefused)
        grants = nextGrants
        screenCaptureRefused = nextRefused
        let nowActiveGranted = active.isGranted(in: nextGrants, screenCaptureRefused: nextRefused)

        guard !wasActiveGranted && nowActiveGranted else {
            return .unchanged
        }
        let completed = active
        lastCompleted = completed
        if let remaining = nextMissing {
            active = remaining
            return .advanced(completed: completed, next: remaining)
        }
        return .allComplete(completed: completed)
    }
}

/// Concise, action-first guidance copy for each permission step in the floating guide.
public struct PermissionGuideCopy: Equatable, Sendable {
    public let headline: String
    public let steps: [String]
    public let dragBadge: String?

    public static func make(
        for kind: PermissionKind,
        microphone: InputReadiness.Microphone,
        version: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion,
        chinese: Bool = SeedLanguage.chinese
    ) -> PermissionGuideCopy {
        let pane = kind.systemPaneTitle(version, chinese: chinese)
        switch kind {
        case .accessibility:
            return PermissionGuideCopy(
                headline: chinese
                    ? "拖入左侧 StarDive 图标到「\(pane)」列表"
                    : "Drag StarDive into the \(pane) list above",
                steps: chinese ? [
                    "按住左侧 StarDive 图标，直接拖到上方「\(pane)」列表中松手",
                    "打开 StarDive 右侧开关（如需验证，输入密码或触控 ID）",
                    "已有旧条目但未生效？选中旧项点「−」移除后再拖入",
                ] : [
                    "Drag the StarDive icon on the left into the \(pane) list above",
                    "Turn on the switch next to StarDive (authenticate if prompted)",
                    "Already listed but not active? Remove the old entry with − and drag again",
                ],
                dragBadge: chinese ? "按住拖进上方列表" : "Drag into list above"
            )
        case .screenRecording:
            return PermissionGuideCopy(
                headline: chinese
                    ? "拖入左侧 StarDive 图标到「\(pane)」"
                    : "Drag StarDive into \(pane) above",
                steps: chinese ? [
                    "按住左侧 StarDive 图标，拖进上方「\(pane)」列表",
                    "打开 StarDive 右侧开关，授权后即可查看共享画面",
                    "若提示「退出并重新打开」，点确认，重启后自动回到引导",
                ] : [
                    "Drag the StarDive icon on the left into \(pane) above",
                    "Turn on the switch next to StarDive so it can see the shared view",
                    "If macOS offers Quit & Reopen, click it — setup resumes right here",
                ],
                dragBadge: chinese ? "按住拖进上方列表" : "Drag into list above"
            )
        case .microphone:
            if microphone == .notAsked {
                return PermissionGuideCopy(
                    headline: chinese ? "点击左侧按钮允许麦克风访问" : "Click Allow Mic on the left",
                    steps: chinese ? [
                        "点击左侧「允许麦克风」，系统会弹出权限确认框",
                        "在系统弹窗中点「允许」，即可按住说话与连续语音",
                    ] : [
                        "Click Allow Mic on the left to show the macOS permission prompt",
                        "Choose Allow so push-to-talk and hands-free voice work",
                    ],
                    dragBadge: nil
                )
            }
            return PermissionGuideCopy(
                headline: chinese ? "在「\(pane)」列表中打开 StarDive 开关" : "Turn on StarDive in \(pane) above",
                steps: chinese ? [
                    "在上方「\(pane)」列表中找到 StarDive",
                    "打开右侧开关，完成后即可使用语音输入",
                ] : [
                    "Locate StarDive in the \(pane) list above",
                    "Toggle its switch on to enable voice commands",
                ],
                dragBadge: nil
            )
        }
    }
}

/// Pure geometry helpers for positioning the floating permission guide directly
/// beneath macOS System Settings without ever clipping off-screen.
public enum PermissionGuidePlacement {
    /// Converts a Quartz window frame (top-left origin on primary display) into
    /// AppKit global screen coordinates (bottom-left origin on primary display).
    public static func appKitRect(fromQuartz quartzRect: CGRect, mainScreenHeight: CGFloat) -> CGRect {
        CGRect(
            x: quartzRect.minX,
            y: mainScreenHeight - quartzRect.maxY,
            width: quartzRect.width,
            height: quartzRect.height
        )
    }

    /// Computes the floating guide frame in AppKit coordinates.
    /// Places the panel centered directly below System Settings when room allows,
    /// and clamps cleanly inside `visibleScreen` otherwise.
    public static func frame(
        panelSize: CGSize,
        settingsWindowFrame: CGRect?,
        visibleScreen: CGRect,
        gap: CGFloat = 12,
        margin: CGFloat = 16
    ) -> CGRect {
        let width = min(panelSize.width, max(320, visibleScreen.width - margin * 2))
        let height = min(panelSize.height, max(160, visibleScreen.height - margin * 2))

        let desiredX: CGFloat
        let desiredY: CGFloat
        if let settings = settingsWindowFrame, !settings.isEmpty {
            desiredX = settings.midX - width / 2
            desiredY = settings.minY - gap - height
        } else {
            desiredX = visibleScreen.midX - width / 2
            desiredY = visibleScreen.minY + max(margin, 40)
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

/// Resolves the `.app` URL dragged from the floating guide into System Settings.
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
