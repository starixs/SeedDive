import AppKit
import FreefallClient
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

    @Test func keyStatusDistinguishesSavedFromVerified() async {
        let state = onboardingState()
        state.provider = Doubao.name
        state.model = "ep-manual"
        state.setCustomBaseURL("https://proxy.invalid/v1", for: Doubao.name)
        let unchecked = tr("已保存，未验证", "Saved, not verified")
        let limited = tr("调用受限或额度不足", "Rate or quota limited")
        let refused = tr("密钥被拒绝", "Key refused")
        let cases: [(Int?, KeyCheck.Verdict, String)] = [
            (404, .notVerified, unchecked), (500, .notVerified, unchecked), (nil, .notVerified, unchecked),
            (402, .limited, limited), (429, .limited, limited),
            (401, .refused, refused), (403, .refused, refused),
            (200, .valid, tr("密钥已验证", "Key verified"))
        ]
        for (code, expected, label) in cases {
            var saves = 0
            state.performHTTPCheck = { _ in .init(status: code) }
            let (inspection, saved) = await state.verifyAndSaveKey(
                provider: Doubao.name, keyAccount: Doubao.key, rawKey: "fixture",
                save: { _ in saves += 1; return true }
            )
            let tag = state.discoveryState(for: Doubao.name).savedKeyTag
            #expect(inspection.verdict == expected)
            #expect(saved == expected.saves)
            #expect(saves == (expected.saves ? 1 : 0))
            #expect(state.model == "ep-manual")
            #expect(state.discoveryState(for: Doubao.name).phase != .verified(verdict: .notVerified, preselected: nil))
            #expect(tag.text == label)
            #expect(tag.symbol == (expected == .valid ? "checkmark.circle.fill" : "exclamationmark.triangle.fill"))
        }
    }

    @Test func savingWithoutCheckingReplacesTheFailedCheck() {
        let state = onboardingState()
        state.modelDiscovery[Doubao.name] = ModelDiscoveryState(phase: .failed(.unreachable))
        #expect(state.discoveryState(for: Doubao.name).savedKeyTag.text == tr("验证未通过", "Check failed"))
        state.savedKeyWithoutChecking(for: Doubao.name)
        let tag = state.discoveryState(for: Doubao.name).savedKeyTag
        #expect(tag.text == tr("已保存，未验证", "Saved, not verified"))
        #expect(tag.symbol == "exclamationmark.triangle.fill")
    }

    @Test func changingTheEndpointClearsOnlyThatCatalogAndKeepsTheModel() {
        let state = onboardingState()
        state.provider = Doubao.name
        state.model = "ep-manual"
        let address = "https://a.invalid/v1"
        state.setCustomBaseURL(address, for: Doubao.name)
        let revision = state.modelEndpointRevision[Doubao.name]
        let catalog = ModelDiscoveryState(phase: .verified(verdict: .valid, preselected: nil),
                                          models: [DiscoveredModel(id: "ep-old")])
        state.modelDiscovery[Doubao.name] = catalog
        state.modelDiscovery["OpenAI"] = catalog
        state.setCustomBaseURL(" \(address) ", for: Doubao.name)
        #expect(state.modelEndpointRevision[Doubao.name] == revision)
        #expect(state.discoveryState(for: Doubao.name) == catalog)
        state.setCustomBaseURL("", for: Doubao.name)
        #expect(state.modelEndpointRevision[Doubao.name] != revision)
        #expect(state.discoveryState(for: Doubao.name) == ModelDiscoveryState())
        #expect(state.discoveryState(for: "OpenAI") == catalog)
        #expect(state.model == "ep-manual")
    }

    @Test func oldEndpointCannotSaveOrSelectAfterSwitchingBack() async {
        let state = onboardingState()
        state.provider = Doubao.name
        state.model = "ep-manual"
        state.setCustomBaseURL("https://a.invalid/v1", for: Doubao.name)
        let revision = state.modelEndpointRevision[Doubao.name]
        var saves = 0
        var applied = 0
        state.applyBrainSettings = { applied += 1 }
        state.performHTTPCheck = { [unowned state] _ in
            await MainActor.run {
                state.setCustomBaseURL("https://b.invalid/v1", for: Doubao.name)
                state.setCustomBaseURL("https://a.invalid/v1", for: Doubao.name)
            }
            return .init(status: 200, body: Data(#"{"data":[{"id":"ep-old"}]}"#.utf8))
        }
        let (_, saved) = await state.verifyAndSaveKey(
            provider: Doubao.name, keyAccount: Doubao.key, rawKey: "fixture",
            save: { _ in saves += 1; return true }
        )
        #expect(!saved && saves == 0 && applied == 0)
        #expect(state.modelEndpointRevision[Doubao.name] != revision)
        #expect(state.discoveryState(for: Doubao.name) == ModelDiscoveryState())
        #expect(state.model == "ep-manual")
    }

    @Test func queuedAndInFlightRefreshesStayWithTheirEndpoint() async {
        for provider in [Doubao.name, OpenAICompatible.name, "Local"] {
            let state = onboardingState()
            state.provider = provider
            state.model = "ep-manual"
            state.setCustomBaseURL("https://a.invalid/v1", for: provider)
            var sent = 0
            state.readSavedKey = { _ in "fixture" }
            state.applyBrainSettings = { Issue.record("Applied an old model") }
            state.performHTTPCheck = { [unowned state] _ in
                sent += 1
                await MainActor.run { state.setCustomBaseURL("https://c.invalid/v1", for: provider) }
                return .init(status: 200, body: Data(#"{"data":[{"id":"ep-old"}]}"#.utf8))
            }
            let queued = state.refreshModels(for: provider)
            state.setCustomBaseURL("https://b.invalid/v1", for: provider)
            await queued.value
            #expect(sent == 0)
            await state.refreshModels(for: provider).value
            #expect(sent == 1)
            #expect(state.discoveryState(for: provider) == ModelDiscoveryState())
            #expect(state.model == "ep-manual")
        }
    }

    @Test func addressChangeDuringKeyCheckSkipsTheSeparateCatalogRequest() async {
        let state = onboardingState()
        state.provider = "OpenRouter"
        state.setCustomBaseURL("https://a.invalid/v1", for: "OpenRouter")
        var paths: [String] = []
        state.readSavedKey = { _ in "fixture" }
        state.performHTTPCheck = { [unowned state] request in
            paths.append(request.url?.path ?? "")
            await MainActor.run { state.setCustomBaseURL("https://b.invalid/v1", for: "OpenRouter") }
            return .init(status: 200)
        }
        let result = await state.discoverModelsForSavedKey(provider: "OpenRouter")
        #expect(result == nil)
        #expect(paths == ["/v1/key"])
        #expect(state.discoveryState(for: "OpenRouter") == ModelDiscoveryState())
    }

    @Test func removingTheOptionalKeyDiscardsItsPendingModelList() async {
        let state = onboardingState()
        let name = OpenAICompatible.name
        state.provider = name
        state.model = "my-current-model"
        state.setCustomBaseURL("https://service.invalid/v1", for: name)
        state.readSavedKey = { _ in "fixture" }
        state.brainIsRunning = { false }
        var applied = 0
        state.applyBrainSettings = { applied += 1 }
        var calls = 0
        state.performHTTPCheck = { [unowned state] _ in
            calls += 1
            await MainActor.run { state.keyRemoved(account: OpenAICompatible.key) }
            return .init(status: 200, body: Data(#"{"data":[{"id":"qwen3-vl:8b"}]}"#.utf8))
        }
        await state.discoverCompatibleModels()
        #expect(calls == 1)
        #expect(applied == 0)
        #expect(state.model == "my-current-model")
        #expect(state.discoveryState(for: name) == ModelDiscoveryState())
    }

    @Test func failedReplacementKeepsTheSavedKeyStatusAndModels() async {
        let state = onboardingState()
        state.provider = Doubao.name
        state.model = "ep-current"
        let models = [DiscoveredModel(id: state.model)]
        let verified = ModelDiscoveryState(phase: .verified(verdict: .valid, preselected: nil), models: models)
        let unchecked = ModelDiscoveryState(phase: .savedUnchecked)
        let checking = ModelDiscoveryState(phase: .checking, models: models)
        let outcomes: [(Int?, KeyCheck.Verdict)] = [(403, .refused), (nil, .unreachable), (200, .valid)]
        for prior in [verified, unchecked, checking] {
            for (status, verdict) in outcomes {
                state.modelDiscovery[Doubao.name] = prior
                state.performHTTPCheck = { _ in .init(status: status) }
                var draft = KeychainDraft()
                draft.beginReplacement()
                draft.value = "replacement"
                let (inspection, saved) = await state.verifyAndSaveKey(
                    provider: Doubao.name, keyAccount: Doubao.key, rawKey: draft.value,
                    replacing: draft.replacing, save: { _ in draft.save(using: { _ in false }) }
                )
                #expect(!saved && inspection.verdict == verdict)
                #expect(draft.replacing && draft.value == "replacement")
                #expect(draft.saveFailed == (verdict == .valid))
                let expected = prior.isChecking ? ModelDiscoveryState(models: prior.models) : prior
                #expect(state.discoveryState(for: Doubao.name) == expected)
            }
        }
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

    @Test func compatibleModelDiscoveryWorksWithoutAndWithKey() async {
        let state = onboardingState()
        state.provider = OpenAICompatible.name
        state.model = ""
        state.setCustomBaseURL("http://127.0.0.1:8000/v1", for: OpenAICompatible.name)
        state.applyBrainSettings = {}
        state.readSavedKey = { _ in nil }
        state.performHTTPCheck = { req in
            #expect(req.url?.absoluteString == "http://127.0.0.1:8000/v1/models")
            #expect(req.value(forHTTPHeaderField: "Authorization") == nil)
            let body = Data(#"{"data":[{"id":"llama3:8b"},{"id":"qwen3-vl:8b"}]}"#.utf8)
            return .init(status: 200, body: body)
        }

        await state.discoverCompatibleModels()
        #expect(state.model == "qwen3-vl:8b")
        #expect(state.discoveryState(for: OpenAICompatible.name).phase == .verified(verdict: .valid, preselected: "qwen3-vl:8b"))

        // With a saved key on a remote HTTPS endpoint, Authorization header is sent.
        state.setCustomBaseURL("https://proxy.example.test/v1", for: OpenAICompatible.name)
        state.model = ""
        state.readSavedKey = { $0 == OpenAICompatible.key ? "sk-compat-sample" : nil }
        state.performHTTPCheck = { req in
            #expect(req.url?.absoluteString == "https://proxy.example.test/v1/models")
            #expect(req.value(forHTTPHeaderField: "Authorization") == "Bearer sk-compat-sample")
            let body = Data(#"{"data":[{"id":"gpt-4o-mini"}]}"#.utf8)
            return .init(status: 200, body: body)
        }

        await state.discoverCompatibleModels()
        #expect(state.model == "gpt-4o-mini")
        #expect(state.discoveryState(for: OpenAICompatible.name).phase == .verified(verdict: .valid, preselected: "gpt-4o-mini"))
    }

    @Test func verifyingCloudKeyUsesConfiguredCustomBaseURL() async {
        let state = onboardingState()
        state.provider = "OpenAI"
        state.model = "gpt-6-luna"
        state.applyBrainSettings = {}
        state.setCustomBaseURL("https://proxy.example.com/v1", for: "OpenAI")
        var checkedURL: String?
        state.performHTTPCheck = { req in
            checkedURL = req.url?.absoluteString
            let body = Data(#"{"data":[{"id":"gpt-6-luna"}]}"#.utf8)
            return .init(status: 200, body: body)
        }

        let (inspection, saved) = await state.verifyAndSaveKey(
            provider: "OpenAI",
            keyAccount: "OPENAI_API_KEY",
            rawKey: "sk-custom-gw",
            save: { _ in true }
        )

        #expect(saved)
        #expect(inspection.verdict == .valid)
        #expect(checkedURL == "https://proxy.example.com/v1/models")
    }

    @Test func onboardingModelReadyValidatesOpenAICompatibleAndCustomBaseURL() {
        let state = onboardingState()
        state.provider = OpenAICompatible.name
        state.model = ""
        state.setCustomBaseURL("", for: OpenAICompatible.name)
        #expect(!OnboardingView(state: state).modelReady, "requires base URL and model ID")

        state.setCustomBaseURL("http://127.0.0.1:8000/v1", for: OpenAICompatible.name)
        #expect(!OnboardingView(state: state).modelReady, "still requires model ID")

        state.model = "qwen3-vl:8b"
        #expect(OnboardingView(state: state).modelReady, "ready without API key once base URL and model ID are set")

        // Invalid remote cleartext base URL blocks onboarding continuation.
        state.setCustomBaseURL("http://remote.example.test/v1", for: OpenAICompatible.name)
        #expect(!OnboardingView(state: state).modelReady)

        // Built-in cloud provider also rejects an invalid custom base URL.
        state.provider = "OpenAI"
        state.model = "gpt-6-luna"
        state.keyIsSaved = { $0 == "OPENAI_API_KEY" }
        state.setCustomBaseURL("http://remote.example.test/v1", for: "OpenAI")
        #expect(!OnboardingView(state: state).modelReady)
        state.setCustomBaseURL("https://proxy.example.test/v1", for: "OpenAI")
        #expect(OnboardingView(state: state).modelReady)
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

        // Also render OpenAI Compatible and built-in cloud provider with custom Base URL.
        state.settingsPane = .models
        for (providerName, modelID, url) in [
            (OpenAICompatible.name, "qwen3-vl:8b", "https://gateway.example.test/v1"),
            ("OpenAI", "gpt-6-luna", "https://proxy.example.test/v1"),
        ] {
            state.provider = providerName
            state.model = modelID
            state.setCustomBaseURL(url, for: providerName)
            let settingsRenderer = ImageRenderer(content: SettingsView(state: state).environment(\.onboardingStatic, true))
            settingsRenderer.scale = 0.5
            #expect(settingsRenderer.cgImage != nil, "Failed to render Settings for \(providerName)")
            let onboardingRenderer = ImageRenderer(
                content: OnboardingView(state: state, manualOpen: true).environment(\.onboardingStatic, true)
            )
            onboardingRenderer.scale = 0.5
            #expect(onboardingRenderer.cgImage != nil, "Failed to render Onboarding for \(providerName)")
        }
    }
}
