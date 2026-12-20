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
}
