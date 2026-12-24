import Foundation
import Testing
@testable import FreefallClient

@Suite struct LocalTestArchiveTests {
    private final class Clock: @unchecked Sendable {
        private let lock = NSLock()
        private var time = 0.0
        func set(_ value: Double) { lock.withLock { time = value } }
        func now() -> Double { lock.withLock { time } }
    }

    private let root = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
    private typealias Object = [String: Any]

    private func read(_ dir: URL, _ name: String = "manifest.js") throws -> Object {
        let js = try String(contentsOf: dir.appending(path: name), encoding: .utf8)
        let manifest = name == "manifest.js"
        let prefix = manifest ? "window.STARDIVE_RUN=" : "window.STARDIVE_PART("
        let suffix = manifest ? ";" : ");"
        try #require(js.hasPrefix(prefix) && js.hasSuffix(suffix))
        let data = Data(js.dropFirst(prefix.count).dropLast(suffix.count).utf8)
        return try #require(JSONSerialization.jsonObject(with: data) as? Object)
    }

    @Test func continuousAndInterrupted() async throws {
        defer { try? FileManager.default.removeItem(at: root) }
        let clock = Clock()
        let run = try LocalTestArchive(root: root, page: "offline", now: { clock.now() }) { _ in Issue.record("write") }
        let dir = run.directory
        #expect(dir.lastPathComponent.wholeMatch(of: #/run-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}/#) != nil)
        #expect(try read(dir)["state"] as? String == "recording")
        #expect(try String(contentsOf: dir.appending(path: "index.html"), encoding: .utf8) == "offline")
        var frame = CapturedFrame(jpeg: Data([1]), seq: 1, ts: 999, width: 1, height: 1,
                                  display: .init(id: 1, x: 0, y: 0, widthPt: 1, heightPt: 1, scale: 1))
        run.recordFrame(frame)
        run.recordFrame(frame)
        let id = "ep-20261110T123456Z-" + String(repeating: "a", count: 32)
        run.link("../" + id)
        run.link(id)
        let pcm = Data((0..<48002).map { UInt8(truncatingIfNeeded: $0) })
        var expected = Data()
        for i in 1...121 {
            clock.set(Double(i * 24001) / 24000)
            run.recordAudio(pcm)
            expected.append(pcm)
            if i == 61 {
                frame.jpeg = Data([2])
                run.recordFrame(frame)
                run.event("note", detail: "a\n\"")
            }
        }
        clock.set(124)
        run.recordAudio(Data([3, 4]))
        expected.append(Data(count: 124 * 48000 - expected.count - 2))
        expected.append(contentsOf: [3, 4])
        let page = try await run.finish()
        run.recordAudio(pcm)
        run.event("late", detail: "")
        let again = try await run.finish()
        #expect(page == again && page.lastPathComponent == "index.html")
        let manifest = try read(dir)
        #expect(manifest["state"] as? String == "closed")
        #expect(manifest["duration"] as? Double == 124)
        let names = try #require(manifest["segments"] as? [String])
        #expect(names == ["part-0001.js", "part-0002.js", "part-0003.js"])
        var actual = Data()
        var images = [Data]()
        var details = [String]()
        for name in names {
            let part = try read(dir, name)
            #expect(part["start"] as? Double == Double(actual.count) / 48000)
            let audio = try #require(part["audio"] as? String)
            let wav = try Data(contentsOf: dir.appending(path: audio))
            #expect(wav.prefix(4) == Data("RIFF".utf8))
            #expect(wav[22..<28] == Data([1, 0, 192, 93, 0, 0]))
            #expect(wav.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: 40, as: UInt32.self) } == wav.count - 44)
            actual.append(wav.dropFirst(44))
            #expect(part["end"] as? Double == Double(actual.count) / 48000)
            for item in try #require(part["frames"] as? [Object]) {
                let file = try #require(item["file"] as? String)
                images.append(try Data(contentsOf: dir.appending(path: file)))
            }
            let events = try #require(part["events"] as? [Object])
            for item in events {
                if item["kind"] as? String == "gap" {
                    #expect(item["t"] as? Double == Double(121 * 24001) / 24000)
                    continue
                }
                let episode = item["kind"] as? String == "episode"
                #expect(item["t"] as? Double == (episode ? 0 : Double(61 * 24001) / 24000))
            }
            details += events.compactMap { $0["detail"] as? String }
        }
        #expect(actual == expected)
        #expect(images == [Data([1]), Data([2])])
        #expect(details == [id, "a\n\"", "麦克风缺音 2.995 秒"])
        let files = try FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)
        for url in [dir] + files {
            let attrs = try FileManager.default.attributesOfItem(atPath: url.path)
            #expect(attrs[.posixPermissions] as? Int == (url == dir ? 0o700 : 0o600))
        }
    }
}

extension LocalTestArchiveTests {
    @Test func resetFrameAndMarkMissingInput() async throws {
        defer { try? FileManager.default.removeItem(at: root) }
        let clock = Clock()
        let run = try LocalTestArchive(root: root, page: "", now: { clock.now() }) { _ in Issue.record("write") }
        let frame = CapturedFrame(jpeg: Data([7]), seq: 1, ts: 0, width: 1, height: 1,
                                  display: .init(id: 1, x: 0, y: 0, widthPt: 1, heightPt: 1, scale: 1))
        run.recordFrame(frame)
        for kind in ["scope", "hold"] {
            run.event(kind, detail: "")
            run.recordFrame(frame)
            run.recordFrame(frame)
        }
        clock.set(0.14)
        run.recordAudio(Data(count: 1920))
        clock.set(0.18)
        run.recordAudio(Data(count: 1920))
        clock.set(65)
        _ = try await run.finish()
        let part = try read(run.directory, "part-0001.js")
        #expect((part["frames"] as? [Object])?.count == 3)
        let events = try #require(part["events"] as? [Object])
        #expect(events.compactMap { $0["kind"] as? String } == ["scope", "hold", "gap"])
        #expect(events.last?["detail"] as? String == "麦克风缺音 59.920 秒")
        let next = try read(run.directory, "part-0002.js")
        let gaps = try #require(next["events"] as? [Object])
        #expect(gaps.compactMap { $0["detail"] as? String } == ["麦克风缺音 5.000 秒"])
    }

