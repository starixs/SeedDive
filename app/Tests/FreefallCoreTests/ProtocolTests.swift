import Foundation
import Testing
@testable import FreefallCore

@Suite struct ProtocolTests {
    @Test func envelopeRoundTrip() throws {
        let create = SessionCreate(
            displays: [DisplayInfo(id: 1, widthPt: 1512, heightPt: 982, scale: 2, originX: 0, originY: 0)],
            mode: .background, inputBackend: "ax+pid", targetApp: "FixtureApp")
        let env = Envelope(type: EventType.sessionCreate, session: nil, ts: 0.0, data: try JSONValue.from(create))
        let text = try env.encoded()
        #expect(text.contains("\"type\":\"session.create\""))
        #expect(text.contains("\"modes\":[\"background\"]"))
        let back = try Envelope.decode(text)
        #expect(back == env)
        let p = try back.payload(SessionCreate.self)
        #expect(p.displays.first?.width_pt == 1512)
        #expect(p.mode == "background")
    }

    @Test func sessionCreateNamesTheMacKeyboardAndPreservesOlderPayloads() throws {
        for mode in [InputMode.drive, .background] {
            let create = SessionCreate(displays: [], mode: mode, inputBackend: "recording")
            let env = Envelope(type: EventType.sessionCreate, ts: 0, data: try JSONValue.from(create))
            let data = try Envelope.decode(env.encoded()).data
            #expect(data["platform"] == .string("macos"))
            #expect(data["client"] == .string(StarDive.clientName))
        }

        let old = #"{"client":"StarDive.app/0.0","displays":[],"modes":["drive"],"mode":"drive","input_backend":"recording"}"#
        let decoded = try JSONDecoder().decode(SessionCreate.self, from: Data(old.utf8))
        #expect(try JSONValue.from(decoded)["platform"] == nil)
    }

    @Test func decodeBrainCommands() throws {
        let text = """
        {"type":"computer.commands","id":"evt_1","session":"s_1","ts":12.5,
         "data":{"cmds":[{"cmd_id":"c1","line":"click 10 20","target":{"x":10,"y":20,"display":1}},
                         {"cmd_id":"c2","line":"type \\"Jev\\"","frame_seq":7}]}}
        """
        let env = try Envelope.decode(text)
        let cmds = try env.payload(CommandsEvent.self)
        #expect(cmds.cmds.count == 2)
        #expect(cmds.cmds[0].target?.display == 1)
        #expect(cmds.cmds[1].frame_seq == 7)
        #expect(CommandParser.parse(cmds.cmds[1].line)?.command == .type(text: "Jev"))
    }

    @Test func copyPayloadPreservesBase64AndEscapedText() throws {
        let bytes = Data(repeating: 0xff, count: 12_288)  // slash-heavy Base64, no clipboard access
        var copy = WireCommand(cmdID: "c1", line: "copy 0 0 64 48", frameSeq: 7)
        copy.image = .init(png: bytes.base64EncodedString(), width: 64, height: 48)
        let text = WireCommand(cmdID: "c2", line: "type \"https://example.invalid/路径/a\\\\b\"")
        let expected = CommandsEvent(cmds: [copy, text])
        let env = Envelope(type: EventType.commands, ts: 1, data: try JSONValue.from(expected))
        let decoded = try env.payload(CommandsEvent.self)
        #expect(decoded == expected)
        #expect(decoded.cmds.first?.image.flatMap { Data(base64Encoded: $0.png) } == bytes)
    }

