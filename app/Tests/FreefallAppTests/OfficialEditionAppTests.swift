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
@Test func officialBuildMigratesLegacyProvidersToRaixis() {
    for legacy in [ChatGPTPlan.providerName, "OpenAI", Doubao.name, "OpenRouter", "DeepSeek", "Demo"] {
        let state = makeEditionState(edition: .official) { d in
            d.set(legacy, forKey: "provider")
            d.set(BrainLaunch.provider(named: legacy, edition: .openSource).defaultModel, forKey: "model")
        }
        #expect(state.provider == RaixisAccount.providerName, "official build must migrate \(legacy) to Raixis")
        #expect(state.model == RaixisAccount.defaultModel)
        #expect(state.providerSpec == "raixis:\(RaixisAccount.defaultModel)")
    }

    let existing = makeEditionState(edition: .official) { d in
        d.set(true, forKey: "onboarded")
        d.set("gpt-6-luna", forKey: "model")
    }
    #expect(existing.provider == RaixisAccount.providerName)
    #expect(existing.model == RaixisAccount.defaultModel)
}

@MainActor
@Test func officialBuildLocksVoiceRealtimeAndModelChoiceToRaixisWhileOpenSourceRetainsAll() {
    let official = makeEditionState(edition: .official) { d in
        d.set("Anthropic", forKey: "provider")
        d.set("claude-haiku-5-5", forKey: "model")
        d.set("openai", forKey: "voiceEngine")
        d.set("openai-realtime:gpt-realtime-2.1", forKey: "liveProvider")
        d.set(true, forKey: "seedRealtime")
    }
    #expect(official.provider == RaixisAccount.providerName)
    #expect(official.voiceEngine == .system)
    #expect(official.speechSettings.engine == .system)
    #expect(!official.seedRealtime)
    #expect(official.doubaoLive)
    #expect(official.selectedLiveProvider == "raixis:\(RaixisAccount.defaultModel)")
    #expect(official.keyAccountsForBrain.isEmpty)
    #expect(!official.firstLookAvailable)

    official.chooseModel("OpenAI")
    #expect(official.provider == RaixisAccount.providerName)
    official.chooseModel("Demo")
    #expect(official.provider == RaixisAccount.providerName)
    official.useDemoModel()
    #expect(official.provider == RaixisAccount.providerName)
    official.setUseChatGPTPlan(true)
    #expect(!official.useChatGPTPlan)

    let openSource = makeEditionState(edition: .openSource) { d in
        d.set("Anthropic", forKey: "provider")
        d.set("claude-haiku-5-5", forKey: "model")
        d.set("openai", forKey: "voiceEngine")
        d.set("openai-realtime:gpt-realtime-2.1", forKey: "liveProvider")
    }
    #expect(openSource.voiceEngine == .openai)
    #expect(openSource.speechSettings.engine == .openai)
    #expect(openSource.selectedLiveProvider == "openai-realtime:gpt-realtime-2.1")
    #expect(openSource.keyAccountsForBrain.contains("OPENAI_API_KEY"))

    openSource.chooseModel("OpenAI")
    #expect(openSource.provider == "OpenAI")
    openSource.chooseModel(RaixisAccount.providerName)
    #expect(openSource.provider == RaixisAccount.providerName)
    openSource.setUseChatGPTPlan(true)
    #expect(openSource.useChatGPTPlan)
}

@MainActor
@Test func officialBuildShowsOnlyRaixisUIInOnboardingAndSettingsWhileOpenSourceRetainsMultiProvider() async {
    _ = NSApplication.shared

    let official = makeEditionState(edition: .official)
    official.raixisStatus = .signedOut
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
    #expect(officialOnboarding.availableManualProviders.isEmpty)
    #expect(openSourceOnboarding.availableManualProviders.contains { $0.value == "OpenAI" })

    let officialLabels = await spoken(.agent, official).map(\.label)
    #expect(officialLabels.contains(tr("登录 / 注册锐识账号", "Sign in / Sign up with Raixis")))
    #expect(!officialLabels.contains(tr("接入方式，自有密钥或开源方式", "Connection: Own key or open-source")))
    #expect(!officialLabels.contains(tr("其他模型", "Configure manually")))
    #expect(!officialLabels.contains(tr("使用离线演示模型", "Use offline demo model")))

    let officialModels = ImageRenderer(content: SettingsView(state: official).models
        .frame(width: 600).environment(\.onboardingStatic, true))
    let openSourceModels = ImageRenderer(content: SettingsView(state: openSource).models
        .frame(width: 600).environment(\.onboardingStatic, true))
    #expect(officialModels.cgImage != nil)
    #expect(openSourceModels.cgImage != nil)
}
