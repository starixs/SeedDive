import Darwin
import Foundation

/// Callback admission and stop share one lock. Only the serial queue touches
/// the recording or does I/O after initialization.
public final class LocalTestArchive: @unchecked Sendable {
    public let directory: URL
    private let queue = DispatchQueue(label: "StarDive.localArchive", qos: .utility)
    private let lock = NSLock()
    private let now: @Sendable () -> Double
    private let onFailure: @Sendable (String) -> Void
    private var accepting = true
    private var pending = 0
    private var bytes = 0
    private let timer: DispatchSourceTimer

    private let disk: ArchiveDirectory
    private var result: Result<URL, Error>?
    private var manifest: Manifest
    private var pcm = Data()
    private var burst = Data()
    private var burstEnd = 0
    private var silenceStart: Int?
    private var frames = [Frame]()
    private var events = [Event]()
    private var lastImage: Data?
    private var frameNumber = 0
    private var number = 1
    private var published = false
    private static let rate = 24_000
    private static let capacity = rate * 60
    private var start: Int { (number - 1) * Self.capacity }
    private var cursor: Int { start + pcm.count / 2 }

    private struct Manifest: Encodable {
        let started: String
        var state = "recording"
        var duration = 0.0
        var segments = [String]()
        var issue = ""
    }
    private struct Frame: Encodable { let t: Double, file: String }
    private struct Event: Encodable { let t: Double, kind: String, detail: String }
    private struct Part: Encodable {
        let start: Double, end: Double, audio: String
        let frames: [Frame]
        let events: [Event]
    }

    public convenience init(root: URL, page: String, onFailure: @escaping @Sendable (String) -> Void) throws {
        let origin = ContinuousClock.now
        try self.init(root: root, page: page, now: {
            let elapsed = origin.duration(to: .now).components
            return Double(elapsed.seconds) + Double(elapsed.attoseconds) / 1e18
        }, onFailure: onFailure)
    }

