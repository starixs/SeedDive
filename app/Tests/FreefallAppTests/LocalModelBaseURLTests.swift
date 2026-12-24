import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallCore

@Suite struct LocalModelBaseURLTests {
    @Test @MainActor func localModelBaseURLFlowsIntoBrainEnvironmentAndDisclosure() {
        let suite = "com.starixs.StarDive.local-base-url.\(UUID().uuidString)"
        guard let store = UserDefaults(suiteName: suite) else { return }
        store.removePersistentDomain(forName: suite)
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store)
        state.provider = "Local"
        state.model = "qwen4-local"
        state.localModelBaseURL = "http://127.0.0.1:18080/v1"

        #expect(state.configuredLocalModelBaseURL == "http://127.0.0.1:18080/v1")
        #expect(state.localBaseURL == "http://127.0.0.1:18080/v1")
        #expect(state.brainEnvironment["FREEFALL_OLLAMA_BASE_URL"] == "http://127.0.0.1:18080/v1")
        #expect(state.recipients(includeLive: false).isEmpty, "loopback llama-server stays local")

        // A non-loopback custom local server is properly disclosed in recipients.
        state.localModelBaseURL = "http://192.168.1.50:18080/v1"
        #expect(state.recipients(includeLive: false).contains("the Ollama server at 192.168.1.50"))

        // Persisted across relaunch.
        let reloaded = AppState(store: store)
        #expect(reloaded.localModelBaseURL == "http://192.168.1.50:18080/v1")
    }

    @Test @MainActor func openSourceCustomBaseURLsFlowIntoBrainEnvironmentAndDisclosure() {
        let suite = "com.starixs.StarDive.custom-base-url.\(UUID().uuidString)"
        guard let store = UserDefaults(suiteName: suite) else { return }
        store.removePersistentDomain(forName: suite)
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .openSource)
        state.keyIsSaved = { _ in false }

        // OpenAI Compatible on loopback stays local and does not require a key.
        state.provider = OpenAICompatible.name
        state.model = "qwen3-vl:8b"
        state.setCustomBaseURL("http://127.0.0.1:8000/v1", for: OpenAICompatible.name)
        #expect(state.configuredCustomBaseURL(forVendor: OpenAICompatible.vendor) == "http://127.0.0.1:8000/v1")
        #expect(state.customBaseURLIssue(for: OpenAICompatible.name) == nil)
        #expect(state.brainEnvironment["FREEFALL_OPENAI_COMPATIBLE_BASE_URL"] == "http://127.0.0.1:8000/v1")
        #expect(state.brainEnvironment["FREEFALL_APP_BASE_URLS"] == "openai-compatible")
        #expect(state.recipients(includeLive: false).isEmpty)
        #expect(state.missingKey == nil)

        // OpenAI Compatible on a remote HTTPS endpoint is disclosed by host and persisted.
        state.setCustomBaseURL("https://gateway.example.test/v1", for: OpenAICompatible.name)
        #expect(state.brainEnvironment["FREEFALL_OPENAI_COMPATIBLE_BASE_URL"] == "https://gateway.example.test/v1")
        #expect(state.recipients(includeLive: false).contains("the OpenAI-compatible server at gateway.example.test"))

        // Built-in cloud providers accept optional custom Base URL overrides and disclose the gateway host.
        for (providerName, vendor, envName, expectedRecipient) in [
            ("OpenAI", "openai", "FREEFALL_OPENAI_BASE_URL", "OpenAI (proxy.example.test)"),
            ("Doubao", "ark", "FREEFALL_ARK_BASE_URL", "Volcengine Ark (Doubao) (proxy.example.test)"),
            (Bailian.name, "bailian", "FREEFALL_BAILIAN_BASE_URL", "Alibaba Cloud (proxy.example.test)"),
            ("DeepSeek", "deepseek", "FREEFALL_DEEPSEEK_BASE_URL", "DeepSeek (proxy.example.test)"),
        ] {
            state.provider = providerName
            state.model = BrainLaunch.provider(named: providerName, edition: .openSource).defaultModel
            state.setCustomBaseURL("https://proxy.example.test/v1", for: providerName)
            #expect(state.brainBaseURL(vendor: vendor) == "https://proxy.example.test/v1")
            #expect(state.brainEnvironment[envName] == "https://proxy.example.test/v1")
            #expect(state.brainEnvironment["FREEFALL_APP_BASE_URLS"] == vendor)
            #expect(state.recipients(includeLive: false).contains(expectedRecipient), "\(providerName) custom gateway disclosed")
        }

        // Invalid remote cleartext URL reports a validation issue and never reaches brainEnvironment.
        state.provider = "OpenAI"
        state.setCustomBaseURL("http://proxy.example.test/v1", for: "OpenAI")
        #expect(state.customBaseURLIssue(for: "OpenAI") != nil)
        #expect(state.configuredCustomBaseURL(forVendor: "openai") == nil)
        #expect(state.brainEnvironment["FREEFALL_OPENAI_BASE_URL"] == nil)
        #expect(state.brainEnvironment["FREEFALL_APP_BASE_URLS"] == nil)

        // Valid values persist across relaunch.
        let reloaded = AppState(store: store, edition: .openSource)
        #expect(reloaded.customBaseURL(for: OpenAICompatible.name) == "https://gateway.example.test/v1")
        #expect(reloaded.customBaseURL(for: "Doubao") == "https://proxy.example.test/v1")

        // Clearing removes the override.
        reloaded.setCustomBaseURL("", for: "Doubao")
        #expect(reloaded.customBaseURL(for: "Doubao").isEmpty)
        #expect(reloaded.configuredCustomBaseURL(forVendor: "ark") == nil)
    }

    @Test @MainActor func officialEditionIgnoresCustomBaseURLs() {
        let suite = "com.starixs.StarDive.official-base-url.\(UUID().uuidString)"
        guard let store = UserDefaults(suiteName: suite) else { return }
        store.removePersistentDomain(forName: suite)
        defer { store.removePersistentDomain(forName: suite) }

        store.set(["openai": "https://proxy.example.test/v1", "openai-compatible": "https://gateway.example.test/v1"],
                  forKey: "customBaseURLs")
        let state = AppState(store: store, edition: .official)
        #expect(state.customBaseURLs.isEmpty)
        state.setCustomBaseURL("https://proxy.example.test/v1", for: "OpenAI")
        state.setCustomBaseURL("https://gateway.example.test/v1", for: OpenAICompatible.name)
        #expect(state.customBaseURLs.isEmpty)
        #expect(state.configuredCustomBaseURL(forVendor: "openai") == nil)
        #expect(state.configuredCustomBaseURL(forVendor: OpenAICompatible.vendor) == nil)
        #expect(state.brainEnvironment["FREEFALL_APP_BASE_URLS"] == nil)
        #expect(state.brainEnvironment["FREEFALL_OPENAI_BASE_URL"] == nil)
        #expect(state.brainBaseURL(vendor: "raixis") == nil)
    }
}
