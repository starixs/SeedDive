import Testing
import FreefallCore

@Suite struct MicCalibrationFlowTests {
    let json = #"{"mic_uid":"usb","device_name":"USB","sensitivity_mode":"quiet","calibrated":true,"snr_db":17.3,"diagnosis":"ok","speaker_updated":false,"speaker_note":""}"#

    @Test func phasesAndReadback() {
        var flow = MicCalibrationFlow()
        #expect(flow.begin(.analyzing, micUid: "usb") == false)
        #expect(flow.begin(.checking, micUid: "usb") == true)
        #expect(flow.finish(success: true) == false)
        #expect(flow.status == nil)
        #expect(flow.begin(.selecting, micUid: "usb") == true)
        flow.receive(json)
        #expect(flow.finish(success: true) == true)
        #expect(flow.begin(.recordingAmbient, micUid: "usb") == true)
        #expect(flow.begin(.checking, micUid: "usb") == false)
        flow.recorded(72_000)
        #expect(flow.progress == 0.5)
        flow.recorded(144_000)
        #expect(flow.phase == .recordingSpeech && flow.progress == 0)
        flow.recorded(384_000)
        #expect(flow.progress == 0.5)
        #expect(flow.begin(.analyzing, micUid: "usb") == false)
        flow.recorded(624_000)
        #expect(flow.begin(.analyzing, micUid: "usb") == true)
        flow.receive(json)
        #expect(flow.finish(success: true) == true)
        #expect(flow.status?.snrDb == 17.3)
        #expect(flow.begin(.setting(.nearfield), micUid: "usb") == true)
        flow.receive(json)
        #expect(flow.finish(success: true) == false)
        #expect(flow.status?.sensitivityMode == .quiet)
        #expect(flow.begin(.setting(.quiet), micUid: "usb") == true)
        flow.receive(json)
        #expect(flow.finish(success: true) == true)
        #expect(flow.begin(.deleting, micUid: "usb") == true)
        flow.receive(json.replacingOccurrences(of: "true", with: "false"))
        #expect(flow.finish(success: true) == true)
        #expect(flow.status?.calibrated == false)
    }

    @Test func recover() {
        var flow = MicCalibrationFlow()
        #expect(flow.begin(.recordingAmbient, micUid: "usb") == true)
        flow.cancel()
        flow.receive(json)
        #expect(flow.status == nil)
        #expect(flow.begin(.checking, micUid: "other") == true)
        flow.receive(json)
        #expect(flow.finish(success: true) == false)
        #expect(flow.begin(.checking, micUid: "usb") == true)
        flow.receive("error no input")
        #expect(flow.finish(success: false) == false)
        #expect(flow.error == "no input")
        #expect(flow.begin(.checking, micUid: "usb") == true)
        flow.receive(json)
        #expect(flow.finish(success: true) == true)
        #expect(flow.error == nil)
    }
}
