import Foundation
import os
import Security

/// Built-in updates, the install half (design: src/freefall/update.py): stage the verified
/// DMG's app next to the running one, check its code signature, swap the
/// bundle keeping the old one, and go back if the new brain fails.
/// The brain has already proved the DMG (signed manifest + SHA-256).
public enum UpdateInstall {
    // MARK: - Code signatures

    public struct Signature: Equatable, Sendable {
        public var valid: Bool
        public var teamID: String?
        public var adhoc: Bool
        public var identifier: String?
        public init(valid: Bool, teamID: String?, adhoc: Bool, identifier: String? = nil) {
            self.valid = valid
            self.teamID = teamID
            self.adhoc = adhoc
            self.identifier = identifier
        }
        public static let unsigned = Signature(valid: false, teamID: nil, adhoc: false)
    }

    /// Reads a bundle's signature. Tests inject a fake.
    public protocol SignatureChecking {
        /// `team`: when given, `valid` is true only if the signature also
        /// chains to Apple as a Developer ID certificate of that team
        /// (`developerIDRequirement`). A team ID read from a signature alone
        /// proves nothing: any self-made certificate can carry one.
        func signature(of bundle: URL, team: String?) -> Signature
        /// Verifies the running app once, checking Apple's Developer ID anchor
        /// directly when a non-ad-hoc team ID is declared.
        func runningSignature(of bundle: URL) -> Signature
    }

    public static func defaultRunningSignature(using checker: some SignatureChecking, of bundle: URL) -> Signature {
        var running = checker.signature(of: bundle, team: nil)
        if let team = running.teamID, !running.adhoc, !checker.signature(of: bundle, team: team).valid {
            running.teamID = nil
        }
        return running
    }

    /// The designated requirement for "Developer ID Application, this team":
    /// Apple's anchor, the Developer ID leaf marker, and the team in the leaf.
    /// nil for anything that is not a 10-character team ID, so nothing can be
    /// injected into the requirement text.
    public static func developerIDRequirement(team: String) -> String? {
        guard team.count == 10, team.allSatisfy({ $0.isASCII && ($0.isUppercase || $0.isNumber) }) else { return nil }
        return "anchor apple generic and certificate leaf[field.1.2.840.113635.100.6.1.13] "
            + "and certificate leaf[subject.OU] = \"\(team)\""
    }

    /// The real checker: SecStaticCodeCheckValidity (strict, every
    /// architecture, nested code, and the Developer ID requirement when a
    /// team is given), then the team ID and ad-hoc flag.
    public struct SecSignatureChecker: SignatureChecking {
        public init() {}

        private static let strictFlags = SecCSFlags(rawValue: kSecCSCheckAllArchitectures | kSecCSStrictValidate | kSecCSCheckNestedCode)

        private static func metadata(of code: SecStaticCode) -> (teamID: String?, adhoc: Bool, identifier: String?)? {
            var info: CFDictionary?
            guard SecCodeCopySigningInformation(code, SecCSFlags(rawValue: kSecCSSigningInformation), &info) == errSecSuccess,
                  let dict = info as? [String: Any] else { return nil }
            let team = dict[kSecCodeInfoTeamIdentifier as String] as? String
            let codeFlags = (dict[kSecCodeInfoFlags as String] as? NSNumber)?.uint32Value ?? 0
            let adhoc = codeFlags & SecCodeSignatureFlags.adhoc.rawValue != 0
            return (team, adhoc, dict[kSecCodeInfoIdentifier as String] as? String)
        }

        public func signature(of bundle: URL, team: String?) -> Signature {
            var code: SecStaticCode?
            guard SecStaticCodeCreateWithPath(bundle as CFURL, [], &code) == errSecSuccess, let code else { return .unsigned }
            var requirement: SecRequirement?
            if let team {
                guard let text = UpdateInstall.developerIDRequirement(team: team),
                      SecRequirementCreateWithString(text as CFString, [], &requirement) == errSecSuccess
                else { return .unsigned }
            }
            let valid = SecStaticCodeCheckValidity(code, Self.strictFlags, requirement) == errSecSuccess
            guard let meta = Self.metadata(of: code) else { return Signature(valid: false, teamID: nil, adhoc: false) }
            return Signature(valid: valid, teamID: meta.teamID, adhoc: meta.adhoc, identifier: meta.identifier)
        }

