import Foundation
import FreefallCore
import Testing
@testable import FreefallClient

@Suite struct ClientSurfaceSessionTests {
    @Test func capabilitiesIncludeMicroSurfaceOnlyWhenOverlayIsPresent() {
        var config = SessionConfig()
        config.captureEnabled = false
        config.inputTap = false

        let headless = ClientSession(config: config, overlay: nil)
        #expect(!headless.capabilities.contains("ui.surface.v1"))
        #expect(!headless.capabilities.contains("ui.pinned.v1"))

        let withOverlay = ClientSession(config: config, overlay: OverlayController())
        #expect(withOverlay.capabilities.contains("ui.surface.v1"))
        #expect(withOverlay.capabilities.contains("ui.pinned.v1"))
    }

    @Test func sendUIActionEncodesValidWireEnvelopeAndHandlesIncomingSurfaceEvents() throws {
        var config = SessionConfig()
        config.captureEnabled = false
        config.inputTap = false
        let session = ClientSession(config: config, overlay: OverlayController())

        // Verify UIAction encodes cleanly into Envelope
        let action = UIAction(surfaceID: "cd_10", action: "timer_done", epoch: 3, context: ["ok": .bool(true)])
        let env = Envelope(type: EventType.uiAction, session: "s_1", ts: 1.0, data: try JSONValue.from(action))
        let decoded = try Envelope.decode(try env.encoded()).payload(UIAction.self)
        #expect(decoded == action)

        // Verify ClientSession.handle routes ui.surface and ui.surface.close onto main queue
        var receivedSurface: UISurface?
        var receivedClose: UISurfaceClose?
        let done = DispatchSemaphore(value: 0)
        session.events.uiSurface = { surface in
            receivedSurface = surface
        }
        session.events.uiSurfaceClose = { close in
            receivedClose = close
            done.signal()
        }

        let surface = UISurface(
            surfaceID: "cd_10",
            op: "upsert",
            placement: "corner_pill",
            lifecycle: "pinned",
            epoch: 1,
            fallbackText: "已开始 10 秒倒计时。",
            components: [
                .object(["id": .string("root"), "type": .string("Countdown"), "duration_ms": .number(10_000)])
            ]
        )
        let close = UISurfaceClose(surfaceID: "cd_10", includePinned: true, reason: "user_request")
        session.handle(Envelope(type: EventType.uiSurface, session: "s_1", ts: 1.0, data: try JSONValue.from(surface)))
        session.handle(Envelope(type: EventType.uiSurfaceClose, session: "s_1", ts: 2.0, data: try JSONValue.from(close)))

        // Pump main runloop briefly so DispatchQueue.main.async callbacks flush
        let deadline = Date().addingTimeInterval(2.0)
        while receivedClose == nil && Date() < deadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        #expect(receivedSurface?.surface_id == "cd_10")
        #expect(receivedClose == close)
    }

    @MainActor
    @Test func surfaceEventsPrecedeAStopInTheSameMainQueueTurn() throws {
        var config = SessionConfig()
        config.captureEnabled = false
        config.inputTap = false
        config.recordInputOnly = true
        let session = ClientSession(config: config, overlay: nil)
        var order: [String] = []
        session.events.uiSurface = { _ in order.append("open") }
        session.events.uiSurfaceClose = { _ in order.append("close") }
        session.events.stoppedInput = { order.append("stop") }
        let wire = UISurface(
            surfaceID: "card", placement: "island", lifecycle: "ephemeral", fallbackText: "Ready",
            components: [["id": "root", "type": "Text", "text": "Ready"]]
        )
        let event = Envelope(type: EventType.uiSurface, session: "s", ts: 1, data: try JSONValue.from(wire))
        session.handle(event)
        session.userStop()
        #expect(order == ["open", "stop"])
        session.handle(event)
        let close = UISurfaceClose(surfaceID: "card")
        session.handle(Envelope(type: EventType.uiSurfaceClose, session: "s", ts: 2, data: try JSONValue.from(close)))
        #expect(order == ["open", "stop", "close"])
    }
}
