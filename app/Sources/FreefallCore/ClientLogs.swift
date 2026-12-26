import Darwin
import Foundation
import OSLog

/// Lightweight, privacy-safe rolling client log for macOS (`~/Library/Logs/StarDive/client.log`)
/// mirrored to unified `OSLog.Logger` by category.
///
/// Every written line passes through `BrainLaunch.redact` before leaving memory,
/// keeps permissions at `0600`, rotates at `maxFileBytes` (default 5 MB, 3 backups),
/// and never logs keys, user text, or screen content.
public final class ClientLogStore: @unchecked Sendable {
    public enum Category: String, CaseIterable, Sendable {
        case session
        case audio
        case capture
        case input
        case keychain
        case brain
        case general
    }

    public enum Level: String, Sendable {
        case info
        case warning
        case error
    }

    public static let defaultMaxFileBytes = 5 * 1024 * 1024
    public static let defaultKeptRotations = 3
    public static let maxMessageLength = 512
    public static let linePrefix = "stardive.client "
    public static let shared = ClientLogStore()

    public static var defaultLogURL: URL {
        let dir = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Logs/StarDive")
        return dir.appendingPathComponent("client.log")
    }

    public let logURL: URL
    public let maxFileBytes: Int
    public let keepRotations: Int
    private let mirrorToOSLog: Bool
    private let queue = DispatchQueue(label: "com.starixs.StarDive.client-logs", qos: .utility)
    private let loggers: [Category: Logger]
    private static let formatterLock = NSLock()
    private static let timestampFormatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        f.timeZone = TimeZone(secondsFromGMT: 0)
        return f
    }()

    public init(
        logURL: URL = ClientLogStore.defaultLogURL,
        maxFileBytes: Int = ClientLogStore.defaultMaxFileBytes,
        keepRotations: Int = ClientLogStore.defaultKeptRotations,
        mirrorToOSLog: Bool = true
    ) {
        self.logURL = logURL
        self.maxFileBytes = max(256, maxFileBytes)
        self.keepRotations = max(0, keepRotations)
        self.mirrorToOSLog = mirrorToOSLog
        var map: [Category: Logger] = [:]
        for cat in Category.allCases {
            map[cat] = Logger(subsystem: "com.starixs.StarDive", category: cat.rawValue)
        }
        self.loggers = map
    }

    /// Formats a single redacted log line without writing to disk (testable).
    public static func formatLine(
        category: Category,
        level: Level,
        message: String,
        secrets: [String] = [],
        date: Date = Date()
    ) -> String {
        let singleLine = message
            .replacingOccurrences(of: "\r\n", with: " ")
            .replacingOccurrences(of: "\r", with: " ")
            .replacingOccurrences(of: "\n", with: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let redacted = BrainLaunch.redact(singleLine, secrets: secrets)
        let bounded = redacted.count > maxMessageLength
            ? String(redacted.prefix(maxMessageLength - 1)) + "…"
            : redacted
        let ts = formatterLock.withLock { timestampFormatter.string(from: date) }
        return "\(linePrefix)\(ts) [\(level.rawValue.uppercased())] [\(category.rawValue)] \(bounded)"
    }

    /// Enqueue a redacted diagnostic log entry asynchronously so callers on
    /// `CGEventTap`, audio, or capture threads never block on regex redaction or disk I/O.
    public func log(
        _ category: Category,
        level: Level = .info,
        _ message: String,
        secrets: [String] = []
    ) {
        let now = Date()
        queue.async { [self] in
            let line = Self.formatLine(category: category, level: level, message: message, secrets: secrets, date: now)
            if mirrorToOSLog, let logger = loggers[category] {
                switch level {
                case .info: logger.info("\(line, privacy: .public)")
                case .warning: logger.warning("\(line, privacy: .public)")
                case .error: logger.error("\(line, privacy: .public)")
                }
            }
            appendLocked(Data((line + "\n").utf8))
        }
    }

    /// Wait for all previously enqueued log writes to reach disk.
    public func flush() {
        queue.sync {}
    }

    /// Read at most the trailing `maxBytes` of this store's active `client.log`
    /// using `FileHandle.seek`, without loading the whole file into memory.
    public func readTail(maxBytes: Int = 64 * 1024) -> String {
        flush()
        return Self.readTail(from: logURL, maxBytes: maxBytes) ?? ""
    }

    /// Returns `(filename, tailText)` for `client.log` and any rotated backups
    /// that exist on disk, newest first, each bounded by `maxBytes`.
    public func logsForReport(maxBytes: Int = 64 * 1024) -> [(name: String, text: String)] {
        flush()
        let urls = [logURL] + BrainLogs.previous(logURL, keep: keepRotations)
        return urls.compactMap { url in
            guard let text = Self.readTail(from: url, maxBytes: maxBytes), !text.isEmpty else { return nil }
            return (url.lastPathComponent, text)
        }
    }

    /// True if `url`'s final path component is a symbolic link (`lstat`).
    static func isSymlink(_ url: URL) -> Bool {
        var st = stat()
        guard lstat(url.path, &st) == 0 else { return false }
        return (st.st_mode & S_IFMT) == S_IFLNK
    }

    /// Read only the last `maxBytes` bytes of any regular log file using `FileHandle.seek`
    /// and bounded `read(upToCount:)`. Refuses symlinks (`O_NOFOLLOW`) and returns `nil`
    /// when the file does not exist or cannot be opened.
    public static func readTail(from url: URL, maxBytes: Int) -> String? {
        guard maxBytes > 0 else { return "" }
        let fd = open(url.path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW)
        guard fd >= 0 else { return nil }
        var st = stat()
        guard fstat(fd, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG else {
            close(fd)
            return nil
        }
        let fh = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        guard let endOffset = try? fh.seekToEnd() else { return nil }
        if endOffset == 0 { return "" }
        let limit = UInt64(maxBytes)
        let startOffset = endOffset > limit ? endOffset - limit : 0
        do {
            try fh.seek(toOffset: startOffset)
            guard var data = try fh.read(upToCount: maxBytes) else { return "" }
            if startOffset > 0 {
                // Skip leading UTF-8 continuation bytes if the byte offset sliced a multi-byte character.
                while let first = data.first, (first & 0xC0) == 0x80 {
                    data.removeFirst()
                }
            }
            return String(decoding: data, as: UTF8.self)
        } catch {
            return nil
        }
    }

    private func hasAnySymlink(in dir: URL) -> Bool {
        if Self.isSymlink(dir) || Self.isSymlink(logURL) { return true }
        for rotated in BrainLogs.previous(logURL, keep: keepRotations) where Self.isSymlink(rotated) {
            return true
        }
        return false
    }

    private func appendLocked(_ payload: Data) {
        let fm = FileManager.default
        let dir = logURL.deletingLastPathComponent()
        if Self.isSymlink(dir) { return }
        if !fm.fileExists(atPath: dir.path) {
            try? fm.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        }
        if hasAnySymlink(in: dir) { return }
        var st = stat()
        let currentSize = (lstat(logURL.path, &st) == 0 && (st.st_mode & S_IFMT) == S_IFREG) ? Int(st.st_size) : 0
        if currentSize > 0 && currentSize + payload.count > maxFileBytes {
            if hasAnySymlink(in: dir) { return }
            BrainLogs.rotate(logURL, keep: keepRotations, fm: fm)
            if hasAnySymlink(in: dir) { return }
        }
        let fd = open(logURL.path, O_CREAT | O_WRONLY | O_APPEND | O_CLOEXEC | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { return }
        defer { close(fd) }
        var openStat = stat()
        guard fstat(fd, &openStat) == 0, (openStat.st_mode & S_IFMT) == S_IFREG else { return }
        _ = fchmod(fd, 0o600)
        payload.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            var written = 0
            while written < raw.count {
                let n = Darwin.write(fd, base.advanced(by: written), raw.count - written)
                if n > 0 {
                    written += n
                } else if n < 0 && errno == EINTR {
                    continue
                } else {
                    break
                }
            }
        }
    }
}

/// Convenience namespace for logging to `ClientLogStore.shared` and reading file tails.
public enum ClientLogs {
    public static var shared: ClientLogStore { ClientLogStore.shared }

    public static func log(
        _ category: ClientLogStore.Category,
        level: ClientLogStore.Level = .info,
        _ message: String,
        secrets: [String] = []
    ) {
        ClientLogStore.shared.log(category, level: level, message, secrets: secrets)
    }

    public static func readTail(maxBytes: Int = 64 * 1024) -> String {
        ClientLogStore.shared.readTail(maxBytes: maxBytes)
    }

    public static func readTail(from url: URL, maxBytes: Int) -> String? {
        ClientLogStore.readTail(from: url, maxBytes: maxBytes)
    }
}
