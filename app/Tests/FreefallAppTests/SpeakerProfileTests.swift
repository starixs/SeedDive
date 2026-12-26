import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

private final class EnrollmentMic: MicrophoneStreaming {
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var onFailure: ((Error) -> Void)?
    var deviceID: UInt32?
    var stops = 0
    func start() throws {}
    func stop() { stops += 1 }
}

@MainActor
@Suite struct SpeakerProfileTests {
    func waitUntil(_ done: () -> Bool) async throws {
        let deadline = ContinuousClock.now + .seconds(5)
        while !done() && ContinuousClock.now < deadline { try await Task.sleep(for: .milliseconds(10)) }
        try #require(done())
    }

    @Test func enrollmentUsesStdinAndRequiresOptIn() async throws {
        let controller = SpeakerProfileController()
        let mic = EnrollmentMic()
        controller.makeMic = { mic }
        var changes = 0
        controller.changed = { changes += 1 }
        var commands: [[String]] = []
        controller.tool = { args in
            commands.append(args)
            let script = """
            test "$1" = speaker-profile || exit 1
            enrolled=false
            enabled=false
            case "$2" in
              status|delete) ;;
              enroll) test "$3" = --rate && test "$4" = 24000 && test "$#" = 4 || exit 2
                      test "$(wc -c)" -eq 480000 || exit 3
                      enrolled=true ;;
              toggle) enrolled=true; test "$3" = on && enabled=true ;;
              *) exit 4 ;;
            esac
            echo '{"runtime":true,"models_ready":true,"enrolled":'$enrolled',"enabled":'$enabled',"broken":false,"error":""}'
            """
            return ("/bin/sh", ["-c", script, "fake"] + args)
        }
        controller.refresh()
        try await waitUntil { controller.flow.status?.available == true }
        #expect(commands == [["speaker-profile", "status"]])
        controller.record(device: 7)
        #expect(mic.deviceID == 7)
        let late = mic.onChunk
        late?(Data(count: 240000))
        try await waitUntil { controller.flow.progress == 0.5 }
        controller.cancel()
        late?(Data(count: 240000))
        #expect(mic.stops == 1)
        controller.record(device: nil)
        mic.onChunk?(Data(count: 120000))
        try await waitUntil { controller.flow.progress == 0.25 }
        mic.onChunk?(Data(count: 361000))
        try await waitUntil { changes == 1 }
        #expect(mic.stops == 2)
        #expect(commands.count == 2)
        #expect(controller.flow.status?.enabled == false)
        controller.toggle(true)
        try await waitUntil { changes == 2 }
        #expect(controller.flow.status?.enabled == true)
        controller.delete()
        try await waitUntil { changes == 3 }
        #expect(controller.flow.status?.enrolled == false)
    }

    @Test func cancellationIgnoresLateOutput() async throws {
        let controller = SpeakerProfileController()
        controller.tool = { args in
            let status = #"{"runtime":true,"models_ready":false,"enrolled":false,"enabled":false,"broken":false,"error":""}"#
            let script = args.last == "prepare" ? "echo progress 0.25; exec sleep 5" : "echo '\(status)'"
            return ("/bin/sh", ["-c", script])
        }
        controller.refresh()
        try await waitUntil { controller.flow.status != nil }
        controller.prepare()
        try await waitUntil { controller.flow.progress == 0.25 }
        controller.cancel()
        controller.refresh()
        try await waitUntil { controller.flow.phase == .idle }
        #expect(controller.flow.error == nil)
        #expect(controller.flow.status?.modelsReady == false)
    }

    @Test func enrollmentFailsImmediatelyWhenMicrophoneRouteFails() async throws {
        let controller = SpeakerProfileController()
        let mic = EnrollmentMic()
        controller.makeMic = { mic }
        controller.tool = { _ in
            ("/bin/sh", ["-c", #"echo '{"runtime":true,"models_ready":true,"enrolled":false,"enabled":false,"broken":false,"error":""}'"#])
        }
        controller.refresh()
        try await waitUntil { controller.flow.status?.available == true }
        controller.record(device: 7)
        #expect(controller.flow.phase == .recording)
        mic.onFailure?(MicStreamer.StartError.unavailable)
        try await waitUntil { controller.flow.phase == .idle }
        #expect(controller.flow.error != nil)
        #expect(mic.stops == 1)
    }
}