    init(root: URL, page: String, now: @escaping @Sendable () -> Double,
         onFailure: @escaping @Sendable (String) -> Void) throws {
        self.now = now
        self.onFailure = onFailure
        let stamp = ISO8601DateFormatter().string(from: Date())
        manifest = Manifest(started: stamp)
        let utc = stamp.filter { $0 != "-" && $0 != ":" }
        let id = UUID().uuidString.lowercased().filter { $0 != "-" }
        directory = root.appending(path: "run-\(utc)-\(id)", directoryHint: .isDirectory)
        disk = try ArchiveDirectory(directory)
        timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + 5, repeating: 5)
        timer.setEventHandler { [weak self] in
            self?.submit(0) { writer, time in
                // Allow an in-flight audio buffer to arrive before sealing silence.
                if !writer.burst.isEmpty {
                    guard writer.burstEnd <= Self.samples(time - 1) else { return }
                    try writer.flushBurst()
                }
                try writer.pad(to: max(0, Self.samples(time - 1)))
                if !writer.pcm.isEmpty { try writer.publish() }
            }
        }
        defer { timer.resume() }
        try index(replace: false)
        try disk.write(Data(page.utf8), "index.html")
    }

    deinit { timer.cancel() }

    private static func samples(_ time: Double) -> Int { Int((time * Double(rate)).rounded()) }

    public func recordAudio(_ pcm: Data) {
        guard !pcm.isEmpty else { return }
        submit(pcm.count) { writer, time in
            guard pcm.count.isMultiple(of: 2) else { throw CocoaError(.fileReadCorruptFile) }
            // A delayed callback can be the first of several queued packets.
            // Group only packets closer to simultaneous delivery than to
            // normal sample spacing. Slight overlaps are ordinary jitter.
            let end = Self.samples(time)
            let first = end - pcm.count / 2
            if !writer.burst.isEmpty && end - writer.burstEnd >= (end - first + 1) / 2 {
                try writer.flushBurst()
            }
            if !writer.burst.isEmpty || first - writer.cursor > Self.rate / 5 {
                writer.burstEnd = end
                writer.burst.append(pcm)
                if writer.burstEnd - writer.burst.count / 2 <= writer.cursor { try writer.flushBurst() }
            } else {
                try writer.writeAudio(pcm, first: first)
            }
        }
    }

    private func flushBurst() throws {
        guard !burst.isEmpty else { return }
        try writeAudio(burst, first: burstEnd - burst.count / 2)
        burst = Data()
    }

    private func writeAudio(_ data: Data, first: Int) throws {
        if silenceStart != nil || first - cursor > Self.rate / 5 { try pad(to: first) }
        if let gap { events.append(gap) }
        silenceStart = nil
        try append(data)
    }

    public func recordFrame(_ frame: CapturedFrame) {
        let jpeg = frame.jpeg
        submit(jpeg.count) { writer, time in
            guard jpeg != writer.lastImage else { return }
            writer.frameNumber += 1
            let file = "frame-\(writer.frameNumber).jpg"
            try writer.disk.write(jpeg, file)
            writer.lastImage = jpeg
            writer.frames.append(Frame(t: time, file: file))
        }
    }

    public func event(_ kind: String, detail: String) {
        if kind == "episode", detail.wholeMatch(of: #/ep-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}/#) == nil { return }
        submit(kind.utf8.count + detail.utf8.count) { writer, time in
            if kind == "scope" || kind == "hold" { writer.lastImage = nil }
            writer.events.append(Event(t: time, kind: kind, detail: detail))
        }
    }

    public func link(_ episodeID: String) { event("episode", detail: episodeID) }

    private func submit(_ size: Int, _ body: @escaping @Sendable (LocalTestArchive, Double) throws -> Void) {
        lock.withLock {
            guard accepting else { return }
            guard pending < 1024, size <= 32 * 1024 * 1024 - bytes else {
                accepting = false
                queue.async { self.fail(POSIXError(.ENOBUFS), "本机录制写入队列已满") }
                return
            }
            let time = now()
            pending += 1
            bytes += size
            queue.async {
                defer { self.lock.withLock { self.pending -= 1; self.bytes -= size } }
                guard self.result == nil else { return }
                do { try body(self, time) }
                catch { self.fail(error) }
            }
        }
    }

    private func fail(_ error: Error, _ issue: String = "本机录制写入失败") {
        guard result == nil else { return }
        lock.withLock { accepting = false }
        timer.cancel()
        result = .failure(error)
        manifest.state = "partial"
        manifest.issue = issue
        try? index()
        onFailure(issue)
    }

    public func finish() async throws -> URL {
        try await withCheckedThrowingContinuation { continuation in
            lock.withLock {
                accepting = false
                timer.cancel()
                let end = Self.samples(now())
                queue.async {
                    if let result = self.result { return continuation.resume(with: result) }
                    do {
                        try self.flushBurst()
                        try self.pad(to: end)
                        self.manifest.state = "closed"
                        if !self.pcm.isEmpty || !self.frames.isEmpty || !self.events.isEmpty || self.number == 1 {
                            try self.publish(final: true)
                        } else {
                            try self.index()
                        }
                        let url = self.directory.appending(path: "index.html")
                        self.result = .success(url)
                        continuation.resume(returning: url)
                    } catch {
                        self.fail(error)
                        continuation.resume(throwing: error)
                    }
                }
            }
        }
    }

    // An open gap is rendered afresh in each snapshot, committed once on
    // resumption and clipped to the current part so sealed files stay immutable.
    private var gap: Event? {
        guard let silenceStart, cursor - silenceStart > Self.rate / 5 else { return nil }
        let from = max(start, silenceStart)
        guard cursor > from else { return nil }
        let seconds = Double(cursor - from) / Double(Self.rate)
        return Event(t: Double(from) / Double(Self.rate), kind: "gap",
                     detail: String(format: "麦克风缺音 %.3f 秒", seconds))
    }

    private func pad(to sample: Int) throws {
        if cursor < sample && silenceStart == nil { silenceStart = cursor }
        while cursor < sample {
            try append(Data(count: min(Self.capacity, sample - cursor) * 2))
        }
    }

    private func append(_ data: Data) throws {
        var rest = data[...]
        while !rest.isEmpty {
            let count = min(Self.capacity * 2 - pcm.count, rest.count)
            pcm.append(rest.prefix(count))
            rest = rest.dropFirst(count)
            if pcm.count == Self.capacity * 2 {
                try publish()
                pcm.removeAll(keepingCapacity: true)
                number += 1
                published = false
            }
        }
    }

    private func index(replace: Bool = true) throws {
        let json = try JSONEncoder().encode(manifest)
        try disk.write(Data("window.STARDIVE_RUN=".utf8) + json + Data(";".utf8), "manifest.js", replace: replace)
    }

    private func publish(final: Bool = false) throws {
        let base = String(format: "part-%04d", number)
        let end = Double(cursor) / Double(Self.rate)
        var visible = events.filter { final || $0.t <= end }
        if let gap { visible.append(gap) }
        let part = Part(start: Double(start) / Double(Self.rate), end: end, audio: base + ".wav",
                        frames: frames.filter { final || $0.t <= end },
                        events: visible.sorted { $0.t < $1.t })
        let json = try JSONEncoder().encode(part)
        try disk.write(wav(), part.audio, replace: published)
        try disk.write(Data("window.STARDIVE_PART(".utf8) + json + Data(");".utf8), base + ".js", replace: published)
        if !published { manifest.segments.append(base + ".js") }
        published = true
        manifest.duration = end
        try index()
        if pcm.count == Self.capacity * 2 {
            frames.removeFirst(part.frames.count)
            events.removeAll { $0.t <= end }
        }
    }

    private func wav() -> Data {
        var data = Data("RIFF".utf8)
        func put<T: FixedWidthInteger>(_ value: T) {
            withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) }
        }
        put(UInt32(36 + pcm.count))
        data.append(contentsOf: "WAVEfmt ".utf8)
        put(UInt32(16))
        put(UInt16(1))
        put(UInt16(1))
        put(UInt32(Self.rate))
        put(UInt32(Self.rate * 2))
        put(UInt16(2))
        put(UInt16(16))
        data.append(contentsOf: "data".utf8)
        put(UInt32(pcm.count))
        data.append(pcm)
        return data
    }
}