    @Test func liveSnapshotThenConcurrentStop() async throws {
        defer { try? FileManager.default.removeItem(at: root) }
        let clock = Clock()
        let run = try LocalTestArchive(root: root, page: "", now: { clock.now() }) { _ in Issue.record("write") }
        clock.set(1.0 / 24000)
        run.recordAudio(Data([1, 2]))
        clock.set(2)
        let deadline = ContinuousClock.now + .seconds(10)
        var live = try read(run.directory)
        while (live["segments"] as? [String]) == [], ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(50))
            live = try read(run.directory)
        }
        #expect(live["state"] as? String == "recording")
        let name = try #require((live["segments"] as? [String])?.first)
        let part = try read(run.directory, name)
        let audio = try #require(part["audio"] as? String)
        let url = run.directory.appending(path: audio)
        #expect(try Data(contentsOf: url)[44..<46] == Data([1, 2]))
        #expect((part["events"] as? [Object])?.count == 1)
        clock.set(3)
        run.recordAudio(Data([3, 4]))
        async let first = run.finish()
        async let second = run.finish()
        let pages = try await (first, second)
        #expect(pages.0 == pages.1)
        #expect(try read(run.directory)["duration"] as? Double == 3)
        let closed = try read(run.directory, name)
        let gaps = try #require(closed["events"] as? [Object])
        #expect(gaps.compactMap { $0["detail"] as? String } == ["麦克风缺音 3.000 秒"])
        #expect(try Data(contentsOf: url).suffix(2) == Data([3, 4]))
    }

    @Test func rejectsSymlink() throws {
        let fm = FileManager.default
        try fm.createSymbolicLink(at: root, withDestinationURL: fm.temporaryDirectory)
        defer { try? fm.removeItem(at: root) }
        #expect(throws: (any Error).self) {
            try LocalTestArchive(root: root, page: "") { _ in }
        }
    }

    @Test func collisionStopsAndReportsPartial() async throws {
        defer { try? FileManager.default.removeItem(at: root) }
        let failures = Clock()
        let run = try LocalTestArchive(root: root, page: "") { _ in failures.set(failures.now() + 1) }
        let existing = run.directory.appending(path: "part-0002.js")
        try Data([9]).write(to: existing)
        run.recordAudio(Data(count: 61 * 48000))
        for _ in 0..<2 {
            await #expect(throws: (any Error).self) { try await run.finish() }
        }
        #expect(failures.now() == 1)
        #expect(try Data(contentsOf: existing) == Data([9]))
        let manifest = try read(run.directory)
        #expect(manifest["state"] as? String == "partial")
        #expect(manifest["segments"] as? [String] == ["part-0001.js"])
    }
}

extension LocalTestArchiveTests {
    @Test func realGapBeforeOverlappingPackets() async throws {
        defer { try? FileManager.default.removeItem(at: root) }
        let clock = Clock()
        let run = try LocalTestArchive(root: root, page: "", now: { clock.now() }) { _ in Issue.record("write") }
        clock.set(0.241)
        run.recordAudio(Data(repeating: 1, count: 1920))
        clock.set(0.2805)
        run.recordAudio(Data(repeating: 2, count: 1920))
        _ = try await run.finish()
        let part = try read(run.directory, "part-0001.js")
        let events = try #require(part["events"] as? [Object])
        #expect(events.compactMap { $0["kind"] as? String } == ["gap"])
        #expect(events.first?["t"] as? Double == 0)
        #expect(events.first?["detail"] as? String == "麦克风缺音 0.201 秒")
    }

    @Test func burstBeforeMinuteBoundary() async throws {
        defer { try? FileManager.default.removeItem(at: root) }
        let clock = Clock()
        let run = try LocalTestArchive(root: root, page: "", now: { clock.now() }) { _ in Issue.record("write") }
        var expected = Data()
        func send(_ time: Double, _ count: Int, _ byte: UInt8) {
            clock.set(time)
            let packet = Data(repeating: byte, count: count)
            run.recordAudio(packet)
            expected.append(packet)
        }
        send(10, 480000, 1)
        for i in 0..<8 { send(10.32, 1920, UInt8(i + 2)) }
        send(59.52, 1180800 * 2, 10)
        send(59.82, 19200, 11)
        clock.set(59.85)
        run.event("action", detail: "click")
        run.recordFrame(LinkedDisplayTests.frame(7))
        clock.set(60.5)
        _ = try await run.finish()
        let first = try read(run.directory, "part-0001.js")
        let next = try read(run.directory, "part-0002.js")
        for key in ["events", "frames"] {
            let items = try #require(first[key] as? [Object])
            #expect(items.compactMap { $0["t"] as? Double } == [59.85])
        }
        #expect((next["frames"] as? [Object])?.isEmpty == true)
        let gaps = try #require(next["events"] as? [Object])
        #expect(gaps.compactMap { $0["detail"] as? String } == ["麦克风缺音 0.500 秒"])
        let wav = try Data(contentsOf: run.directory.appending(path: "part-0001.wav"))
        expected.append(Data(count: 3840))
        #expect(wav.dropFirst(44).elementsEqual(expected))
    }
}
