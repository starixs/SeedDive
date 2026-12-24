import Testing
@testable import FreefallClient
import FreefallCore

extension BrainProofTests {
    @Test func onlyExplicitOwnedSkydiveStartRecords() throws {
        let (s, sent) = session(owner: true)
        let provider = LiveProviders.qwenDirect
        s.opened()
        s.startLive(provider: provider, recordReplay: true)
        #expect(!sent.value.contains { $0.type == EventType.liveStart })
        s.handle(created(proof: try #require(s.expectedBrainProof)))
        s.startLive(provider: LiveProviders.raixisSkydive, recordReplay: true)
        #expect(!sent.value.contains { $0.type == EventType.liveStart })
        s.startLive(provider: provider)
        s.stopLive()
        s.startLive(provider: provider, recordReplay: true)
        var acknowledged: String?
        s.events.liveState = { acknowledged = $0.replay_id }
        let on = Envelope(type: EventType.liveState, ts: 0, data: [
            "provider": .string(provider), "on": true, "replay_id": "episode"
        ])
        s.handle(on)
        #expect(acknowledged == nil)
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["provider": .string(provider), "on": false]))
        s.handle(on)
        #expect(acknowledged == "episode")
        s.stopLive()
        s.startLive(provider: provider)
        let starts = sent.value.filter { $0.type == EventType.liveStart }
        try #require(starts.count == 3)
        for (i, start) in starts.enumerated() {
            guard case .object(let data) = start.data else { Issue.record("Missing live.start body"); return }
            if i == 1 {
                #expect(data["record_replay"] == .bool(true))
            } else {
                #expect(!data.keys.contains("record_replay"))
            }
        }
        s.close()
        s.startLive(provider: provider, recordReplay: true)
        #expect(sent.value.filter { $0.type == EventType.liveStart }.count == 3)
    }

    @Test func externalServiceCannotRecordSkydive() {
        let (s, sent) = session(owner: false)
        s.opened()
        s.handle(created(proof: nil))
        s.startLive(provider: LiveProviders.qwenDirect, recordReplay: true)
        #expect(!sent.value.contains { $0.type == EventType.liveStart })
        s.close()
    }
}
