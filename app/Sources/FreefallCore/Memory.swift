import Foundation

/// A small local memory of the user's recent tasks and stated preferences.
///
/// Stored only in `~/.stardive/memory.json` (folder 0700, file 0600). It
/// leaves the Mac only inside the planner prompt sent to the model the user
/// chose (`memory.set`, PROTOCOL.md). Viewable and clearable in Settings.
public final class MemoryStore {
    public struct Entry: Codable, Equatable, Sendable, Identifiable {
        public var text: String
        public var at: Date
        // Settings reloads these IDs from ISO 8601 dates stored with whole-second precision.
        public var id: String { "\(at.timeIntervalSince1970.rounded(.down))|\(text)" }
        public init(text: String, at: Date) {
            self.text = text
            self.at = at
        }
    }

    public struct Contents: Codable, Equatable, Sendable {
        public var version = 1
        public var tasks: [Entry] = []
        public var preferences: [Entry] = []
        public init() {}
        public var isEmpty: Bool { tasks.isEmpty && preferences.isEmpty }
    }

    public static let maxTasks = 12
    public static let maxPreferences = 12
    public static let maxEntryChars = 200
    public static let maxContextChars = 1_500

    public let directory: URL
    public var url: URL { directory.appendingPathComponent("memory.json") }
    public private(set) var contents = Contents()

