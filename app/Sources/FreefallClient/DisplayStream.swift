import CryptoKit
import Foundation
import FreefallCore

/// The caller owns a single client session and calls this on the main queue.
/// At most one visual segment can be awaiting a socket completion. PCM and
/// control events bypass this queue so they never wait behind a whole JPEG.
final class DisplayStream {
    private struct Record {
        let stamp: Double
        let sourceSequence: UInt32
        let digest: SHA256.Digest
        let foreground: CapturedFrame?
        let revision: UInt32
    }

    struct Output {
        let media: MediaFrame
        let foreground: CapturedFrame?
        let lease: ScreenLease
    }

    let selection: LinkedDisplays
    private(set) var grants: CaptureEpochs
    private var plan: ObservationPlan
    private var queue = EvidenceQueue()
    private var records: [UInt64: Record] = [:]
    private var sizes: [ScreenLease: ScreenBudget.Sizes] = [:]
    private var nextID: UInt32 = 0
    private var activeImage: Data?
    private var activeRevision: UInt32 = 0
    private var deliveredRevision: UInt32?
    private var round = 0
    private var marked: [UInt32] = []
    private var retainNextForeground = false
    private var markedUntil = 0.0
    private var full = Set<ScreenLease>()
    private var nextBudget = 0.0
    private let maxFPS: Double
    private(set) var rate: Double
    private(set) var stopped = false
    private(set) var cutoff = -1.0
    var pending: Int { queue.count }

    init(_ selection: LinkedDisplays, fps: Double = 4, bitsPerSecond: Double = 8_000_000) {
        self.selection = selection
        grants = selection.grants()
        plan = ObservationPlan(topology: selection.layout, grants: grants)
        maxFPS = min(60, max(1, fps))
        rate = bitsPerSecond
    }

    /// Retire queued and partially transmitted images. Keep sequence numbers
    /// increasing even across a privacy hold. Late producers carry old leases.
    func reset(at t: Double, stop: Bool = false) {
        cutoff = max(t, cutoff)
        stopped = stop || stopped
        grants = stopped ? CaptureEpochs() : selection.grants()
        plan = ObservationPlan(topology: selection.layout, grants: grants)
        queue = EvidenceQueue()
        activeImage = nil
        deliveredRevision = nil
        records.removeAll()
        sizes.removeAll()
        marked.removeAll()
        retainNextForeground = false
        full.removeAll()
        nextBudget = 0
    }

    func prioritize(_ sources: [UInt32], at t: Double) {
        marked = sources.filter { $0 != selection.foreground && grants.issue($0) != nil }
        retainNextForeground = true
        markedUntil = t + 4
        nextBudget = 0
    }

    /// A local socket completion is not an estimate of cloud bandwidth.
    /// Reduce optional traffic on slow writes and recover gradually.
    func observe(bytes: Int, elapsed: Double) {
        guard elapsed.isFinite, elapsed > 0, bytes >= 4096 else { return }
        let sample = min(8_000_000, max(128_000, Double(bytes) * 8 / elapsed))
        rate = sample < rate ? min(rate, (rate + 3 * sample) / 4) : (rate * 15 + sample) / 16
    }

    private func priority(_ frame: CapturedFrame, lease: ScreenLease, at t: Double) -> EvidenceQueue.Priority {
        let active = lease.source == selection.foreground
        // Budget per second. Background streams are capped at 1 Hz.
        let fullSize = frame.jpeg.count * (active ? Int(maxFPS.rounded(.up)) : 1)
        let known = sizes[lease] != nil
        sizes[lease] = ScreenBudget.Sizes(full: fullSize, preview: frame.preview?.jpeg.count ?? fullSize)
        if !known || t >= nextBudget {
            if t >= markedUntil { marked.removeAll() }
            let views = plan.views(foreground: selection.foreground, references: marked,
                                   includeStatus: true, grants: grants) ?? []
            let available = views.filter { sizes[$0.lease] != nil }
            full = ScreenBudget.assign(available, sizes: sizes, bitsPerSecond: rate,
                                       grants: grants, round: round, seconds: 1,
                                       maxOverestimate: 0.25)?.fullSources ?? []
            if t >= nextBudget { round &+= 1 }
            nextBudget = t + 1
        }
        if active { return .active }
        if t < markedUntil, marked.contains(lease.source) { return .reference }
        return .background
    }

