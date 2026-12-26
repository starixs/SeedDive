import Darwin
import Foundation

/// Built-in updates, the app's half of the check (design: src/freefall/update.py). The
/// network, the signed manifest and the SHA-256 live in the brain
/// (`freefall/update.py`); the app runs it as
/// `python -I -m freefall.cli update check|download --json` and reads one
/// JSON object. Everything here except `Runner` is pure and unit tested.
public enum UpdateCheck {
    // MARK: - Versions

    /// MAJOR.MINOR.PATCH, nothing else (no "v", no suffix).
    public struct Version: Comparable, Equatable, Sendable, CustomStringConvertible {
        public let major: Int, minor: Int, patch: Int

        public init?(_ text: String) {
            let parts = text.trimmingCharacters(in: .whitespaces).split(separator: ".", omittingEmptySubsequences: false)
            guard parts.count == 3 else { return nil }
            var nums: [Int] = []
            for p in parts {
                guard !p.isEmpty, p.count <= 6, p.allSatisfy(\.isASCII), p.allSatisfy(\.isNumber),
                      p == "0" || !p.hasPrefix("0"), let n = Int(p) else { return nil }
                nums.append(n)
            }
            (major, minor, patch) = (nums[0], nums[1], nums[2])
        }

        public static func < (a: Version, b: Version) -> Bool {
            (a.major, a.minor, a.patch) < (b.major, b.minor, b.patch)
        }

        public var description: String { "\(major).\(minor).\(patch)" }
    }

    /// True only for a strictly newer, well-formed version: never a downgrade
    /// or a reinstall of the same one.
    public static func isNewer(_ candidate: String, than current: String) -> Bool {
        guard let c = Version(candidate), let cur = Version(current) else { return false }
        return c > cur
    }

    /// 3-part (`X.Y.Z`) or 4-part (`X.Y.Z.P`) version used for pure-Python brain hotfixes.
    public struct PatchVersion: Comparable, Equatable, Sendable, CustomStringConvertible {
        public let major: Int, minor: Int, patch: Int, hotfix: Int

        public init?(_ text: String) {
            let parts = text.trimmingCharacters(in: .whitespaces).split(separator: ".", omittingEmptySubsequences: false)
            guard parts.count == 3 || parts.count == 4 else { return nil }
            var nums: [Int] = []
            for p in parts {
                guard !p.isEmpty, p.count <= 6, p.allSatisfy(\.isASCII), p.allSatisfy(\.isNumber),
                      p == "0" || !p.hasPrefix("0"), let n = Int(p) else { return nil }
                nums.append(n)
            }
            (major, minor, patch, hotfix) = (nums[0], nums[1], nums[2], nums.count == 4 ? nums[3] : 0)
        }

        public static func < (a: PatchVersion, b: PatchVersion) -> Bool {
            (a.major, a.minor, a.patch, a.hotfix) < (b.major, b.minor, b.patch, b.hotfix)
        }

        public var description: String {
            hotfix == 0 ? "\(major).\(minor).\(patch)" : "\(major).\(minor).\(patch).\(hotfix)"
        }
    }

    /// True only for a strictly newer 3-part or 4-part version.
    public static func isNewerPatch(_ candidate: String, than current: String) -> Bool {
        guard let c = PatchVersion(candidate), let cur = PatchVersion(current) else { return false }
        return c > cur
    }

    // MARK: - The brain's answer

    public struct Asset: Codable, Equatable, Sendable {
        public var name: String
        public var size: Int64
        public var sha256: String
        public var teamID: String?
        enum CodingKeys: String, CodingKey { case name, size, sha256, teamID = "team_id" }
    }

    /// A verified newer release (from `check`), a verified file on disk (from `download`),
    /// or an extracted brain hotfix overlay (from `apply-hotfix`).
    public struct Offer: Equatable, Sendable {
        public var current: String
        public var version: String
        public var tag: String
        public var notesURL: URL?
        public var releasesURL: URL?
        public var source: String?
        public var kind: String
        public var asset: Asset
        public var path: String?
        public var isHotfix: Bool { kind == "brain_patch" }
        public init(current: String, version: String, tag: String, notesURL: URL?, releasesURL: URL?,
                    asset: Asset, path: String?, source: String? = nil, kind: String = "installer") {
            self.current = current
            self.version = version
            self.tag = tag
            self.notesURL = notesURL
            self.releasesURL = releasesURL
            self.source = source
            self.kind = kind
            self.asset = asset
            self.path = path
        }
    }

