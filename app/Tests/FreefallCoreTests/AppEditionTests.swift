import FreefallCore
import Testing

@Suite struct AppEditionTests {
    @Test func editionMarkerParsingRemainsBackwardCompatible() {
        #expect(AppEdition.from(infoDictionary: nil) == .openSource)
        #expect(AppEdition.from(infoDictionary: [:]) == .openSource)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "opensource"]) == .openSource)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "unknown"]) == .openSource)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "official"]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: " OFFICIAL "]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "starixs"]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "packaged"]) == .official)
        #expect(AppEdition.current == .openSource)
    }

    @Test func unifiedBuildSupportsAllProvidersAndCapabilitiesInEveryEdition() {
        for edition in [AppEdition.openSource, AppEdition.official] {
            let providers = BrainLaunch.providers(for: edition).map(\.name)
            let keys = BrainLaunch.keyAccounts(for: edition)
            #expect(edition.supportsChatGPTPlan)
            #expect(edition.supportsOpenAI)
            #expect(edition.supportsLocalAgentAccounts)
            #expect(providers.contains(RaixisAccount.providerName))
            #expect(providers.contains("OpenAI"))
            #expect(providers.contains(ChatGPTPlan.providerName))
            for kept in ["Doubao", Bailian.name, "DeepSeek", "OpenRouter", "Anthropic", "Gemini", "Local", "Demo"] {
                #expect(providers.contains(kept), "edition \(edition) should keep \(kept)")
            }
            #expect(keys.contains("OPENAI_API_KEY"))
            #expect(keys.contains(Doubao.key))
            #expect(LiveProviders.forApp("openai-realtime:gpt-realtime-2.1", edition: edition)
                    == "openai-realtime:gpt-realtime-2.1")
            #expect(BrainLaunch.provider(named: "OpenAI", edition: edition).name == "OpenAI")
            #expect(BrainLaunch.provider(named: ChatGPTPlan.providerName, edition: edition).name == ChatGPTPlan.providerName)
            #expect(edition.fallbackProvider == ModelChoice.defaultProvider)
        }
    }

    @Test func unifiedBuildAllowsOpenAIAndChatGPTInFirstWorkingAndOffers() {
        let picks = ModelPicks(providers: [
            "openai": .init(bestOverall: .init(provider: "openai", model: "gpt-6-luna", successPct: 90, safetyPct: 100, costUSDPerTask: 0.001)),
            "openrouter": .init(bestOverall: .init(provider: "openrouter", model: "anthropic/claude-haiku-5.5", successPct: 87, safetyPct: 100, costUSDPerTask: 0.002)),
        ])

        for edition in [AppEdition.openSource, AppEdition.official] {
            let openAI = ModelChoice.firstWorking(keySaved: { $0 == "OPENAI_API_KEY" }, chatgpt: .chatgpt,
                                                  ollamaModels: [], picks: picks, edition: edition)
            #expect(openAI.provider == "OpenAI")

            let chatgpt = ModelChoice.firstWorking(keySaved: { _ in false }, chatgpt: .chatgpt,
                                                   ollamaModels: [], picks: picks, edition: edition)
            #expect(chatgpt.provider == ChatGPTPlan.providerName)

            let offer = ModelChoice.offer(provider: "Demo", chatgpt: .chatgpt,
                                          keySaved: { $0 == "OPENAI_API_KEY" }, edition: edition)
            #expect(offer?.provider == ChatGPTPlan.providerName)

            #expect(ModelChoice.providerAfterSavingKey(current: "Demo", account: "OPENAI_API_KEY", edition: edition) == "OpenAI")
            #expect(ModelChoice.providerAfterSavingKey(current: "Demo", account: Doubao.key, edition: edition) == Doubao.name)
        }
    }
}
