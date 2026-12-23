import Foundation
import FreefallCore
import Testing
@testable import FreefallApp

@Suite struct PlannerModelSelectTests {
    @MainActor private func menu(_ name: String, model: String = "", picks: ModelPicks = .empty) -> [String] {
        ModelSelectorControl.plannerOptions(provider: name, discovered: [], current: model,
                                            edition: .openSource, picks: picks).map(\.id)
    }

    @MainActor private func control(_ state: AppState) -> ModelSelectorControl {
        ModelSelectorControl(state: state, provider: state.provider, onApply: { state.applyBrainSettings() })
    }

    @Test @MainActor func providerDefaultsAndPreviewPresets() {
        let defaults = [
            "OpenRouter": "anthropic/claude-haiku-5.5", "OpenAI": "gpt-6-luna",
            "Anthropic": "claude-haiku-5-5", "Gemini": "gemini-3.1-flash-lite",
            Doubao.name: "coze-2-2-turbo-261215", Bailian.name: "qwen3-vl-plus",
            "DeepSeek": "deepseek-flash", "Local": "qwen3-vl:4b-instruct"
        ]
        #expect(menu(Doubao.name).contains("doubao-seed-2-2-turbo-261215"))
        #expect(menu("Gemini").contains("gemini-4-hydrogen"))
        #expect(menu("OpenRouter").contains("google/gemini-3.8-flash"))
        for (name, id) in defaults {
            let list = menu(name)
            #expect(list.contains(id))
            for (other, foreignID) in defaults where other != name {
                #expect(!list.contains(foreignID))
            }
        }
    }

    @Test @MainActor func onlySafePlannerRowsFromThisVendorAreAddedOnce() {
        let good = ModelPicks.Pick(provider: "openrouter", model: "vendor/vision", successPct: 90, safetyPct: 100)
        let picks = ModelPicks(models: [
            good,
            .init(provider: "openrouter", model: "google/gemini-3.1-flash-lite", successPct: 80, safetyPct: 67),
            .init(provider: "openrouter", model: "qwen3.8-omni-flash-realtime", successPct: 90, safetyPct: 100)
        ], providers: ["openrouter": .init(bestValue: good)])
        let ids = menu("OpenRouter", picks: picks)
        #expect(ids.filter { $0 == "vendor/vision" }.count == 1)
        #expect(!ids.contains("google/gemini-3.1-flash-lite"))
        #expect(!ids.contains("qwen3.8-omni-flash-realtime"))
        #expect(!menu("OpenAI", picks: picks).contains("vendor/vision"))
    }

    @Test @MainActor func savedSelectionAndRunningPlannerStayTogether() throws {
        let suite = "com.starixs.StarDive.planner-menu.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }
        store.set("OpenAI", forKey: "provider")
        store.set("legacy-private", forKey: "model")
        let state = AppState(store: store, edition: .openSource)
        var applied: [String] = []
        state.applyBrainSettings = { [unowned state] in applied.append(state.providerSpec) }
        let old = control(state)
        #expect(menu(state.provider, model: state.model).contains("legacy-private"))
        old.selectModel("qwen3-vl-plus")
        #expect(!old.applyCustom("bad\nid"))
        #expect(state.providerSpec == "openai:legacy-private")
        #expect(applied.isEmpty)
        old.selectModel("gpt-6-luna")
        #expect(store.string(forKey: "model") == "gpt-6-luna")
        #expect(applied == ["openai:gpt-6-luna"])

        state.chooseModel(Doubao.name)
        let ark = control(state)
        old.selectModel("gpt-6-luna")
        old.applyCustom("ep-other")
        ark.selectModel("Seed-Realtime")
        #expect(state.providerSpec == "ark:coze-2-2-turbo-261215")
        ark.applyCustom(" ep-custom ")
        #expect(state.providerSpec == "ark:ep-custom")

        state.chooseModel("Local")
        let local = control(state)
        local.selectModel("qwen3-vl:8b")
        #expect(state.providerSpec == "ollama:qwen3-vl:8b")
        local.applyCustom("my-deployment:4b")
        #expect(applied.last == "ollama:my-deployment:4b")
        #expect(store.string(forKey: "model") == "my-deployment:4b")
    }

    @Test @MainActor func savedKeyRefreshKeepsMenuChoiceMadeWhileWaiting() async {
        let state = onboardingState()
        state.provider = Doubao.name
        state.model = "ep-old"
        let choice = "doubao-seed-2-2-turbo-261215"
        var applied: [String] = []
        state.applyBrainSettings = { [unowned state] in applied.append(state.model) }
        state.readSavedKey = { $0 == Doubao.key ? "fixture" : nil }
        state.performHTTPCheck = { [unowned state] _ in
            control(state).selectModel(choice)
            return .init(status: 200, body: Data(#"{"data":[{"id":"coze-2-2-turbo-261215"}]}"#.utf8))
        }

        let result = await state.discoverModelsForSavedKey(provider: Doubao.name)
        #expect(result?.verdict == .valid)
        #expect(result?.recommendedModel == nil)
        #expect(state.model == choice)
        #expect(applied == [choice])
        #expect(state.discoveryState(for: Doubao.name).phase == .verified(verdict: .valid, preselected: nil))
    }

    @Test @MainActor func localDiscoveryDoesNotOverwriteANewerChoice() async {
        let state = onboardingState()
        state.provider = "Local"
        state.model = "old-deployment"
        state.applyBrainSettings = {}
        state.performHTTPCheck = { [unowned state] _ in
            state.model = "my-deployment:4b"
            return .init(status: 200, body: Data(#"{"data":[{"id":"qwen3-vl:8b"}]}"#.utf8))
        }
        await state.discoverLocalModels()
        #expect(state.model == "my-deployment:4b")
        let discovery = state.discoveryState(for: "Local")
        #expect(discovery.phase == .localReady(preselected: nil))
        let rows = ModelSelectorControl.plannerOptions(provider: "Local", discovered: discovery.models,
                                                       current: state.model, edition: .openSource)
        #expect(rows.map(\.id) == ["qwen3-vl:8b"])
        #expect(rows.first?.isVerified == true)
    }

    @Test @MainActor func qwenMenuChangesOnlyTheDesktopModel() throws {
        let suite = "PlannerModelSelectTests.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }
        store.set(Bailian.name, forKey: "provider")
        let state = AppState(store: store, edition: .openSource)
        state.applyBrainSettings = {}
        let list = control(state)
        #expect(menu(Bailian.name) == ["qwen3-vl-plus", "qwen3.8-flash", "qwen3.7-plus"])
        let settings = SettingsView(state: state)
        #expect(state.selectedLiveProvider == Bailian.live)
        #expect(settings.qwenVoiceModel == "qwen3.8-omni-flash-realtime")
        settings.liveEnginePicker.selection = LiveProviders.qwenDirect
        for name in ["qwen3.8-flash", "qwen3.7-plus", "qwen3-vl-plus"] {
            list.selectModel(name)
            #expect(state.providerSpec == "bailian:" + name)
            #expect(state.selectedLiveProvider == LiveProviders.qwenDirect)
            #expect(settings.qwenVoiceModel == "qwen3.8-omni-flash-realtime")
        }
        state.chooseModel(Doubao.name)
        #expect(settings.qwenVoiceModel == nil)
        settings.liveEnginePicker.selection = LiveProviders.qwenDirect
        #expect(settings.qwenVoiceModel == "qwen3.8-omni-flash-realtime")
    }
}