    public enum Outcome: Equatable, Sendable {
        case available(Offer)
        case downloaded(Offer)
        case applied(Offer)
        case upToDate(String)
        /// This build ships no update key: nothing can be verified, nothing was asked.
        case noKey(String, releasesURL: URL?)
        case noBuild(String)
        case failed(String, releases: URL?)
    }

    public struct HotfixStatus: Decodable, Equatable, Sendable {
        public var bundled_version: String
        public var deps_sha256: String
        public var patch_version: String?
        public var effective_version: String
        public var patch_healthy: Bool
        public var patch_failures: Int
    }

    public struct HotfixHealth: Decodable, Equatable, Sendable {
        public var status: String
        public var version: String?
        public var from_version: String?
        public var to_version: String?
        public var failures: Int?
    }

    struct Raw: Decodable {
        var status: String
        var kind: String?
        var current: String?
        var version: String?
        var tag: String?
        var notes_url: String?
        var releases_url: String?
        var source: String?
        var asset: Asset?
        var path: String?
        var patch_dir: String?
        var message: String?
        var error: String?
    }

    public static let unreadable = tr("无法读取更新检查结果，请稍后再试。", "StarDive could not read the update check's answer. Try again later.")

    public static let allowedHosts: Set<String> = [
        "github.com",
        "starixs.com",
        "www.starixs.com",
        "downloads.starixs.com",
        "starixs-downloads.oss-cn-hangzhou.aliyuncs.com",
    ]

    /// Allow only official `https://` release/notes URLs on `allowedHosts`
    /// (without embedded credentials, percent-encoded host characters, invalid
    /// DNS labels, or non-443 ports), plus `http://`/`https://` loopback test
    /// feeds (`127.0.0.0/8`, `localhost`, `::1`).
    public static func validatedURL(_ raw: String?) -> URL? {
        guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty,
              let components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(),
              scheme == "https" || scheme == "http",
              components.user == nil, components.password == nil,
              let rawHost = components.host, !rawHost.isEmpty,
              let encodedHost = components.percentEncodedHost,
              !encodedHost.contains("%")
        else { return nil }

        let unbracketed = rawHost.trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        let stripped = unbracketed.hasSuffix(".") ? String(unbracketed.dropLast()) : unbracketed
        guard !stripped.isEmpty, !stripped.hasPrefix("."), !stripped.contains("..") else { return nil }
        let host = stripped.lowercased()

        if Disclosure.isLoopback(host: unbracketed) || host == "localhost" {
            let normalizedEncoded = encodedHost.trimmingCharacters(in: CharacterSet(charactersIn: "[]")).lowercased()
            guard normalizedEncoded == unbracketed.lowercased(),
                  components.port.map({ (1...65535).contains($0) }) ?? true
            else { return nil }
            return components.url
        }

        guard scheme == "https",
              encodedHost == rawHost,
              components.port == nil || components.port == 443
        else { return nil }
        let labels = host.split(separator: ".", omittingEmptySubsequences: false)
        let validLabels = !labels.isEmpty && labels.allSatisfy { label in
            guard !label.isEmpty, !label.hasPrefix("-"), !label.hasSuffix("-") else { return false }
            return label.unicodeScalars.allSatisfy { s in
                (s.value >= 0x61 && s.value <= 0x7A)
                    || (s.value >= 0x30 && s.value <= 0x39)
                    || s.value == 0x2D
            }
        }
        guard validLabels, allowedHosts.contains(host) else { return nil }
        return components.url
    }

