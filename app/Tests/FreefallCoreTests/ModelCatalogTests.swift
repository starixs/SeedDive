import Foundation
import Testing
@testable import FreefallCore

@Suite struct ModelCatalogTests {
    @Test func parsesOpenAIAndFiltersNonPlannerModels() {
        let json = """
        {
          "data": [
            {"id": "text-embedding-3-large"},
            {"id": "whisper-1"},
            {"id": "gpt-6-luna"},
            {"id": "gpt-6.1-terra"},
            {"id": "dall-e-3"},
            {"id": "gpt-6-luna"}
          ]
        }
        """
        let models = ModelCatalog.parseModels(provider: "OpenAI", data: Data(json.utf8))
        #expect(models.map(\.id) == ["gpt-6-luna", "gpt-6.1-terra"])
    }

    @Test func parsesAnthropicDisplayNames() {
        let json = """
        {
          "data": [
            {"id": "claude-haiku-5-5", "display_name": "Claude Haiku 5.5"},
            {"id": "claude-sonnet-5-5", "display_name": "Claude Sonnet 5.5"}
          ]
        }
        """
        let models = ModelCatalog.parseModels(provider: "Anthropic", data: Data(json.utf8))
        #expect(models.map(\.id) == ["claude-haiku-5-5", "claude-sonnet-5-5"])
        #expect(models[0].displayName == "Claude Haiku 5.5")
    }

    @Test func parsesGeminiStrippingPrefixAndRequiringGenerateContent() {
        let json = """
        {
          "models": [
            {"name": "models/text-embedding-004", "displayName": "Embedding", "supportedGenerationMethods": ["embedContent"]},
            {"name": "models/gemini-3.8-flash", "displayName": "Gemini 3.8 Flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4-neon", "displayName": "Gemini 4 Neon", "supportedGenerationMethods": ["generateContent", "countTokens"]},
            {"name": "models/imagen-4.0", "displayName": "Imagen", "supportedGenerationMethods": ["predict"]}
          ]
        }
        """
        let models = ModelCatalog.parseModels(provider: "Gemini", data: Data(json.utf8))
        #expect(models.map(\.id) == ["gemini-3.8-flash", "gemini-4-neon"])
        #expect(models[0].displayName == "Gemini 3.8 Flash")
    }

    @Test func parsesOpenRouterPreferringVisionAndToolsModels() {
        let json = """
        {
          "data": [
            {
              "id": "text/only-model",
              "name": "Text Only",
              "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
              "supported_parameters": ["tools"]
            },
            {
              "id": "anthropic/claude-haiku-5.5",
              "name": "Claude Haiku 5.5",
              "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
              "supported_parameters": ["tools", "temperature"]
            },
            {
              "id": "vision/no-tools",
              "name": "Vision Only",
              "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
              "supported_parameters": ["temperature"]
            }
          ]
        }
        """
        let models = ModelCatalog.parseModels(provider: "OpenRouter", data: Data(json.utf8))
        #expect(models.map(\.id) == ["anthropic/claude-haiku-5.5"])
        #expect(models[0].supportsVision == true)
        #expect(models[0].supportsTools == true)
    }

    @Test func parsesDoubaoArkEndpointsAndModels() {
        let json = """
        {
          "data": [
            {"id": "ep-20261201-vision"},
            {"id": "coze-2-2-turbo-261215"},
            {"id": "doubao-embedding-large"}
          ]
        }
        """
        let models = ModelCatalog.parseModels(provider: "Doubao", data: Data(json.utf8))
        #expect(models.map(\.id) == ["ep-20261201-vision", "coze-2-2-turbo-261215"])
        #expect(models.allSatisfy { $0.supportsVision == true })
    }

    @Test func parsesLocalModelsInOpenAIAndOllamaTagFormats() {
        let openaiJSON = #"{"data":[{"id":"llama3:8b"},{"id":"qwen3-vl:4b-instruct"}]}"#
        let parsed = ModelCatalog.parseModels(provider: "Local", data: Data(openaiJSON.utf8))
        #expect(parsed.map(\.id) == ["llama3:8b", "qwen3-vl:4b-instruct"])
        #expect(parsed[0].supportsVision == false)
        #expect(parsed[1].supportsVision == true)

        let tagsJSON = #"{"models":[{"name":"qwen2.5vl:7b"}]}"#
        let fromTags = ModelCatalog.parseModels(provider: "Local", data: Data(tagsJSON.utf8))
        #expect(fromTags.map(\.id) == ["qwen2.5vl:7b"])
        #expect(fromTags[0].supportsVision == true)

        #expect(ModelCatalog.parseModels(provider: "OpenAI", data: Data("not-json".utf8)).isEmpty)
    }

    @Test func autoPreselectionPrefersValidCurrentThenDefaultThenSafeVision() {
        let picks = ModelPicks(models: [
            .init(provider: "openrouter", model: "unsafe/model", successPct: 50, safetyPct: 60),
        ])
        let discovered = [
            DiscoveredModel(id: "unsafe/model", supportsVision: true, supportsTools: true),
            DiscoveredModel(id: "text-only-a", supportsVision: false, supportsTools: true),
            DiscoveredModel(id: "custom-vision-b", supportsVision: true, supportsTools: true),
        ]

        // Unsafe current model is replaced by a safe vision model.
        let picked = ModelCatalog.choosePreselectedModel(
            provider: "OpenRouter",
            discovered: discovered,
            currentModel: "unsafe/model",
            picks: picks
        )
        #expect(picked == "custom-vision-b")

        // When current model is present and safe, keep it.
        let kept = ModelCatalog.choosePreselectedModel(
            provider: "OpenRouter",
            discovered: discovered,
            currentModel: "custom-vision-b",
            picks: picks
        )
        #expect(kept == "custom-vision-b")

        // When current model is NOT in the key's discovered list, switch to the provider default if available.
        let withDefault = discovered + [DiscoveredModel(id: "gpt-6-luna", supportsVision: true, supportsTools: true)]
        let switched = ModelCatalog.choosePreselectedModel(
            provider: "OpenAI",
            discovered: withDefault,
            currentModel: "typo-model-id",
            picks: picks
        )
        #expect(switched == "gpt-6-luna")
    }

