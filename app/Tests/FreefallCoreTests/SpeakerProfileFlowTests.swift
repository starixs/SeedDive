import FreefallCore
import Testing

@Suite struct SpeakerProfileFlowTests {
    let ready = #"{"runtime":true,"models_ready":true,"enrolled":false,"enabled":false,"broken":false,"error":""}"#

    @Test func requiresReadback() {
        var flow = SpeakerProfileFlow()
        #expect(flow.begin(.recording) == false)
        #expect(flow.begin(.checking) == true)
        flow.receive(ready)
        flow.finish(success: true)
        #expect(flow.status?.available == true)
        #expect(flow.begin(.preparing) == true)
        flow.receive("progress 0.43")
        flow.receive("progress nan")
        #expect(flow.progress == 0.43)
        #expect(flow.begin(.recording) == false)
        flow.receive("ready")
        flow.finish(success: true)
        #expect(flow.error != nil)
        #expect(flow.begin(.recording) == true)
        flow.recorded(0.5)
        #expect(flow.progress == 0.5)
        flow.cancel()
        #expect(flow.begin(.enrolling) == false)
    }

    @Test func brokenAndMissingRuntime() {
        var flow = SpeakerProfileFlow()
        #expect(flow.begin(.checking) == true)
        flow.receive(#"{"runtime":false,"models_ready":false,"enrolled":false,"enabled":false,"broken":true,"error":"损坏"}"#)
        flow.finish(success: true)
        #expect(flow.status?.error == "损坏")
        #expect(flow.begin(.preparing) == false)
        #expect(flow.begin(.toggling(true)) == false)
        #expect(flow.begin(.recording) == false)
        #expect(flow.begin(.deleting) == true)
        flow.receive("error 钥匙串不可用")
        #expect(flow.finish(success: false) == false)
        #expect(flow.error == "钥匙串不可用")
        #expect(flow.status?.broken == true)
    }
}
