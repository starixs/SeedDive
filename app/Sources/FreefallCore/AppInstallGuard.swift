import Foundation

/// Pure policy decisions for install location checks and duplicate running
/// copies of StarDive.app. Kept in FreefallCore so every edge case is unit-tested
/// without launching processes or touching /Applications.
public enum AppInstallGuard {
    public enum MoveReason: Equatable, Sendable {
        case translocated
        case diskImage
        case outsideApplications
    }

    public enum InstallStatus: Equatable, Sendable {
        case ok
        case needsMoveToApplications(reason: MoveReason, targetPath: String)
    }

    public struct RunningPeer: Equatable, Sendable {
        public let pid: Int32
        public let bundlePath: String?
        public init(pid: Int32, bundlePath: String?) {
            self.pid = pid
            self.bundlePath = bundlePath
        }
    }

    public enum RunningConflict: Equatable, Sendable {
        case none
        case sameInstall(pid: Int32)
        case differentInstall(peers: [RunningPeer])
    }

    public static let skipEnvKey = "FREEFALL_SKIP_INSTALL_GUARD"

    /// Normalize a bundle path for stable equality checks across trailing slashes and symlinks.
    public static func normalizedPath(_ path: String) -> String {
        URL(fileURLWithPath: path).standardizedFileURL.path
    }

    /// True when the bundle sits inside `/Applications` or `~/Applications` (and is not translocated).
    public static func isInApplications(_ bundlePath: String,
                                        applicationsDir: String = "/Applications",
                                        userApplicationsDir: String? = nil) -> Bool {
        let p = normalizedPath(bundlePath)
        if p.contains("/AppTranslocation/") { return false }
        let systemApps = normalizedPath(applicationsDir)
        if p == systemApps || p.hasPrefix(systemApps + "/") { return true }
        if let userDir = userApplicationsDir, !userDir.isEmpty {
            let userApps = normalizedPath(userDir)
            if p == userApps || p.hasPrefix(userApps + "/") { return true }
        }
        return false
    }

    /// True when the bundle looks like a local developer build tree rather than a user download/DMG.
    public static func isDeveloperBuildPath(_ bundlePath: String) -> Bool {
        let p = normalizedPath(bundlePath)
        if p.contains("/AppTranslocation/") || p.hasPrefix("/Volumes/") { return false }
        return p.contains("/.build/")
            || p.contains("/DerivedData/")
            || p.contains("/app/build/")
            || p.contains("/build/dmg/")
    }

    /// Choose `/Applications/<App>.app` when writable, falling back to `~/Applications/<App>.app`.
    public static func preferredTargetPath(bundleName: String = "StarDive.app",
                                           applicationsDir: String = "/Applications",
                                           applicationsWritable: Bool,
                                           userApplicationsDir: String?) -> String {
        let dir = (applicationsWritable || userApplicationsDir == nil)
            ? normalizedPath(applicationsDir)
            : normalizedPath(userApplicationsDir!)
        return URL(fileURLWithPath: dir, isDirectory: true).appendingPathComponent(bundleName).path
    }

    /// Decide whether launching from `bundlePath` should offer moving the app into Applications.
    public static func evaluateInstall(
        bundlePath: String,
        applicationsDir: String = "/Applications",
        userApplicationsDir: String? = nil,
        applicationsWritable: Bool = true,
        isReadOnlyVolume: Bool = false,
        environment: [String: String] = ProcessInfo.processInfo.environment,
        isDebugBuild: Bool = false,
        promptForDeveloperBuilds: Bool = false
    ) -> InstallStatus {
        let p = normalizedPath(bundlePath)
        guard p.hasSuffix(".app") else { return .ok }
        if environment[skipEnvKey] == "1" || environment["XCTestConfigurationFilePath"] != nil {
            return .ok
        }
        if isDebugBuild && !promptForDeveloperBuilds {
            return .ok
        }
        if isInApplications(p, applicationsDir: applicationsDir, userApplicationsDir: userApplicationsDir) {
            return .ok
        }
        let appName = URL(fileURLWithPath: p).lastPathComponent
        let target = preferredTargetPath(
            bundleName: appName.isEmpty ? "StarDive.app" : appName,
            applicationsDir: applicationsDir,
            applicationsWritable: applicationsWritable,
            userApplicationsDir: userApplicationsDir
        )
        if p.contains("/AppTranslocation/") {
            return .needsMoveToApplications(reason: .translocated, targetPath: target)
        }
        if isReadOnlyVolume || p.hasPrefix("/Volumes/") {
            return .needsMoveToApplications(reason: .diskImage, targetPath: target)
        }
        if !promptForDeveloperBuilds && isDeveloperBuildPath(p) {
            return .ok
        }
        return .needsMoveToApplications(reason: .outsideApplications, targetPath: target)
    }

    /// True when launching from `bundlePath` should force-refresh LaunchServices
    /// registration so macOS drops stale Info.plist metadata (such as an older
    /// version's `LSUIElement` or superseded DMG/dev bundle records) and binds
    /// Dock/Applications visibility and TCC to the installed copy.
    public static func shouldRegisterRunningBundle(
        bundlePath: String,
        applicationsDir: String = "/Applications",
        userApplicationsDir: String? = nil,
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> Bool {
        if environment[skipEnvKey] == "1" || environment["XCTestConfigurationFilePath"] != nil {
            return false
        }
        let p = normalizedPath(bundlePath)
        guard p.lowercased().hasSuffix(".app") else { return false }
        return isInApplications(p, applicationsDir: applicationsDir, userApplicationsDir: userApplicationsDir)
    }

    /// True when the original bundle should be moved to Trash after being copied to Applications.
    public static func shouldTrashSourceAfterInstall(sourcePath: String,
                                                     targetPath: String,
                                                     isReadOnlyVolume: Bool) -> Bool {
        let src = normalizedPath(sourcePath)
        let dst = normalizedPath(targetPath)
        if src == dst { return false }
        if isReadOnlyVolume || src.hasPrefix("/Volumes/") || src.contains("/AppTranslocation/") {
            return false
        }
        if isDeveloperBuildPath(src) {
            return false
        }
        return true
    }

    /// Classify other running processes that share StarDive's bundle identifier.
    public static func evaluateRunningConflict(currentPID: Int32,
                                               currentBundlePath: String,
                                               peers: [RunningPeer]) -> RunningConflict {
        let current = normalizedPath(currentBundlePath)
        let others = peers.filter { $0.pid != currentPID && $0.pid > 0 }
        guard !others.isEmpty else { return .none }
        let different = others.filter { peer in
            guard let path = peer.bundlePath, !path.isEmpty else { return true }
            return normalizedPath(path) != current
        }
        if !different.isEmpty {
            return .differentInstall(peers: different)
        }
        return .sameInstall(pid: others[0].pid)
    }
}
