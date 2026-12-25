import Foundation
import FreefallCore
@testable import FreefallClient
import Testing
@testable import FreefallApp

@MainActor
struct SkydiveModeTests {
    @Test(arguments: ["Local", Bailian.name])
    func missingSharedTargetEndsSkydive(provider: String) throws {
        let suite = "SkydiveModeTests.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }
        store.set(provider, forKey: "provider")
        store.set(LiveProviders.qwenDirect, forKey: "liveProvider")
        let state = AppState(store: store, edition: .openSource)
        state.brainIsRunning = { false }
        state.keyIsSaved = { $0 == Bailian.key }
        state.captureMode = .screen
        state.privateApp = ""
        #expect(state.usesSkydive)
        state.live = true
        state.captureMode = .app
        #expect(state.needsTarget)
        #expect(!state.live)
        state.privateApp = "FixtureApp"
        #expect(!state.live)
    }

    @Test(arguments: [true, false])
    func skydiveKeepsTheDoubaoPlannerAndItsVoicePreferences(realtime: Bool) throws {
        let suite = "SkydiveModeTests.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }
        store.set(Doubao.name, forKey: "provider")
        store.set("ep-synthetic", forKey: "model")
        store.set(true, forKey: "doubaoLive")
        store.set(realtime, forKey: "seedRealtime")
        let state = AppState(store: store, edition: .openSource)
        state.brainIsRunning = { false }
        state.keyIsSaved = { $0 == Bailian.key }
        let regular = realtime ? LiveProviders.seedRealtime : "ark:ep-synthetic"
        #expect(state.selectedLiveProvider == regular)
        #expect(state.automaticIslandVoice)
        let settings = SettingsView(state: state)
        settings.liveEnginePicker.selection = LiveProviders.qwenDirect
        #expect(state.selectedLiveProvider == LiveProviders.qwenDirect)
        #expect(!state.automaticIslandVoice)
        #expect(!state.usesDoubaoLive && !state.usesSeedRealtime)
        #expect(!state.live && !state.listening)
        #expect(state.providerSpec == "ark:ep-synthetic")
        #expect(state.brainAccounts == [Doubao.key, Bailian.key])
        #expect(state.brainEnvironment["FREEFALL_BAILIAN_PLATFORM"] == "qianwen")
        let recipients = state.recipients(includeLive: true)
        #expect(recipients.contains("Alibaba Cloud"))
        #expect(!recipients.contains(Disclosure.seedRealtimeRecipient))
        #expect(!state.recipients(includeLive: false).contains("Alibaba Cloud"))
        let saved = AppState(store: store, edition: .openSource)
        saved.brainIsRunning = { false }
        saved.keyIsSaved = { _ in false }
        #expect(saved.selectedLiveProvider == LiveProviders.qwenDirect)
        #expect(!saved.automaticIslandVoice)
        saved.realtimeOnWake = LiveProviders.qwenDirect
        #expect(saved.automaticIslandVoice)
        SettingsView(state: saved).liveEnginePicker.selection = LiveProviders.appDefault
        #expect(saved.model == "ep-synthetic" && saved.provider == Doubao.name)
        #expect(saved.selectedLiveProvider == regular)
        #expect(saved.automaticIslandVoice && saved.doubaoLive)
        #expect(!saved.brainAccounts.contains(Bailian.key))
        #expect(saved.brainEnvironment["FREEFALL_BAILIAN_PLATFORM"] == nil)
    }
}

@MainActor @Test(arguments: [AppEdition.openSource, .official])
func raixisSkydiveFollowsAccountAndRequiresSeparateConsent(edition: AppEdition) throws {
    let suite = "RaixisSkydive.\(UUID().uuidString)"
    let store = try #require(UserDefaults(suiteName: suite))
    defer { store.removePersistentDomain(forName: suite) }
    store.set(RaixisAccount.providerName, forKey: "provider")
    store.set(RaixisAccount.defaultModel, forKey: "model")
    store.set(true, forKey: "seedRealtime")
    store.set(true, forKey: "skydiveForArk")
    store.set(LiveProviders.qwenDirect, forKey: "liveProvider")
    struct EmptyAudioInputs: AudioInputListing {
        func inputDevices() -> [AudioInputDevice] { [] }
        func defaultInputDeviceID() -> UInt32? { nil }
    }
    let state = AppState(store: store, microphones: EmptyAudioInputs(), edition: edition)
    state.brainIsRunning = { false }
    state.keyIsSaved = { _ in Issue.record("Account route read a local key"); return false }
    store.set(edition == .openSource, forKey: RaixisAccount.jevPreference)
    func capabilities() -> [String] {
        var config = SessionConfig()
        state.configureLiveCapabilities(&config)
        return ClientSession(config: config).capabilities
    }
    let legacy = RaixisAccount.Profile(email: "", displayName: "", credits: 2, realtimeAvailable: true)
    state.raixisStatus = .signedIn(legacy)
    #expect(state.selectedLiveProvider == LiveProviders.raixisRealtime)
    #expect(!capabilities().contains("seed.direct"))
    #expect(capabilities().contains("seed.jev") == (edition == .openSource))
    state.consent.accept(state.recipients(includeLive: true) + ["Alibaba Cloud"])
    let data = Data(#"{"ok":true,"authenticated":true,"credits":2,"jev_available":true,"realtime_available":true,"realtime_models":["qwen3.8-omni-flash-realtime"]}"#.utf8)
    var changes = 0
    state.applyBrainSettings = { changes += 1 }
    state.runRaixisCLI = { args, _, done in
        #expect(args == ["whoami", "--json"])
        done(0, data, Data(), false)
        return {}
    }
    state.refreshRaixisAccount()
    #expect(changes == 1)
    #expect(capabilities().contains("seed.direct") && !capabilities().contains("seed.jev"))
    state.refreshRaixisAccount()
    #expect(changes == 1)
    #expect(state.brainEnvironment.isEmpty)
    SettingsView(state: state).liveEnginePicker.selection = LiveProviders.appDefault
    #expect(state.selectedLiveProvider == "raixis-realtime:qwen3.8-omni-flash-realtime")
    #expect(state.usesSkydive && state.automaticIslandVoice)
    #expect(!state.usesSeedRealtime && !state.usesJev)
    #expect(!state.canChooseSkydive && !state.localSkydive && !state.canAccessSkydiveReplay)
    #expect(state.keyAccountsForBrain.isEmpty)
    #expect(!state.consent.covers(state.recipients(includeLive: true)))
    state.raixisStatus = .signedOut
    #expect(!state.usesSkydive && state.selectedLiveProvider == state.providerSpec)
    #expect(!capabilities().contains("seed.direct"))
}
