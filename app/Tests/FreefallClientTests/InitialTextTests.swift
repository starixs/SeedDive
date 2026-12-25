import Testing
@testable import FreefallClient
import FreefallCore

@MainActor @Suite struct InitialTextTests {
    @Test func initialRequestSubmitsOnce() {
        var config = SessionConfig()
        config.mode = .drive
        config.recordInputOnly = true
        let s = ClientSession(config: config)
        var sent = 0
        s.afterInitialContext(live: false) { sent += 1 }
        s.submitInitialRequest()
        s.submitInitialRequest()
        #expect(sent == 1)
    }

    @Test func takeoverDropsTheRequestBeforeItSubmits() {
        var config = SessionConfig()
        config.mode = .drive
        config.recordInputOnly = true
        let s = ClientSession(config: config)
        var sent = 0
        s.afterInitialContext(live: false) { sent += 1 }
        s.halt(nack: .userInput)
        s.submitInitialRequest()
        #expect(sent == 0)
    }

    @Test func liveAndNoCaptureStillUseTheInitialRequestHook() {
        for (live, capture) in [(true, true), (false, false)] {
            var config = SessionConfig()
            config.mode = .drive
            config.recordInputOnly = true
            config.captureEnabled = capture
            let s = ClientSession(config: config)
            var sent = 0
            s.afterInitialContext(live: live) { sent += 1 }
            s.submitInitialRequest()
            #expect(sent == 1)
        }
    }
}
