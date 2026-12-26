import Foundation
import SwiftUI
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

private final class CalibrationMic: MicrophoneStreaming {
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var onFailure: ((Error) -> Void)?
    var deviceID: UInt32?
    var stops = 0
    func start() throws {}
    func stop() { stops += 1 }
}

@MainActor
@Suite struct MicCalibrationTests {
    func waitUntil(_ done: () -> Bool) async throws {
        let deadline = ContinuousClock.now + .seconds(5)
        while !done() && ContinuousClock.now < deadline { try await Task.sleep(for: .milliseconds(10)) }
        try #require(done())
    }

    @Test func combinedCapture() async throws {
        let controller = MicCalibrationController()
        let mic = CalibrationMic()
        controller.makeMic = { mic }
        var commands: [[String]] = []
        controller.tool = { args in
            commands.append(args)
            let script = """
            test "$(wc -c)" -eq 624000 || exit 3
            echo '{"mic_uid":"usb","device_name":"USB","sensitivity_mode":"auto","calibrated":true,"snr_db":22,"diagnosis":"近场人声分离清晰，自动档即可有效滤除背景杂音。","speaker_updated":true,"speaker_note":"个人声纹已更新，开关保持原状。"}'
            """
            return ("/bin/sh", ["-c", script])
        }
        controller.calibrate(device: 7, micUid: "usb", deviceName: "USB", alsoEnrollSpeaker: true)
        #expect(mic.deviceID == 7)
        mic.onChunk?(Data(count: 72_000))
        try await waitUntil { controller.flow.progress == 0.5 }
        #expect(controller.flow.phase == .recordingAmbient)
        mic.onChunk?(Data(count: 72_000))
        try await waitUntil { controller.flow.phase == .recordingSpeech }
        mic.onChunk?(Data(count: 480_001))
        try await waitUntil { controller.flow.status?.speakerUpdated == true }
        #expect(mic.stops == 1)
        if let directory = ProcessInfo.processInfo.environment["MIC_CALIBRATION_PREVIEW"] {
            let section = MicCalibrationSection(controller: controller, speaker: SpeakerProfileController(),
                                                updateSpeaker: .constant(false), busy: false,
                                                device: .init(id: 7, uid: "usb", name: "USB Microphone"))
            try CatalogRender.render(section.frame(width: 597).padding().background(P.surface),
                                     appearance: NSAppearance(named: .aqua),
                                     to: URL(fileURLWithPath: directory).appendingPathComponent("w5-preview.png"))
        }
        #expect(commands == [["mic-calibrate", "calibrate", "--rate", "24000", "--ambient-seconds", "3",
                              "--mic-uid", "usb", "--mic-name", "USB", "--also-enroll-speaker"]])
    }

    @Test func cancellation() async throws {
        let controller = MicCalibrationController()
        let mic = CalibrationMic()
        controller.makeMic = { mic }
        controller.tool = { _ in ("/bin/sh", ["-c", "cat >/dev/null; exec sleep 5"]) }
        controller.calibrate(device: 7, micUid: "usb", deviceName: "USB", alsoEnrollSpeaker: false)
        let late = mic.onChunk
        controller.cancel()
        controller.calibrate(device: 7, micUid: "usb", deviceName: "USB", alsoEnrollSpeaker: false)
        late?(Data(count: 624_000))
        mic.onChunk?(Data(count: 144_000))
        try await waitUntil { controller.flow.phase == .recordingSpeech }
        mic.onChunk?(Data(count: 480_000))
        try await waitUntil { controller.flow.phase == .analyzing }
        controller.cancel()
        controller.tool = { _ in ("/bin/sh", ["-c", "echo 'error new'"]) }
        controller.refresh()
        try await waitUntil { controller.flow.phase == .idle }
        #expect(controller.flow.error == "new")
        #expect(mic.stops == 2)
    }

    @Test func routing() async throws {
        struct Inputs: AudioInputListing {
            func inputDevices() -> [AudioInputDevice] {
                [.init(id: 1, uid: "internal", name: "Mac"), .init(id: 2, uid: "usb", name: "USB")]
            }
            func defaultInputDeviceID() -> UInt32? { 1 }
        }
        for edition in [AppEdition.official, .openSource] {
            let defaults = UserDefaults(suiteName: UUID().uuidString)!
            let state = AppState(store: defaults, microphones: Inputs(), edition: edition)
            var command: [String] = []
            state.micCalibration.tool = { args in
                command = args
                return ("/usr/bin/false", [])
            }
            #expect(state.resolvedMicrophone?.id == 1)
            #expect(state.brainEnvironment["FREEFALL_MIC_UID"] == "internal")
            state.companion.microphoneUID = "usb"
            try await waitUntil { command.contains("usb") }
            #expect(state.resolvedMicrophone?.id == 2)
            #expect(state.brainEnvironment["FREEFALL_MIC_UID"] == "usb")
        }
    }

    @Test func calibrationFailsImmediatelyWhenMicrophoneRouteFails() async throws {
        let controller = MicCalibrationController()
        let mic = CalibrationMic()
        controller.makeMic = { mic }
        controller.calibrate(device: 7, micUid: "usb", deviceName: "USB", alsoEnrollSpeaker: false)
        #expect(controller.flow.phase == .recordingAmbient)
        mic.onFailure?(MicStreamer.StartError.unavailable)
        try await waitUntil { controller.flow.phase == .idle }
        #expect(controller.flow.error != nil)
        #expect(mic.stops == 1)
    }
}
