import Foundation
import Testing
@testable import FreefallApp
import FreefallCore

@MainActor
struct QwenDirectEntryTests {
    @Test(arguments: ["Local", Bailian.name])
    func savedSelection(provider: String) {
        let suite = "QwenDirectEntryTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }
        store.set(provider, forKey: "provider")
        let initial = AppState(store: store, edition: .openSource)
        let expectedInitial = provider == Bailian.name ? LiveProviders.qwenDirect : LiveProviders.appDefault
        #expect(initial.selectedLiveProvider == expectedInitial)
        #expect(initial.usesSkydive == (provider == Bailian.name))
        initial.liveProvider = LiveProviders.qwenDirect
        initial.realtimeOnWake = initial.liveProvider

        let state = AppState(store: store, edition: .openSource)
        #expect(state.selectedLiveProvider == LiveProviders.qwenDirect)
        #expect(state.automaticIslandVoice)
        let saved = [Bailian.key: "synthetic", "GEMINI_API_KEY": "unused"]
        let keys = saved.filter { state.brainAccounts.contains($0.key) }
        let env = BrainLaunch.childEnvironment(base: [Bailian.key: "inherited"], keys: keys,
                                                providerSpec: state.providerSpec, extraEnv: state.brainEnvironment)
        #expect(env["DASHSCOPE_API_KEY"] == "synthetic")
        #expect(env["FREEFALL_BAILIAN_PLATFORM"] == "qianwen")
        #expect(env["GEMINI_API_KEY"] == nil)
        let recipients = Disclosure.recipients(provider: provider, liveProvider: state.selectedLiveProvider,
                                                 openAIKey: false)
        #expect(recipients == ["Alibaba Cloud"])
        #expect(Disclosure.company(vendor: "qwen-direct") == "Alibaba Cloud")

        let official = AppState(store: store, edition: .official)
        #expect(official.selectedLiveProvider.hasPrefix("raixis:"))
        #expect(official.brainAccounts.isEmpty)
    }

    @Test func switchingEnginesPreservesWakeChoice() {
        let suite = "QwenDirectEntryTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }
        store.set("Local", forKey: "provider")
        let state = AppState(store: store, edition: .openSource)
        let settings = SettingsView(state: state)
        state.realtimeOnWake = nil
        settings.liveEnginePicker.selection = LiveProviders.qwenDirect
        #expect(state.realtimeOnWake == nil)
        let qwen = AppState.recipientLabel("Alibaba Cloud")
        #expect(settings.liveStreamNote.contains(qwen))
        #expect(!settings.liveStreamNote.contains(LiveProviders.qwenDirect))
        state.realtimeOnWake = state.selectedLiveProvider
        settings.liveEnginePicker.selection = LiveProviders.appDefault
        let restored = AppState(store: store, edition: .openSource)
        #expect(restored.selectedLiveProvider == LiveProviders.appDefault)
        #expect(restored.automaticIslandVoice)
        #expect(settings.liveStreamNote.contains("Google"))
        #expect(state.brainEnvironment["FREEFALL_BAILIAN_PLATFORM"] == nil)
        #expect(settings.liveEnginePicker.options.first?.title == tr("标准", "Standard"))
        #expect(settings.liveEnginePicker.options.last?.title == tr("多步任务", "Multi-step tasks"))
        settings.liveEnginePicker.selection = LiveProviders.qwenDirect
        #expect(state.automaticIslandVoice)
    }

    @Test func typedCommandRoutesToQwenLiveOnlyWhenEligible() throws {
        let suite = "QwenDirectEntryTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let official = AppState(store: store, edition: .official)
        official.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "t@example.com", displayName: "Test", credits: 100,
            realtimeAvailable: true, skydiveAvailable: true
        ))
        #expect(official.textLiveProvider == LiveProviders.raixisSkydive)

        let open = AppState(store: store, edition: .openSource)
        open.provider = "Local"
        open.liveProvider = LiveProviders.qwenDirect
        open.realtimeOnWake = nil
        #expect(open.textLiveProvider == LiveProviders.qwenDirect)
        #expect(!open.automaticIslandVoice)
        // Typing in Qwen Multi-step mode with wake-on-invoke off still surfaces Alibaba Cloud in disclosure.
        open.needsDisclosure = true
        #expect(open.shownRecipients.contains("Alibaba Cloud"))
        open.needsDisclosure = false

        open.provider = Bailian.name
        open.liveProvider = LiveProviders.appDefault
        #expect(open.usesSkydive)
        #expect(!open.usesPushToTalkShortcut)
        #expect(open.selectedLiveProvider == LiveProviders.qwenDirect)
        #expect(open.textLiveProvider == LiveProviders.qwenDirect)

        // Turning on local transcription restores push-to-talk and refreshes global shortcuts immediately.
        var shortcutRefreshes = 0
        open.shortcutsChanged = { shortcutRefreshes += 1 }
        open.voiceLocal = true
        #expect(!open.usesSkydive)
        #expect(open.usesPushToTalkShortcut)
        #expect(shortcutRefreshes == 1)
        open.voiceLocal = false
        #expect(shortcutRefreshes == 2)
        open.speechModel = "sensevoice:small"
        #expect(!open.usesSkydive && open.usesPushToTalkShortcut)
        #expect(shortcutRefreshes == 3)
        open.speechModel = ""
        #expect(shortcutRefreshes == 4)
        open.brainReportsVoiceLocal = true
        #expect(!open.usesSkydive && open.usesPushToTalkShortcut)
        #expect(shortcutRefreshes == 5)
        open.brainReportsVoiceLocal = nil
        #expect(shortcutRefreshes == 6)
        open.shortcutsChanged = nil

        open.provider = "Local"
        open.liveProvider = LiveProviders.appDefault
        #expect(open.textLiveProvider == nil)

        open.liveProvider = LiveProviders.qwenDirect
        open.firstLook = true
        #expect(open.textLiveProvider == nil)
        open.firstLook = false

        var payload = InputTextAppend(text: "点击按钮", liveProvider: LiveProviders.raixisSkydive)
        let data = try JSONEncoder().encode(payload)
        let decoded = try JSONDecoder().decode(InputTextAppend.self, from: data)
        #expect(decoded.live_provider == LiveProviders.raixisSkydive)
        payload = InputTextAppend(text: "重放", replay: true, liveProvider: LiveProviders.raixisSkydive)
        #expect(payload.live_provider == nil)
    }
}