    /// Parse the one JSON object `update check|download --json` prints. Any
    /// surprise is a plain failure, and an offer that is not strictly newer
    /// than `current` is refused here too.
    public static func parse(_ data: Data, current: String) -> Outcome {
        let line = String(decoding: data, as: UTF8.self).split(separator: "\n").last { $0.hasPrefix("{") }
        guard let line, let raw = try? JSONDecoder().decode(Raw.self, from: Data(line.utf8)) else {
            return .failed(unreadable, releases: nil)
        }
        let releases = validatedURL(raw.releases_url)
        switch raw.status {
        case "up_to_date": return .upToDate(raw.message ?? tr("StarDive 已是最新版本。", "StarDive is up to date."))
        case "no_key": return .noKey(raw.message ?? tr("当前构建不支持自动验证更新。", "This build cannot verify updates."), releasesURL: releases)
        case "no_build": return .noBuild(raw.message ?? tr("暂无适用于当前 Mac 的版本。", "There is no build for this Mac."))
        case "error": return .failed(raw.error ?? unreadable, releases: releases)
        case "available", "downloaded", "applied":
            let kind = raw.kind ?? "installer"
            guard kind == "installer" || kind == "brain_patch",
                  let v = raw.version, let tag = raw.tag, let asset = raw.asset, tag == "v" + v,
                  asset.size > 0, asset.sha256.count == 64 else { return .failed(unreadable, releases: releases) }
            if kind == "installer" {
                guard Version(v) != nil else { return .failed(unreadable, releases: releases) }
            } else {
                guard PatchVersion(v) != nil else { return .failed(unreadable, releases: releases) }
            }
            guard isNewerPatch(v, than: current) else {
                return .failed(tr("安装包版本不高于当前版本 \(current)，已拒绝安装。", "The update would not be newer than \(current), so it was refused."), releases: releases)
            }
            let fileOrDir = raw.status == "applied" ? raw.patch_dir : raw.path
            let offer = Offer(current: current, version: v, tag: tag, notesURL: validatedURL(raw.notes_url),
                              releasesURL: releases, asset: asset, path: fileOrDir, source: raw.source, kind: kind)
            if raw.status == "available" { return .available(offer) }
            if raw.status == "applied" {
                guard kind == "brain_patch", let p = fileOrDir, p.hasPrefix("/") else {
                    return .failed(unreadable, releases: releases)
                }
                return .applied(offer)
            }
            guard let p = raw.path, p.hasPrefix("/") else { return .failed(unreadable, releases: releases) }
            return .downloaded(offer)
        default:
            return .failed(unreadable, releases: releases)
        }
    }

    /// Download progress line on stderr: {"progress": N, "total": M}.
    public static func progress(_ line: String) -> (done: Int64, total: Int64)? {
        struct P: Decodable { var progress: Int64; var total: Int64 }
        guard let p = try? JSONDecoder().decode(P.self, from: Data(line.utf8)), p.total > 0 else { return nil }
        return (p.progress, p.total)
    }

    // MARK: - Commands

    public static let module = ["-m", "freefall.cli", "update"]

    public static func checkArguments(current: String) -> [String] {
        module + ["check", "--json", "--current", current, "--platform", "macos-arm64"]
    }

    public static func checkWithHotfixArguments(current: String, shellVersion: String, patchRoot: String? = nil) -> [String] {
        var args = checkArguments(current: current) + ["--include-hotfix", "--shell-version", shellVersion]
        if let patchRoot, !patchRoot.isEmpty { args += ["--patch-root", patchRoot] }
        return args
    }

    public static func downloadArguments(current: String, to dir: String) -> [String] {
        module + ["download", "--json", "--progress", "--current", current, "--platform", "macos-arm64", "--to", dir]
    }

    public static func applyHotfixArguments(current: String, shellVersion: String, patchRoot: String? = nil) -> [String] {
        var args = module + ["apply-hotfix", "--json", "--progress", "--current", current,
                             "--platform", "macos-arm64", "--shell-version", shellVersion]
        if let patchRoot, !patchRoot.isEmpty { args += ["--patch-root", patchRoot] }
        return args
    }

    public static func hotfixStatusArguments(patchRoot: String? = nil) -> [String] {
        var args = module + ["hotfix-status", "--json"]
        if let patchRoot, !patchRoot.isEmpty { args += ["--patch-root", patchRoot] }
        return args
    }

    public static func hotfixHealthArguments(ok: Bool, patchRoot: String? = nil) -> [String] {
        var args = module + ["hotfix-health", "--json", ok ? "--ok" : "--failed"]
        if let patchRoot, !patchRoot.isEmpty { args += ["--patch-root", patchRoot] }
        return args
    }

    public static func parseHotfixStatus(_ data: Data) -> HotfixStatus? {
        guard let line = String(decoding: data, as: UTF8.self).split(separator: "\n").last(where: { $0.hasPrefix("{") })
        else { return nil }
        return try? JSONDecoder().decode(HotfixStatus.self, from: Data(line.utf8))
    }

