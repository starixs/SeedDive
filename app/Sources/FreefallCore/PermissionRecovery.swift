import Foundation

/// Privacy permissions that StarDive opens in System Settings or resets via `tccutil`.
public enum PermissionKind: String, CaseIterable, Equatable, Sendable {
    case accessibility
    case screenRecording
    case microphone

    public var settingsPane: String {
        switch self {
        case .accessibility: return "Privacy_Accessibility"
        case .screenRecording: return "Privacy_ScreenCapture"
        case .microphone: return "Privacy_Microphone"
        }
    }

    /// Whitelisted `tccutil` service name. Never accepts arbitrary strings.
    public var tccService: String {
        switch self {
        case .accessibility: return "Accessibility"
        case .screenRecording: return "ScreenCapture"
        case .microphone: return "Microphone"
        }
    }

    public init?(settingsPane: String) {
        switch settingsPane {
        case "Privacy_Accessibility": self = .accessibility
        case "Privacy_ScreenCapture": self = .screenRecording
        case "Privacy_Microphone": self = .microphone
        default: return nil
        }
    }

    public func displayName(_ version: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion,
                            chinese: Bool = SeedLanguage.chinese) -> String {
        switch self {
        case .accessibility: return ControlPermission.displayName(version, chinese: chinese)
        case .screenRecording: return chinese ? "屏幕录制" : "Screen Recording"
        case .microphone: return chinese ? "麦克风" : "Microphone"
        }
    }
}

/// Pure URL construction, `tccutil` validation, and reset outcome classification.
public enum PermissionRecovery {
    public enum ResetOutcome: Equatable, Sendable {
        case succeeded(usedAdminPrompt: Bool)
        case cancelled
        case invalidBundleID
        case failed(String)
    }

    /// Candidate System Settings URLs in priority order:
    /// 1. Legacy security preference anchor (still handled by SecurityPrivacyExtension on macOS 14–27.2)
    /// 2. ExtensionKit Privacy & Security bundle anchor (direct fallback on modern macOS)
    /// 3. Top-level Privacy & Security pane (guaranteed fallback)
    public static func settingsURLs(for pane: String) -> [URL] {
        let candidates: [String]
        if pane.isEmpty {
            candidates = [
                "x-apple.systempreferences:com.apple.preference.security",
                "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension",
            ]
        } else {
            candidates = [
                "x-apple.systempreferences:com.apple.preference.security?\(pane)",
                "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?\(pane)",
                "x-apple.systempreferences:com.apple.preference.security",
            ]
        }
        return candidates.compactMap(URL.init(string:))
    }

    /// Strict allow-list check for a macOS bundle identifier before passing to `tccutil` or AppleScript.
    public static func isSafeBundleIdentifier(_ bundleID: String) -> Bool {
        guard !bundleID.isEmpty, bundleID.count <= 160, bundleID.contains(".") else { return false }
        guard !bundleID.hasPrefix("."), !bundleID.hasSuffix("."), !bundleID.contains("..") else { return false }
        return bundleID.unicodeScalars.allSatisfy { scalar in
            (scalar.value >= 48 && scalar.value <= 57)   // 0-9
            || (scalar.value >= 65 && scalar.value <= 90) // A-Z
            || (scalar.value >= 97 && scalar.value <= 122) // a-z
            || scalar == "." || scalar == "-" || scalar == "_"
        }
    }

    /// Arguments for `/usr/bin/tccutil`. Never resets all apps: always requires a valid bundle ID.
    public static func tccutilArguments(for kind: PermissionKind, bundleID: String) -> [String]? {
        guard isSafeBundleIdentifier(bundleID) else { return nil }
        return ["reset", kind.tccService, bundleID]
    }

    /// AppleScript snippet for the administrator-privileges fallback.
    /// Both `kind.tccService` (enum literal) and `bundleID` (validated against `[A-Za-z0-9._-]+`)
    /// are strictly constrained so shell/AppleScript injection is impossible.
    public static func adminResetAppleScript(for kind: PermissionKind, bundleID: String) -> String? {
        adminResetAppleScript(for: [kind], bundleID: bundleID)
    }

    /// Batch AppleScript reset so the user authenticates at most once when multiple permissions need resetting.
    public static func adminResetAppleScript(for kinds: [PermissionKind], bundleID: String) -> String? {
        guard !kinds.isEmpty, isSafeBundleIdentifier(bundleID) else { return nil }
        var seen = Set<PermissionKind>()
        let unique = kinds.filter { seen.insert($0).inserted }
        let commands = unique.map { "/usr/bin/tccutil reset \($0.tccService) \(bundleID)" }
        return "do shell script \"\(commands.joined(separator: " && "))\" with administrator privileges"
    }

    /// Classify an AppleScript failure as user cancellation vs real error.
    public static func isUserCancelled(exitCode: Int32, stderr: String) -> Bool {
        guard exitCode != 0 else { return false }
        let lower = stderr.lowercased()
        return lower.contains("user canceled") || lower.contains("(-128)") || lower.contains("用户已取消")
    }

    /// Which resettable permissions are currently missing or refused despite a stale preflight.
    public static func missingResettablePermissions(
        from granted: InputReadiness.Permissions,
        screenCaptureRefused: Bool = false
    ) -> [PermissionKind] {
        var out: [PermissionKind] = []
        if !granted.accessibility { out.append(.accessibility) }
        if !granted.screenRecordingWorks || screenCaptureRefused { out.append(.screenRecording) }
        return out
    }
}
