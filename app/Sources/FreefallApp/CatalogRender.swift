import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// Offline visual regression fixtures. Rasterize only our NSHostingView.
/// No CGWindow capture, session, account checks, hotkeys, input or real tasks.
@MainActor
enum CatalogRender {
    static func run(to path: String) -> Bool {
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        let suite = "com.starixs.StarDive.catalog.\(UUID().uuidString)"
        guard let defaults = UserDefaults(suiteName: suite) else { return false }
        defer { defaults.removePersistentDomain(forName: suite) }
        KeychainStore.service = suite
        defaults.set(Doubao.name, forKey: "provider")
        defaults.set(Doubao.model, forKey: "model")
        AppState.memoryDirectory = directory.appendingPathComponent("sample-memory")
        Shots.isolateSettings(store: defaults)
        NSApp.setActivationPolicy(.prohibited)
        let state = AppState.shared
        state.quietSessions = true
        state.readPermissions = { .init(screenRecording: true, accessibility: false, microphone: .notAsked) }
        state.recordReadiness = { _ in }
        state.keyIsSaved = { _ in false }
        state.chatgptSignIn = .missing
        state.agentAccounts = OnboardingRender.accounts([])
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            for dark in [false, true] {
                let appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
                NSApp.appearance = appearance
                func save<V: View>(_ name: String, _ view: V) throws {
                    let file = directory.appendingPathComponent(name + (dark ? "-dark.png" : "-light.png"))
                    try render(view.environment(\.onboardingStatic, true)
                               .environment(\.colorScheme, dark ? .dark : .light), appearance: appearance, to: file)
                }
                OnboardingRender.reset(state)
                state.status = .connected
                state.label = .idle
                state.tasks = []
                state.answer = nil
                state.answerIsProblem = false
                state.brainNote = nil
                state.arkFrameReady = true
                state.draft = ""
                state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: false)))
                for pane in SettingsView.Pane.allCases {
                    state.settingsPane = pane
                    try save("settings-" + pane.rawValue.lowercased(), SettingsView(state: state))
                }
                state.settingsPane = .privacy
                state.status = .off
                state.arkFrameReady = false
                state.arkCaptureIssue = ScreenCapturer.needsScreenRecording
                state.answer = AppState.screenPermissionMessage
                state.answerIsProblem = true
                let originalPermissions = state.readPermissions
                state.readPermissions = { .init(screenRecording: false, accessibility: true, microphone: .allowed) }
                try save("settings-screen-permission", SettingsView(state: state))
                try save("island-screen-permission", AgentIsland(state: state, preview: .problem))
                state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
                state.defaults.set(true, forKey: PermissionRepair.refusedKey)
                try save("settings-screen-refused", SettingsView(state: state))
                state.defaults.removeObject(forKey: PermissionRepair.refusedKey)
                state.readPermissions = originalPermissions
                state.status = .connected
                state.arkCaptureIssue = nil
                state.arkFrameReady = true
                state.answer = nil
                state.answerIsProblem = false
                state.provider = "Local"
                state.model = "qwen4-local"
                state.localModelBaseURL = "http://127.0.0.1:18080/v1"
                state.settingsPane = .models
                try save("settings-models-local", SettingsView(state: state))
                state.modelDiscovery["Local"] = ModelDiscoveryState(phase: .localUnreachable, models: [])
                try save("settings-models-local-unreachable", SettingsView(state: state))
                state.modelDiscovery = [:]
                state.provider = "OpenAI"
                state.model = "gpt-6-luna"
                state.keyIsSaved = { $0 == "OPENAI_API_KEY" }
                state.modelDiscovery["OpenAI"] = ModelDiscoveryState(
                    phase: .verified(verdict: .valid, preselected: "gpt-6-luna"),
                    models: [
                        DiscoveredModel(id: "gpt-6-luna", supportsVision: true, supportsTools: true, isRecommended: true),
                        DiscoveredModel(id: "gpt-6.1-terra", supportsVision: true, supportsTools: true),
                    ]
                )
                try save("settings-models-verified", SettingsView(state: state))
                state.modelDiscovery = [:]
                // Clicked-open sub-sheets & missing-state fixtures
                state.permissionRepairs = [.accessibility: .manual, .screenRecording: .failed]
                try save("sheet-permission-repair", PermissionRepairSheet(state: state, missing: [.accessibility, .screenRecording]))
                state.permissionRepairs = [:]
                if let sampleTopology = DisplayTopology([
                    ScreenEndpoint(id: 1, rect: CGRect(x: 0, y: 0, width: 1512, height: 982), scale: 2),
                    ScreenEndpoint(id: 2, rect: CGRect(x: 1512, y: 0, width: 1920, height: 1080), scale: 2),
                ], main: 1) {
                    try save("sheet-display-selection", DisplaySelectionView(state: state, layout: sampleTopology, done: {}))
                }
                state.captureMode = .app
                state.privateApp = ""
                try save("sharing-missing-app", DisclosureView(state: state))
                try save("onboarding-share-missing-app", OnboardingView(state: state, flow: .walked(to: .share), previewGrants: [true, true, true]))
                state.captureMode = .screen
                // Official edition (Raixis-only) full retention states
                let officialSuite = suite + ".official"
                if let officialStore = UserDefaults(suiteName: officialSuite) {
                    officialStore.removePersistentDomain(forName: officialSuite)
                    defer { officialStore.removePersistentDomain(forName: officialSuite) }
                    let official = AppState(store: officialStore, edition: .official)
                    official.quietSessions = true
                    official.keyIsSaved = { _ in false }
                    official.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
                    official.status = .connected
                    official.raixisStatus = .signedOut
                    try save("official-onboarding-signedout", OnboardingView(state: official, flow: .walked(to: .agent)))
                    official.settingsPane = .general
                    try save("official-settings-general-signedout", SettingsView(state: official))
                    official.settingsPane = .about
                    try save("official-settings-about", SettingsView(state: official))
                    official.raixisStatus = .signingIn
                    try save("official-onboarding-signingin", OnboardingView(state: official, flow: .walked(to: .agent)))
                    official.raixisStatus = .failed(tr("无法连接星图锐识，请检查网络后重试。", "Could not reach Raixis. Check your connection and try again."))
                    try save("official-onboarding-failed", OnboardingView(state: official, flow: .walked(to: .agent)))
                    official.raixisStatus = .signedIn(.init(email: "lin@example.com", displayName: "林小满", credits: 1280, creditDebt: 0))
                    try save("official-onboarding-signedin", OnboardingView(state: official, flow: .walked(to: .agent)))
                    try save("official-onboarding-step2-pending", OnboardingView(state: official, flow: .walked(to: .share), previewGrants: [true, false, false]))
                    try save("official-onboarding-step2-all", OnboardingView(state: official, flow: .walked(to: .share), previewGrants: [true, true, true]))
                    official.settingsPane = .voice
                    try save("official-settings-voice", SettingsView(state: official))
                    official.raixisStatus = .signedIn(.init(email: "lin@example.com", displayName: "林小满", credits: 2, skydiveAvailable: true))
                    try save("official-settings-voice-qwen", SettingsView(state: official))
                    official.wantsLive = true
                    try save("official-share-qwen", DisclosureView(state: official))
                    official.wantsLive = false
                    official.raixisStatus = .signedIn(.init(email: "lin@example.com", displayName: "林小满", credits: 0, creditDebt: 0))
                    try save("official-onboarding-lowcredits", OnboardingView(state: official, flow: .walked(to: .agent)))
                    official.settingsPane = .general
                    try save("official-settings-general-lowcredits", SettingsView(state: official))
                    official.settingsPane = .models
                    try save("official-settings-models-lowcredits", SettingsView(state: official))
                }
                let sampleAppURL = URL(fileURLWithPath: "/Applications/StarDive.app")
                let guideDrag = PermissionGuideViewModel(
                    guide: PermissionGuideState(focus: .accessibility, grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)),
                    dragBundleURL: sampleAppURL
                )
                try save("permission-guide-drag", PermissionGuideView(model: guideDrag))
                var guidePostDropState = PermissionGuideState(focus: .screenRecording, grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked))
                guidePostDropState.noteDropCompleted()
                let guidePostDrop = PermissionGuideViewModel(guide: guidePostDropState, dragBundleURL: sampleAppURL)
                try save("permission-guide-postdrop", PermissionGuideView(model: guidePostDrop))
                var guideNextState = PermissionGuideState(focus: .accessibility, grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked))
                guideNextState.update(grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked))
                let guideNext = PermissionGuideViewModel(guide: guideNextState, dragBundleURL: sampleAppURL)
                try save("permission-guide-next", PermissionGuideView(model: guideNext))
                var guideNextMicState = PermissionGuideState(focus: .screenRecording, grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked))
                guideNextMicState.update(grants: .init(screenRecording: true, accessibility: true, microphone: .notAsked))
                let guideNextMic = PermissionGuideViewModel(guide: guideNextMicState, dragBundleURL: sampleAppURL)
                try save("permission-guide-next-mic", PermissionGuideView(model: guideNextMic))
                var guideDoneState = PermissionGuideState(focus: .screenRecording, grants: .init(screenRecording: false, accessibility: true, microphone: .allowed))
                guideDoneState.update(grants: .init(screenRecording: true, accessibility: true, microphone: .allowed))
                let guideDone = PermissionGuideViewModel(guide: guideDoneState, dragBundleURL: sampleAppURL)
                try save("permission-guide-done", PermissionGuideView(model: guideDone))
                OnboardingRender.reset(state)
                state.status = .connected
                state.label = .idle
                state.arkFrameReady = true
                state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: false)))
                state.settingsPane = .models
                state.model = "SeedRealtime"
                try save("settings-voice-mismatch", SettingsView(state: state))
                state.model = Doubao.model
                state.settingsPane = .voice
                state.seedRealtime = true
                try save("settings-voice-realtime", SettingsView(state: state))
                state.doubaoLive = true
                state.settingsPane = .safety
                try save("settings-safety-realtime", SettingsView(state: state))
                state.seedRealtime = false
                try save("history-empty", HistoryView(state: state))
                try save("sharing", DisclosureView(state: state))
                state.keyIsSaved = { $0 == Doubao.key }
                try save("brand", PointingPoster())
                try save("dropdown", SeedSelectShowcase())
                #if DEBUG
                let tuner = IslandTuner()
                tuner.preview = .thinking
                try save("motion-tuner", TuningView(tuner: tuner).frame(width: 650, height: 700))
                #endif
                try save("command", AgentIsland(state: state, preview: .ready))
                try save("ready", AgentIsland(state: state, preview: .invitation))
                state.captureMode = .app
                state.privateApp = "Safari"
                state.draft = tr("帮我找到上次会议的纪要", "Find the notes from our last meeting")
                state.mode = .guide
                try save("command-guide", AgentIsland(state: state, preview: .typing))
                state.listening = true
                state.micBars = 4
                let pair = IslandSession(state: state, preview: .listening, previewPoints: 2)
                try save("pointing", AgentIsland(session: pair))
                state.micBars = nil
                state.listening = false
                state.privateApp = tr("本机演示用的一个非常长的应用窗口名称", "An application with a very long window name")
                state.live = true
                state.arkFrameReady = true
                state.liveReady = false
                try save("command-long", AgentIsland(state: state, preview: .listening))
                state.live = false
                state.privateApp = "Safari"
                state.arkFrameReady = false
                state.status = .unreachable(tr("本机服务没有响应，请检查连接。", "The local service is unavailable. Check the connection."))
                state.brainNote = tr("连接已断开。恢复后可继续输入。", "The connection dropped. Reconnect to continue.")
                state.answer = state.brainNote
                try save("command-offline", AgentIsland(state: state, preview: .problem))
                try save("offline", AgentIsland(state: state, preview: .problem))
                state.answer = nil
                state.brainNote = nil
                state.draft = ""
                state.arkFrameReady = true
                state.status = .connected
                state.live = true
                state.liveReady = true
                state.micBars = 4
                state.label = .listening
                try save("command-live", AgentIsland(state: state, preview: .listening))
                state.turnProgress = .thinking
                try save("command-thinking", AgentIsland(state: state, preview: .processing))
                state.turnProgress = .working
                try save("command-working", AgentIsland(state: state, preview: .working))
                state.answer = tr("搜索框在右上角。", "Search is in the upper right.")
                state.turnProgress = .done
                try save("command-done", AgentIsland(state: state, preview: .reply))
                state.turnProgress = .idle
                try save("command-live-reply", AgentIsland(state: state, preview: .reply))
                state.answer = nil
                state.live = false
                state.liveReady = false
                state.micBars = nil
                state.label = .idle
                state.mode = .background
                state.answer = tr("找到了两份会议纪要。最新一份是周五的产品设计评审，另一份是周三的项目例会。", "I found two sets of meeting notes. The latest is Friday’s design review, followed by Wednesday’s project sync.")
                try save("command-reply", AgentIsland(state: state, preview: .reply))
                try save("reply", AgentIsland(state: state, preview: .reply))
                state.answer = nil
                state.privateApp = ""
                state.captureMode = .screen
                _ = Shots.sample()
                state.arkFrameReady = true
                try save("command-active", AgentIsland(state: state, preview: .working))
                try save("history", HistoryView(state: state))
                try save("activity", AgentIsland(state: state, preview: .working))
                try save("compact", AgentIsland(state: state, preview: .working))
                let prompt = tr("将「设计评审纪要」发送给林小满？", "Send the design review notes to Lin?")
                state.live = true
                state.liveReady = true
                state.micBars = 2
                state.overlay.model.requestConfirm(id: "live", summary: prompt, countdown: state.confirmationWait, voice: true)
                try save("command-approval-live", AgentIsland(state: state, preview: .approval))
                state.overlay.model.answerConfirm(false)
                state.live = false
                state.liveReady = false
                state.micBars = nil
                state.overlay.model.requestConfirm(id: "preview", summary: prompt, countdown: 5)
                try save("approve", AgentIsland(state: state, preview: .approval))
                state.overlay.model.requestConfirm(id: "long", summary: String(repeating: prompt + " ", count: 6), countdown: 5)
                state.overlay.model.hoverConfirm(true)
                try save("approval-long", AgentIsland(state: state, preview: .approval))
                state.overlay.model.answerConfirm(false)
                try save("pointer", LandingPointer().padding(22).background(P.surfaceSunken))
                let heading = tr("## 导出检索结果", "## Export your search results")
                let lines = (1...14).map { i in
                    tr("\(i). 核对第 \(i) 条记录的标题和来源，确认后再导出。", "\(i). Review the title and source of result \(i) before exporting.")
                }
                state.answer = ([heading] + lines).joined(separator: "\n")
                try save("screen-answer", DrawShots.answer(([heading] + lines.prefix(3)).joined(separator: "\n")))
                try save("long-answer", AgentIsland(state: state, preview: .reply))
                state.answer = nil
                try save("stage", DemoStageView(card: DemoCard()).frame(width: 600, height: 360))
                state.captureMode = .app
                state.privateApp = tr("邮件", "Mail")
                state.arkFrameReady = true
                state.label = .waiting
                state.overlay.model.requestConfirm(id: "app", summary: prompt, countdown: 10)
                try save("desktop", AgentIsland(state: state, preview: .approval))
                state.overlay.model.answerConfirm(false)
            }
        } catch {
            print("Could not render the view catalog. \(error)")
            return false
        }
        return true
    }

    static func render<V: View>(_ view: V, appearance: NSAppearance?, to file: URL) throws {
        let host = NSHostingView(rootView: view)
        let size = host.fittingSize
        guard size.width >= 1, size.height >= 1, size.width <= 2048, size.height <= 3000 else { throw CocoaError(.fileWriteUnknown) }
        let rect = NSRect(x: -20_000, y: -20_000, width: ceil(size.width), height: ceil(size.height))
        let window = NSWindow(contentRect: rect, styleMask: [.borderless], backing: .buffered, defer: false)
        window.appearance = appearance
        window.isReleasedWhenClosed = false
        window.isOpaque = false
        window.backgroundColor = .clear
        window.hasShadow = false
        window.contentView = host
        window.setFrameOrigin(rect.origin)
        window.orderFrontRegardless()
        defer { window.orderOut(nil); window.contentView = nil; window.close() }
        host.layoutSubtreeIfNeeded()
        // Let standard text fields, pickers and scroll views complete layout.
        RunLoop.main.run(until: Date().addingTimeInterval(0.065))
        host.layoutSubtreeIfNeeded()
        guard let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { throw CocoaError(.fileWriteUnknown) }
        host.cacheDisplay(in: host.bounds, to: rep)
        guard let data = rep.representation(using: .png, properties: [:]) else { throw CocoaError(.fileWriteUnknown) }
        try data.write(to: file, options: .atomic)
        print("\(file.lastPathComponent) \(rep.pixelsWide) × \(rep.pixelsHigh)")
    }
}