    public static func parseHotfixHealth(_ data: Data) -> HotfixHealth? {
        guard let line = String(decoding: data, as: UTF8.self).split(separator: "\n").last(where: { $0.hasPrefix("{") })
        else { return nil }
        return try? JSONDecoder().decode(HotfixHealth.self, from: Data(line.utf8))
    }

    // MARK: - When to check and when to install

    public enum Trigger: Equatable, Sendable {
        case user  // "Check for Updates..."
        case daily  // Settings > Startup, off by default
    }

    /// Whether the daily check should ask GitHub now. Off (the default):
    /// never. On: at most once a day. A user click always checks.
    public static func shouldCheck(_ trigger: Trigger, dailyOptIn: Bool, lastCheck: Date?, now: Date = Date()) -> Bool {
        switch trigger {
        case .user: return true
        case .daily:
            guard dailyOptIn else { return false }
            guard let last = lastCheck else { return true }
            return now.timeIntervalSince(last) >= 24 * 3600 || now < last
        }
    }

    /// What the app does with a check's answer. The daily check only tells
    /// the user; it never downloads on its own.
    public enum Next: Equatable, Sendable {
        case askToDownload
        case notifyOnly
        case tellUser(String)
        case stayQuiet
    }

    public static func next(after outcome: Outcome, trigger: Trigger) -> Next {
        switch (outcome, trigger) {
        case (.available, .user): return .askToDownload
        case (.available, .daily): return .notifyOnly
        case (.upToDate(let m), .user), (.noBuild(let m), .user), (.failed(let m, _), .user), (.noKey(let m, _), .user):
            return .tellUser(m)
        case (.downloaded, _): return .askToDownload
        default: return .stayQuiet
        }
    }

    public enum InstallGate: Equatable, Sendable {
        case ready
        case waitForTask(String)
    }

    public static let stopTaskFirst = tr("请先停止当前任务，StarDive 需要重启以安装更新。", "Stop the current task first. StarDive restarts to install the update.")

    /// Restarting stops the brain and the session: never while a task runs.
    public static func installGate(taskRunning: Bool) -> InstallGate {
        taskRunning ? .waitForTask(stopTaskFirst) : .ready
    }

    // MARK: - Running the brain

    /// Runs the updater command and returns its stdout. Progress lines on
    /// stderr go to `progress`. Kills it after `timeout`.
    public struct Runner {
        public var executable: String
        public var prefix: [String]  // interpreter flags or `uv run ... python`
        public var environment: [String: String]
        public init(executable: String, prefix: [String], environment: [String: String] = ProcessInfo.processInfo.environment) {
            self.executable = executable
            self.prefix = prefix
            self.environment = environment
        }

        /// From BrainLaunch's interpreter search: `-I` keeps the user's Python setup out.
        public init(command: BrainLaunch.Command, environment: [String: String] = ProcessInfo.processInfo.environment) {
            let python = command.arguments.prefix { $0 != "-m" }
            var flags = Array(python)
            if !flags.contains("-I") && command.arguments.first != "run" { flags.insert("-I", at: 0) }
            self.init(executable: command.executable, prefix: flags, environment: environment)
        }