        /// Reads lightweight signing metadata first so a valid Developer ID
        /// running bundle is deep-verified once with Apple's anchor instead of
        /// scanning all nested files twice.
        public func runningSignature(of bundle: URL) -> Signature {
            var code: SecStaticCode?
            guard SecStaticCodeCreateWithPath(bundle as CFURL, [], &code) == errSecSuccess, let code else { return .unsigned }
            guard let meta = Self.metadata(of: code) else { return Signature(valid: false, teamID: nil, adhoc: false) }
            if let team = meta.teamID, !meta.adhoc,
               let text = UpdateInstall.developerIDRequirement(team: team) {
                var requirement: SecRequirement?
                if SecRequirementCreateWithString(text as CFString, [], &requirement) == errSecSuccess,
                   SecStaticCodeCheckValidity(code, Self.strictFlags, requirement) == errSecSuccess {
                    return Signature(valid: true, teamID: team, adhoc: false, identifier: meta.identifier)
                }
                // Either unanchored (self-signed, falls back to signed manifest)
                // or tampered (valid stays false and update is refused).
                let plainValid = SecStaticCodeCheckValidity(code, Self.strictFlags, nil) == errSecSuccess
                return Signature(valid: plainValid, teamID: plainValid ? nil : team, adhoc: false, identifier: meta.identifier)
            }
            let valid = SecStaticCodeCheckValidity(code, Self.strictFlags, nil) == errSecSuccess
            return Signature(valid: valid, teamID: meta.teamID, adhoc: meta.adhoc, identifier: meta.identifier)
        }
    }

    public enum Trust: Equatable, Sendable {
        /// `note`: what the user should know (ad-hoc builds: not notarized,
        /// permissions asked again).
        case accept(note: String?)
        case refuse(String)
    }

    public static let adhocNote = tr(
        "当前版本未经公证，已通过签名清单与 SHA-256 校验。重启后需要重新允许屏幕录制、辅助功能与麦克风权限。",
        "This build is not notarized. StarDive checked the signed update manifest and the "
            + "download's SHA-256 instead. After the restart, macOS will ask you to allow Screen Recording, "
            + "Accessibility and Microphone again."
    )

    public static let runningBroken = tr(
        "当前安装的 StarDive 签名校验未通过，请重新下载安装包。",
        "Your installed StarDive's signature does not verify; reinstall from the releases page."
    )

    /// The rule: a running Developer ID build accepts only the same team ID,
    /// and the signed manifest must name that team too. A running ad-hoc build
    /// relies on the signed manifest plus SHA-256 and says so, but only when
    /// its own signature verifies: a tampered install has no rule to trust by.
    public static func trust(running: Signature, candidate: Signature, manifestTeamID: String?) -> Trust {
        guard running.valid else { return .refuse(runningBroken) }
        guard candidate.valid else {
            return .refuse(tr("下载的应用代码签名已损坏，未执行安装。", "The downloaded app's code signature is broken, so it was not installed."))
        }
        if let team = running.teamID, !team.isEmpty, !running.adhoc {
            guard candidate.teamID == team, !candidate.adhoc else {
                return .refuse(tr("下载的应用由其他开发者签名（\(candidate.teamID ?? "无")），未执行安装。",
                                  "The downloaded app is signed by a different developer (\(candidate.teamID ?? "none")), so it was not installed."))
            }
            guard manifestTeamID == team else {
                return .refuse(tr("签名清单中的开发者不匹配（\(manifestTeamID ?? "无")），未执行安装。",
                                  "The signed manifest names another developer (\(manifestTeamID ?? "none")), so the update was not installed."))
            }
            return .accept(note: nil)
        }
        return .accept(note: adhocNote)
    }

    // MARK: - Disk images

    public protocol DiskImageMounting {
        /// Returns the image's disk device (/dev/diskN) when known, for detach.
        func attach(_ dmg: URL, at mountPoint: URL) throws -> String?
        func detach(_ mountPoint: URL, device: String?)
    }