    @Test func taskUpdatedAcceptsIntIDsAndStringNotes() throws {
        let env = try Envelope.decode(#"{"type":"task.updated","id":"e","ts":1,"data":{"task_id":3,"state":"active","title":"Search","notes":"one"}}"#)
        let t = try env.payload(TaskUpdated.self)
        #expect(t.task_id == "3")
        #expect(t.notes == ["one"])
        #expect(t.needs_input == nil)
        #expect(try JSONValue.from(t)["needs_input"] == nil)
    }

    @Test func taskUpdatedPreservesQuestionOnDone() throws {
        let env = try Envelope.decode(#"{"type":"task.updated","id":"e","ts":1,"data":{"task_id":3,"state":"done","title":"Search","needs_input":true}}"#)
        let task = try env.payload(TaskUpdated.self)
        #expect(task.needs_input == true)
        #expect(task == TaskUpdated(taskID: "3", state: "done", title: "Search", needsInput: true))
        #expect(try JSONValue.from(task)["needs_input"] == .bool(true))
    }

    @Test func nackAndResultsEncode() throws {
        let nack = InputNack(scope: .escape, cmdIDs: ["c3", "c4"], released: ["shift", "mouse_left"])
        let v = try JSONValue.from(nack)
        #expect(v["scope"]?.string == "escape")
        #expect(v["released"]?.array?.count == 2)
        let r = CommandResults(results: [CommandResult(cmdID: "c1", ok: false, at: 1.25, error: "stale_target")])
        let rv = try JSONValue.from(r)
        #expect(rv["results"]?.array?.first?["error"]?.string == "stale_target")
    }

    @Test func labelKnownValues() {
        #expect(LabelUpdated(label: "Waiting for you").known == .waiting)
        #expect(LabelUpdated(label: "Something new").known == .working)
    }

    @Test func jsonValueNumbersStayIntegers() throws {
        let v: JSONValue = ["a": 3, "b": 1.5, "c": [true, nil, "x"]]
        let s = String(decoding: try JSONEncoder().encode(v), as: UTF8.self)
        #expect(s.contains("\"a\":3"))
        #expect(s.contains("1.5"))
        #expect(v["c"]?.array?.count == 3)
    }

    @Test func mediaFrameRoundTripBigEndian() throws {
        let f = MediaFrame(kind: .jpeg, ts: 1350.478, seq: 258, payload: Data([0xFF, 0xD8, 0xFF]))
        let data = f.encoded()
        #expect(data.count == 16)
        #expect(data[0] == 0x01)
        // seq 258 big-endian = 00 00 01 02 at bytes 9..12
        #expect(Array(data[9...12]) == [0, 0, 1, 2])
        // ts big-endian: first byte of 1350.478 as float64 is 0x40
        #expect(data[1] == 0x40)
        let back = try MediaFrame.decode(data)
        #expect(back == f)
        #expect(throws: MediaFrame.DecodeError.tooShort) { try MediaFrame.decode(Data([1, 2])) }
        #expect(throws: MediaFrame.DecodeError.unknownKind(9)) { try MediaFrame.decode(Data(repeating: 9, count: 13)) }
    }

    @Test func fastBrainControlFieldsAndNorm1000InkRoundTrip() throws {
        let cmd = WireCommand(cmdID: "c9", line: "wait 500", frameSeq: 12, mode: "drive",
                              frameTs: 12.5, epoch: 4, elapsedCreditMs: 135.5, readonlyMode: false,
                              sensitiveIntent: true)
        let batch = CommandsEvent(cmds: [cmd], frameSeq: 12, frameTs: 12.5, epoch: 4, readonlyMode: false,
                                  sensitiveIntent: true)
        let env = Envelope(type: EventType.commands, ts: 13.0, data: try JSONValue.from(batch))
        let back = try Envelope.decode(try env.encoded()).payload(CommandsEvent.self)
        #expect(back == batch)
        #expect(back.cmds.first?.frame_ts == 12.5)
        #expect(back.cmds.first?.epoch == 4)
        #expect(back.cmds.first?.elapsed_credit_ms == 135.5)
        #expect(back.cmds.first?.readonly_mode == false)
        #expect(back.cmds.first?.sensitive_intent == true)

        let ink = InkDraw(shape: "rect", params: ["x": 100, "y": 200, "w": 300, "h": 150],
                          frameSeq: 12, coordSpace: "norm_1000", frameTs: 12.5, epoch: 4, color: "#16a34a", ttlMs: 8000)
        let inkEnv = Envelope(type: EventType.inkDraw, ts: 13.0, data: try JSONValue.from(ink))
        let inkBack = try Envelope.decode(try inkEnv.encoded()).payload(InkDraw.self)
        #expect(inkBack == ink)
    }

    @Test func questionKindAndOptionsRoundTrip() throws {
        let say = SayEvent(text: "要操作哪个页面？", kind: "question", options: ["微信", "浏览器"])
        let sayEnv = Envelope(type: EventType.say, ts: 14.0, data: try JSONValue.from(say))
        let sayBack = try Envelope.decode(try sayEnv.encoded()).payload(SayEvent.self)
        #expect(sayBack == say)
        #expect(sayBack.kind == "question")
        #expect(sayBack.options == ["微信", "浏览器"])

        let transcript = LiveTranscript(role: "agent", text: "要操作哪个页面？", final: true,
                                        kind: "question", options: ["微信", "浏览器"])
        let trEnv = Envelope(type: EventType.liveTranscript, ts: 14.5, data: try JSONValue.from(transcript))
        let trBack = try Envelope.decode(try trEnv.encoded()).payload(LiveTranscript.self)
        #expect(trBack == transcript)
        #expect(trBack.kind == "question")
        #expect(trBack.options == ["微信", "浏览器"])

        let lateUser = LiveTranscript(
            role: "user",
            text: "打开黄金矿工",
            final: true,
            after_reply: true,
            acting: false
        )
        let lateEnv = Envelope(type: EventType.liveTranscript, ts: 14.6, data: try JSONValue.from(lateUser))
        let lateBack = try Envelope.decode(try lateEnv.encoded()).payload(LiveTranscript.self)
        #expect(lateBack == lateUser)
        #expect(lateBack.after_reply == true)
        #expect(lateBack.acting == false)
    }
}
