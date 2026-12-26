import AppKit
import Foundation
import FreefallCore
import ScreenCaptureKit

/// Capture and scheduling for a frozen selection. Only masked JPEGs cross
/// the capture-queue boundary. Session changes always create a new group.
final class LinkedDisplayCapture {
    let stream: DisplayStream
    let clock: SessionClock
    /// All freshness decisions are on the same monotonic session timeline.
    /// Offline tests can drive acquisition and expiry without wall-clock sleeps.
    var timestamp: () -> Double
    private let options: CaptureOptions
    private var sources = [UInt32: ScreenCapturer]()
    private var held = Set<UInt32>()
    private var writing = false
    private var observer: NSObjectProtocol?
    private struct Sample {
        let frame: CapturedFrame
        var verified: Double
    }
    private struct Lookup {
        let id = UUID()
        let query: String
        let deadline: Double
        var remaining: [UInt32]
        var retried = Set<UInt32>()
        var checked: [UInt32: UInt32] = [:]
        var matches = [ScreenTextEvidence]()
    }
    private var reading = false
    // IDs only. Never retain pixels, OCR, grants or an old command across a hold.
    private var questionSources = [UInt32]()
    var isRecognizing: Bool { reading || lookup != nil }
    private var lookup: Lookup?
    private(set) var requestID = UUID()
    private(set) var needsScreenChoice = false
    var awaitingTarget: Bool { lookup != nil }
    var onTargetReady: () -> Void = {}
    private var latest = [UInt32: Sample]()
    private var cachedBytes = 0
    private let ocr = DispatchQueue(label: "com.starixs.StarDive.reference-text", qos: .userInitiated)
    var recognize: (CapturedFrame, ScreenLease, CaptureEpochs) -> ScreenTextEvidence? = { frame, lease, grants in
        try? ScreenTextEvidence.recognize(jpeg: frame.jpeg, display: lease.source,
                                          sequence: frame.seq, lease: lease, grants: grants)
    }
    var inventory: () -> DisplayTopology? = Displays.inventory
    var write: (MediaFrame, @escaping (Bool) -> Void) -> Void = { _, done in done(false) }
    var foreground: (CapturedFrame) -> Void = { _ in }
    var onHold: (SecureFieldMask.Hold?, Double) -> Void = { _, _ in }
    var onFailure: (String) -> Void = { _ in }
    var onMatches: ([UInt32]) -> Void = { _ in }
    var paused = false
    var active: ScreenCapturer? { sources[stream.selection.foreground] }

    init(_ selection: LinkedDisplays, options: CaptureOptions, clock: SessionClock) {
        self.stream = DisplayStream(selection, fps: options.maxFPS)
        self.clock = clock
        timestamp = clock.now
        self.options = options
    }

    /// A common start produces bursts of same-tick watchdog snapshots and
    /// AX probes. Start the input source first, then space the reference
    /// streams across one watchdog interval, never more than half a second.
    static func captureOffset(index: Int, count: Int, heartbeat: Double) -> Double {
        guard count > 1, (1..<count).contains(index), heartbeat.isFinite, heartbeat > 0 else { return 0 }
        return min(0.5, heartbeat / 2) * Double(index) / Double(count)
    }