    /// hdiutil, read-only, not shown in Finder, nothing opened. Detaches by
    /// device, so an image whose volume is already unmounted is released too.
    public struct Hdiutil: DiskImageMounting {
        public init() {}
        public func attach(_ dmg: URL, at mountPoint: URL) throws -> String? {
            // The DMG's SHA-256 was already verified against the signed manifest
            // before mounting, so skip hdiutil's redundant image checksum pass.
            let (status, out) = Self.run(["attach", "-nobrowse", "-readonly", "-noautoopen", "-noverify", "-plist",
                                          "-mountpoint", mountPoint.path, dmg.path])
            if status != 0 { throw Failure(tr("无法打开下载的磁盘映像（hdiutil \(status)）。", "The downloaded disk image could not be opened (hdiutil \(status)).")) }
            return Self.wholeDisk(plist: out)
        }
        public func detach(_ mountPoint: URL, device: String?) {
            let target = device ?? mountPoint.path
            if Self.run(["detach", target, "-quiet"]).0 != 0 {
                _ = Self.run(["detach", target, "-force", "-quiet"])
            }
        }
        /// The whole-disk entry (/dev/disk7, not /dev/disk7s1) in `hdiutil attach -plist` output.
        static func wholeDisk(plist: Data) -> String? {
            guard let root = try? PropertyListSerialization.propertyList(from: plist, format: nil) as? [String: Any],
                  let entities = root["system-entities"] as? [[String: Any]] else { return nil }
            return entities.compactMap { $0["dev-entry"] as? String }
                .filter { $0.hasPrefix("/dev/disk") }.min { $0.count < $1.count }
        }
        static func run(_ args: [String]) -> (Int32, Data) {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/hdiutil")
            p.arguments = args
            let out = Pipe()
            p.standardOutput = out
            p.standardError = FileHandle.nullDevice
            do { try p.run() } catch { return (-1, Data()) }
            let data = out.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()
            return (p.terminationStatus, data)
        }
    }

    public struct Failure: Error, Equatable, CustomStringConvertible {
        public let message: String
        public init(_ message: String) { self.message = message }
        public var description: String { message }
    }

    // MARK: - State kept across the restart

    /// profile/update-state.json: what was installed over what, and how
    /// the new build's brain has done since.
    public struct State: Codable, Equatable, Sendable {
        public var fromVersion: String
        public var toVersion: String
        public var appPath: String
        public var previousPath: String
        public var launches = 0
        public var brainFailures = 0
        public var healthy = false
    }

    public enum Health: Equatable, Sendable {
        case nothingPending
        case confirmed
        case watching(failures: Int)
        /// The new build's brain failed twice in a row: offer to go back.
        case offerRollback(to: String)
    }

    public static let failuresBeforeRollback = 2
}

/// Stages, installs and rolls back. `profile` is the app's own folder
/// (~/Library/Application Support/StarDive, or a test folder): the DMG
/// mount point, the previous app and the state live there.
public final class UpdateInstaller {
    public let profile: URL
    public var signatures: UpdateInstall.SignatureChecking
    public var mounter: UpdateInstall.DiskImageMounting
    /// Optional hook for non-fatal post-commit warnings after `replaceItemAt` has
    /// irreversibly swapped the app bundle on disk.
    public var onWarning: ((String) -> Void)?
    let fm = FileManager.default
    private static let logger = Logger(subsystem: "com.starixs.StarDive", category: "UpdateInstall")

    public init(profile: URL, signatures: UpdateInstall.SignatureChecking = UpdateInstall.SecSignatureChecker(),
                mounter: UpdateInstall.DiskImageMounting = UpdateInstall.Hdiutil()) {
        self.profile = profile
        self.signatures = signatures
        self.mounter = mounter
    }

    public var updatesDir: URL { profile.appendingPathComponent("Updates") }
    public var previousApp: URL { profile.appendingPathComponent("StarDive-previous.app") }
    public var stateURL: URL { profile.appendingPathComponent("update-state.json") }
    public static func stagedApp(next running: URL) -> URL {
        running.deletingLastPathComponent().appendingPathComponent(".StarDive-update.app")
    }

    public struct Staged: Equatable {
        public var app: URL
        public var version: String
        /// Shown in the "Restart and install?" dialog.
        public var note: String?
        public var manifestTeamID: String?
    }