/// A printable handout from the same vector mark and type as the client.
/// It contains only the gesture and its scope, no simulated model response.
private struct PointingPoster: View {
    @Environment(\.colorScheme) private var scheme
    private var dark: Bool { scheme == .dark }
    private var paper: Color { dark ? P.midnight : Color(red: 0.982, green: 0.977, blue: 0.953) }
    private var ink: Color { dark ? .white : P.midnight }
    private var accent: Color { dark ? P.signal : P.brand }
    private var chinese: Bool { SeedLanguage.chinese }

    var body: some View {
        ZStack(alignment: .topLeading) {
            paper
            VStack(alignment: .leading, spacing: 0) {
                HStack(spacing: 12) {
                    SeedMark(size: 40)
                    Text("StarDive").font(.system(size: 34, weight: .bold)).tracking(-1.3)
                    Spacer()
                    Text(tr("指到哪，问到哪。", "Point anywhere. Ask right there."))
                        .font(.system(size: 24, weight: .medium))
                }
                Spacer()
                Rectangle().fill(ink.opacity(0.3)).frame(height: 1)
                HStack(spacing: 18) {
                    Text(tr("指导模式", "Guide mode")).fontWeight(.bold)
                    Text(tr("在同一画面上，指向第一处按住说话键，移到第二处松开。", "In one shared view, hold the talk key at A. Move to B and release."))
                    Spacer()
                    Text(tr("只指认，不点击。", "No clicks.")).foregroundStyle(accent).fontWeight(.semibold)
                }
                .font(.system(size: 20, weight: .regular)).padding(.top, 24)
            }
            .foregroundStyle(ink)
            .padding(.horizontal, 70).padding(.top, 52).padding(.bottom, 48)
            Group {
                word(tr("这个", "This"), index: 0).position(x: 290, y: 281)
                Text(tr("和", "vs.")).font(.system(size: 58, weight: .medium)).foregroundStyle(ink)
                    .position(x: 620, y: 329)
                word(tr("这个", "this"), index: 1).position(x: 924, y: 382)
                Text(tr("差在哪？", "What’s the difference?"))
                    .font(.system(size: chinese ? 89 : 67, weight: .semibold)).tracking(chinese ? -4 : -3.1)
                    .foregroundStyle(ink).fixedSize().position(x: chinese ? 250 : 410, y: 551)
            }
        }
        .frame(width: 1280, height: 768)
    }

    private func word(_ text: String, index: Int) -> some View {
        let color = index == 0 ? accent : ink
        return Text(text).font(.system(size: chinese ? 216 : 210, weight: .heavy))
            .tracking(chinese ? -12 : -11).fixedSize().foregroundStyle(color)
            .overlay(alignment: .bottomTrailing) {
                ZStack(alignment: .topLeading) {
                    Circle().stroke(paper, lineWidth: 7).frame(width: 44, height: 44)
                        .overlay(Circle().stroke(color, lineWidth: 3))
                    Text(index == 0 ? "A" : "B").font(.system(size: 22, weight: .heavy, design: .rounded))
                        .foregroundStyle(paper).frame(width: 42, height: 42).background(color, in: Circle())
                        .overlay(Circle().stroke(paper, lineWidth: 4))
                        .offset(x: 37, y: -34)
                    SeedWing(size: 105, monochrome: true).foregroundStyle(color)
                        .offset(x: 39, y: 30)
                }
                .frame(width: 144, height: 144, alignment: .topLeading)
                .offset(x: chinese ? 60 : 96, y: 84)
            }
    }
}
