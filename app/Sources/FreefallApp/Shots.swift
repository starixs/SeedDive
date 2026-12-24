import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// `FreefallApp --shot NAME`: render one window with sample data so the
/// design can be checked against the mock. No brain, no microphone, no prompts.
enum Shots {
    static var keep: [AnyObject] = []
    static let suite = "com.starixs.StarDive.shots"

    /// Sample settings go to a throwaway suite. They used to go to the user's
    /// own settings: a shot of the dry-run page left the real install on the
    /// Demo model, which plans and never acts.
    static func isolateSettings(store given: UserDefaults? = nil) {
        guard let store = given ?? UserDefaults(suiteName: suite) else { exit(2) }
        if given == nil { store.removePersistentDomain(forName: suite) }
        AppState.store = store
        HistoryStore.enabled = false
    }

    @MainActor static func run(name: String, argv: [String]) {
        KeychainStore.service = suite
        isolateSettings()
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        if let i = argv.firstIndex(of: "--theme"), i + 1 < argv.count {
            app.appearance = NSAppearance(named: argv[i + 1] == "dark" ? .darkAqua : .aqua)
        }
        let state = sample()
        state.quietSessions = true
        state.readPermissions = { .init(screenRecording: true, accessibility: false, microphone: .notAsked) }
        state.recordReadiness = { _ in }
        state.agentAccounts = OnboardingRender.accounts([])
        let w: NSWindow
        switch name {
        case "island":
            let session = IslandSession(state: state, preview: .ready)
            w = IslandPanel(session: session)
            w.setContentSize(session.size)
        case "permission-guide":
            let guideState = PermissionGuideState(
                focus: .accessibility,
                grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)
            )
            let vm = PermissionGuideViewModel(
                guide: guideState,
                dragBundleURL: URL(fileURLWithPath: "/Applications/StarDive.app")
            )
            let host = NSHostingView(rootView: PermissionGuideView(model: vm).environment(\.onboardingStatic, true))
            let size = PermissionGuideController.panelSize
            w = NSWindow(contentRect: NSRect(origin: .zero, size: size), styleMask: [.borderless], backing: .buffered, defer: false)
            w.isOpaque = false
            w.backgroundColor = .clear
            w.contentView = host
        case "settings", "privacy", "settings-about":
            if name == "privacy" { state.settingsPane = .privacy }
            if name == "settings-about" { state.settingsPane = .about }
            w = AppWindows.window(SettingsView(state: state).environment(\.onboardingStatic, true),
                                  title: tr("设置", "Settings"))
        case "feedback-official", "feedback-official-qr":
            let official = AppState(store: AppState.store, edition: .official)
            official.quietSessions = true
            official.raixisStatus = .signedIn(.init(email: "demo@example.com", displayName: "StarDive Demo", credits: 120))
            official.keyIsSaved = { _ in true }
            let ctx = UserFeedback.Context(source: .problem, prefilledTitle: tr("桌面任务遇到问题", "Desktop task issue"),
                                           prefilledProblem: tr("未能在目标应用中定位输入框。", "Could not locate input field in target app."))
            w = AppWindows.window(
                FeedbackView(state: official, context: ctx, previewWeChatPopover: name == "feedback-official-qr")
                    .environment(\.onboardingStatic, true),
                title: tr("提交反馈", "Send feedback")
            )
        case "feedback-oss":
            let oss = AppState(store: AppState.store, edition: .openSource)
            oss.quietSessions = true
            oss.raixisStatus = .signedOut
            oss.keyIsSaved = { _ in true }
            let ctx = UserFeedback.Context(source: .menuBar)
            w = AppWindows.window(FeedbackView(state: oss, context: ctx).environment(\.onboardingStatic, true),
                                  title: tr("反馈与报障", "Feedback & issues"))
        case "popover", "popover-demo":
            if name == "popover-demo" {  // the Demo model with a Codex CLI signed in
                state.provider = "Demo"
                state.model = "demo"
                state.status = .off
                state.tasks = []
                state.chatgptSignIn = .chatgpt
                state.keyIsSaved = { _ in false }
            }
            let host = NSHostingView(rootView: AgentIsland(state: state)
                .background(P.surface)
                .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.popover))
                .overlay(RoundedRectangle(cornerRadius: Theme.Radius.popover).stroke(P.hairline, lineWidth: 0.5)))
            let size = host.fittingSize
            w = NSWindow(contentRect: NSRect(origin: .zero, size: size), styleMask: [.borderless], backing: .buffered, defer: false)
            w.isOpaque = false
            w.backgroundColor = .clear
            w.contentView = host
        case _ where name == "onboarding" || name.hasPrefix("onboarding-"):
            // onboarding (agent), onboarding-share, -permissions, -voice, -practice (old names still work)
            let step = OnboardingRender.step(named: String(name.dropFirst("onboarding".count).drop { $0 == "-" }))
            w = AppWindows.make("onboarding", state: state)
            AppWindows.replaceStep(OnboardingView(state: state, flow: .walked(to: step)), in: w)
            w.titlebarAppearsTransparent = true
            w.titleVisibility = .hidden
        default:
            w = AppWindows.make(name, state: state)
        }
        w.ignoresMouseEvents = true
        w.level = .floating
        w.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        w.center()
        w.orderFrontRegardless()
        keep.append(w)
        DispatchQueue.main.async {
            w.displayIfNeeded()
            guard w.isVisible, w.windowNumber > 0 else { exit(2) }
            let mainH = CGDisplayBounds(CGMainDisplayID()).height
            let f = w.frame
            let s = String(format: "%.0f,%.0f,%.0f,%.0f", f.minX, mainH - f.maxY, f.width, f.height)
            // Window id for `screencapture -l` (captures only this window).
            if let i = argv.firstIndex(of: "--frame-file"), i + 1 < argv.count {
                do {
                    try String(w.windowNumber).write(toFile: argv[i + 1], atomically: true, encoding: .utf8)
                } catch { exit(2) }
            }
            print("window \(w.windowNumber) \(s)")
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 4) { exit(0) }
        app.run()
    }

    /// Sample tasks shaped like the design mock. Never saved to disk.
    static func sample() -> AppState {
        let s = AppState.shared
        s.keyIsSaved = { _ in true }  // the sample has a working model: no Keychain read, no offer
        s.chatgptSignIn = .missing  // and the Codex CLI is never run for a shot
        s.raixisStatus = .signedOut  // and `stardive whoami` is never run for a shot
        s.status = .connected
        s.label = .waiting
        s.mode = .background
        let now = Date()
        func step(_ id: String, _ line: String, _ text: String, _ st: Step.Status, _ c: [Double], waited: Double? = nil) -> Step {
            var x = Step(id: id, line: line, text: text, status: st)
            if c.count == 6 { (x.see, x.send, x.think, x.act, x.app, x.check) = (c[0], c[1], c[2], c[3], c[4], c[5]) }
            x.waitedMs = waited
            return x
        }
        var current = TaskRecord(id: "9", title: tr("在通讯录中查找林小满", "Find Lin in Contacts"), state: "active", started: now.addingTimeInterval(-6), mode: "background")
        current.steps = [
            step("c1", tr("say \"查找林小满\"", "say \"search for Lin\""), tr("听到「查找林小满」", "Heard \"search for Lin\""), .done, [120, 60, 520, 40, 80, 80]),
            step("c2", "click 712 116", tr("选中搜索框", "Clicked the search field"), .done, [90, 40, 610, 60, 210, 130]),
            step("c3", tr("type \"林小满\"", "type \"Lin\""), tr("输入「林小满」", "Typed \"Lin\""), .done, [80, 40, 430, 90, 120, 80]),
            step("c4", "click 852 116", tr("点击搜索", "Press Search"), .waiting, []),
            step("c5", "done \"Check the results\"", tr("检查结果", "Check the results"), .todo, []),
        ]
        var t1 = TaskRecord(id: "8", title: tr("在通讯录中查找林小满", "Find Lin in Contacts"), state: "done", started: now.addingTimeInterval(-600), ended: now.addingTimeInterval(-591.6), mode: "background",
                            notes: [tr("已在通讯录中输入「林小满」，确认后执行搜索，找到一位匹配的联系人。", "Typed Lin in Directory and pressed Search after the 3 s confirm. One result, Lin.")])
        t1.steps = [
            step("a1", "click 712 116", tr("选中搜索框", "Clicked the search field"), .done, [90, 40, 610, 120, 180, 100]),
            step("a2", tr("type \"林小满\"", "type \"Lin\""), tr("输入联系人姓名", "Typed into the field"), .done, [80, 40, 430, 90, 120, 80]),
            step("a3", "click 852 116", tr("确认并点击搜索", "Pressed Search"), .done, [90, 40, 410, 3260, 120, 100], waited: 3000),
            step("a4", tr("check \"林小满\"", "check \"Results for Lin\""), tr("检查匹配结果", "Confirmed one result"), .done, [60, 30, 300, 0, 0, 70]),
        ]
        t1.steps[2].applicationName = tr("通讯录", "Contacts")
        t1.approvals = [HistoryApproval(commandID: "a3", action: .click, date: now.addingTimeInterval(-594))]
        let t2 = TaskRecord(id: "7", title: tr("在访达重命名季度汇报", "Rename the Q4 deck in Finder"), state: "done", started: now.addingTimeInterval(-7200), ended: now.addingTimeInterval(-7186), mode: "background")
        let t3 = TaskRecord(id: "6", title: tr("在邮件中查找酒店发票", "Find the Kitehouse invoice in Mail"), state: "done", started: now.addingTimeInterval(-14400), ended: now.addingTimeInterval(-14378), mode: "dry-run")
        let t4 = TaskRecord(id: "5", title: tr("预约周四下午的评审会", "Book Thursday 3 pm with Sam"), state: "stopped", started: now.addingTimeInterval(-90000), ended: now.addingTimeInterval(-89991), mode: "background")
        s.tasks = [current, t1, t2, t3, t4]
        return s
    }
}

struct VisualEffect: NSViewRepresentable {
    let material: NSVisualEffectView.Material
    func makeNSView(context: Context) -> NSVisualEffectView {
        let v = NSVisualEffectView()
        v.material = material
        v.blendingMode = .behindWindow
        v.state = .active
        return v
    }
    func updateNSView(_ v: NSVisualEffectView, context: Context) {}
}
