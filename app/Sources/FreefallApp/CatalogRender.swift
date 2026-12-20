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
        let suite = "com.starixs.SeedDive.catalog.\(UUID().uuidString)"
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
                state.provider = "Local"
                state.model = "qwen4-local"
                state.localModelBaseURL = "http://127.0.0.1:18080/v1"
                state.settingsPane = .models
                try save("settings-models-local", SettingsView(state: state))
                OnboardingRender.reset(state)
                state.status = .connected
                state.label = .idle
                state.arkFrameReady = true
                state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: false)))
                try save("history-empty", HistoryView(state: state))
                try save("sharing", DisclosureView(state: state))
                state.keyIsSaved = { $0 == Doubao.key }
                try save("command", ArkBar(state: state, hide: {}, settings: {}))
                try save("ready", PopoverView(state: state))
                state.captureMode = .app
                state.privateApp = "Safari"
                state.draft = tr("帮我找到上次会议的纪要", "Find the notes from our last meeting")
                state.mode = .guide
                try save("command-guide", ArkBar(state: state, hide: {}, settings: {}))
                state.privateApp = tr("本机演示用的一个非常长的应用窗口名称", "An application with a very long window name")
                state.live = true
                state.arkFrameReady = true
                state.liveReady = false
                try save("command-long", ArkBar(state: state, hide: {}, settings: {}))
                state.live = false
                state.privateApp = "Safari"
                state.arkFrameReady = false
                state.status = .unreachable(tr("本机服务没有响应，请检查连接。", "The local service is unavailable. Check the connection."))
                state.brainNote = tr("连接已断开。恢复后可继续输入。", "The connection dropped. Reconnect to continue.")
                try save("command-offline", ArkBar(state: state, hide: {}, settings: {}))
                try save("offline", PopoverView(state: state))
                state.brainNote = nil
                state.draft = ""
                state.arkFrameReady = true
                state.status = .connected
                state.live = true
                state.liveReady = true
                state.micBars = 4
                state.label = .listening
                try save("command-live", ArkBar(state: state, hide: {}, settings: {}))
                state.live = false
                state.liveReady = false
                state.micBars = nil
                state.label = .idle
                state.mode = .background
                state.answer = tr("找到了两份会议纪要。最新一份是周五的产品设计评审，另一份是周三的项目例会。", "I found two sets of meeting notes. The latest is Friday’s design review, followed by Wednesday’s project sync.")
                try save("reply", PopoverView(state: state))
                state.answer = nil
                state.privateApp = ""
                state.captureMode = .screen
                _ = Shots.sample()
                state.arkFrameReady = true
                try save("history", HistoryView(state: state))
                try save("activity", PopoverView(state: state))
                try save("compact", PopoverView(state: state, maximumHeight: 466))
                let prompt = tr("将「设计评审纪要」发送给林小满？", "Send the design review notes to Lin?")
                try save("approve", DecisionBar(summary: prompt, remaining: 3, total: 5, onApprove: { _ in }, onCancel: {}).padding(18))
                try save("approval-long", DecisionBar(summary: String(repeating: prompt + " ", count: 4), remaining: 2, total: 5, hovering: true,
                                                      onApprove: { _ in }, onCancel: {}).padding(18))
                try save("pointer", PointerStates())
                let heading = tr("## 导出检索结果", "## Export your search results")
                let lines = (1...14).map { i in
                    tr("\(i). 核对第 \(i) 条记录的标题和来源，确认后再导出。", "\(i). Review the title and source of result \(i) before exporting.")
                }
                try save("long-answer", DrawShots.answer(([heading] + lines).joined(separator: "\n")))
                try save("approval-hidden", DrawShots.decision(CGPoint(x: 628, y: 245), hidden: true))
                try save("approval-left", DrawShots.decision(CGPoint(x: 0, y: 0), hidden: false))
                try save("stage", DemoStageView(card: DemoCard()).frame(width: 600, height: 360))
                state.captureMode = .app
                state.privateApp = tr("邮件", "Mail")
                state.arkFrameReady = true
                state.label = .waiting
                state.barDetail = tr("已找到收件人，请确认是否发送。", "Recipient found. Review the draft before sending.")
                try save("desktop", DesktopExample(state: state))
                state.barDetail = ""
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