    public static var defaultDirectory: URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".stardive")
    }

    public init(directory: URL = MemoryStore.defaultDirectory) {
        self.directory = directory
        contents = load()
    }

    public func load() -> Contents {
        guard let d = try? Data(contentsOf: url) else { return Contents() }
        return (try? JSONDecoder.memory.decode(Contents.self, from: d)) ?? Contents()
    }

    /// Record a task the user asked for, plus the preference it states, if any.
    public func record(task: String, at now: Date = Date()) {
        guard let t = Self.clean(task) else { return }
        contents.tasks.removeAll { $0.text.caseInsensitiveCompare(t) == .orderedSame }
        contents.tasks.insert(Entry(text: t, at: now), at: 0)
        contents.tasks = Array(contents.tasks.prefix(Self.maxTasks))
        if let p = Self.statedPreference(in: task).flatMap(Self.clean) {
            contents.preferences.removeAll { $0.text.caseInsensitiveCompare(p) == .orderedSame }
            contents.preferences.insert(Entry(text: p, at: now), at: 0)
            contents.preferences = Array(contents.preferences.prefix(Self.maxPreferences))
        }
        try? save()
    }

    /// Add one user-stated preference directly (Settings > Privacy > Memory).
    /// Returns false when empty or filtered as sensitive.
    @discardableResult
    public func addPreference(_ text: String, at now: Date = Date()) -> Bool {
        let extracted = Self.statedPreference(in: text) ?? text
        guard let p = Self.clean(extracted) else { return false }
        contents.preferences.removeAll { $0.text.caseInsensitiveCompare(p) == .orderedSame }
        contents.preferences.insert(Entry(text: p, at: now), at: 0)
        contents.preferences = Array(contents.preferences.prefix(Self.maxPreferences))
        try? save()
        return true
    }

    /// Replace one stored preference by id (Settings > Privacy > Memory).
    /// Returns false when not found, empty, or filtered as sensitive.
    @discardableResult
    public func updatePreference(id: String, text: String, at now: Date = Date()) -> Bool {
        guard let idx = contents.preferences.firstIndex(where: { $0.id == id }) else { return false }
        let extracted = Self.statedPreference(in: text) ?? text
        guard let p = Self.clean(extracted) else { return false }
        let previous = contents.preferences
        contents.preferences[idx] = Entry(text: p, at: now)
        var kept: [Entry] = []
        for (i, entry) in contents.preferences.enumerated() {
            if i != idx && entry.text.caseInsensitiveCompare(p) == .orderedSame { continue }
            kept.append(entry)
        }
        contents.preferences = Array(kept.prefix(Self.maxPreferences))
        do {
            try save()
            return true
        } catch {
            contents.preferences = previous
            return false
        }
    }

    /// Remove one stored preference by id. Deletes memory.json when nothing remains.
    @discardableResult
    public func removePreference(id: String) -> Bool {
        let before = contents.preferences.count
        contents.preferences.removeAll { $0.id == id }
        guard contents.preferences.count != before else { return false }
        persistOrClear()
        return true
    }

    /// Remove one stored recent task by id. Deletes memory.json when nothing remains.
    @discardableResult
    public func removeTask(id: String) -> Bool {
        let before = contents.tasks.count
        contents.tasks.removeAll { $0.id == id }
        guard contents.tasks.count != before else { return false }
        persistOrClear()
        return true
    }

    private func persistOrClear() {
        if contents.isEmpty {
            try? clear()
        } else {
            try? save()
        }
    }

    public func clear() throws {
        contents = Contents()
        if FileManager.default.fileExists(atPath: url.path) { try FileManager.default.removeItem(at: url) }
    }

    /// Write with 0600 in a 0700 folder; refuses a folder another user owns or can write.
    public func save() throws {
        let fm = FileManager.default
        if !fm.fileExists(atPath: directory.path) {
            try fm.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        }
        let attrs = try fm.attributesOfItem(atPath: directory.path)
        let owner = (attrs[.ownerAccountID] as? NSNumber)?.uint32Value
        let mode = (attrs[.posixPermissions] as? NSNumber)?.intValue ?? 0
        guard owner == getuid(), mode & 0o022 == 0 else { throw MemoryError.folderNotPrivate }
        let data = try JSONEncoder.memory.encode(contents)
        let tmp = directory.appendingPathComponent(".memory.json.tmp")
        try? fm.removeItem(at: tmp)
        guard fm.createFile(atPath: tmp.path, contents: data, attributes: [.posixPermissions: 0o600]) else {
            throw MemoryError.writeFailed
        }
        if fm.fileExists(atPath: url.path) {
            _ = try fm.replaceItemAt(url, withItemAt: tmp)
        } else {
            try fm.moveItem(at: tmp, to: url)
        }
        try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }

    /// The short context the planner gets ("" when empty).
    public func context() -> String { Self.context(contents) }

    public static func context(_ c: Contents) -> String {
        guard !c.isEmpty else { return "" }
        var lines: [String] = []
        if !c.preferences.isEmpty { lines.append("Stated preferences: " + c.preferences.map(\.text).joined(separator: " | ")) }
        if !c.tasks.isEmpty { lines.append("Recent tasks (newest first): " + c.tasks.map(\.text).joined(separator: " | ")) }
        return lines.joined(separator: "\n").prefixScalars(maxContextChars)  // well under WireLimits.memoryChars
    }

    /// "Remember that I use Arc", "I prefer dark mode", "always reply in French",
    /// "记住我用飞书", "以后都用中文回复", "我习惯暗黑模式".
    public static func statedPreference(in text: String) -> String? {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return nil }
        let lower = t.lowercased()
        for p in ["remember that ", "remember: ", "remember "] where lower.hasPrefix(p) {
            let body = String(t.dropFirst(p.count)).trimmingCharacters(in: .whitespacesAndNewlines)
            return body.isEmpty ? nil : body
        }
        for p in ["i prefer ", "i always ", "i never ", "i like ", "i use ", "call me ", "always ", "never ", "my name is "]
        where lower.hasPrefix(p) {
            return t
        }
        for p in ["请帮我记住", "帮我记住", "请记住", "记住", "记一下", "备忘"] where t.hasPrefix(p) {
            let rest = String(t.dropFirst(p.count))
                .trimmingCharacters(in: CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: ":：,，")))
            return rest.isEmpty ? nil : rest
        }
        for p in [
            "我习惯", "我喜欢", "我偏好", "我常用", "我平时用", "我一般用", "我通常",
            "以后都", "以后请", "以后用", "以后别", "以后不要",
            "总是", "始终", "永远", "默认", "叫我", "请叫我", "我叫", "我的名字是",
        ] where t.hasPrefix(p) {
            return t.count > p.count ? t : nil
        }
        return nil
    }

    private static let sensitiveKeywords = [
        "password", "passwd", "passcode", "api key", "api_key", "apikey",
        "secret", "token", "private key", "private_key", "credential",
        "密码", "口令", "验证码", "密钥", "令牌", "私钥", "助记词", "银行卡号", "身份证号",
    ]

    private static let secretTokenPrefixes = [
        "sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "akia", "eyj",
    ]

    /// One line, capped, with anything that looks like a key or password dropped.
    static func clean(_ text: String) -> String? {
        let words = text.split(whereSeparator: \.isWhitespace).map(String.init).filter { !looksSecret($0) }
        let lower = text.lowercased()
        if sensitiveKeywords.contains(where: lower.contains) { return nil }
        let t = words.joined(separator: " ")
        guard !t.isEmpty else { return nil }
        return String(t.prefix(maxEntryChars))
    }

    static func looksSecret(_ w: String) -> Bool {
        let core = w.trimmingCharacters(in: .punctuationCharacters)
        let lower = core.lowercased()
        if core.count >= 10, secretTokenPrefixes.contains(where: { lower.hasPrefix($0) }) { return true }
        guard core.count >= 20 else { return false }
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_./+="))
        guard core.unicodeScalars.allSatisfy(allowed.contains) else { return false }
        return core.contains(where: \.isNumber) && core.contains(where: \.isLetter)
    }
}

public enum MemoryError: Error, Equatable { case folderNotPrivate, writeFailed }

/// Which task updates go into memory: only tasks the user started (typed,
/// spoken or re-activated) that actually finished (`state == "done"` and not
/// waiting for more input), with memory on and outside the first-run dry run.
/// Stopped, failed, interrupted or model-added tasks never become stored tasks
/// or preferences.
public enum MemoryPolicy {
    public static func remembers(_ t: TaskUpdated, memoryOn: Bool, firstRun: Bool) -> Bool {
        memoryOn && !firstRun && t.startedByUser && t.state == "done" && t.needs_input != true
    }
}

extension JSONEncoder {
    static var memory: JSONEncoder {
        let e = JSONEncoder()
        e.dateEncodingStrategy = .iso8601
        e.outputFormatting = [.prettyPrinted, .sortedKeys]
        return e
    }
}

extension JSONDecoder {
    static var memory: JSONDecoder {
        let d = JSONDecoder()
        d.dateDecodingStrategy = .iso8601
        return d
    }
}
