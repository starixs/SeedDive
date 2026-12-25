import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@MainActor @Suite struct ElementTablePublicationTests {
    @Test func fullTableMatchesTheWireEnvelope() throws {
        var field = AXElementInfo(role: "AXTextField", title: "目录/One", x: 2, y: 3, w: 60, h: 20, n: 1, enabled: false)
        field.can_type = false
        let button = AXElementInfo(role: "AXButton", x: 2, y: 30, w: 60, h: 20, n: 2, help: "Next")
        for session in [nil, "fixture"] {
            let table = AXElements(table: "e1", frameSeq: 1, frame: [640, 480], elements: [field, button],
                                   truncated: session == nil ? nil : true)
            let actual = try Envelope.encodedElements(table, session: session, ts: 1.25)
            let id = try Envelope.decode(actual).id
            #expect(id.hasPrefix("evt_"))
            let expected = try Envelope(type: EventType.axElements, id: id, session: session, ts: 1.25,
                                        data: JSONValue.from(table)).encoded()
            #expect(actual.utf8.elementsEqual(expected.utf8))
        }
    }

    @Test(arguments: [false, true])
    func changingOnlyTruncationPublishesANewTable(initiallyCut: Bool) throws {
        var config = SessionConfig()
        config.mode = .drive
        config.recordInputOnly = true
        config.inputTap = false
        config.captureEnabled = false
        let client = ClientSession(config: config)

        // Signal an open connection without starting a socket. Only the tap receives events.
        let connection = client.connection
        let session = URLSession(configuration: .ephemeral)
        defer { session.invalidateAndCancel() }
        let task = session.webSocketTask(with: connection.url)
        connection.task = task
        connection.urlSession(session, webSocketTask: task, didOpenWithProtocol: nil)
        try #require(connection.isOpen)
        connection.task = nil  // Never resume a socket or send traffic outside the tap.
        try #require(task.state == .suspended && connection.task == nil)
        var sent: [Envelope] = []
        connection.sentTap = { sent.append($0) }

        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 640, heightPt: 480, scale: 1)
        let mapping = Mapping(shotW: 640, shotH: 480, display: display)
        let pid = ProcessInfo.processInfo.processIdentifier
        let info = AXElementInfo(role: "AXButton", title: "Next", x: 10, y: 10, w: 30, h: 20)
        let snapshot = ElementSnapshot(role: info.role, name: "Next", frame: [10, 10, 30, 20], enabled: true, pid: pid)
        // The handle is never queried. Only the number of identical candidates changes.
        let entry = ElementEntry(info: info, actionable: true, snapshot: snapshot, ref: AXNode.application(pid: pid))
        let limit = ElementOrdering.defaultLimit
        func publish(_ seq: UInt32, _ count: Int) throws -> AXElements {
            let (entries, cut) = ElementOrdering.numbered(Array(repeating: entry, count: count))
            sent.removeAll()
            client.publishTable(seq: seq, mapping: mapping, entries: entries, truncated: cut)
            try #require(sent.count == 1)
            #expect(sent[0].type == EventType.axElements)
            return try sent[0].payload(AXElements.self)
        }

        let first = try publish(1, initiallyCut ? limit + 1 : limit)
        let count = initiallyCut ? limit : limit + 1
        let changed = try publish(2, count)
        let same = try publish(3, initiallyCut ? limit : limit + 2)

        #expect(client.tables.order == [first.table, changed.table])
        #expect(first.unchanged == nil)
        let original = try #require(first.elements)
        #expect(original.count == limit)
        #expect(first.truncated == (initiallyCut ? true : nil))
        #expect(changed.table != first.table)
        #expect(changed.frame_seq == 2)
        #expect(changed.unchanged == nil)
        #expect(changed.truncated == (initiallyCut ? nil : true))
        let retained = try #require(changed.elements)
        #expect(retained == original)
        #expect(same == AXElements(table: changed.table, frameSeq: 3, frame: [640, 480], elements: nil, unchanged: true))
    }
}