    func start() {
        guard !stream.stopped, sources.isEmpty, options.mode == .screen, options.targetApp == nil,
              checkLayout() else { return }
        observer = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
        ) { [weak self] _ in
            _ = self?.checkLayout()
        }
        for id in stream.selection.sources {
            var config = options
            config.displayID = id
            config.emitTileGrid = false
            if id != stream.selection.foreground {
                config.maxFPS = 1
                config.makePreview = true
            }
            let c = ScreenCapturer(options: config, clock: clock) { [weak self] f in
                DispatchQueue.main.async { self?.receive(f, from: id) }
            }
            sources[id] = c
            c.holdReportAfter = 0
            c.onHold = { [weak self] why, since in
                DispatchQueue.main.async { self?.maskChanged(id, why: why, since: since) }
            }
            c.onError = { [weak self] note in
                DispatchQueue.main.async {
                    if note != ScreenCapturer.needsAccessibility { self?.fail("display_capture") }
                }
            }
            c.onStop = { [weak self] error in
                DispatchQueue.main.async { self?.failCapture(error) }
            }
        }
        Task { @MainActor [weak self] in
            guard let self, !self.stream.stopped else { return }
            do {
                let content = try await self.options.checkedContent()
                if !self.stream.stopped { self.startStreams(content) }
            } catch {
                self.failCapture(error)
            }
        }
    }

    private func failCapture(_ error: Error) {
        fail(ScreenCaptureInterruption.reason(for: error)?.sharingCode ?? "display_capture")
    }

    private func startStreams(_ content: SCShareableContent) {
        let ordered = stream.selection.sources
        let origin = DispatchTime.now()
        for (index, id) in ordered.enumerated() {
            let delay = Self.captureOffset(index: index, count: ordered.count, heartbeat: options.heartbeat)
            DispatchQueue.main.asyncAfter(deadline: origin + delay) { [weak self] in
                guard let self, self.checkLayout(), let source = self.sources[id], !source.stopped else { return }
                Task { @MainActor [weak self] in
                    do { try await source.start(content: content) }
                    catch { if !source.stopped { self?.failCapture(error) } }
                }
            }
        }
    }

    func stop() {
        if let observer { NotificationCenter.default.removeObserver(observer) }
        observer = nil
        reset(stop: true)
        for source in sources.values { source.stop() }
        sources.removeAll()
    }

    deinit {
        if let observer { NotificationCenter.default.removeObserver(observer) }
    }

    func reset(stop: Bool = false, duringHold: Bool = false) {
        if !duringHold || stop { endQuestion() }
        requestID = UUID()
        needsScreenChoice = false
        lookup = nil
        latest.removeAll()
        cachedBytes = 0
        stream.reset(at: timestamp(), stop: stop)
    }

    func maskChanged(_ id: UInt32, why: SecureFieldMask.Hold?, since: Double) {
        guard !stream.stopped, stream.grants.issue(id) != nil else { return }
        if let why {
            let first = held.isEmpty
            held.insert(id)
            if first {
                reset(duringHold: true)
                onHold(why, since)
            }
        } else if held.remove(id) != nil, held.isEmpty {
            reset(duringHold: true)
            if !questionSources.isEmpty { stream.prioritize(questionSources, at: timestamp()) }
            onHold(nil, since)
            refreshMissingViews()
        }
    }

    private func refreshMissingViews() {
        let ordered = stream.selection.sources
        for (index, id) in ordered.enumerated() {
            guard let lease = stream.grants.issue(id) else { continue }
            let delay = Self.captureOffset(index: index, count: ordered.count, heartbeat: options.heartbeat)
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                guard let self, !self.paused, self.held.isEmpty, self.stream.grants.admits(lease),
                      self.latest[id] == nil, let source = self.sources[id], self.checkLayout() else { return }
                source.queue.async { [weak source] in source?.quietTick(afterHold: true) }
            }
        }
    }

    private func fail(_ code: String) {
        guard !stream.stopped else { return }
        stop()
        onFailure(code)
    }

    func checkLayout() -> Bool {
        guard !stream.stopped else { return false }
        guard inventory() == stream.selection.layout else {
            fail("display_changed")
            return false
        }
        return true
    }

    func receive(_ frame: CapturedFrame, from id: UInt32) {
        guard !paused, held.isEmpty, !stream.stopped, let lease = stream.grants.issue(id),
              frame.display.id == id, checkLayout() else { return }
        guard stream.selection.layout.members[id]?.geometry == frame.display, !frame.cropped else {
            fail("display_changed")
            return
        }
        guard stream.enqueue(frame, lease: lease, at: timestamp()) else { return }
        // A byte-identical heartbeat verifies the same observation. Keep its
        // original sequence. A changed image, hold or regrant retires it.
        if latest[id]?.frame.jpeg == frame.jpeg {
            latest[id]?.verified = frame.ts
        } else {
            cachedBytes -= latest.removeValue(forKey: id)?.frame.jpeg.count ?? 0
            if cachedBytes + frame.jpeg.count <= 32_000_000 {
                var sample = frame
                sample.preview = nil
                latest[id] = Sample(frame: sample, verified: frame.ts)
                cachedBytes += sample.jpeg.count
            }
        }
        if lookup != nil && !reading { readNext() }
        pump()
    }

    private func pump() {
        let now = timestamp()
        guard !writing, !paused, held.isEmpty, !stream.stopped else { return }
        let layout = stream.selection.layout
        let valid = layout.generation == nil ? inventory() == layout : Displays.configurationGeneration == layout.generation
        guard valid else { return fail("display_changed") }
        guard let output = stream.next(at: now) else { return }
        writing = true
        write(output.media) { [weak self] ok in
            DispatchQueue.main.async {
                guard let self, !self.stream.stopped else { return }
                self.writing = false
                guard ok else { return self.fail("display_transport") }
                guard self.stream.grants.admits(output.lease) else { return self.pump() }
                self.stream.observe(bytes: output.media.payload.count, elapsed: self.timestamp() - now)
                if let frame = output.foreground, self.checkLayout() { self.foreground(frame) }
                self.pump()
            }
        }
    }

    func beginQuestion(_ text: String) {
        let selection = stream.selection
        let named = selection.mentioned(in: String(text.prefix(512))).filter { $0 != selection.foreground }
        let other = selection.sources.dropFirst().filter { !named.contains($0) }
        // The planner shows at most three individual references. If it
        // needs to recheck a reply after a hold, send those details first.
        questionSources = Array((named + other).prefix(3))
        prioritize(text)
    }

    func endQuestion() { questionSources.removeAll() }

    /// A match can prioritize a view or veto ambiguous input. It never
    /// grants input authority, forwards OCR strings or switches displays.
    func prioritize(_ text: String) {
        guard !stream.stopped, !paused, held.isEmpty, !text.isEmpty else { return }
        requestID = UUID()
        needsScreenChoice = false
        lookup = nil
        let selection = stream.selection
        let query = String(text.prefix(512))
        let explicit = selection.mentioned(in: query)
        stream.prioritize(explicit, at: timestamp())
        if !explicit.isEmpty {
            needsScreenChoice = !explicit.contains(selection.foreground)
            onMatches(explicit)
            onTargetReady()
            return
        }
        guard query.count >= 2 else { return onTargetReady() }
        lookup = Lookup(query: query, deadline: timestamp() + 4, remaining: selection.sources)
        let request = requestID
        DispatchQueue.main.asyncAfter(deadline: .now() + 4) { [weak self] in
            guard let self, self.requestID == request else { return }
            self.expireLookup()
        }
        readNext()
    }

    func expireLookup() {
        guard let job = lookup, timestamp() >= job.deadline else { return }
        lookup = nil
        needsScreenChoice = true
        onTargetReady()
    }

    /// Start each read from its current sample, including after a correction.
    /// No unbounded queue of obsolete requests or screen buffers.
    private func readNext() {
        guard !reading, var job = lookup else { return }
        guard !stream.stopped, !paused, held.isEmpty, timestamp() < job.deadline else {
            lookup = nil
            needsScreenChoice = true
            onTargetReady()
            return
        }
        let grants = stream.grants
        // An earlier screen can change while the last one is being read.
        // Recheck it at most once. Dropping a stale hint alone could turn a
        // tie into a false unique match on the input display.
        if job.remaining.isEmpty {
            for id in stream.selection.sources {
                guard let seq = job.checked[id] else { continue }
                guard latest[id]?.frame.seq != seq || timestamp() - (latest[id]?.verified ?? 0) > 2 else { continue }
                job.matches.removeAll { $0.source == id }
                job.checked[id] = nil
                if job.retried.insert(id).inserted { job.remaining.append(id) }
                else { needsScreenChoice = true }
            }
            lookup = job
        }
        if job.remaining.isEmpty {
            lookup = nil
            finish(job, grants: grants)
            onTargetReady()
            return
        }
        // On startup, a slower reference can arrive after its foreground.
        // Wait for a fresh sample or the existing timeout rather than
        // declaring a unique match from an incomplete set of screens.
        guard let index = job.remaining.firstIndex(where: {
            guard let sample = latest[$0] else { return false }
            return timestamp() - sample.verified <= 2
        }) else { return }
        let id = job.remaining.remove(at: index)
        lookup = job
        guard let sample = latest[id], let lease = grants.issue(id) else { return }
        reading = true
        let read = recognize
        let token = job.id
        ocr.async { [weak self] in
            let result = read(sample.frame, lease, grants)
            DispatchQueue.main.async {
                guard let self else { return }
                self.reading = false
                defer { self.readNext() }
                guard var current = self.lookup, current.id == token, self.stream.grants.admits(lease) else { return }
                if self.latest[id]?.frame.seq != sample.frame.seq {
                    if current.retried.insert(id).inserted { current.remaining.append(id) }
                    else { self.needsScreenChoice = true }
                } else if let result {
                    current.checked[id] = sample.frame.seq
                    if result.matches(current.query) { current.matches.append(result) }
                } else {
                    self.needsScreenChoice = true
                }
                self.lookup = current
            }
        }
    }

    private func finish(_ job: Lookup, grants: CaptureEpochs) {
        guard !job.matches.isEmpty, checkLayout() else { return }
        let hints = job.matches.compactMap { hit -> ObservationPlan.Hint? in
            guard let sample = latest[hit.source], let lease = grants.issue(hit.source),
                  timestamp() - sample.verified <= 2,
                  hit.current(in: grants, frame: sample.frame.jpeg, sequence: sample.frame.seq) else { return nil }
            return .init(job.query, lease: lease)
        }
        let selection = stream.selection
        let plan = ObservationPlan(topology: selection.layout, grants: grants)
        let ids: [UInt32]
        switch plan.route(job.query, hints: hints, focus: selection.foreground, grants: grants) {
        case .exact(let lease):
            ids = [lease.source]
            needsScreenChoice = needsScreenChoice || lease.source != selection.foreground
        case .ask(let choices):
            ids = choices.map(\.source)
            needsScreenChoice = true
        case .unavailable:
            needsScreenChoice = true
            return
        }
        stream.prioritize(ids, at: timestamp())
        onMatches(ids)
    }
}

