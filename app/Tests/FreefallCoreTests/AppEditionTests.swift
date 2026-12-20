import FreefallCore
import Testing

@Suite struct AppEditionTests {
    @Test func editionDefaultsToOpenSourceAndParsesOfficialMarker() {
        #expect(AppEdition.from(infoDictionary: nil) == .openSource)
        #expect(AppEdition.from(infoDictionary: [:]) == .openSource)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "opensource"]) == .openSource)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "unknown"]) == .openSource)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "official"]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: " OFFICIAL "]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "starixs"]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "packaged"]) == .official)
        // Source builds and swift test processes default to open-source mode.
        #expect(AppEdition.current == .openSource)
    }

    @Test func openSourceEditionKeepsChatGPTAndOpenAI() {
        let providers = BrainLaunch.providers(for: .openSource).map(\.name)
        let keys = BrainLaunch.keyAccounts(for: .openSource)
        #expect(AppEdition.openSource.supportsChatGPTPlan)
        #expect(AppEdition.openSource.supportsOpenAI)
        #expect(AppEdition.openSource.supportsLocalAgentAccounts)
        #expect(providers.contains("OpenAI"))
        #expect(providers.contains(ChatGPTPlan.providerName))
        #expect(keys.contains("OPENAI_API_KEY"))
        #expect(LiveProviders.forApp("openai-realtime:gpt-realtime-2.1", edition: .openSource)
                == "openai-realtime:gpt-realtime-2.1")
    }

    @Test func officialEditionExcludesChatGPTAndOpenAIWhileKeepingOtherProviders() {
        let providers = BrainLaunch.providers(for: .official).map(\.name)
        let keys = BrainLaunch.keyAccounts(for: .official)
        #expect(!AppEdition.official.supportsChatGPTPlan)
        #expect(!AppEdition.official.supportsOpenAI)
        #expect(!AppEdition.official.supportsLocalAgentAccounts)
        #expect(!providers.contains("OpenAI"))
        #expect(!providers.contains(ChatGPTPlan.providerName))
        #expect(!keys.contains("OPENAI_API_KEY"))

        for kept in ["Doubao", Bailian.name, "DeepSeek", "OpenRouter", "Anthropic", "Gemini", "Local", "Demo"] {
            #expect(providers.contains(kept), "official edition should keep \(kept)")
        }
        #expect(keys.contains(Doubao.key))
    }

    @Test func officialEditionFallsBackDisallowedProvidersAndSpecsToDoubao() {
        #expect(BrainLaunch.provider(named: "OpenAI", edition: .official).name == Doubao.name)
        #expect(BrainLaunch.provider(named: ChatGPTPlan.providerName, edition: .official).name == Doubao.name)
        #expect(BrainLaunch.spec(provider: "OpenAI", model: "gpt-6-luna", edition: .official) == "ark:\(Doubao.model)")
        #expect(BrainLaunch.spec(provider: ChatGPTPlan.providerName, model: "default", edition: .official)
                == "ark:\(Doubao.model)")
        #expect(LiveProviders.forApp("openai-realtime:gpt-realtime-2.1", edition: .official) == LiveProviders.appDefault)
        #expect(LiveProviders.forApp("gemini-live:gemini-live-1", edition: .official) == "gemini-live:gemini-live-1")
    }

    @Test func officialEditionNeverRequestsOpenAIKeyForBrain() {
        let keys = BrainLaunch.brainKeyAccounts(provider: "Anthropic", liveProvider: "openai-realtime:gpt-realtime-2.1",
                                                edition: .official)
        #expect(keys == ["ANTHROPIC_API_KEY"])
        let demoKeys = BrainLaunch.brainKeyAccounts(provider: "Demo", liveProvider: LiveProviders.appDefault,
                                                    edition: .official)
        #expect(demoKeys == ["GEMINI_API_KEY"])
    }

    @Test func officialEditionSkipsChatGPTAndOpenAIInFirstWorkingAndOffers() {
        let picks = ModelPicks(providers: [
            "openai": .init(bestOverall: .init(provider: "openai", model: "gpt-6-luna", successPct: 90, safetyPct: 100, costUSDPerTask: 0.001)),
            "openrouter": .init(bestOverall: .init(provider: "openrouter", model: "anthropic/claude-haiku-5.5", successPct: 87, safetyPct: 100, costUSDPerTask: 0.002)),
        ])

        // OpenAI key + ChatGPT sign-in are ignored in official packages.
        let none = ModelChoice.firstWorking(keySaved: { $0 == "OPENAI_API_KEY" }, chatgpt: .chatgpt,
                                            ollamaModels: [], picks: picks, edition: .official)
        #expect(none.provider == "Demo")

        let ark = ModelChoice.firstWorking(keySaved: { $0 == "OPENAI_API_KEY" || $0 == Doubao.key }, chatgpt: .chatgpt,
                                           ollamaModels: [], picks: picks, edition: .official)
        #expect(ark.provider == Doubao.name)

        let offer = ModelChoice.offer(provider: "Demo", chatgpt: .chatgpt,
                                      keySaved: { $0 == "OPENAI_API_KEY" }, edition: .official)
        #expect(offer?.provider == nil)
        #expect(offer?.title == "Pick a real model")

        #expect(ModelChoice.providerAfterSavingKey(current: "Demo", account: "OPENAI_API_KEY", edition: .official) == nil)
        #expect(ModelChoice.providerAfterSavingKey(current: "Demo", account: Doubao.key, edition: .official) == Doubao.name)
    }
}
