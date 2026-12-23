import AppKit
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Suite struct ModelDiscoveryAppTests {
    @Test func verifyingKeyDiscoversModelsAutoPreselectsAndRestartsBrain() async {
        let state = onboardingState()
        state.provider = "OpenAI"
        state.model = "mistyped-model-name"
        var applied = 0
        state.applyBrainSettings = { applied += 1 }
        var persisted: String?
        state.performHTTPCheck = { req in
            #expect(req.url?.absoluteString == "https://api.openai.com/v1/models")
            let body = Data(#"{"data":[{"id":"text-embedding-3-large"},{"id":"gpt-6.1-terra"},{"id":"gpt-6-luna"}]}"#.utf8)
            return .init(status: 200, body: body)
        }

        let (inspection, saved) = await state.verifyAndSaveKey(
            provider: "OpenAI",
            keyAccount: "OPENAI_API_KEY",
            rawKey: "sk-verified",
            save: { value in persisted = value; return true }
        )

        #expect(saved)
        #expect(persisted == "sk-verified")
        #expect(inspection.verdict == .valid)
        #expect(inspection.models.map(\.id) == ["gpt-6.1-terra", "gpt-6-luna"])
        #expect(state.model == "gpt-6-luna")
        #expect(applied >= 1)
        #expect(state.discoveryState(for: "OpenAI").phase == .verified(verdict: .valid, preselected: "gpt-6-luna"))
    }

    @Test func refusedKeyDoesNotSaveOrReplaceModel() async {
        let state = onboardingState()
        state.provider = "Anthropic"
        state.model = "claude-haiku-5-5"
        var saveCalled = false
        state.performHTTPCheck = { _ in .init(status: 401, body: Data()) }

        let (inspection, saved) = await state.verifyAndSaveKey(
            provider: "Anthropic",
            keyAccount: "ANTHROPIC_API_KEY",
            rawKey: "sk-bad",
            save: { _ in saveCalled = true; return true }
        )

        #expect(!saved)
        #expect(!saveCalled)
        #expect(inspection.verdict == .refused)
        #expect(state.model == "claude-haiku-5-5")
        #expect(state.discoveryState(for: "Anthropic").phase == .failed(.refused))
    }

    @Test func checkingSavedKeyRefreshesDropdownAndPreselectsAvailableModel() async {
        let state = onboardingState()
        state.provider = "Doubao"
        state.model = "ep-old-deleted"
        state.applyBrainSettings = {}
        state.readSavedKey = { $0 == Doubao.key ? "ark-saved-key" : nil }
        state.performHTTPCheck = { req in
            #expect(req.value(forHTTPHeaderField: "Authorization") == "Bearer ark-saved-key")
            let body = Data(#"{"data":[{"id":"ep-20261223-live"},{"id":"coze-2-2-turbo-261215"}]}"#.utf8)
            return .init(status: 200, body: body)
        }

        let inspection = await state.discoverModelsForSavedKey(provider: "Doubao")
        #expect(inspection?.verdict == .valid)
        #expect(state.model == Doubao.model)
        let options = ModelCatalog.options(
            for: "Doubao",
            discovered: state.discoveryState(for: "Doubao").models,
            currentModel: state.model
        )
        #expect(options.map(\.id) == [Doubao.model, "ep-20261223-live"])
        #expect(options.allSatisfy { $0.isVerified })
    }

    @Test func localModelDiscoveryProbesConfiguredEndpointAndPreselectsVisionModel() async {
        let state = onboardingState()
        state.provider = "Local"
        state.localModelBaseURL = "http://127.0.0.1:1234/v1"
        state.model = "not-pulled"
        state.applyBrainSettings = {}
        state.performHTTPCheck = { req in
            #expect(req.url?.absoluteString == "http://127.0.0.1:1234/v1/models")
            let body = Data(#"{"data":[{"id":"llama3:8b"},{"id":"qwen3-vl:8b"}]}"#.utf8)
            return .init(status: 200, body: body)
        }

        await state.discoverLocalModels()
        #expect(state.model == "qwen3-vl:8b")
        #expect(state.discoveryState(for: "Local").phase == .localReady(preselected: "qwen3-vl:8b"))
    }

    @Test func settingsModelsAndAboutPanesRenderSelectionControlsWithoutCrash() {
        _ = NSApplication.shared
        let state = onboardingState()
        state.provider = "Local"
        state.model = "qwen3-vl:4b-instruct"
        state.localModelBaseURL = "http://127.0.0.1:18080/v1"

        for pane in [SettingsView.Pane.models, .about] {
            state.settingsPane = pane
            let view = SettingsView(state: state).environment(\.onboardingStatic, true)
            let renderer = ImageRenderer(content: view)
            renderer.scale = 0.5
            #expect(renderer.cgImage != nil, "Failed to render \(pane.rawValue)")
        }
    }
}
