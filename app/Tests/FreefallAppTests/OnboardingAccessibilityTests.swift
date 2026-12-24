import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

// MARK: - Contrast (WCAG 2.1 AA)

@MainActor
@Test func onboardingTextMeetsAAContrastInLightAndDark() {
    #expect(abs(SetupTheme.contrast(0x000000, 0xFFFFFF) - 21) < 0.01)
    let savedVariant = Theme.variant
    defer { Theme.variant = savedVariant }
    for variant in Theme.Variant.allCases {
        Theme.variant = variant
        for p in SetupTheme.textPairs {
            let light = SetupTheme.contrast(p.text.light, p.on.light)
            let dark = SetupTheme.contrast(p.text.dark, p.on.dark)
            #expect(light >= 4.5, "\(variant.rawValue) \(p.name), light: \(light)")
            #expect(dark >= 4.5, "\(variant.rawValue) \(p.name), dark: \(dark)")
        }
    }
}

@MainActor
@Test func heroTextAndControlsStandOut() {
    let savedVariant = Theme.variant
    defer { Theme.variant = savedVariant }
    for variant in Theme.Variant.allCases {
        Theme.variant = variant
        // Check the text on the setup index in each appearance.
        for stop in SetupTheme.skyLight { #expect(SetupTheme.contrast(SetupTheme.heroInkHex.light, stop) >= 4.5) }
        for stop in SetupTheme.skyDark { #expect(SetupTheme.contrast(SetupTheme.heroInkHex.dark, stop) >= 4.5) }
        // Buttons and selected borders against the page: 3:1 for non-text (WCAG 1.4.11).
        #expect(SetupTheme.contrast(SetupTheme.actionHex.light, SetupTheme.surfaceHex.light) >= 3)
        #expect(SetupTheme.contrast(SetupTheme.actionHex.dark, SetupTheme.surfaceHex.dark) >= 3)
        #expect(SetupTheme.contrast(SetupTheme.okHex.light, SetupTheme.cardHex.light) >= 3)
        #expect(SetupTheme.contrast(SetupTheme.okHex.dark, SetupTheme.cardHex.dark) >= 3)
    }
}

// MARK: - VoiceOver labels on every screen
//
// SwiftUI builds its AppKit accessibility tree only for a connected
// accessibility client, so a test process sees an empty tree. Instead every
// onboarding control sets its label and hint through `obControl` (and every
// heading or status through `obLabel`), which records what it set while the
// real view body runs. Each screen is rendered once and the record checked.

@MainActor
func onboardingState(edition: AppEdition = .openSource) -> AppState {
    KeychainStore.service = "com.starixs.StarDive.onboarding-tests"  // never the real keys
    let suite = "com.starixs.StarDive.onboarding-tests"
    let store = UserDefaults(suiteName: suite)!  // never the real settings
    store.removePersistentDomain(forName: suite)
    let s = AppState(store: store, edition: edition)
    s.keyIsSaved = { _ in false }
    s.chatgptSignIn = .chatgpt  // no `codex` process in tests
    s.agentAccounts = [.codex: .signedIn, .claude: .missing, .antigravity: .missing]  // no CLI runs in tests
    s.speechModel = ""
    s.provider = "OpenAI"
    s.model = "gpt-6-luna"
    s.captureMode = .screen
    s.voiceOn = true
    s.consent = Disclosure.Consent(accepted: Set(s.recipients(includeLive: false)))
    return s
}

/// Renders one screen and returns what it gave VoiceOver. Yields the main
/// actor first, so tests in other suites waiting on the main queue keep running.
@MainActor
func spoken(_ step: OnboardingStep, _ state: AppState) async -> [OBAccessibilityLog.Entry] {
    try? await Task.sleep(nanoseconds: 2_000_000)
    _ = NSApplication.shared
    OBAccessibilityLog.entries = []
    OBAccessibilityLog.recording = true
    defer { OBAccessibilityLog.recording = false }
    var install = SpeechInstall()  // no brain is asked in tests
    for m in LocalSpeechModel.all { install.status(line: "\(m.id) missing") }
    let r = ImageRenderer(content: OnboardingView(state: state, flow: .walked(to: step), previewGrants: [true, false, false],
                                                  speechPreview: install)
        .environment(\.onboardingStatic, true))
    r.scale = 0.25  // only the view bodies matter here, not the pixels
    let image = r.cgImage
    #expect(image != nil, "\(step.name): did not render")
    return OBAccessibilityLog.entries
}

/// What each screen must give VoiceOver, controls and text.
let expectedLabels: [OnboardingStep: [String]] = SeedLanguage.chinese ? [
    .agent: ["第 1 步，共 2 步，模型与接入方式", "接入方式，自有密钥或本地模型", "接入方式，锐识账号（可选）", "本机账号", "使用 ChatGPT", "重新检测", "其他模型", "使用离线演示模型", "继续"],
    .share: ["第 2 步，共 2 步，权限与共享范围", "StarDive 会把所选画面", "共享: 整个屏幕", "共享: 仅一个应用",
             "\(ControlPermission.chineseName())，已授权", "屏幕录制，未授权", "麦克风，未授权", "返回", "同意并完成"],
] : [
    .agent: ["Step 1 of 2: Model & connection", "Connection: API key or local model", "Connection: Raixis account (optional)", "Signed in on this Mac", "Use ChatGPT", "Check again",
             "Configure manually", "Use offline demo model", "Continue"],
    .share: ["Step 2 of 2: Permissions & sharing", "StarDive sends your screen",
             "Share: Whole screen", "Share: Private mode: one app", "\(ControlPermission.name()): allowed",
             "Screen Recording: not allowed yet", "Microphone: not allowed yet", "Back", "Agree and finish"],
]

@MainActor
@Test func privateSharingNeedsAnAppAndTalkHintUsesTheConfiguredShortcut() {
    let state = onboardingState()
    state.keyIsSaved = { _ in true }
    state.captureMode = .app
    state.privateApp = ""
    state.companion.talk = .defaultOpen
    let view = OnboardingView(state: state, flow: .walked(to: .permissions), previewGrants: [false, false, false])
    #expect(!view.primaryEnabled)
    state.privateApp = "Safari"
    #expect(view.primaryEnabled)
    #expect(view.talkHint.contains(Shortcut.defaultOpen.display))
    state.shortcutNote = "Unavailable"
    #expect(view.talkHint == "Unavailable")
}

@MainActor
@Test func pointingExampleRequiresUsableSetupAndNeverReplacesAConflict() {
    let state = onboardingState()
    state.keyIsSaved = { _ in true }
    func page(_ grants: [Bool]) -> OnboardingView {
        OnboardingView(state: state, flow: .walked(to: .share), previewGrants: grants)
    }
    for missing in 0..<3 {
        #expect(!page((0..<3).map { $0 != missing }).showPointingExample)
    }
    let ready = page([true, true, true])
    #expect(ready.showPointingExample)
    #expect(ready.footerNote == nil)
    state.shortcutNote = "Unavailable"
    #expect(!ready.showPointingExample)
    #expect(ready.footerNote == "Unavailable")
    state.shortcutNote = nil
    state.captureMode = .app
    state.privateApp = ""
    #expect(!ready.showPointingExample)
    state.captureMode = .screen
    state.provider = "Demo"
    #expect(!ready.showPointingExample)
}

@MainActor
@Test func doubaoIsAvailableDuringManualSetup() async {
    let state = onboardingState()
    state.provider = "Doubao"
    state.model = BrainLaunch.provider(named: state.provider).defaultModel
    state.keyIsSaved = { $0 == "ARK_API_KEY" }
    let entries = await spoken(.agent, state)
    #expect(entries.contains { $0.control && $0.label == tr("模型服务商，火山方舟", "Provider: Volcengine Ark") })
    #expect(entries.contains { $0.control && $0.label == tr("管理方舟密钥", "Manage Ark keys") })
    #expect(ArkKeyHelp.destination.scheme == "https")
    #expect(ArkKeyHelp.destination.host == "ark.volcengine.com")
    #expect(ArkKeyHelp.destination.query == nil)
    #expect(state.recipients(includeLive: false) == ["Volcengine Ark (Doubao)"])
}

@MainActor
@Test func everyOnboardingScreenGivesVoiceOverLabelsAndHints() async {
    let state = onboardingState()
    for step in OnboardingStep.allCases {
        let entries = await spoken(step, state)
        let labels = entries.map(\.label)
        #expect(entries.contains { $0.control }, "\(step.name): no controls")
        for want in expectedLabels[step == .agent ? .agent : .share] ?? [] {
            #expect(labels.contains { $0.contains(want) }, "\(step.name): nothing labelled \"\(want)\"")
        }
        for e in entries {
            #expect(!e.label.isEmpty, "\(step.name): an element with no label")
            if e.control { #expect(!(e.hint ?? "").isEmpty, "\(step.name): \"\(e.label)\" has no hint") }
        }
    }
}

@MainActor
@Test func skipIsNeverOfferedOnTheDisclosureOrPermissions() async {
    let state = onboardingState()
    for step in OnboardingStep.allCases {
        let offersSkip = await spoken(step, state).contains { $0.control && $0.label == tr("跳过", "Skip") }
        #expect(!offersSkip, "\(step.name) offers Skip")
    }
}

@MainActor
@Test func theDisclosureShownIsTheDisclosureTextWordForWord() async {
    let state = onboardingState()
    let entries = await spoken(.share, state)
    #expect(entries.contains { $0.label == state.disclosureText })
}

@MainActor
@Test func aReadyAccountIsActionableBeforeOtherChecksFinish() async {
    let state = onboardingState()
    state.chatgptSignIn = .unchecked
    let old = state.beginAgentAccountCheck()
    let scan = state.beginAgentAccountCheck()
    state.receiveAgentAccount(.signedIn, for: .codex, check: old)
    #expect(state.agentAccounts[.codex] == .checking && state.chatgptSignIn == .unchecked)
    state.receiveAgentAccount(.signedIn, for: .codex, check: scan)
    #expect(state.agentAccounts[.claude] == .checking && state.chatgptSignIn == .chatgpt)
    let labels = await spoken(.agent, state).map(\.label)
    #expect(labels.contains(tr("使用 ChatGPT", "Use ChatGPT")))
    #expect(labels.contains(tr("正在检查登录状态…", "Checking local accounts…")))
    #expect(!labels.contains(tr("未找到已登录账号", "No signed-in agent found on this Mac. Set one up below.")))
    state.receiveAgentAccount(.timedOut, for: .claude, check: scan)
    state.receiveAgentAccount(.missing, for: .antigravity, check: scan)
    #expect(AgentAccounts.signedIn(state.agentAccounts) == [.codex])

    // A successful interactive sign-in has already replaced the checking status.
    let refresh = state.beginAgentAccountCheck()
    state.agentAccounts[.codex] = .signedIn
    state.receiveAgentAccount(.signedOut, for: .codex, check: refresh)
    #expect(state.chatgptSignIn == .chatgpt && state.agentAccounts[.codex] == .signedIn)
}

@MainActor
@Test func theAgentPageKeepsTheSelectedKeyVisibleAlongsideAccountOptions() async {
    let state = onboardingState()
    var labels = await spoken(.agent, state).map(\.label)
    #expect(labels.contains(tr("使用 ChatGPT", "Use ChatGPT")) && labels.contains(tr("其他模型", "Configure manually")))
    // The selected provider's key must be reachable even with an alternative account.
    #expect(labels.contains(tr("OpenAI API 密钥", "OpenAI API key")))
    // Nothing signed in: the manual setup is open, with the checked key field.
    state.agentAccounts = [.codex: .signedOut, .claude: .missing, .antigravity: .timedOut]
    labels = await spoken(.agent, state).map(\.label)
    #expect(!labels.contains(tr("使用 ChatGPT", "Use ChatGPT")))
    #expect(labels.contains(tr("未找到已登录账号", "No signed-in agent found on this Mac. Set one up below.")))
    #expect(labels.contains(tr("OpenAI API 密钥", "OpenAI API key")) && labels.contains(tr("验证并保存密钥", "Check and save key")))
    // A Claude sign-in leads to an Anthropic key, never to the Claude plan.
    state.agentAccounts = [.codex: .missing, .claude: .signedIn, .antigravity: .missing]
    labels = await spoken(.agent, state).map(\.label)
    #expect(labels.contains(tr("配置 Anthropic", "Add Anthropic key")))
    #expect(!labels.contains { $0.hasPrefix(tr("使用 Claude", "Use Claude")) })
}

@MainActor
@Test func setupFinishAcceptsOnlyAValidScopeAndClearsResume() {
    let state = onboardingState()
    state.consent = Disclosure.Consent()
    state.onboarded = false
    state.onboardingResumeStep = "permissions"
    state.captureMode = .app
    state.privateApp = ""
    var finished = 0
    let view = OnboardingView(state: state, flow: .walked(to: .share), previewGrants: [false, false, false]) {
        finished += 1
    }
    view.primary()
    #expect(!state.disclosureAccepted && !state.onboarded && finished == 0)
    state.privateApp = "Safari"
    view.primary()
    #expect(!state.disclosureAccepted && !state.onboarded && finished == 0)
    state.keyIsSaved = { _ in true }
    view.primary()
    #expect(state.disclosureAccepted && state.onboarded && finished == 1)
    #expect(state.onboardingResumeStep == nil)
    #expect(state.session == nil && !state.brain.running)
}

@MainActor
@Test func setupNeedsTheSelectedProvidersCredential() {
    let state = onboardingState()
    state.provider = Doubao.name
    let view = OnboardingView(state: state)
    #expect(!view.primaryEnabled && view.footerNote != nil)
    state.keyIsSaved = { $0 == Doubao.key }
    #expect(view.primaryEnabled)
    state.provider = "OpenAI"
    #expect(!view.primaryEnabled)
    state.provider = ChatGPTPlan.providerName
    state.chatgptSignIn = .missing
    #expect(!view.primaryEnabled)
    state.chatgptSignIn = .chatgpt
    #expect(view.primaryEnabled)
    state.provider = "Demo"
    #expect(view.primaryEnabled)
}
