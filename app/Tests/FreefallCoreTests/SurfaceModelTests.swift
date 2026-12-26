import Foundation
import Testing
@testable import FreefallCore

@Suite struct SurfaceModelTests {
    static func countdownWire(surfaceID: String = "cd_10", durationMs: Int = 10_000, onFinish: JSONValue? = nil) -> UISurface {
        var timerObj: [String: JSONValue] = [
            "id": .string("timer"),
            "type": .string("Countdown"),
            "duration_ms": .number(Double(durationMs)),
            "label": .string("倒计时"),
            "sound_on_end": .bool(true),
        ]
        if let onFinish { timerObj["on_finish"] = onFinish }
        return UISurface(
            surfaceID: surfaceID,
            op: "upsert",
            placement: "corner_pill",
            lifecycle: "pinned",
            epoch: 3,
            fallbackText: "已开始 10 秒倒计时。",
            components: [
                .object([
                    "id": .string("root"),
                    "type": .string("Row"),
                    "gap": .string("sm"),
                    "justify": .string("between"),
                    "children": .array([.string("timer"), .string("pause"), .string("close")]),
                ]),
                .object(timerObj),
                .object([
                    "id": .string("pause"),
                    "type": .string("Button"),
                    "label": .string("暂停"),
                    "tone": .string("secondary"),
                    "local_op": .object(["target": .string("timer"), "op": .string("toggle_pause")]),
                ]),
                .object([
                    "id": .string("close"),
                    "type": .string("Button"),
                    "label": .string("关闭"),
                    "tone": .string("secondary"),
                    "local_op": .object(["target": .string("surface"), "op": .string("dismiss")]),
                ]),
            ]
        )
    }

    @Test func parsesValidCountdownAndRejectsCyclesAndUnknownTypes() throws {
        let parsed = try #require(ParsedSurface.parse(Self.countdownWire()))
        #expect(parsed.surfaceID == "cd_10")
        #expect(parsed.placement == .cornerPill)
        #expect(parsed.lifecycle == .pinned)
        #expect(parsed.rootID == "root")
        #expect(parsed.nodes.count == 4)

        // Cycle rejected
        let cyclic = UISurface(
            surfaceID: "bad_cycle",
            op: "upsert",
            placement: "island",
            lifecycle: "ephemeral",
            fallbackText: "bad",
            components: [
                .object(["id": .string("root"), "type": .string("Row"), "children": .array([.string("child")])]),
                .object(["id": .string("child"), "type": .string("Column"), "children": .array([.string("root")])]),
            ]
        )
        #expect(ParsedSurface.parse(cyclic) == nil)

        // Unknown widget type rejected
        let html = UISurface(
            surfaceID: "bad_html",
            op: "upsert",
            placement: "island",
            lifecycle: "ephemeral",
            fallbackText: "bad",
            components: [.object(["id": .string("root"), "type": .string("Html"), "html": .string("<b>hi</b>")])]
        )
        #expect(ParsedSurface.parse(html) == nil)
    }

    @Test func jsonPointerResolvesAndMergesPatchData() {
        let base: JSONValue = .object([
            "reservation": .object(["destination": .string("京都"), "count": .number(2)]),
        ])
        #expect(SurfaceTextValue.path("/reservation/destination").resolve(in: base) == "京都")
        #expect(SurfaceTextValue.path("/reservation/count").resolve(in: base) == "2")

        let merged = JSONPointer.merge(
            base: base,
            patch: .object(["reservation": .object(["destination": .string("大阪")])])
        )
        #expect(SurfaceTextValue.path("/reservation/destination").resolve(in: merged) == "大阪")
        #expect(SurfaceTextValue.path("/reservation/count").resolve(in: merged) == "2")

        let action = SurfaceActionSpec(
            name: "confirm",
            context: ["city": .object(["@path": .string("/reservation/destination")]), "fixed": .bool(true)]
        )
        #expect(action.resolvedContext(data: merged) == .object(["city": .string("大阪"), "fixed": .bool(true)]))
    }