extension LinkedDisplays {
    /// Screen numbers are the stable UI order for this grant. Ties in a
    /// direction stay ambiguous. A mirror never gets a separate ordinal.
    func mentioned(in text: String) -> [UInt32] {
        let normalized = text.precomposedStringWithCompatibilityMapping.lowercased()
        let query = normalized.filter { !$0.isWhitespace }
        let positions = geometries
        let digits = ["", "一", "二", "三", "四", "五", "六", "七", "八", "九"]
        func ordinal(_ i: Int) -> String {
            if i < 10 { return digits[i] }
            return (i < 20 ? "" : digits[i / 10]) + "十" + digits[i % 10]
        }
        var hits = Set<UInt32>()
        for (index, d) in positions.enumerated() {
            let n = index + 1
            let numeric = n == 2 ? "(?:2|二|两)" : "(?:\(n)|\(ordinal(n)))"
            let number = "第\(numeric)(?:个|块|台)?(?:屏|显示器)"
            let label = "(?<![0-9一二两三四五六七八九十])\(numeric)号(?:屏|显示器)|(?:屏幕|screen)\(n)(?![0-9])"
            let system = "(?:显示器|display)\(d.id)(?![0-9])"
            if query.range(of: "\(number)|\(label)|\(system)", options: .regularExpression) != nil {
                hits.insert(d.id)
            }
        }
        if query.contains("操作屏") || query.contains("inputscreen") { hits.insert(foreground) }
        for (cn, en, key, sign) in [
            ("左[侧边面方]?", "left", \DisplayGeometry.x, 1.0),
            ("右[侧边面方]?", "right", \DisplayGeometry.x, -1.0),
            ("上[方边面]", "top", \DisplayGeometry.y, 1.0),
            ("下[方边面]", "bottom", \DisplayGeometry.y, -1.0)
        ] {
            var pattern = "\(cn)的?(?:那[一1]?[块台个])?(?:屏|显示器)"
            if let side = cn.first, side == "上" || side == "下" {
                pattern += "|(?<!一)\(side)屏(?!幕)"
            }
            guard query.range(of: pattern, options: .regularExpression) != nil ||
                  normalized.range(of: "\\b\(en)\\s*(?:screen|display|monitor)\\b", options: .regularExpression) != nil
            else { continue }
            let ranked = positions.map { $0[keyPath: key] * sign }
            if let min = ranked.min(), min != ranked.max() {
                for (d, value) in zip(positions, ranked) where value == min { hits.insert(d.id) }
            }
        }
        return sources.filter(hits.contains)
    }
}

extension ScreenTextEvidence {
    func matches(_ text: String) -> Bool {
        let query = text.lowercased()
        return spans.contains { span in
            let name = span.text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            return (span.confidence >= 0.65 || span.repeatedInCrop == true)
                && (2...64).contains(name.count) && query.contains(name)
        }
    }
}