    func prepareProfile() throws {
        try fm.createDirectory(at: updatesDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    }

    public static func bundleInfo(_ app: URL) -> (id: String?, version: String?) {
        guard let d = NSDictionary(contentsOf: app.appendingPathComponent("Contents/Info.plist")) else { return (nil, nil) }
        return (d["CFBundleIdentifier"] as? String, d["CFBundleShortVersionString"] as? String)
    }

    /// Mount the DMG read-only, copy its StarDive.app next to the running
    /// app as .StarDive-update.app, detach, then check the copy: same bundle
    /// id, the version the manifest promised, a signature we trust.
    public func stage(dmg: URL, runningApp: URL, expectedVersion: String, manifestTeamID: String?) throws -> Staged {
        try prepareProfile()
        let mount = updatesDir.appendingPathComponent("mount-\(UUID().uuidString.prefix(8))")
        try fm.createDirectory(at: mount, withIntermediateDirectories: true)
        let staged = Self.stagedApp(next: runningApp)
        if fm.fileExists(atPath: staged.path) { try fm.removeItem(at: staged) }
        do {
            let device = try mounter.attach(dmg, at: mount)
            defer {
                mounter.detach(mount, device: device)
                try? fm.removeItem(at: mount)
            }
            let source = mount.appendingPathComponent("StarDive.app")
            // attributesOfItem does not follow a final symlink (lstat): a link
            // named StarDive.app pointing anywhere else is refused, not copied.
            guard let type = (try? fm.attributesOfItem(atPath: source.path))?[.type] as? FileAttributeType else {
                throw UpdateInstall.Failure(tr("磁盘映像中缺少 StarDive.app，未执行安装。", "The disk image has no StarDive.app, so nothing was installed."))
            }
            guard type == .typeDirectory else {
                throw UpdateInstall.Failure(tr("磁盘映像中的 StarDive.app 不是有效应用包，未执行安装。", "The disk image's StarDive.app is a link or a file, not an app, so nothing was installed."))
            }
            try fm.copyItem(at: source, to: staged)
        } catch let f as UpdateInstall.Failure {
            try? fm.removeItem(at: mount)
            throw f
        } catch {
            try? fm.removeItem(at: staged)
            throw UpdateInstall.Failure(tr("无法复制新版本到应用目录。", "Could not copy the new version next to StarDive: \(error.localizedDescription)"))
        }
        let note: String?
        do {
            note = try check(staged: staged, runningApp: runningApp, expectedVersion: expectedVersion,
                             manifestTeamID: manifestTeamID)
        } catch {
            try? fm.removeItem(at: staged)
            throw error
        }
        return Staged(app: staged, version: expectedVersion, note: note, manifestTeamID: manifestTeamID)
    }

    private func requireDirectoryBundle(_ url: URL, rollback: Bool) throws {
        var path = url.path
        while path.count > 1 && path.hasSuffix("/") { path.removeLast() }
        guard let attrs = try? fm.attributesOfItem(atPath: path),
              let type = attrs[.type] as? FileAttributeType,
              type == .typeDirectory else {
            if rollback {
                throw UpdateInstall.Failure(tr("待回退的应用包不是有效目录，未执行回退。",
                                               "The staged rollback app is a link or not a valid app bundle, so nothing was changed."))
            }
            throw UpdateInstall.Failure(tr("待安装的应用包不是有效目录，未执行安装。",
                                           "The staged update app is a link or not a valid app bundle, so nothing was changed."))
        }
    }

    @discardableResult
    func check(staged: URL, runningApp: URL, expectedVersion: String, manifestTeamID: String?) throws -> String? {
        try requireDirectoryBundle(staged, rollback: false)
        let new = Self.bundleInfo(staged), old = Self.bundleInfo(runningApp)
        guard let id = new.id, id == old.id else {
            throw UpdateInstall.Failure(tr("下载的应用标识不匹配（\(new.id ?? "无")），未执行安装。", "The downloaded app is not StarDive (\(new.id ?? "no bundle id")), so it was not installed."))
        }
        guard new.version == expectedVersion else {
            throw UpdateInstall.Failure(tr("下载的应用版本为 \(new.version ?? "?")，与目标版本 \(expectedVersion) 不符，未执行安装。", "The downloaded app is version \(new.version ?? "?"), not \(expectedVersion), so it was not installed."))
        }
        if let current = old.version, !UpdateCheck.isNewer(expectedVersion, than: current) {
            throw UpdateInstall.Failure(tr("更新包版本更旧，未执行安装。", "The update would go back to an older version, so it was not installed."))
        }
        let (running, candidate) = signaturePair(runningApp: runningApp, staged: staged)
        switch UpdateInstall.trust(running: running, candidate: candidate, manifestTeamID: manifestTeamID) {
        case .accept(let note): return note
        case .refuse(let why): throw UpdateInstall.Failure(why)
        }
    }

    /// The running app counts as a Developer ID build of team T only when its
    /// own signature satisfies the Apple-anchored requirement for T; then the
    /// candidate must satisfy that same requirement. Otherwise the running
    /// app has no team (the ad-hoc rule: signed manifest plus SHA-256).
    func signaturePair(runningApp: URL, staged: URL) -> (UpdateInstall.Signature, UpdateInstall.Signature) {
        let running = signatures.runningSignature(of: runningApp)
        guard let team = running.adhoc ? nil : running.teamID else {
            return (running, signatures.signature(of: staged, team: nil))
        }
        let anchored = signatures.signature(of: staged, team: team)
        if anchored.valid { return (running, anchored) }
        // Not a Developer ID of our team. Another valid signature keeps its own
        // team, so the refusal names it; our team ID without Apple's anchor is broken.
        var plain = signatures.signature(of: staged, team: nil)
        if plain.teamID == team { plain.valid = false }
        return (running, plain)
    }

    /// Swap the bundle in place (FileManager.replaceItemAt, same folder, same
    /// name), keep the old one as StarDive-previous.app in the profile, and
    /// record the state the new build reads on launch.
    @discardableResult
    public func install(_ staged: Staged, runningApp: URL) throws -> UpdateInstall.State {
        try prepareProfile()
        let fromVersion = Self.bundleInfo(runningApp).version ?? "?"
        // Check again right before the swap: the staged copy sat on disk.
        try check(staged: staged.app, runningApp: runningApp, expectedVersion: staged.version,
                  manifestTeamID: staged.manifestTeamID)
        if (try? fm.attributesOfItem(atPath: previousApp.path)) != nil {
            try? fm.removeItem(at: previousApp)
        }
        let backupName = ".StarDive-previous.app"
        let backup = runningApp.deletingLastPathComponent().appendingPathComponent(backupName)
        if (try? fm.attributesOfItem(atPath: backup.path)) != nil {
            try fm.removeItem(at: backup)
        }
        do {
            _ = try fm.replaceItemAt(runningApp, withItemAt: staged.app, backupItemName: backupName,
                                     options: [.withoutDeletingBackupItem])
        } catch {
            throw UpdateInstall.Failure(tr("无法替换现有 StarDive，未作任何更改。", "Could not replace StarDive (\(error.localizedDescription)). Nothing was changed."))
        }
        // `replaceItemAt` succeeded: the new bundle is already committed on disk.
        // Moving the backup and persisting update-state.json are best-effort so we
        // never throw a misleading "nothing was changed" error that would keep the
        // old process running against the replaced bundle on disk.
        var backupMoved = false
        if (try? fm.attributesOfItem(atPath: backup.path)) != nil {
            do {
                if (try? fm.attributesOfItem(atPath: previousApp.path)) != nil {
                    try fm.removeItem(at: previousApp)
                }
                try fm.moveItem(at: backup, to: previousApp)
                backupMoved = true
            } catch {
                recordPostCommitWarning("failed to move update backup to \(previousApp.path): \(error.localizedDescription)")
                try? fm.removeItem(at: backup)
            }
        }
        let state = UpdateInstall.State(fromVersion: fromVersion, toVersion: staged.version, appPath: runningApp.path,
                                        previousPath: backupMoved ? previousApp.path : "")
        if backupMoved {
            do {
                try save(state)
            } catch {
                recordPostCommitWarning("failed to save update state to \(stateURL.path): \(error.localizedDescription)")
            }
        } else {
            // Avoid leaving a stale update-state.json pointing at a missing or
            // outdated backup when moving the previous bundle failed.
            try? fm.removeItem(at: stateURL)
        }
        return state
    }

    private func recordPostCommitWarning(_ message: String) {
        Self.logger.error("\(message, privacy: .public)")
        onWarning?(message)
    }

    public func load() -> UpdateInstall.State? {
        guard let d = try? Data(contentsOf: stateURL) else { return nil }
        return try? JSONDecoder().decode(UpdateInstall.State.self, from: d)
    }

    func save(_ s: UpdateInstall.State) throws {
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        try enc.encode(s).write(to: stateURL, options: .atomic)
        try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: stateURL.path)
    }

