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
    #expect(!officialLabels.contains(tr("接入方式，自有密钥或本地模型", "Connection: API key or local model")))
    #expect(!officialLabels.contains(tr("其他模型", "Configure manually")))
    #expect(!officialLabels.contains(tr("使用离线演示模型", "Use offline demo model")))

    let officialModels = ImageRenderer(content: SettingsView(state: official).models
        .frame(width: 600).environment(\.onboardingStatic, true))
    let openSourceModels = ImageRenderer(content: SettingsView(state: openSource).models
        .frame(width: 600).environment(\.onboardingStatic, true))
    #expect(officialModels.cgImage != nil)
    #expect(openSourceModels.cgImage != nil)
}

@MainActor
@Test func sourceBuildCanLeaveASavedRaixisAccountWithoutCompletingSignIn() {
    let suite = "com.starixs.StarDive.edition-switch.\(UUID().uuidString)"
    let store = UserDefaults(suiteName: suite)!
    defer { store.removePersistentDomain(forName: suite) }
    store.set("raixis", forKey: "provider")
    store.set(RaixisAccount.defaultModel, forKey: "model")
    store.set(true, forKey: "doubaoLive")
    let state = AppState(store: store)
    state.raixisStatus = .signedOut
    state.keyIsSaved = { _ in false }
    let setup = OnboardingView(state: state, flow: .walked(to: .agent))
    #expect(state.needsRaixisSignIn && !setup.primaryEnabled)

    var reply: ((Int32?, Data, Data, Bool) -> Void)?
    var cancelled = false
    state.runRaixisCLI = { _, _, done in
        reply = done
        return { cancelled = true }
    }
    state.signInRaixis()
    state.chooseModel("Local")
    reply?(0, Data(#"{"ok":true,"authenticated":true,"credits":42}"#.utf8), Data(), false)
    #expect(cancelled && !state.needsRaixisSignIn && setup.primaryEnabled)
    #expect(state.brainProviderSpec == "ollama:qwen3-vl:4b-instruct")
    #expect(!state.automaticIslandVoice && state.brainAccounts.isEmpty)
    #expect(!state.brainArguments.contains("--self-test"))
    #expect(AppState(store: store).provider == "Local")

    state.chooseModel(Doubao.name)
    #expect(!state.needsRaixisSignIn && !setup.primaryEnabled)
    state.keyIsSaved = { $0 == Doubao.key }
    #expect(setup.primaryEnabled)
    #expect(state.brainAccounts == [Doubao.key])
    #expect(state.recipients(includeLive: true) == ["Volcengine Ark (Doubao)"])
    #expect(state.brainProviderSpec == "ark:\(Doubao.model)")
}

@MainActor
@Test func localModelKeepsCloudKeysOutOfTheServiceUnlessLiveIsSelected() {
    let state = makeEditionState(edition: .openSource) { $0.set("Local", forKey: "provider") }
    state.localModelBaseURL = "http://127.0.0.1:11434/v1"
    state.keyIsSaved = { _ in true }
    #expect(state.brainAccounts.isEmpty)
    #expect(state.recipients(includeLive: false).isEmpty)
    state.realtimeOnWake = state.selectedLiveProvider
    #expect(state.brainAccounts == ["GEMINI_API_KEY"])
    #expect(state.recipients(includeLive: true) == ["Google"])

    state.realtimeOnWake = nil
    state.consent = Disclosure.Consent(accepted: [])
    state.session = ClientSession(config: SessionConfig())
    var disclosures = 0
    state.showDisclosure = { disclosures += 1 }
    state.voiceEngine = .openai
    state.voiceOn = true
    #expect(disclosures == 1 && state.needsDisclosure)
    #expect(state.recipients(includeLive: false) == ["OpenAI"])
    #expect(state.brainAccounts.isEmpty)
}

@MainActor
@Test func aSourcePlannerDisclosesItsActualCheckerAfterSwitchingFromRaixis() {
    let state = makeEditionState(edition: .openSource) { $0.set("Local", forKey: "provider") }
    let old = "structured:raixis:fixture"
    let configured = Disclosure.deciderSpec(env: [:], configText: "decider = \"\(old)\"")
    #expect(state.resolvedDecider(configured) == "local")
    #expect(Disclosure.deciderCompany(state.resolvedDecider(configured)) == nil)
    state.chooseModel("OpenAI")
    #expect(state.resolvedDecider(" STRUCTURED: Raixis:fixture") == "local")
    #expect(state.resolvedDecider("raixis-jev:jev-latest") == "local")
    #expect(state.resolvedDecider("structured:gemini:fixture") == "structured:gemini:fixture")
    state.autoStartBrain = false
    #expect(state.resolvedDecider(configured) == old)
    state.autoStartBrain = true
    state.brainReportsDecider = old
    #expect(state.deciderSpec == old)
    #expect(state.recipients(includeLive: false).contains("Raixis"))
}

@MainActor
@Test func officialLaunchDoesNotAdoptExternalServiceOrOverwriteSourceSettings() {
    let suite = "com.starixs.StarDive.edition-roundtrip.\(UUID().uuidString)"
    let store = UserDefaults(suiteName: suite)!
    defer { store.removePersistentDomain(forName: suite) }
    for provider in ["Local", "OpenAI"] {
        store.set(provider, forKey: "provider")
        store.set("fixture-model", forKey: "model")
        store.set("wss://example.invalid/v1/session", forKey: "brainURL")
        store.set(false, forKey: "autoStartBrain")

        let release = AppState(store: store, edition: .official)
        #expect(release.provider == RaixisAccount.providerName)
        #expect(release.brainURL == StarDive.defaultBrainURL)
        #expect(release.autoStartBrain)
        #expect(release.keyAccountsForBrain.isEmpty)
        release.model = "fixture-official"
        #expect(AppState(store: store, edition: .official).model == "fixture-official")

        let source = AppState(store: store, edition: .openSource)
        #expect(source.provider == provider)
        #expect(source.model == "fixture-model")
        #expect(!source.needsRaixisSignIn)
        #expect(source.brainURL == "wss://example.invalid/v1/session")
        #expect(!source.autoStartBrain)
    }
}

@MainActor
@Test func officialServiceIgnoresUnmanagedLoopbackAndRequiresOwnerProof() throws {
    let state = makeEditionState(edition: .official) { d in
        d.set("ws://localhost:9999/custom", forKey: "brainURL")
    }
    #expect(state.brainURL == StarDive.defaultBrainURL)
    state.openSession(at: try #require(URL(string: "wss://example.invalid/v1/session")))
    #expect(state.session == nil)
    #expect(state.status == .unreachable(BrainLaunch.ownBrainMissingNote))
}
