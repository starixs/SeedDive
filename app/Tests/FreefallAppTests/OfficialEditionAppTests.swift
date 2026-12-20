import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
private func makeEditionState(edition: AppEdition, seed: (UserDefaults) -> Void = { _ in }) -> AppState {
    let suite = "com.starixs.StarDive.edition-tests.\(UUID().uuidString)"
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    seed(store)
    let state = AppState(store: store, edition: edition)
    state.keyIsSaved = { _ in false }
    return state
}

@MainActor
@Test func officialEditionMigratesSavedChatGPTAndOpenAIProvidersToDoubao() {
    for legacy in [ChatGPTPlan.providerName, "OpenAI"] {
        let state = makeEditionState(edition: .official) { d in
            d.set(legacy, forKey: "provider")
            d.set("gpt-6-luna", forKey: "model")
        }
        #expect(state.provider == Doubao.name, "legacy provider \(legacy) should migrate to Doubao")
        #expect(state.model == Doubao.model)
        #expect(state.providerSpec == "ark:\(Doubao.model)")
        #expect(!state.useChatGPTPlan)
    }

    let existing = makeEditionState(edition: .official) { d in
        d.set(true, forKey: "onboarded")
        d.set("gpt-6-luna", forKey: "model")
    }
    #expect(existing.provider == Doubao.name)
    #expect(existing.model == Doubao.model)
}

@MainActor @Test func officialEditionSkipsOllamaWhenASavedKeyWins() {
    let state = makeEditionState(edition: .official)
    state.keyIsSaved = { $0 == Doubao.key }
    state.applyBrainSettings = {}
    var codex = 0, ollama = 0, finished = 0
    state.checkCodexSignIn = { done in codex += 1; done() }
    state.listOllamaModels = { done in
        ollama += 1
        done(["qwen2.5vl:7b"])
    }
    state.pickFirstModel { finished += 1 }
    #expect(finished == 1)
    #expect(codex == 0 && ollama == 0)
    #expect(state.provider == Doubao.name)
}

@MainActor @Test func officialEditionWaitsForLocalModelsWithNoEligibleKey() {
    let state = makeEditionState(edition: .official)
    state.keyIsSaved = { $0 == "OPENAI_API_KEY" }
    state.chatgptSignIn = .chatgpt
    state.applyBrainSettings = {}
    var codex = 0, finished = 0
    var ollama: (([String]) -> Void)?
    state.checkCodexSignIn = { done in codex += 1; done() }
    state.listOllamaModels = { ollama = $0 }
    state.pickFirstModel { finished += 1 }
    #expect(codex == 0 && finished == 0)
    ollama?(["qwen2.5vl:7b"])
    #expect(finished == 1 && state.provider == "Local")
}

@MainActor
@Test func officialEditionDisablesOpenAISpeechRealtimeAndBrainKeys() {
    let state = makeEditionState(edition: .official) { d in
        d.set("Anthropic", forKey: "provider")
        d.set("claude-haiku-5-5", forKey: "model")
        d.set("openai", forKey: "voiceEngine")
        d.set("openai-realtime:gpt-realtime-2.1", forKey: "liveProvider")
    }
    #expect(state.voiceEngine == .system)
    #expect(state.speechSettings.engine == .system)
    state.voiceEngine = .openai
    #expect(state.speechSettings.engine == .system, "official edition always keeps speech on-device")
    #expect(state.selectedLiveProvider == LiveProviders.appDefault)
    #expect(!state.keyAccountsForBrain.contains("OPENAI_API_KEY"))
    #expect(!state.recipients(includeLive: true).contains("OpenAI"))
}