    /// The launch marker: the new build counts its launches.
    public func recordLaunch(version: String) {
        guard var s = load(), s.toVersion == version, !s.healthy else { return }
        s.launches += 1
        try? save(s)
    }

    /// The brain's health after an update: one good start confirms it; two
    /// failures in a row offer the previous version. Builds that were not
    /// just installed by the updater are left alone.
    public func recordBrain(ok: Bool, version: String) -> UpdateInstall.Health {
        guard var s = load(), s.toVersion == version else { return .nothingPending }
        if s.healthy { return .confirmed }
        if ok {
            s.healthy = true
            s.brainFailures = 0
            try? save(s)
            return .confirmed
        }
        s.brainFailures += 1
        try? save(s)
        guard s.brainFailures >= UpdateInstall.failuresBeforeRollback,
              validatedPreviousURL(for: s) != nil else { return .watching(failures: s.brainFailures) }
        return .offerRollback(to: s.fromVersion)
    }

    public var rollbackVersion: String? {
        guard let s = load(), !s.healthy, s.brainFailures >= UpdateInstall.failuresBeforeRollback,
              validatedPreviousURL(for: s) != nil else { return nil }
        return s.fromVersion
    }

    /// Validates that `state.previousPath` resolves strictly to the controlled
    /// `previousApp` directory inside `profile` — rejecting relative paths,
    /// path traversal (`..`), symlinks (via `lstat`), and any external target.
    func validatedPreviousURL(for state: UpdateInstall.State) -> URL? {
        var raw = state.previousPath
        guard raw.hasPrefix("/") else { return nil }
        while raw.count > 1 && raw.hasSuffix("/") { raw.removeLast() }
        let candidate = URL(fileURLWithPath: raw)
        guard !candidate.pathComponents.contains("..") else { return nil }
        // `attributesOfItem` uses `lstat` and never follows a final symlink.
        guard let attrs = try? fm.attributesOfItem(atPath: raw),
              let type = attrs[.type] as? FileAttributeType,
              type == .typeDirectory else { return nil }
        let expectedCanonical = profile.resolvingSymlinksInPath().standardizedFileURL
            .appendingPathComponent(previousApp.lastPathComponent).path
        let candidateCanonical = candidate.resolvingSymlinksInPath().standardizedFileURL.path
        guard candidateCanonical == expectedCanonical else { return nil }
        return candidate
    }