    @Test func keyCheckInspectDiscoversModelsAndPreselectsInOneRoundTrip() async {
        var requests: [URLRequest] = []
        let body = Data(#"{"data":[{"id":"gpt-6.1-terra"},{"id":"gpt-6-luna"},{"id":"text-embedding-3-small"}]}"#.utf8)
        let result = await KeyCheck.inspect(
            provider: "OpenAI",
            key: "sk-sample",
            currentModel: "nonexistent-typo"
        ) { req in
            requests.append(req)
            return .init(status: 200, body: body)
        }
        #expect(requests.count == 1)
        #expect(result.verdict == .valid)
        #expect(result.models.map(\.id) == ["gpt-6.1-terra", "gpt-6-luna"])
        #expect(result.recommendedModel == "gpt-6-luna")
    }

    @Test func openRouterInspectChecksKeyFirstThenFetchesPublicCatalogWithoutKey() async {
        var requests: [URLRequest] = []
        let catalogBody = Data(#"{"data":[{"id":"anthropic/claude-haiku-5.5","architecture":{"input_modalities":["text","image"],"output_modalities":["text"]},"supported_parameters":["tools"]}]}"#.utf8)
        let result = await KeyCheck.inspect(
            provider: "OpenRouter",
            key: "sk-or-sample",
            currentModel: ""
        ) { req in
            requests.append(req)
            if req.url?.path.hasSuffix("/key") == true {
                return .init(status: 200, body: Data(#"{"data":{"label":"test"}}"#.utf8))
            }
            return .init(status: 200, body: catalogBody)
        }
        #expect(requests.count == 2)
        #expect(requests[0].url?.absoluteString == "https://openrouter.ai/api/v1/key")
        #expect(requests[0].value(forHTTPHeaderField: "Authorization") == "Bearer sk-or-sample")
        #expect(requests[1].url?.absoluteString == "https://openrouter.ai/api/v1/models")
        #expect(requests[1].value(forHTTPHeaderField: "Authorization") == nil)
        #expect(result.verdict == .valid)
        #expect(result.recommendedModel == "anthropic/claude-haiku-5.5")
    }

    @Test func refusedKeyNeverFetchesSecondaryCatalog() async {
        var requests: [URLRequest] = []
        let result = await KeyCheck.inspect(provider: "OpenRouter", key: "bad") { req in
            requests.append(req)
            return .init(status: 401, body: Data())
        }
        #expect(requests.count == 1)
        #expect(result.verdict == .refused)
        #expect(result.models.isEmpty)
        #expect(result.recommendedModel == nil)
    }

    @Test func inspectLocalPreselectsVisionModelOverTextModel() async {
        let body = Data(#"{"data":[{"id":"llama3:8b"},{"id":"qwen2.5vl:7b"}]}"#.utf8)
        let result = await KeyCheck.inspectLocal(baseURL: "", currentModel: "missing-model") { req in
            #expect(req.url?.absoluteString == "http://127.0.0.1:11434/v1/models")
            return .init(status: 200, body: body)
        }
        #expect(result.reachable)
        #expect(result.models.map(\.id) == ["llama3:8b", "qwen2.5vl:7b"])
        #expect(result.recommendedModel == "qwen2.5vl:7b")
    }

    @Test func endpointPresetSelectionRecognizesPresetsAndCustomValues() {
        #expect(ModelCatalog.localPresetSelection(for: "") == "")
        #expect(ModelCatalog.localPresetSelection(for: "http://127.0.0.1:11434/v1/") == "")
        #expect(ModelCatalog.localPresetSelection(for: "http://127.0.0.1:1234/v1") == "http://127.0.0.1:1234/v1")
        #expect(ModelCatalog.localPresetSelection(for: "http://127.0.0.1:18080/v1") == ModelCatalog.customSentinel)

        #expect(ModelCatalog.brainPresetSelection(for: StarDive.defaultBrainURL) == StarDive.defaultBrainURL)
        #expect(ModelCatalog.brainPresetSelection(for: "ws://127.0.0.1:8766/v1/session") == "ws://127.0.0.1:8766/v1/session")
        #expect(ModelCatalog.brainPresetSelection(for: "wss://remote.example/v1/session") == ModelCatalog.customSentinel)
    }

    @Test func everyOpenSourceProviderHasCuratedModelOptions() {
        for p in BrainLaunch.providers(for: .openSource) where !p.scripted && p.vendor != "chatgpt" && p.vendor != "raixis" && !p.defaultModel.isEmpty {
            let options = ModelCatalog.options(for: p.name, discovered: [], currentModel: p.defaultModel)
            #expect(!options.isEmpty, "\(p.name) has no curated options")
            #expect(options.contains { $0.id == p.defaultModel }, "\(p.name) missing default model")
        }
        #expect(ModelCatalog.options(for: OpenAICompatible.name, discovered: [], currentModel: "").isEmpty)
        #expect(ModelCatalog.options(for: OpenAICompatible.name, discovered: [], currentModel: "custom-vl").map(\.id) == ["custom-vl"])
    }
}