    @Test func monotonicCountdownTicksSmoothlyPausesResetsAndFiresOnce() {
        var timer = CountdownState(durationSeconds: 10, now: 100.0)
        #expect(timer.formattedClock == "00:10")
        #expect(timer.displaySeconds == 10)

        let f1 = timer.tick(now: 101.0)
        #expect(!f1)
        #expect(timer.formattedClock == "00:09")

        let f2 = timer.tick(now: 102.0)
        #expect(!f2)
        #expect(timer.formattedClock == "00:08")

        // Pause freezes remaining time across wall/monotonic advances
        timer.togglePause(now: 102.5)
        #expect(timer.isPaused)
        let f3 = timer.tick(now: 120.0)
        #expect(!f3)
        #expect(timer.displaySeconds == 8)

        // Resume continues from frozen remaining time (7.5s left)
        timer.togglePause(now: 120.0)
        #expect(!timer.isPaused)
        let f4 = timer.tick(now: 127.0)
        #expect(!f4)
        #expect(timer.displaySeconds == 1)

        // Crosses zero: transitions to finished exactly once
        let f5 = timer.tick(now: 127.6)
        #expect(f5)
        #expect(timer.isFinished)
        #expect(timer.formattedClock == "00:00")
        let f6 = timer.tick(now: 128.0)
        #expect(!f6)

        // Reset restarts cleanly
        timer.reset(now: 130.0)
        #expect(!timer.isFinished && !timer.isPaused)
        #expect(timer.formattedClock == "00:10")
    }

    @Test func parsesPhase2PrimitivesAndStopwatchTicksCleanly() throws {
        let wire = UISurface(
            surfaceID: "p2_1",
            op: "upsert",
            placement: "island",
            lifecycle: "ephemeral",
            epoch: 9,
            fallbackText: "Phase 2 组合卡片",
            components: [
                .object(["id": .string("root"), "type": .string("Column"), "children": .array([.string("sw"), .string("cl"), .string("kv"), .string("ch")])]),
                .object(["id": .string("sw"), "type": .string("Stopwatch"), "label": .string("演讲"), "autostart": .bool(true)]),
                .object(["id": .string("cl"), "type": .string("Checklist"), "title": .string("待办"), "items": .array([
                    .object(["id": .string("t1"), "text": .string("发周报"), "checked": .bool(false)]),
                    .object(["id": .string("t2"), "text": .string("回邮件"), "checked": .bool(true)]),
                ])]),
                .object(["id": .string("kv"), "type": .string("KeyValue"), "items": .array([
                    .object(["label": .string("邮箱"), "value": .object(["@path": .string("/email")]), "copyable": .bool(true), "insertable": .bool(true)]),
                ])]),
                .object(["id": .string("ch"), "type": .string("ChoiceList"), "action": .string("pick"), "items": .array([
                    .object(["id": .string("c1"), "title": .string("张明"), "subtitle": .string("产品组"), "badge": .string("微信")]),
                ])]),
            ],
            data: .object(["email": .string("ming@example.com")])
        )
        let parsed = try #require(ParsedSurface.parse(wire))
        #expect(parsed.nodes.count == 5)
        if case .keyValue(_, let items)? = parsed.nodes["kv"] {
            #expect(items[0].value.resolve(in: parsed.data) == "ming@example.com")
            #expect(items[0].copyable && items[0].insertable)
        } else {
            Issue.record("expected keyValue node")
        }

        var sw = StopwatchState(autostart: true, now: 10.0)
        sw.tick(now: 75.4)
        #expect(sw.formattedClock == "01:05")
        sw.togglePause(now: 75.4)
        sw.tick(now: 120.0)
        #expect(sw.formattedClock == "01:05")
        sw.togglePause(now: 120.0)
        sw.tick(now: 125.0)
        #expect(sw.formattedClock == "01:10")
        sw.reset(now: 125.0)
        #expect(sw.formattedClock == "00:00")
    }
}