    /// Verifies a staged rollback candidate with the same bundle-identity and
    /// code-signature guarantees enforced by `check(...)` on forward updates.
    func checkRollback(staged: URL, runningApp: URL, state: UpdateInstall.State) throws {
        try requireDirectoryBundle(staged, rollback: true)
        let prev = Self.bundleInfo(staged), cur = Self.bundleInfo(runningApp)
        guard let prevID = prev.id, !prevID.isEmpty, prevID == cur.id else {
            throw UpdateInstall.Failure(tr("备份的应用标识不匹配（\(prev.id ?? "无")），未执行回退。",
                                           "The backup app is not StarDive (\(prev.id ?? "no bundle id")), so nothing was changed."))
        }
        guard let prevVersion = prev.version, UpdateCheck.Version(prevVersion) != nil else {
            throw UpdateInstall.Failure(tr("备份的应用版本无效（\(prev.version ?? "无")），未执行回退。",
                                           "The backup app has an invalid version (\(prev.version ?? "none")), so nothing was changed."))
        }
        if state.fromVersion != "?", prevVersion != state.fromVersion {
            throw UpdateInstall.Failure(tr("备份的应用版本为 \(prevVersion)，与记录的上一版本 \(state.fromVersion) 不符，未执行回退。",
                                           "The backup app is version \(prevVersion), not \(state.fromVersion), so nothing was changed."))
        }
        let (running, candidate) = signaturePair(runningApp: runningApp, staged: staged)
        if let runIdent = running.identifier, !runIdent.isEmpty,
           candidate.identifier != runIdent {
            throw UpdateInstall.Failure(tr("备份的应用签名标识不匹配，未执行回退。",
                                           "The backup app's signing identifier does not match, so nothing was changed."))
        }
        let expectedTeam = running.adhoc ? nil : running.teamID
        switch UpdateInstall.trust(running: running, candidate: candidate, manifestTeamID: expectedTeam) {
        case .accept: return
        case .refuse(let why): throw UpdateInstall.Failure(why)
        }
    }

