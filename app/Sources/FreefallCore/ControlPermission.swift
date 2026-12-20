import Foundation

/// The macOS permission that lets StarDive press and type in other apps.
/// - macOS < 27.2: "Accessibility" / "辅助功能"
/// - macOS 27.2: "Device Control and Data Access" / "设备控制和数据访问"
/// - macOS >= 27.3: "System & App Protection Override" (support.apple.com/149699, public #1508)
public enum ControlPermission {
    public static let deviceControlName = "Device Control and Data Access"
    public static let deviceControlChineseName = "设备控制和数据访问"
    public static let overrideName = "System & App Protection Override"
    public static let overrideChineseName = "系统与 App 保护覆盖"

    static func movesToDeviceControl(_ v: OperatingSystemVersion) -> Bool {
        v.majorVersion == 27 && v.minorVersion == 2
    }

    static func movesToOverride(_ v: OperatingSystemVersion) -> Bool {
        v.majorVersion > 27 || (v.majorVersion == 27 && v.minorVersion >= 3)
    }

    /// The English name System Settings shows for it on macOS `v`.
    public static func name(_ v: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion) -> String {
        if movesToOverride(v) { return overrideName }
        if movesToDeviceControl(v) { return deviceControlName }
        return "Accessibility"
    }

    /// The Simplified Chinese name System Settings shows for it on macOS `v`.
    public static func chineseName(_ v: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion) -> String {
        if movesToOverride(v) { return overrideChineseName }
        if movesToDeviceControl(v) { return deviceControlChineseName }
        return "辅助功能"
    }

    /// Localized display name matching the active interface language.
    public static func displayName(_ v: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion,
                                   chinese: Bool = SeedLanguage.chinese) -> String {
        chinese ? chineseName(v) : name(v)
    }

    /// One line under the permission row (English), nil where the old name still holds.
    public static func note(_ v: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion) -> String? {
        if movesToOverride(v) {
            return "On this macOS, Accessibility for apps like StarDive is called \(overrideName). "
                + "You can choose only the apps StarDive may control (Ask First or At Any Time) "
                + "instead of Bypass System Protections."
        }
        if movesToDeviceControl(v) {
            return "On this macOS, Accessibility for apps like StarDive is called \(deviceControlName)."
        }
        return nil
    }

    /// One line under the permission row (Simplified Chinese), nil where the old name still holds.
    public static func chineseNote(_ v: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion) -> String? {
        if movesToOverride(v) {
            return "当前系统在「\(overrideChineseName)」中按应用管理控制权限，可只允许需要操作的应用。"
        }
        if movesToDeviceControl(v) {
            return "当前系统中，原来的「辅助功能」已更名为「\(deviceControlChineseName)」。"
        }
        return nil
    }

    /// Localized note matching the active interface language.
    public static func displayNote(_ v: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion,
                                   chinese: Bool = SeedLanguage.chinese) -> String? {
        chinese ? chineseNote(v) : note(v)
    }
}