    @discardableResult
    func enqueue(_ original: CapturedFrame, lease: ScreenLease, at t: Double) -> Bool {
        guard !stopped, grants.admits(lease), original.display.id == lease.source,
              selection.layout.members[lease.source]?.geometry == original.display, !original.cropped,
              !original.jpeg.isEmpty, original.jpeg.count <= 4_194_304,
              nextID < UInt32.max, original.ts > cutoff, original.ts <= t, t - original.ts < 1.5,
              (original.captured ?? original.ts) > cutoff else { return false }
        var frame = original
        let kind = priority(original, lease: lease, at: t)
        if kind == .background, !full.contains(lease), let preview = original.preview {
            frame.jpeg = preview.jpeg
            frame.width = preview.width
            frame.height = preview.height
        }
        frame.preview = nil
        // A superseded frame may contain the only change at a target.
        // Don't claim a partial damage rectangle across dropped samples.
        frame.changedRect = nil
        frame.tileGrid = nil
        frame.tileDiffRatio = nil
        frame.tileRGBDiffRatio = nil
        nextID += 1
        frame.seq = nextID
        if kind == .active, activeImage != frame.jpeg {
            activeImage = frame.jpeg
            activeRevision = nextID
        }
        guard let meta = try? JSONEncoder().encode(frame.meta), meta.count <= 2048 else { return false }
        var body = Data()
        body.putNetwork(UInt16(meta.count))
        body.append(meta)
        body.append(frame.jpeg)
        guard body.count <= 4_194_304 else { return false }
        let job = EvidenceQueue.Item(id: UInt64(frame.seq), kind: kind, lease: lease, ready: original.ts,
                                     deadline: original.ts + 1.5, bytes: body,
                                     replaceable: kind == .active && !retainNextForeground)
        let accepted = queue.put(job, at: t, leases: grants)
        trim()
        guard accepted else { return false }
        if kind == .active { retainNextForeground = false }
        records[job.id] = Record(stamp: frame.ts, sourceSequence: original.seq, digest: SHA256.hash(data: body),
                                 foreground: kind == .active ? frame : nil, revision: activeRevision)
        return true
    }

    private func trim() {
        let ids = queue.pendingIDs
        records = records.filter { ids.contains($0.key) }
    }

    func next(at t: Double) -> Output? {
        guard let segment = queue.next(at: t, leases: grants), let lease = segment.lease,
              let record = records[segment.id] else {
            trim()
            return nil
        }
        var payload = Data(capacity: 49 + segment.bytes.count)
        payload.putNetwork(lease.source)
        payload.putNetwork(UInt32(segment.offset))
        payload.putNetwork(UInt32(segment.length))
        payload.append(UInt8(segment.kind.rawValue))
        payload.putNetwork(record.sourceSequence)
        if segment.offset == 0 { payload.append(contentsOf: record.digest) }
        payload.append(segment.bytes)
        if segment.last { records[segment.id] = nil }
        var active = segment.last ? record.foreground : nil
        if active != nil {
            // Preserve the exact heartbeat proof across an unchanged run,
            // but never across a changed and superseded intermediate image.
            active?.changedRect = deliveredRevision == record.revision ? [] : nil
            deliveredRevision = record.revision
        }
        return Output(media: MediaFrame(kind: .displaySegment, ts: record.stamp, seq: UInt32(segment.id),
                                        payload: payload), foreground: active, lease: lease)
    }
}

private extension Data {
    mutating func putNetwork<I: FixedWidthInteger>(_ value: I) {
        var be = value.bigEndian
        Swift.withUnsafeBytes(of: &be) { append(contentsOf: $0) }
    }
}