        public func run(_ arguments: [String], timeout: TimeInterval,
                        progress: @escaping (Int64, Int64) -> Void = { _, _ in }) -> Data? {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: executable)
            p.arguments = prefix + arguments
            var env = environment
            env["PYTHONUNBUFFERED"] = "1"
            p.environment = env
            let out = Pipe(), err = Pipe()
            p.standardOutput = out
            p.standardError = err
            p.standardInput = FileHandle.nullDevice
            let outRead = out.fileHandleForReading
            let errRead = err.fileHandleForReading
            defer {
                outRead.readabilityHandler = nil
                errRead.readabilityHandler = nil
                try? outRead.close()
                try? errRead.close()
            }
            var collected = Data()
            let lock = NSLock()
            outRead.readabilityHandler = { h in
                guard let d = try? h.read(upToCount: 65536), !d.isEmpty else {
                    h.readabilityHandler = nil
                    return
                }
                lock.lock(); collected.append(d); lock.unlock()
            }
            var pending = ""
            func lines(_ d: Data, flush: Bool) {
                lock.lock()
                pending += String(decoding: d, as: UTF8.self)
                if flush { pending += "\n" }
                var found: [(Int64, Int64)] = []
                while let nl = pending.firstIndex(of: "\n") {
                    let line = String(pending[..<nl])
                    pending = String(pending[pending.index(after: nl)...])
                    if let pr = UpdateCheck.progress(line) { found.append((pr.done, pr.total)) }
                }
                lock.unlock()
                for (d, t) in found { progress(d, t) }
            }
            errRead.readabilityHandler = { h in
                guard let d = try? h.read(upToCount: 65536), !d.isEmpty else {
                    h.readabilityHandler = nil
                    return
                }
                lines(d, flush: false)
            }
            do {
                try p.run()
            } catch {
                try? out.fileHandleForWriting.close()
                try? err.fileHandleForWriting.close()
                return nil
            }
            try? out.fileHandleForWriting.close()
            try? err.fileHandleForWriting.close()
            let deadline = Date().addingTimeInterval(timeout)
            while p.isRunning && Date() < deadline { Thread.sleep(forTimeInterval: 0.05) }
            if p.isRunning {
                p.terminate()
                let killDeadline = Date().addingTimeInterval(0.5)
                while p.isRunning && Date() < killDeadline {
                    Thread.sleep(forTimeInterval: 0.05)
                }
                if p.isRunning && p.processIdentifier > 0 {
                    kill(p.processIdentifier, SIGKILL)
                }
                p.waitUntilExit()
                return nil
            }
            p.waitUntilExit()
            outRead.readabilityHandler = nil
            errRead.readabilityHandler = nil
            let rest = (try? outRead.readToEnd()) ?? Data()
            lines((try? errRead.readToEnd()) ?? Data(), flush: true)
            lock.lock(); defer { lock.unlock() }
            return collected + rest
        }

        public func check(current: String, timeout: TimeInterval = 60) -> Outcome {
            guard let d = run(UpdateCheck.checkArguments(current: current), timeout: timeout) else {
                return .failed(tr("检查更新超时或失败，请稍后重试。", "The update check did not finish. Try again later."), releases: nil)
            }
            return UpdateCheck.parse(d, current: current)
        }

        public func checkWithHotfix(current: String, shellVersion: String, patchRoot: String? = nil,
                                    timeout: TimeInterval = 60) -> Outcome {
            let args = UpdateCheck.checkWithHotfixArguments(current: current, shellVersion: shellVersion, patchRoot: patchRoot)
            guard let d = run(args, timeout: timeout) else {
                return .failed(tr("检查更新超时或失败，请稍后重试。", "The update check did not finish. Try again later."), releases: nil)
            }
            return UpdateCheck.parse(d, current: current)
        }

        public func download(current: String, to dir: String, timeout: TimeInterval = 1800,
                             progress: @escaping (Int64, Int64) -> Void = { _, _ in }) -> Outcome {
            guard let d = run(UpdateCheck.downloadArguments(current: current, to: dir), timeout: timeout,
                              progress: progress) else {
                return .failed(tr("更新包下载未完成，请稍后重试。", "The download did not finish. Try again later."), releases: nil)
            }
            return UpdateCheck.parse(d, current: current)
        }

        public func applyHotfix(current: String, shellVersion: String, patchRoot: String? = nil,
                                timeout: TimeInterval = 300,
                                progress: @escaping (Int64, Int64) -> Void = { _, _ in }) -> Outcome {
            let args = UpdateCheck.applyHotfixArguments(current: current, shellVersion: shellVersion, patchRoot: patchRoot)
            guard let d = run(args, timeout: timeout, progress: progress) else {
                return .failed(tr("快速更新未完成，请稍后重试。", "The quick update did not finish. Try again later."), releases: nil)
            }
            return UpdateCheck.parse(d, current: current)
        }

        public func hotfixStatus(patchRoot: String? = nil, timeout: TimeInterval = 15) -> HotfixStatus? {
            guard let d = run(UpdateCheck.hotfixStatusArguments(patchRoot: patchRoot), timeout: timeout) else { return nil }
            return UpdateCheck.parseHotfixStatus(d)
        }

        public func recordHotfixHealth(ok: Bool, patchRoot: String? = nil, timeout: TimeInterval = 15) -> HotfixHealth? {
            guard let d = run(UpdateCheck.hotfixHealthArguments(ok: ok, patchRoot: patchRoot), timeout: timeout) else { return nil }
            return UpdateCheck.parseHotfixHealth(d)
        }
    }
}
