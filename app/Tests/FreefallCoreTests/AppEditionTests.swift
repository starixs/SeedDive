import FreefallCore
import Testing

@Suite struct AppEditionTests {
    @Test func unmarkedBuildUsesSourceEditionAndInvalidMarkerStaysRestricted() {
        #expect(AppEdition.from(infoDictionary: nil) == .openSource)
        #expect(AppEdition.from(infoDictionary: [:]) == .openSource)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "unknown"]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "official"]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: " OFFICIAL "]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "starixs"]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "packaged"]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "opensource"]) == .openSource)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "open-source"]) == .openSource)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: "oss"]) == .openSource)
        #expect(AppEdition.from(infoDictionary: ["SeedDiveEdition": "official"]) == .official)
        #expect(AppEdition.from(infoDictionary: [AppEdition.infoPlistKey: 1, "SeedDiveEdition": "oss"]) == .official)
        #expect(AppEdition.current == .openSource)
    }

    @Test func childServiceUsesTheBundleEditionEvenWhenLaunchedFromAShell() {
        let key = "OPENAI_API_KEY"
        let stale = ["STARDIVE_EDITION": "opensource", key: "inherited"]
        let official = BrainLaunch.childEnvironment(base: stale, keys: [key: "saved"], providerSpec: "openai:fixture",
                                                    extraEnv: stale, edition: .official)
        #expect(official["STARDIVE_EDITION"] == "official")
        #expect(official[key] == nil && official["FREEFALL_APP_KEYS"] == "")

        let source = BrainLaunch.childEnvironment(base: ["STARDIVE_EDITION": "official"], keys: [key: "saved"],
                                                  providerSpec: "openai:fixture")
        #expect(source["STARDIVE_EDITION"] == "opensource")
        #expect(source[key] == "saved")
        let raixis = BrainLaunch.childEnvironment(base: stale, keys: [key: "saved"], providerSpec: "raixis:fixture")
        #expect(raixis[key] == nil && raixis["FREEFALL_APP_KEYS"] == "")
    }

    @Test func officialEditionIsRaixisOnlyWhileOpenSourceRetainsAllProviders() {
        let officialProviders = BrainLaunch.providers(for: .official).map(\.name)
        #expect(!AppEdition.official.supportsChatGPTPlan)
        #expect(!AppEdition.official.supportsOpenAI)
        #expect(!AppEdition.official.supportsLocalAgentAccounts)
        #expect(officialProviders == [RaixisAccount.providerName])
        #expect(BrainLaunch.keyAccounts(for: .official).isEmpty)
        #expect(LiveProviders.forApp("openai-realtime:gpt-realtime-2.1", edition: .official) == "raixis:\(RaixisAccount.defaultModel)")
        #expect(LiveProviders.forApp("raixis:doubao-seed-2-2-turbo", edition: .official) == "raixis:doubao-seed-2-2-turbo")
        #expect(BrainLaunch.provider(named: "OpenAI", edition: .official).name == RaixisAccount.providerName)
        #expect(BrainLaunch.provider(named: ChatGPTPlan.providerName, edition: .official).name == RaixisAccount.providerName)
        #expect(AppEdition.official.fallbackProvider == RaixisAccount.providerName)

        let openProviders = BrainLaunch.providers(for: .openSource).map(\.name)
        let openKeys = BrainLaunch.keyAccounts(for: .openSource)
        #expect(AppEdition.openSource.supportsChatGPTPlan)
        #expect(AppEdition.openSource.supportsOpenAI)
        #expect(AppEdition.openSource.supportsLocalAgentAccounts)
        #expect(openProviders.contains(RaixisAccount.providerName))
        #expect(openProviders.contains("OpenAI"))
        #expect(openProviders.contains(ChatGPTPlan.providerName))
        for kept in ["Doubao", Bailian.name, "DeepSeek", "OpenRouter", "Anthropic", "Gemini", "Local", "Demo"] {
            #expect(openProviders.contains(kept), "openSource edition should retain \(kept)")
        }
        #expect(openKeys.contains("OPENAI_API_KEY"))
        #expect(openKeys.contains(Doubao.key))
        #expect(LiveProviders.forApp("openai-realtime:gpt-realtime-2.1", edition: .openSource)
                == "openai-realtime:gpt-realtime-2.1")
        #expect(BrainLaunch.provider(named: "OpenAI", edition: .openSource).name == "OpenAI")
        #expect(BrainLaunch.provider(named: ChatGPTPlan.providerName, edition: .openSource).name == ChatGPTPlan.providerName)
        #expect(AppEdition.openSource.fallbackProvider == ModelChoice.defaultProvider)
    }

    @Test func officialFirstWorkingAlwaysPicksRaixisWhileOpenSourceRetainsAutoPick() {
        let picks = ModelPicks(providers: [
            "openai": .init(bestOverall: .init(provider: "openai", model: "gpt-6-luna", successPct: 90, safetyPct: 100, costUSDPerTask: 0.001)),
            "openrouter": .init(bestOverall: .init(provider: "openrouter", model: "anthropic/claude-haiku-5.5", successPct: 87, safetyPct: 100, costUSDPerTask: 0.002)),
        ])

        let officialPick = ModelChoice.firstWorking(keySaved: { $0 == "OPENAI_API_KEY" }, chatgpt: .chatgpt,
                                                    ollamaModels: ["qwen3-vl:4b"], picks: picks, edition: .official)
        #expect(officialPick.provider == RaixisAccount.providerName)
        #expect(officialPick.model == RaixisAccount.defaultModel)
        #expect(!ModelChoice.mayImprove(provider: RaixisAccount.providerName, picks: picks, edition: .official))
        #expect(ModelChoice.offer(provider: "Demo", chatgpt: .chatgpt,
                                  keySaved: { $0 == "OPENAI_API_KEY" }, edition: .official) == nil)
        #expect(ModelChoice.providerAfterSavingKey(current: "Demo", account: "OPENAI_API_KEY", edition: .official) == nil)

        let openAI = ModelChoice.firstWorking(keySaved: { $0 == "OPENAI_API_KEY" }, chatgpt: .chatgpt,
                                              ollamaModels: [], picks: picks, edition: .openSource)
        #expect(openAI.provider == "OpenAI")

        let chatgpt = ModelChoice.firstWorking(keySaved: { _ in false }, chatgpt: .chatgpt,
                                               ollamaModels: [], picks: picks, edition: .openSource)
        #expect(chatgpt.provider == ChatGPTPlan.providerName)

        let offer = ModelChoice.offer(provider: "Demo", chatgpt: .chatgpt,
                                      keySaved: { $0 == "OPENAI_API_KEY" }, edition: .openSource)
        #expect(offer?.provider == ChatGPTPlan.providerName)

        #expect(ModelChoice.providerAfterSavingKey(current: "Demo", account: "OPENAI_API_KEY", edition: .openSource) == "OpenAI")
        #expect(ModelChoice.providerAfterSavingKey(current: "Demo", account: Doubao.key, edition: .openSource) == Doubao.name)
    }
}
