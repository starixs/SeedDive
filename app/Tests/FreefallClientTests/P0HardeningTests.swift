import Combine
import Darwin
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct P0HardeningTests {
    // #2: BrainConnection refuses remote cleartext ws://
    @Test func brainConnectionRejectsCleartextRemoteWS() async {
        let conn = BrainConnection(url: URL(string: "ws://example.com:8765/v1/session")!)
        let closedReason: String? = await withCheckedContinuation { cont in
            conn.onClose = { reason in cont.resume(returning: reason) }
            conn.connect()
        }
        #expect(closedReason?.contains("wss://") == true)
        #expect(!conn.isOpen)
    }

    // #4: ClientSession.halt() never blocks the main thread indefinitely when `work` is stuck
    @Test @MainActor func haltDoesNotDeadlockWhenWorkQueueIsStuck() async {
        var cfg = SessionConfig()
        cfg.mode = .background
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        let unblock = DispatchSemaphore(value: 0)
        // Simulate a hung AX IPC call on the serial `work` queue.
        session.work.async { _ = unblock.wait(timeout: .now() + 2.0) }
        // Give `work` a moment to enter the blocked closure.
        try? await Task.sleep(nanoseconds: 30_000_000)

        let t0 = Date()
        session.userStop()
        let elapsed = Date().timeIntervalSince(t0)
        unblock.signal()

        #expect(elapsed < 0.6, "halt() should abort after brief wait instead of deadlocking main thread (took \(elapsed)s)")
        #expect(session.stopped)
        session.close()
    }

    // #6: BrainConnection enforces in-flight media backpressure under stalled sends
    @Test func brainConnectionDropsVideoFramesUnderBackpressure() {
        let conn = BrainConnection(url: URL(string: "ws://127.0.0.1:8765/v1/session")!)
        conn.maxInFlightVideo = 2
        // Without a live socket (`task == nil`), sends must return false and not increment `sentFrames`.
        let frame = MediaFrame(kind: .jpeg, ts: 1, seq: 1, payload: Data([0xFF, 0xD8]))
        let group = DispatchGroup()
        for _ in 0..<20 {
            group.enter()
            DispatchQueue.global().async {
                let queued = conn.send(media: frame)
                #expect(!queued)
                group.leave()
            }
        }
        group.wait()
        #expect(conn.sentFrames == 0)

        // With a stalled transport, at most `maxInFlightVideo` frames are queued and the rest drop.
        var pending: [(Error?) -> Void] = []
        let pendingLock = NSLock()
        conn.mediaSender = { _, done in
            pendingLock.withLock { pending.append(done) }
        }
        var queuedCount = 0
        for i in 1...5 {
            if conn.send(media: MediaFrame(kind: .jpeg, ts: Double(i), seq: UInt32(i), payload: Data([0xFF, 0xD8]))) {
                queuedCount += 1
            }
        }
        #expect(queuedCount == 2)
        #expect(conn.sentFrames == 2)
        #expect(conn.droppedFrames == 3)

        // Draining in-flight callbacks restores capacity.
        let callbacks = pendingLock.withLock { () -> [(Error?) -> Void] in
            let copy = pending
            pending.removeAll()
            return copy
        }
        for done in callbacks { done(nil) }
        #expect(conn.send(media: MediaFrame(kind: .jpeg, ts: 6, seq: 6, payload: Data([0xFF, 0xD8]))))
        #expect(conn.sentFrames == 3)
        #expect(conn.droppedFrames == 3)
    }

    // #8: BuddyModel avoids redundant @Published pose updates when idle and hidden
    @Test @MainActor func buddyModelDoesNotPublishIdleFramesWhenHidden() {
        let model = BuddyModel(initialPointer: CGPoint(x: 100, y: 100))
        model.visible = false
        model.state = .idle
        model.advance(pointer: CGPoint(x: 100, y: 100), now: 1.0) // seed initial timestamp

        var updates = 0
        let bag = model.$pose.dropFirst().sink { _ in updates += 1 }
        for i in 1...60 {
            model.advance(pointer: CGPoint(x: 100, y: 100), now: 1.0 + Double(i) / 60.0)
        }
        withExtendedLifetime(bag) {}
        #expect(updates == 0, "hidden idle BuddyModel must not emit 60 Hz pose updates")
        #expect(model.isIdleStatic)
    }

    // #9: Chinese bubbles stay visible long enough to read (not treated as 1 space-separated word)
    @Test func chineseBubbleReadingDurationScalesWithCharacters() {
        let zh = "我已经帮你定位到了右侧的搜索输入框，接下来请确认是否继续输入关键词并提交查询结果，如需取消请连按两次退出键。"
        let bubble = BuddyModel.Bubble(text: zh, style: .say, start: 0)
        #expect(BuddyModel.Bubble.readingSeconds(for: zh) >= 10.0)
        #expect(!bubble.expired(at: 6.0), "50+ Chinese chars must still be readable at 6 s")
        #expect(bubble.expired(at: 14.0), "bubble should still eventually expire")
    }

    // #11: LiveProviders.isDoubao supports Coze/Seed models and Ark endpoints (`ep-*`)
    @Test func doubaoLiveAcceptsArkEndpoints() {
        #expect(LiveProviders.isDoubao(LiveProviders.doubao))
        #expect(LiveProviders.isDoubao("ark:coze-2-2-turbo-261215"))
        #expect(LiveProviders.isDoubao("ark:coze-2-3-turbo-261230"))
        #expect(LiveProviders.isDoubao("ark:doubao-seed-2-2-turbo-261215"))
        #expect(LiveProviders.isDoubao("ark:ep-20261220-abc123"))
        #expect(!LiveProviders.isDoubao("ark:doubao-pro-32k"))
        #expect(!LiveProviders.isDoubao("openai:gpt-6-luna"))
    }

    // #12: BrainProcess.listening supports real IPv6 loopback (::1) sockets
    @Test func brainProcessListeningProbesIPv6Loopback() throws {
        // An ephemeral v6 port can already be in use by a separate v4
        // listener. Reserve both families, but only listen on IPv6.
        for _ in 0..<8 {
            let fd = socket(AF_INET6, SOCK_STREAM, 0)
            try #require(fd >= 0)
            defer { close(fd) }
            var one: Int32 = 1
            let onlyV6 = setsockopt(fd, IPPROTO_IPV6, IPV6_V6ONLY, &one, socklen_t(MemoryLayout<Int32>.size))
            try #require(onlyV6 == 0)
            var addr = sockaddr_in6()
            addr.sin6_len = UInt8(MemoryLayout<sockaddr_in6>.size)
            addr.sin6_family = sa_family_t(AF_INET6)
            addr.sin6_addr = in6addr_loopback
            let bound = withUnsafePointer(to: &addr) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in6>.size))
                }
            }
            try #require(bound == 0)
            var len = socklen_t(MemoryLayout<sockaddr_in6>.size)
            let assigned = withUnsafeMutablePointer(to: &addr) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(fd, $0, &len) }
            }
            try #require(assigned == 0)
            let port = Int(UInt16(bigEndian: addr.sin6_port))
            try #require(port > 0)
            let v4 = socket(AF_INET, SOCK_STREAM, 0)
            try #require(v4 >= 0)
            defer { close(v4) }
            var reserved = sockaddr_in()
            reserved.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
            reserved.sin_family = sa_family_t(AF_INET)
            reserved.sin_port = addr.sin6_port
            reserved.sin_addr.s_addr = INADDR_LOOPBACK.bigEndian
            let result = withUnsafePointer(to: &reserved) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    bind(v4, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
                }
            }
            if result != 0 && errno == EADDRINUSE { continue }
            try #require(result == 0)
            try #require(listen(fd, 4) == 0)
            #expect(BrainProcess.listening(host: "::1", port: port))
            #expect(BrainProcess.listening(host: "[::1]", port: port))
            #expect(!BrainProcess.listening(host: "127.0.0.1", port: port))
            return
        }
        Issue.record("Could not reserve the same ephemeral port on both loopback families")
    }

    // #13: Executor.waitRunning aborts immediately on cancel() instead of blocking `work` for launchWait
    @Test func waitRunningAbortsImmediatelyWhenCancelled() {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        ex.launchWait = 2.0
        ex.runningPID = { _ in nil }
        DispatchQueue.global(qos: .userInteractive).asyncAfter(deadline: .now() + .milliseconds(40)) {
            ex.cancel()
        }
        let t0 = Date()
        let pid = ex.waitRunning("/Applications/NeverLaunches.app")
        let elapsed = Date().timeIntervalSince(t0)
        #expect(pid == nil)
        #expect(elapsed < 0.4, "waitRunning must exit promptly when cancelled (took \(elapsed)s)")
    }

    // #14: Executor.selectedAll stays thread-safe under concurrent releaseAll()
    @Test func selectedAllRemainsThreadSafeUnderConcurrentRelease() {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        let field = Executor.AXTextField(
            readValue: { "hello" },
            isSettable: { _ in true },
            set: { _, _ in true }
        )
        var fieldWithRange = field
        fieldWithRange.readRange = { NSRange(location: 0, length: 5) }
        fieldWithRange.setRange = { _ in true }
        let group = DispatchGroup()
        for _ in 0..<2 {
            group.enter()
            DispatchQueue.global().async {
                for _ in 0..<400 {
                    _ = ex.selectAll(field: fieldWithRange, pid: 1, planned: [], matchesFocus: { _ in true })
                    _ = ex.selectedAll
                }
                group.leave()
            }
            group.enter()
            DispatchQueue.global().async {
                for _ in 0..<400 {
                    ex.releaseAll()
                }
                group.leave()
            }
        }
        group.wait()
        ex.releaseAll()
        #expect(ex.selectedAll == nil)
    }
}