/// Walk from / without following user-controlled symlinks. Keep the run
/// descriptor so a subsequent path swap cannot redirect media writes.
private final class ArchiveDirectory {
    private let fd: Int32

    init(_ url: URL) throws {
        guard url.isFileURL, url.host?.isEmpty != false, !url.path.contains("\0") else {
            throw CocoaError(.fileWriteInvalidFileName)
        }
        var parts = Array(url.pathComponents.dropFirst())
        // macOS exposes its temporary directories through these system links.
        if parts.first == "var" || parts.first == "tmp" { parts.insert("private", at: 0) }
        let flags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC
        var parent = open("/", flags)
        guard parent >= 0 else { throw Self.failure() }
        do {
            for (i, name) in parts.enumerated() {
                guard name != "..", name != "." else { throw CocoaError(.fileWriteInvalidFileName) }
                let run = i == parts.count - 1
                var child = run ? -1 : openat(parent, name, flags)
                if run || (child < 0 && errno == ENOENT) {
                    if mkdirat(parent, name, 0o700) != 0 && (run || errno != EEXIST) {
                        throw Self.failure()
                    }
                    child = openat(parent, name, flags)
                }
                guard child >= 0 else { throw Self.failure() }
                close(parent)
                parent = child
            }
            fd = parent
        } catch {
            close(parent)
            throw error
        }
    }

    deinit { close(fd) }

    private static func failure() -> POSIXError { POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }

    func write(_ data: Data, _ name: String, replace: Bool = false) throws {
        let temp = "." + UUID().uuidString
        let file = openat(fd, temp, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0o600)
        guard file >= 0 else { throw Self.failure() }
        let handle = FileHandle(fileDescriptor: file, closeOnDealloc: true)
        do {
            try handle.write(contentsOf: data)
            try handle.close()
            guard renameatx_np(fd, temp, fd, name, replace ? 0 : UInt32(RENAME_EXCL)) == 0 else {
                throw Self.failure()
            }
        } catch {
            unlinkat(fd, temp, 0)
            throw error
        }
    }
}