private struct PointerStates: View {
    var body: some View {
        VStack(alignment: .leading, spacing: 25) {
            ForEach([0, 4], id: \.self) { start in
                HStack(spacing: 18) {
                    ForEach(Array(BuddyState.allCases.dropFirst(start).prefix(4)), id: \.self) { state in
                        VStack(spacing: 10) {
                            GuidePointer(state: state, micLevel: 0.7, time: 0.4)
                            ActivityBadge(state: state, text: state.localizedWord, time: 0.5, onStop: {})
                        }.frame(width: 167)
                    }
                }
            }
        }.padding(28).background(P.surfaceSunken)
    }
}

/// A composition of the real command controls and a synthetic draft. It
/// appears only in the export catalog. None of these callbacks sends input.
private struct DesktopExample: View {
    @ObservedObject var state: AppState
    @Environment(\.colorScheme) var scheme
    private var dark: Bool { scheme == .dark }

    var body: some View {
        HStack(spacing: 47) {
            VStack(spacing: 0) {
                OrbitArtwork(size: 243).padding(.bottom, 25)
                SeedWordmark(size: 38)
                Text(tr("豆包 Seed 桌面助手", "Doubao Seed for desktop"))
                    .font(.system(size: 16, weight: .medium)).foregroundStyle(P.ink2).padding(.top, 10)
            }.frame(width: 339)
            VStack(spacing: 22) {
                ArkBar(state: state, hide: {}, settings: {})
                    .compositingGroup().shadow(color: P.shadow, radius: 20, y: 10)
                ZStack(alignment: .topLeading) {
                    mail
                    GuidePointer(state: .waiting, time: 0, breath: 0)
                        .offset(x: 396, y: 98)
                    DecisionBar(summary: tr("将会议纪要发送给林小满？", "Send the meeting notes to Lin?"),
                                remaining: 3, total: 5, onApprove: { _ in }, onCancel: {})
                        .frame(width: 522).offset(y: 145)
                }.frame(width: 522, height: 216, alignment: .topLeading)
            }.padding(.top, 9)
        }
        .frame(width: 1040, height: 510)
        .background {
            LinearGradient(colors: [P.surfaceSunken, P.tint, P.surfaceSunken], startPoint: .topLeading, endPoint: .bottomTrailing)
            RadialGradient(colors: [P.cyan.opacity(dark ? 0.11 : 0.09), .clear], center: .top, startRadius: 20, endRadius: 600)
            RadialGradient(colors: [P.indigo.opacity(dark ? 0.17 : 0.10), .clear], center: .bottomLeading, startRadius: 2, endRadius: 720)
        }
        .clipShape(RoundedRectangle(cornerRadius: 30, style: .continuous))
    }

    private var mail: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                SeedMark(size: 18)
                Text(tr("会议纪要", "Meeting notes")).font(T.headline)
                Spacer()
                Image(systemName: "paperclip").foregroundStyle(P.ink2)
                Text(tr("1 份附件", "1 attachment")).font(T.callout).foregroundStyle(P.ink2)
            }.padding(.horizontal, 18).frame(height: 42)
            Rectangle().fill(P.hairline).frame(height: 1)
            HStack(spacing: 13) {
                Image(systemName: "person.fill").font(.system(size: 14)).foregroundStyle(P.accent)
                    .frame(width: 36, height: 36).background(P.tint, in: Circle())
                VStack(alignment: .leading, spacing: 6) {
                    Text(tr("林小满", "Lin Xiaoman")).font(T.headline)
                    Text(tr("请查收本周设计评审的会议纪要。", "Here are this week’s design review notes."))
                        .font(T.callout).foregroundStyle(P.ink2)
                }
                Spacer(minLength: 4)
                HStack(spacing: 7) {
                    Image(systemName: "paperplane.fill").font(.system(size: 12))
                    Text(tr("发送", "Send")).font(T.headline)
                }
                .foregroundStyle(.white).padding(.horizontal, 18).frame(height: 34)
                .background(P.primaryFill, in: RoundedRectangle(cornerRadius: 10))
                .padding(4).overlay(RoundedRectangle(cornerRadius: 13).stroke(P.accent.opacity(0.74), lineWidth: 1.3))
            }
            .padding(.horizontal, 18).frame(height: 89)
        }.foregroundStyle(P.ink)
            .frame(width: 465, height: 132).seedSurface(radius: 18)
            .compositingGroup().shadow(color: P.shadow, radius: 12, y: 6).offset(x: 29, y: 0)
    }
}