    /// Go back: swap verified StarDive-previous.app into the app's place. The failed
    /// build is deleted and the state cleared.
    public func rollback(runningApp: URL) throws {
        guard let s = load() else {
            throw UpdateInstall.Failure(tr("本机已不存在上一版本备份。", "The previous version is no longer on this Mac."))
        }
        guard let previous = validatedPreviousURL(for: s) else {
            if (try? fm.attributesOfItem(atPath: previousApp.path)) == nil && s.previousPath == previousApp.path {
                throw UpdateInstall.Failure(tr("本机已不存在上一版本备份。", "The previous version is no longer on this Mac."))
            }
            throw UpdateInstall.Failure(tr("上一版本备份路径无效或不受信任，未执行回退。",
                                           "The previous version backup path is invalid or untrusted, so nothing was changed."))
        }
        // Fail fast on bundle metadata before copying into `runningApp`'s folder.
        let prevInfo = Self.bundleInfo(previous), curInfo = Self.bundleInfo(runningApp)
        guard let prevID = prevInfo.id, !prevID.isEmpty, prevID == curInfo.id else {
            throw UpdateInstall.Failure(tr("备份的应用标识不匹配（\(prevInfo.id ?? "无")），未执行回退。",
                                           "The backup app is not StarDive (\(prevInfo.id ?? "no bundle id")), so nothing was changed."))
        }
        guard let prevVersion = prevInfo.version, UpdateCheck.Version(prevVersion) != nil else {
            throw UpdateInstall.Failure(tr("备份的应用版本无效（\(prevInfo.version ?? "无")），未执行回退。",
                                           "The backup app has an invalid version (\(prevInfo.version ?? "none")), so nothing was changed."))
        }
        let staged = Self.stagedApp(next: runningApp)
        if (try? fm.attributesOfItem(atPath: staged.path)) != nil { try fm.removeItem(at: staged) }
        do {
            try fm.copyItem(at: previous, to: staged)
        } catch {
            try? fm.removeItem(at: staged)
            throw UpdateInstall.Failure(tr("无法复制上一版本到应用目录，未作任何更改。",
                                           "Could not copy the previous version next to StarDive (\(error.localizedDescription)). Nothing was changed."))
        }
        do {
            try checkRollback(staged: staged, runningApp: runningApp, state: s)
        } catch {
            try? fm.removeItem(at: staged)
            throw error
        }
        do {
            _ = try fm.replaceItemAt(runningApp, withItemAt: staged)
        } catch {
            try? fm.removeItem(at: staged)
            throw UpdateInstall.Failure(tr("无法退回上一版本，未作任何更改。", "Could not go back (\(error.localizedDescription)). Nothing was changed."))
        }
        try? fm.removeItem(at: previous)
        try? fm.removeItem(at: stateURL)
    }

    /// Remove a downloaded DMG and any staged copy (after an install or "Later").
    public func cleanDownloads(runningApp: URL) {
        try? fm.removeItem(at: updatesDir)
        try? fm.removeItem(at: Self.stagedApp(next: runningApp))
    }
}

public extension UpdateInstall.SignatureChecking {
    func runningSignature(of bundle: URL) -> UpdateInstall.Signature {
        UpdateInstall.defaultRunningSignature(using: self, of: bundle)
    }
}