@MainActor
@Test func officialEditionBlocksChatGPTSelectionAndSkipsCodexAndCLIProbing() async {
    let state = makeEditionState(edition: .official)
    var codexChecks = 0
    var ollamaChecks = 0
    state.checkCodexSignIn = { [unowned state] done in
        codexChecks += 1
        state.chatgptSignIn = .chatgpt
        done()
    }
    state.listOllamaModels = { done in
        ollamaChecks += 1
        done([])
    }
    await withCheckedContinuation { cont in
        state.pickFirstModel { cont.resume() }
    }
    #expect(codexChecks == 0, "official edition must never run codex login status")
    #expect(ollamaChecks == 1)
    #expect(state.provider == "Demo")

    state.setUseChatGPTPlan(true)
    #expect(!state.useChatGPTPlan)
    #expect(state.provider == "Demo")

    state.chooseModel(ChatGPTPlan.providerName)
    #expect(state.provider == "Demo")
    state.chooseModel("OpenAI")
    #expect(state.provider == "Demo")

    state.checkAgentAccounts()
    #expect(state.agentAccounts.isEmpty)

    var checked = false
    state.checkChatGPTPlan { checked = true }
    #expect(checked)
    #expect(state.chatgptSignIn == .missing)
}

@MainActor
@Test func officialEditionHidesAccountSectionAndOpenAIFromSettingsAndOnboardingViews() {
    _ = NSApplication.shared

    let official = makeEditionState(edition: .official) { d in
        d.set(Doubao.name, forKey: "provider")
        d.set(Doubao.model, forKey: "model")
    }
    official.chatgptSignIn = .chatgpt
    official.agentAccounts = [.codex: .signedIn, .claude: .signedIn, .antigravity: .signedIn]

    let openSource = makeEditionState(edition: .openSource) { d in
        d.set(Doubao.name, forKey: "provider")
        d.set(Doubao.model, forKey: "model")
    }
    openSource.chatgptSignIn = .chatgpt
    openSource.agentAccounts = [.codex: .signedIn, .claude: .signedIn, .antigravity: .signedIn]

    let officialOnboarding = OnboardingView(state: official, flow: .walked(to: .agent))
    let openSourceOnboarding = OnboardingView(state: openSource, flow: .walked(to: .agent))
    #expect(!officialOnboarding.availableManualProviders.contains { $0.value == "OpenAI" })
    #expect(openSourceOnboarding.availableManualProviders.contains { $0.value == "OpenAI" })

    // Render Models content in both editions: omitting the ChatGPT account section measurably shrinks height.
    let officialModels = ImageRenderer(content: SettingsView(state: official).models
        .frame(width: 600).environment(\.onboardingStatic, true))
    let openSourceModels = ImageRenderer(content: SettingsView(state: openSource).models
        .frame(width: 600).environment(\.onboardingStatic, true))
    guard let officialImg = officialModels.cgImage, let openSourceImg = openSourceModels.cgImage else {
        Issue.record("failed to render SettingsView.models for edition comparison")
        return
    }
    #expect(officialImg.height < openSourceImg.height,
            "official Models view (\(officialImg.height)) should omit the subscription account section present in open-source (\(openSourceImg.height))")

    // Render Onboarding agent step in both editions with signed-in local CLIs:
    // official hides the local accounts section so its agent step is shorter.
    let officialAgent = ImageRenderer(content: OnboardingView(state: official, flow: .walked(to: .agent)).agentStep
        .frame(width: 600).environment(\.onboardingStatic, true))
    let openSourceAgent = ImageRenderer(content: OnboardingView(state: openSource, flow: .walked(to: .agent)).agentStep
        .frame(width: 600).environment(\.onboardingStatic, true))
    guard let officialAgentImg = officialAgent.cgImage, let openSourceAgentImg = openSourceAgent.cgImage else {
        Issue.record("failed to render OnboardingView.agentStep for edition comparison")
        return
    }
    #expect(officialAgentImg.height < openSourceAgentImg.height,
            "official Onboarding agent step (\(officialAgentImg.height)) should omit local accounts present in open-source (\(openSourceAgentImg.height))")
}
