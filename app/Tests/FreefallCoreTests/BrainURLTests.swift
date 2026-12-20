import Foundation
import Testing
import FreefallCore

@Test(arguments: [
    "", "local-brain", "http://localhost:8765/v1/session", "ws:/v1/session", "ws://localhost:99999",
    "ws://brain.example/v1/session", "ws://192.168.1.10:8765/v1/session",
])
func brainURLRejectsInvalidOrCleartextRemoteWebSockets(_ value: String) {
    #expect(BrainLaunch.sessionURL(value) == nil)
}

@Test(arguments: [
    "ws://127.0.0.1:8765/v1/session",
    "ws://localhost:8765/v1/session",
    "ws://[::1]:8765/v1/session",
    "wss://brain.example/v1/session",
])
func brainURLAcceptsLocalAndSecureRemoteWebSockets(_ value: String) {
    #expect(BrainLaunch.sessionURL(" \(value) \n")?.absoluteString == value)
}
