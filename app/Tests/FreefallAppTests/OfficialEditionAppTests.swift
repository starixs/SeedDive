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
@Test func unifiedBuildPreservesSavedProvidersIncludingChatGPTAndOpenAI() {
    for legacy in [ChatGPTPlan.providerName, "OpenAI", RaixisAccount.providerName, Doubao.name] {
        let state = makeEditionState(edition: .official) { d in
            d.set(legacy, forKey: "provider")
            d.set(BrainLaunch.provider(named: legacy).defaultModel, forKey: "model")
        }
        #expect(state.provider == legacy, "unified build should preserve saved provider \(legacy)")
    }

    let existing = makeEditionState(edition: .official) { d in
        d.set(true, forKey: "onboarded")
        d.set("gpt-6-luna", forKey: "model")
    }
    #expect(existing.provider == "OpenAI")
    #expect(existing.model == "gpt-6-luna")
}

@MainActor
@Test func unifiedBuildSupportsOpenAISpeechRealtimeAndChatGPTInAllEditions() {
    for edition in [AppEdition.official, AppEdition.openSource] {
        let state = makeEditionState(edition: edition) { d in
            d.set("Anthropic", forKey: "provider")
            d.set("claude-haiku-5-5", forKey: "model")
            d.set("openai", forKey: "voiceEngine")
            d.set("openai-realtime:gpt-realtime-2.1", forKey: "liveProvider")
        }
        #expect(state.voiceEngine == .openai)
        #expect(state.speechSettings.engine == .openai)
        #expect(state.selectedLiveProvider == "openai-realtime:gpt-realtime-2.1")
        #expect(state.keyAccountsForBrain.contains("OPENAI_API_KEY"))

        state.chooseModel("OpenAI")
        #expect(state.provider == "OpenAI")
        state.chooseModel(RaixisAccount.providerName)
        #expect(state.provider == RaixisAccount.providerName)
        state.setUseChatGPTPlan(true)
        #expect(state.useChatGPTPlan)
    }
}

@MainActor
@Test func unifiedBuildRendersIdenticalModelsAndOnboardingAcrossEditions() {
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
    #expect(officialOnboarding.availableManualProviders.map(\.value) == openSourceOnboarding.availableManualProviders.map(\.value))
    #expect(officialOnboarding.availableManualProviders.contains { $0.value == "OpenAI" })

    let officialModels = ImageRenderer(content: SettingsView(state: official).models
        .frame(width: 600).environment(\.onboardingStatic, true))
    let openSourceModels = ImageRenderer(content: SettingsView(state: openSource).models
        .frame(width: 600).environment(\.onboardingStatic, true))
    guard let officialImg = officialModels.cgImage, let openSourceImg = openSourceModels.cgImage else {
        Issue.record("failed to render SettingsView.models for edition comparison")
        return
    }
    #expect(officialImg.height == openSourceImg.height)

    let officialAgent = ImageRenderer(content: OnboardingView(state: official, flow: .walked(to: .agent)).agentStep
        .frame(width: 600).environment(\.onboardingStatic, true))
    let openSourceAgent = ImageRenderer(content: OnboardingView(state: openSource, flow: .walked(to: .agent)).agentStep
        .frame(width: 600).environment(\.onboardingStatic, true))
    guard let officialAgentImg = officialAgent.cgImage, let openSourceAgentImg = openSourceAgent.cgImage else {
        Issue.record("failed to render OnboardingView.agentStep for edition comparison")
        return
    }
    #expect(officialAgentImg.height == openSourceAgentImg.height)
}
