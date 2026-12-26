import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Real Swift -> Python -> Swift WebSocket, no desktop pixels or input.
@Suite(.serialized) struct LinkedDisplayLoopbackTests {
    @MainActor
    @Test(.enabled(if: BrainProcessTests.hasVenv))
    func onlyTheForegroundReturnsWithCommandCoordinates() async throws {
        let helper = BrainProcessTests()
        let brain = helper.repoBrain("linked-displays")
        let port = helper.freePort()
        let endpoint = try #require(URL(string: "ws://127.0.0.1:\(port)/v1/session"))
        defer { brain.stop() }
        let started = await Task.detached {
            helper.ensure(brain, port: port, spec: "fake:demo", keys: { [:] })
        }.value
        try #require(started == .started)
        let own = try #require(brain.ownerConnection(for: endpoint))
        let selection = LinkedDisplayTests.selection
        var config = SessionConfig()
        config.brainURL = own.url
        config.ownerToken = own.token
        config.sharedDisplayID = selection.foreground
        config.linkedDisplays = selection
        config.mode = .drive
        config.recordInputOnly = true
        config.confirmations = false
        config.inputTap = false
        config.sendsMicrophone = false
        let s = ClientSession(config: config)
        defer { s.close() }
        s.inventory = { selection.layout }
        // Synthetic displays [3, 12, 7] do not exist on the host OS; keep
        // key-destination checks deterministic regardless of real frontmost app.
        let fgDisplay = selection.geometries.first(where: { $0.id == selection.foreground })
        s.executor.frontmostPID = { 99999 }
        s.executor.focusedBounds = { _ in
            fgDisplay.map { CGRect(x: $0.x + 10, y: $0.y + 10, width: 100, height: 40) }
        }
        var group: LinkedDisplayCapture?
        s.beginLinkedCapture = { group = $0 }  // never open ScreenCaptureKit
        var connected = false
        var failures = [String]()
        var targets = [UInt32]()
        s.events.connected = { hello in
            connected = hello.display_segments == true
            s.stateTimer?.invalidate()
        }
        s.events.sharingEnded = { failures.append($0) }
        s.events.error = { failures.append($0.code) }
        s.events.commandDone = { command, outcome in
            if !outcome.ok { failures.append(outcome.error ?? "command failed") }
            if let display = command.target?.display { targets.append(display) }
        }
        s.start()
        for _ in 0..<500 where !connected && failures.isEmpty {
            try await Task.sleep(for: .milliseconds(20))
        }
        try #require(connected)
        let capture = try #require(group)
        var foreground: CapturedFrame?
        for id: UInt32 in [3, 12, 7] {
            var f = LinkedDisplayTests.frame(id, t: s.clock.now())
            f.width = 160
            f.height = 100
            let image = ClientSession.grayJPEG(width: f.width, height: f.height)
            f.jpeg = try #require(image)
            if id == selection.foreground { foreground = f }
            capture.receive(f, from: id)
        }
        for _ in 0..<300 where s.lastFrameSeq == 0 && failures.isEmpty {
            try await Task.sleep(for: .milliseconds(10))
        }
        try #require(s.lastFrameSeq == 3)
        #expect(s.frames.keys.sorted() == [3] && s.latest?.display.id == 7)
        #expect(s.sendText("Use screen 1 in the offline display demo"))
        // The synthetic capture has no live source. Keep verifying the same
        // foreground pixels while the planner runs, as real heartbeats do.
        var pulse = try #require(foreground)
        for _ in 0..<500 where targets.isEmpty && failures.isEmpty {
            let now = s.clock.now()
            if now - pulse.ts >= 0.2 {
                pulse.seq += 1
                pulse.ts = now
                pulse.captured = now
                capture.receive(pulse, from: selection.foreground)
            }
            try await Task.sleep(for: .milliseconds(10))
        }
        #expect(!targets.isEmpty && Set(targets) == [7])
        #expect(failures.isEmpty)
        s.userStop()
        #expect(s.frames.isEmpty && s.latest == nil && capture.paused)
    }
}
