import AppKit
import Combine
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@Suite struct SurfaceAppTests {
    static func countdownWire(id: String = "cd_10", durationMs: Int = 10_000, onFinish: JSONValue? = nil) -> UISurface {
        var timerObj: [String: JSONValue] = [
            "id": .string("timer"),
            "type": .string("Countdown"),
            "duration_ms": .number(Double(durationMs)),
            "label": .string("倒计时"),
            "sound_on_end": .bool(true),
        ]
        if let onFinish { timerObj["on_finish"] = onFinish }
        return UISurface(
            surfaceID: id,
            op: "upsert",
            placement: "corner_pill",
            lifecycle: "pinned",
            epoch: 2,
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

    static func ephemeralCardWire(id: String = "card_1") -> UISurface {
        UISurface(
            surfaceID: id,
            op: "upsert",
            placement: "island",
            lifecycle: "ephemeral",
            epoch: 5,
            fallbackText: "准备就绪。",
            components: [
                .object(["id": .string("root"), "type": .string("Column"), "gap": .string("sm"), "children": .array([.string("title"), .string("go")])]),
                .object(["id": .string("title"), "type": .string("Text"), "text": .object(["@path": .string("/msg")]), "style": .string("title")]),
                .object([
                    "id": .string("go"),
                    "type": .string("Button"),
                    "label": .string("继续"),
                    "tone": .string("primary"),
                    "action": .object([
                        "name": .string("continue_step"),
                        "context": .object(["msg": .object(["@path": .string("/msg")])]),
                    ]),
                ]),
            ],
            data: .object(["msg": .string("确认执行下一步")])
        )
    }

    @MainActor
    @Test func countdownTicksChimesOnceAndSupportsLocalPauseAndLimitEviction() {
        var now = 500.0
        var chimes = 0
        var actions: [UIAction] = []
        let store = SurfaceStore(monotonicNow: { now }, wallNow: { 1_700_000_000.0 }, playChime: { chimes += 1 })
        store.onAction = { actions.append($0) }

        store.apply(Self.countdownWire(id: "cd_10", durationMs: 10_000))
        #expect(store.pinnedSurfaces.count == 1)
        #expect(store.pinnedSurfaces[0].countdowns["timer"]?.formattedClock == "00:10")

        now = 501.0; store.tickNow()
        #expect(store.pinnedSurfaces[0].countdowns["timer"]?.formattedClock == "00:09")
        now = 502.0; store.tickNow()
        #expect(store.pinnedSurfaces[0].countdowns["timer"]?.formattedClock == "00:08")

        // Local pause does not emit brain action
        store.performLocalOp(SurfaceLocalOp(target: "timer", op: .togglePause), surfaceID: "cd_10")
        now = 520.0; store.tickNow()
        #expect(store.pinnedSurfaces[0].countdowns["timer"]?.isPaused == true)
        #expect(store.pinnedSurfaces[0].countdowns["timer"]?.displaySeconds == 8)
        #expect(actions.isEmpty && chimes == 0)

        // Resume and finish
        store.performLocalOp(SurfaceLocalOp(target: "timer", op: .togglePause), surfaceID: "cd_10")
        now = 528.1; store.tickNow()
        #expect(store.pinnedSurfaces[0].countdowns["timer"]?.isFinished == true)
        #expect(store.pinnedSurfaces[0].countdowns["timer"]?.formattedClock == "00:00")
        #expect(chimes == 1)
        #expect(actions.isEmpty)  // pure reminder never wakes the model

        // Max 3 pinned surfaces FIFO eviction
        store.apply(Self.countdownWire(id: "cd_2"))
        store.apply(Self.countdownWire(id: "cd_3"))
        store.apply(Self.countdownWire(id: "cd_4"))
        #expect(store.pinnedSurfaces.map(\.id) == ["cd_2", "cd_3", "cd_4"])

        // Dismiss local op cleans up cleanly
        store.performLocalOp(SurfaceLocalOp(target: "surface", op: .dismiss), surfaceID: "cd_2")
        #expect(store.pinnedSurfaces.map(\.id) == ["cd_3", "cd_4"])
    }

    @MainActor
    @Test func escapeKeepsPinnedCountdownVisibleButInvalidatesDeferredCallback() {
        var now = 100.0
        var chimes = 0
        var actions: [UIAction] = []
        let store = SurfaceStore(monotonicNow: { now }, playChime: { chimes += 1 })
        store.onAction = { actions.append($0) }

        store.apply(Self.countdownWire(id: "cd_hook", durationMs: 5_000, onFinish: .object(["name": .string("timer_done")])))
        store.apply(Self.ephemeralCardWire(id: "eph_1"))
        #expect(store.ephemeralSurface?.id == "eph_1")
        #expect(store.pinnedSurfaces.count == 1)

        // Double-Esc: clears ephemeral, keeps pinned visible, invalidates on_finish callback
        store.handleEscapeStop()
        #expect(store.ephemeralSurface == nil)
        #expect(store.pinnedSurfaces.map(\.id) == ["cd_hook"])

        now = 106.0
        store.tickNow()
        #expect(store.pinnedSurfaces[0].countdowns["timer"]?.isFinished == true)
        #expect(chimes == 1)
        #expect(actions.isEmpty)
    }

    @MainActor
    @Test func islandDisplaysEphemeralSurfaceAndDispatchesResolvedAction() throws {
        _ = NSApplication.shared
        let state = onboardingState()
        state.onboarded = true
        state.status = .connected
        var sent: [UIAction] = []
        state.onSurfaceActionForTesting = { sent.append($0) }

        let island = IslandSession(state: state)
        state.surfaceStore.apply(Self.ephemeralCardWire(id: "card_island"))
        island.refresh()
        #expect(island.phase == .reply)
        #expect(island.isTimeoutSuppressed)

        let entry = try #require(state.surfaceStore.ephemeralSurface)
        if case .button(_, _, _, _, let actionSpec?) = entry.surface.nodes["go"] {
            state.surfaceStore.triggerAction(actionSpec, surfaceID: entry.id)
        } else {
            Issue.record("expected button node")
        }
        #expect(sent.count == 1)
        #expect(sent[0].surface_id == "card_island")
        #expect(sent[0].action == "continue_step")
        #expect(sent[0].context == .object(["msg": .string("确认执行下一步")]))
        #expect(state.surfaceStore.ephemeralSurface == nil)
    }

    @MainActor
    @Test func pinnedPanelProtectsFromCaptureStaysNonActivatingAndPositionsTopRight() throws {
        _ = NSApplication.shared
        let store = SurfaceStore(monotonicNow: { 10.0 }, playChime: {})
        store.apply(Self.countdownWire(id: "cd_panel", durationMs: 10_000))

        let panel = PinnedSurfacePanel(rootView: AnyView(PinnedSurfaceStackView(store: store)))
        #expect(panel.sharingType == .none)
        #expect(!panel.canBecomeKey)
        #expect(!panel.canBecomeMain)
        #expect(panel.isMovableByWindowBackground)

        let visible = NSRect(x: 0, y: 0, width: 1512, height: 950)
        let frame = PinnedSurfaceController.topRightFrame(size: CGSize(width: 304, height: 68), visible: visible)
        #expect(frame.maxX == visible.maxX - PinnedSurfaceController.marginRight)
        #expect(frame.maxY == visible.maxY - PinnedSurfaceController.marginTop)

        // Offscreen SwiftUI render check in both Light and Dark appearances
        var previewNow = 10.0
        let previewStore = SurfaceStore(monotonicNow: { previewNow }, playChime: {})
        previewStore.apply(Self.countdownWire(id: "cd_running", durationMs: 10_000))
        previewStore.apply(Self.countdownWire(id: "cd_done", durationMs: 1_000))
        previewNow = 12.0
        previewStore.tickNow()  // cd_running shows 00:08, cd_done shows 00:00 时间到

        let outDir = ProcessInfo.processInfo.environment["STARDIVE_SURFACE_PREVIEW_DIR"]
        for (name, scheme) in [("light", ColorScheme.light), ("dark", ColorScheme.dark)] {
            let renderer = ImageRenderer(
                content: PinnedSurfaceStackView(store: previewStore)
                    .padding(12)
                    .background(scheme == .dark ? Color(red: 0.07, green: 0.08, blue: 0.10) : Color(red: 0.93, green: 0.93, blue: 0.95))
                    .environment(\.colorScheme, scheme)
            )
            renderer.scale = 2
            let image = try #require(renderer.nsImage)
            #expect(image.size.width >= 300)
            #expect(image.size.height >= 100)
            if let outDir, !outDir.isEmpty,
               let tiff = image.tiffRepresentation,
               let rep = NSBitmapImageRep(data: tiff),
               let png = rep.representation(using: .png, properties: [:]) {
                let dirURL = URL(fileURLWithPath: outDir)
                try? FileManager.default.createDirectory(at: dirURL, withIntermediateDirectories: true)
                try png.write(to: dirURL.appendingPathComponent("pinned-countdown-\(name).png"))
            }
        }
    }

    @MainActor
    @Test func phase2ChecklistKeyValueChoiceListAndStopwatchWorkEndToEnd() throws {
        var now = 200.0
        var copied: [String] = []
        var inserted: [String] = []
        var actions: [UIAction] = []
        let store = SurfaceStore(
            monotonicNow: { now },
            playChime: {},
            copyToClipboard: { copied.append($0) }
        )
        store.onInsertText = { inserted.append($0) }
        store.onAction = { actions.append($0) }

        // 1. Pinned Checklist + Stopwatch
        let pinnedWire = UISurface(
            surfaceID: "note_1",
            op: "upsert",
            placement: "corner_pill",
            lifecycle: "pinned",
            epoch: 4,
            fallbackText: "今日待办与计时",
            components: [
                .object(["id": .string("root"), "type": .string("Column"), "gap": .string("sm"), "children": .array([.string("sw"), .string("cl")])]),
                .object(["id": .string("sw"), "type": .string("Stopwatch"), "label": .string("专注"), "autostart": .bool(true)]),
                .object(["id": .string("cl"), "type": .string("Checklist"), "title": .string("今日待办"), "items": .array([
                    .object(["id": .string("t1"), "text": .string("发周报"), "checked": .bool(false)]),
                    .object(["id": .string("t2"), "text": .string("回邮件"), "checked": .bool(true)]),
                ])]),
            ]
        )
        store.apply(pinnedWire)
        now = 265.0
        store.tickNow()
        #expect(store.pinnedSurfaces[0].stopwatches["sw"]?.formattedClock == "01:05")

        // Local checklist toggle emits zero brain actions
        store.toggleChecklistItem(surfaceID: "note_1", componentID: "cl", itemID: "t1")
        #expect(store.pinnedSurfaces[0].checklistChecked["cl"]?["t1"] == true)
        #expect(actions.isEmpty)

        // 2. Ephemeral KeyValue + ChoiceList card
        let ephWire = UISurface(
            surfaceID: "pick_1",
            op: "upsert",
            placement: "island",
            lifecycle: "ephemeral",
            epoch: 6,
            fallbackText: "请选择联系人",
            components: [
                .object(["id": .string("root"), "type": .string("Column"), "gap": .string("sm"), "children": .array([.string("kv"), .string("ch")])]),
                .object(["id": .string("kv"), "type": .string("KeyValue"), "items": .array([
                    .object(["label": .string("邮箱"), "value": .string("ming@example.com"), "copyable": .bool(true), "insertable": .bool(true)]),
                ])]),
                .object(["id": .string("ch"), "type": .string("ChoiceList"), "action": .string("pick_contact"), "items": .array([
                    .object(["id": .string("c1"), "title": .string("张明"), "subtitle": .string("产品组"), "badge": .string("微信")]),
                    .object(["id": .string("c2"), "title": .string("张铭"), "subtitle": .string("研发组"), "badge": .string("飞书")]),
                ])]),
            ]
        )
        store.apply(ephWire)
        store.copyValue("ming@example.com")
        store.insertValue("ming@example.com")
        #expect(copied == ["ming@example.com"])
        #expect(inserted == ["ming@example.com"])

        // Offscreen render check for Phase 2 island card
        let ephEntry = try #require(store.ephemeralSurface)
        let renderer = ImageRenderer(
            content: SurfaceView(entry: ephEntry, store: store)
                .padding(14)
                .frame(width: 460)
                .background(Color.white)
        )
        renderer.scale = 2
        let img = try #require(renderer.nsImage)
        #expect(img.size.width >= 440 && img.size.height >= 120)
        if let outDir = ProcessInfo.processInfo.environment["STARDIVE_SURFACE_PREVIEW_DIR"], !outDir.isEmpty,
           let tiff = img.tiffRepresentation,
           let rep = NSBitmapImageRep(data: tiff),
           let png = rep.representation(using: .png, properties: [:]) {
            let dirURL = URL(fileURLWithPath: outDir)
            try? FileManager.default.createDirectory(at: dirURL, withIntermediateDirectories: true)
            try png.write(to: dirURL.appendingPathComponent("phase2-island-card.png"))
        }

        // Selecting choice emits structured UIAction and dismisses ephemeral card
        store.selectChoice(
            surfaceID: "pick_1",
            action: "pick_contact",
            item: SurfaceChoiceItem(id: "c2", title: "张铭", subtitle: "研发组", badge: "飞书"),
            index: 2
        )
        #expect(store.ephemeralSurface == nil)
        #expect(actions.count == 1)
        #expect(actions[0].surface_id == "pick_1")
        #expect(actions[0].action == "pick_contact")
        #expect(actions[0].context == .object(["id": .string("c2"), "index": .number(2), "title": .string("张铭")]))
    }

    @MainActor
    @Test func movingAnIDBetweenSurfacesReplacesItsPreviousState() {
        var now = 0.0
        var sounds = 0
        var actions: [UIAction] = []
        let store = SurfaceStore(monotonicNow: { now }, playChime: { sounds += 1 })
        store.onAction = { actions.append($0) }
        let countdown = Self.countdownWire(id: "same", durationMs: 1_000, onFinish: ["name": "finished"])
        store.apply(countdown)
        store.apply(Self.ephemeralCardWire(id: "same"))
        now = 2
        store.tickNow()
        #expect(store.pinnedSurfaces.isEmpty)
        #expect(store.ephemeralSurface?.id == "same")
        #expect(sounds == 0 && actions.isEmpty)
        store.apply(Self.countdownWire(id: "other"))
        store.apply(countdown)
        #expect(store.ephemeralSurface == nil)
        #expect(store.pinnedSurfaces.map(\.id) == ["other", "same"])
        store.performLocalOp(SurfaceLocalOp(target: "timer", op: .togglePause), surfaceID: "same")
        #expect(store.pinnedSurfaces.last?.countdowns["timer"]?.isPaused == true)
    }

    @MainActor
    @Test func pauseJustAfterDeadlinePreservesOneFinishAndRespectsEscape() {
        for stopped in [false, true] {
            var now = 0.0
            var sounds = 0
            var actions: [UIAction] = []
            let store = SurfaceStore(monotonicNow: { now }, playChime: { sounds += 1 })
            store.onAction = { actions.append($0) }
            store.apply(Self.countdownWire(durationMs: 1_000, onFinish: ["name": "finished"]))
            if stopped { store.handleEscapeStop() }
            now = 1.01
            store.performLocalOp(SurfaceLocalOp(target: "timer", op: .togglePause), surfaceID: "cd_10")
            store.tickNow()
            #expect(sounds == 1)
            #expect(actions.count == (stopped ? 0 : 1))
            #expect(!store.hasActiveTickingTimer)
        }
    }

    @MainActor
    @Test func clockTickPublishesOneBatchAndSkipsStaticSurfaces() {
        var now = 0.0
        let store = SurfaceStore(monotonicNow: { now }, playChime: {})
        store.apply(Self.ephemeralCardWire())
        for id in ["a", "b", "c"] { store.apply(Self.countdownWire(id: id)) }
        store.performLocalOp(SurfaceLocalOp(target: "timer", op: .togglePause), surfaceID: "c")
        var pinned = 0, island = 0
        let pins = store.$pinnedSurfaces.dropFirst().sink { _ in pinned += 1 }
        let card = store.$ephemeralSurface.dropFirst().sink { _ in island += 1 }
        withExtendedLifetime((pins, card)) {
            for i in 1...10 {
                now = Double(i) / 10
                store.tickNow()
            }
            #expect(pinned == 10 && island == 0)
            #expect(store.pinnedSurfaces.map { $0.countdowns["timer"]?.displaySeconds } == [9, 9, 10])
        }
    }

    @MainActor
    @Test func pinnedLayoutSkipsProgressOnlyTicksButTracksLabelsAndWidth() {
        var now = 0.0
        let store = SurfaceStore(monotonicNow: { now }, playChime: {})
        store.apply(Self.countdownWire(durationMs: 3_600_500))
        let start = store.pinnedSurfaces
        now = 0.1
        store.tickNow()
        #expect(PinnedSurfaceController.samePanelLayout(start, store.pinnedSurfaces))
        now = 1.6
        store.tickNow()
        let shorter = store.pinnedSurfaces
        #expect(!PinnedSurfaceController.samePanelLayout(start, shorter))
        store.performLocalOp(SurfaceLocalOp(target: "timer", op: .togglePause), surfaceID: "cd_10")
        #expect(!PinnedSurfaceController.samePanelLayout(shorter, store.pinnedSurfaces))
        store.dismiss(surfaceID: "cd_10")
        #expect(!PinnedSurfaceController.samePanelLayout(shorter, store.pinnedSurfaces))
    }

    @MainActor
    @Test func islandForwardsSurfaceChangesWhenFallbackTextIsUnchanged() {
        let state = onboardingState()
        state.onboarded = true
        state.status = .connected
        let island = IslandSession(state: state)
        let card = UISurface(
            surfaceID: "list", placement: "island", lifecycle: "ephemeral",
            epoch: 2, fallbackText: "Checklist", components: [
                ["id": "root", "type": "Checklist", "items": [["id": "a", "text": "Item"]]],
            ]
        )
        state.surfaceStore.apply(card)
        island.refresh()
        #expect(island.phase == .reply)
        var changes = 0
        let observation = island.objectWillChange.sink { _ in changes += 1 }
        withExtendedLifetime(observation) {
            state.surfaceStore.toggleChecklistItem(surfaceID: "list", componentID: "root", itemID: "a")
            #expect(changes > 0)
            let afterCheck = changes
            state.surfaceStore.apply(UISurface(
                surfaceID: "list", op: "patch_data", placement: "island", lifecycle: "ephemeral",
                epoch: 2, fallbackText: "Checklist", data: ["message": "Updated"]
            ))
            #expect(changes > afterCheck)
            #expect(state.surfaceStore.ephemeralSurface?.checklistChecked["root"]?["a"] == true)
        }
        island.send(.edit)
        state.draft = "Unsent draft"
        state.surfaceStore.apply(Self.ephemeralCardWire())
        island.refresh()
        #expect(island.phase == .typing && state.draft == "Unsent draft")
    }

    @MainActor
    @Test func delayedControlsAreNotReboundToAnotherSurfaceWithTheSameID() throws {
        var now = 0.0
        let store = SurfaceStore(monotonicNow: { now }, playChime: {})
        let card = Self.ephemeralCardWire()
        store.apply(card)
        let first = try #require(store.ephemeralSurface)
        #expect(store.isCurrent(first))
        store.apply(UISurface(
            surfaceID: first.id, op: "patch_data", placement: "island", lifecycle: "ephemeral",
            epoch: 5, fallbackText: "Updated", data: ["msg": "Updated"]
        ))
        #expect(!store.isCurrent(first))
        store.apply(card)
        let second = try #require(store.ephemeralSurface)
        #expect(!store.isCurrent(first) && store.isCurrent(second))
        store.dismiss(surfaceID: second.id)
        #expect(!store.isCurrent(second))
        store.apply(Self.countdownWire())
        let timer = try #require(store.pinnedSurfaces.first)
        now = 0.2
        store.tickNow()
        #expect(store.isCurrent(timer))
    }
}
