import AppKit
import Foundation
@testable import FreefallClient
@testable import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
private func raixisTestState(suite: String = "com.starixs.StarDive.raixis-app-tests") -> (AppState, UserDefaults) {
    KeychainStore.service = suite
    AppState.keyPresence.clear()
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    let state = AppState(store: store)
    state.keyIsSaved = { _ in false }
    state.applyBrainSettings = {}
    return (state, store)
}

@MainActor
@Test func raixisSignInSelectsProviderEnablesDoubaoLiveAndRestartsBrain() {
    let (state, store) = raixisTestState(suite: "com.starixs.StarDive.raixis-signin")
    defer { store.removePersistentDomain(forName: "com.starixs.StarDive.raixis-signin") }
    var applied = 0
    state.applyBrainSettings = { applied += 1 }
    var capturedArgs: [String] = []
    var finish: ((Int32?, Data, Data, Bool) -> Void)?
    state.runRaixisCLI = { args, _, done in
        capturedArgs = args
        finish = done
        return {}
    }

    state.signInRaixis()
    #expect(state.raixisStatus == .signingIn)
    #expect(capturedArgs == ["login", "--json"])

    let payload = """
    {"ok": true, "authenticated": true, "email": "dev@example.com", "display_name": "Dev", "credits": 88, "credit_debt": 0, "recharge_url": "https://www.raixis.com/recharge?tab=credits&from=stardive"}
    """
    finish?(0, Data(payload.utf8), Data(), false)

    #expect(state.raixisStatus.isSignedIn)
    #expect(state.provider == RaixisAccount.providerName)
    #expect(state.model == RaixisAccount.defaultModel)
    #expect(state.providerSpec == "raixis:doubao-seed-2-2-turbo")
    #expect(state.usesRaixis && state.usesSeedModel && state.singlePlatform)
    #expect(state.doubaoLive && state.usesDoubaoLive && state.automaticIslandVoice)
    #expect(state.selectedLiveProvider == "raixis:doubao-seed-2-2-turbo")
    #expect(state.keyAccountsForBrain == [])
    #expect(state.brainBaseURL(vendor: "raixis") == nil)
    #expect(state.recipients(includeLive: true) == ["Raixis (Doubao Seed)"])
    #expect(AppState.recipientLabel("Raixis (Doubao Seed)") == (SeedLanguage.chinese ? "星图锐识（豆包 Seed）" : "Raixis (Doubao Seed)"))
    #expect(applied == 1)
}

@MainActor
@Test func raixisCancelIgnoresLateCLICallbackAndDoesNotDisruptRefreshWhenIdle() {
    let (state, store) = raixisTestState(suite: "com.starixs.StarDive.raixis-cancel")
    defer { store.removePersistentDomain(forName: "com.starixs.StarDive.raixis-cancel") }
    var cancelled = false
    var finish: ((Int32?, Data, Data, Bool) -> Void)?
    state.runRaixisCLI = { _, _, done in
        finish = done
        return { cancelled = true }
    }

    state.signInRaixis()
    #expect(state.raixisStatus == .signingIn)
    state.cancelRaixisSignIn()
    #expect(cancelled)
    #expect(state.raixisStatus == .signedOut)

    // Late callback from cancelled subprocess must be ignored.
    finish?(3, Data(#"{"ok": false, "authenticated": false, "error": "canceled"}"#.utf8), Data(), false)
    #expect(state.raixisStatus == .signedOut)

    // Calling cancelRaixisSignIn when idle must NOT invalidate an in-flight refresh.
    var refreshDone: ((Int32?, Data, Data, Bool) -> Void)?
    state.runRaixisCLI = { _, _, done in
        refreshDone = done
        return {}
    }
    state.refreshRaixisAccount(showError: false)
    state.cancelRaixisSignIn()
    refreshDone?(0, Data(#"{"ok": true, "authenticated": true, "email": "alice@example.com", "display_name": "Alice", "credits": 15}"#.utf8), Data(), false)
    #expect(state.raixisStatus.isSignedIn)
}

@MainActor
@Test func raixisRefreshAndSignOutBehavior() {
    let (state, store) = raixisTestState(suite: "com.starixs.StarDive.raixis-signout")
    defer { store.removePersistentDomain(forName: "com.starixs.StarDive.raixis-signout") }

    // Background refresh with "not signed in" settles quietly to .signedOut
    state.runRaixisCLI = { args, _, done in
        #expect(args == ["whoami", "--json"])
        done(3, Data(#"{"ok": false, "authenticated": false, "error": "not signed in to Raixis; run `stardive login`"}"#.utf8), Data(), false)
        return {}
    }
    state.refreshRaixisAccount(showError: false)
    #expect(state.raixisStatus == .signedOut)

    // Explicit refresh with network error surfaces .failed
    state.runRaixisCLI = { _, _, done in
        done(3, Data(#"{"ok": false, "authenticated": false, "error": "account lookup failed: network offline"}"#.utf8), Data(), false)
        return {}
    }
    state.refreshRaixisAccount(showError: true)
    #expect(state.raixisStatus == .failed("account lookup failed: network offline"))

    // Sign out failure / timeout must NOT falsely claim signedOut, and duplicate clicks while signing out are ignored.
    state.provider = RaixisAccount.providerName
    state.model = RaixisAccount.defaultModel
    state.raixisStatus = .signedIn(.init(email: "alice@example.com", displayName: "A", credits: 10))
    var logoutCalls = 0
    var logoutTimeout: TimeInterval = 0
    var logoutFinish: ((Int32?, Data, Data, Bool) -> Void)?
    state.runRaixisCLI = { args, timeout, done in
        #expect(args == ["logout", "--json"])
        logoutCalls += 1
        logoutTimeout = timeout
        logoutFinish = done
        return {}
    }
    state.signOutRaixis()
    state.signOutRaixis()  // duplicate click ignored while signing out
    #expect(state.raixisSigningOut)
    #expect(logoutCalls == 1)
    #expect(logoutTimeout >= 35)

    logoutFinish?(nil, Data(), Data(), true)  // timed out
    #expect(!state.raixisSigningOut)
    if case .failed = state.raixisStatus {
        // expected
    } else {
        Issue.record("expected .failed on timed-out logout, got \(state.raixisStatus)")
    }

    // Successful synchronous sign-out clears reconnect state & dismisses the island even with session == nil,
    // stops brain, and does NOT leave stale cancel closures blocking a follow-up refresh.
    state.raixisStatus = .signedIn(.init(email: "alice@example.com", displayName: "A", credits: 10))
    state.session = nil
    state.status = .unreachable("dropped")
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    var scheduledWork: DispatchWorkItem?
    state.scheduleReconnect = { _, work in scheduledWork = work }
    state.recover(after: "dropped")
    #expect(state.reconnectAttempt == 1)
    #expect(scheduledWork != nil)
    var islandDismissed = false
    state.dismissIsland = { islandDismissed = true }
    var stoppedBrain = false
    state.brainIsRunning = { true }
    state.stopOwnBrain = { stoppedBrain = true }
    state.runRaixisCLI = { args, _, done in
        #expect(args == ["logout", "--json"])
        done(0, Data(#"{"ok": true, "authenticated": false, "logged_out": true}"#.utf8), Data(), false)
        return {}
    }
    state.signOutRaixis()
    #expect(!state.raixisSigningOut)
    #expect(state.raixisStatus == .signedOut)
    #expect(state.status == .off)
    #expect(state.reconnectAttempt == 0)
    #expect(scheduledWork?.isCancelled == true)
    #expect(islandDismissed)
    #expect(stoppedBrain)

    // Follow-up refresh after synchronous sign-out must still execute `whoami --json`.
    var whoamiCalled = false
    state.runRaixisCLI = { args, _, done in
        #expect(args == ["whoami", "--json"])
        whoamiCalled = true
        done(3, Data(#"{"ok": false, "authenticated": false, "error": "not signed in"}"#.utf8), Data(), false)
        return {}
    }
    state.refreshRaixisAccount(showError: false)
    #expect(whoamiCalled)
}

@MainActor
@Test func raixisLiveStateRecognizesRaixisProviderSpecAndRefusalUsesPlainCopy() throws {
    let (state, store) = raixisTestState(suite: "com.starixs.StarDive.raixis-live")
    defer { store.removePersistentDomain(forName: "com.starixs.StarDive.raixis-live") }
    state.provider = RaixisAccount.providerName
    state.model = RaixisAccount.defaultModel
    state.doubaoLive = true
    let session = ClientSession(config: SessionConfig(), overlay: state.overlay)
    state.session = session
    state.wire(session)
    state.live = true

    session.handle(Envelope(type: EventType.liveState, ts: 1, data: [
        "on": true, "provider": .string("raixis:doubao-seed-2-2-turbo")
    ]))
    #expect(state.liveReady)
    #expect(state.liveDetail == tr("锐识 Dive 正在按句听写", "Raixis Dive: speak, then pause"))

    let refusal = "Local speech is on. Doubao Live would send a voice clip to Raixis after you pause."
    session.handle(Envelope(type: EventType.liveState, ts: 2, data: [
        "on": false, "provider": .string("raixis:doubao-seed-2-2-turbo"), "error": .string(refusal)
    ]))
    #expect(!state.live)
    #expect(state.overlay.model.state == .error && state.overlay.model.labelText == "Doubao Live is off")
    #expect(state.answer == refusal && state.answerIsProblem)

    // Planner mismatch refusal under Raixis must not expose internal config.toml / FREEFALL_PROVIDER / Ark jargon.
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    session.events.connected(SessionCreated(session: "test", provider: "raixis:ep-custom", decider: "local",
                                             stt: "off", voice_local: false))
    let plannerRefusal = try #require(state.doubaoLiveRefusal)
    #expect(!plannerRefusal.full.contains("config.toml"))
    #expect(!plannerRefusal.full.contains("FREEFALL_PROVIDER"))
    #expect(!plannerRefusal.full.contains("Ark"))
    #expect(!plannerRefusal.full.contains("方舟"))
}

@MainActor
@Test func raixisIslandGuidesUnsignedInUserToSignInInsteadOfStartingMicOrTyping() {
    _ = NSApplication.shared
    let (state, store) = raixisTestState(suite: "com.starixs.StarDive.raixis-island")
    defer { store.removePersistentDomain(forName: "com.starixs.StarDive.raixis-island") }
    state.provider = RaixisAccount.providerName
    state.model = RaixisAccount.defaultModel
    state.onboarded = true
    state.raixisStatus = .signedOut
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))

    let island = IslandSession(state: state)
    #expect(state.needsRaixisSignIn)
    #expect(!state.canInvokeLive)

    island.send(.invoke)
    #expect(island.phase == .problem)
    #expect(!state.live && !state.listening)
    #expect(island.content == .text(tr("请先登录锐识账号后再使用豆包 Seed。", "Sign in with your Raixis account to use Doubao Seed.")))

    // Rendering the signed-out, signing-in, and failed island views must succeed cleanly.
    for status in [RaixisAccount.Status.signedOut, .signingIn, .failed("sign-in error")] {
        state.raixisStatus = status
        island.refresh()
        #expect(island.phase == .problem)
        let r = ImageRenderer(content: AgentIsland(session: island).environment(\.onboardingStatic, true))
        r.scale = 0.5
        #expect(r.cgImage != nil, "island failed to render for \(status)")
    }

    // Once signed in, the island transitions out of sign-in problem state cleanly.
    state.raixisStatus = .signedIn(.init(email: "alice@example.com", displayName: "Alice", credits: 42))
    #expect(!state.needsRaixisSignIn)
    island.refresh()
    #expect(island.phase == .ready)
}

@MainActor
@Test func raixisCardRendersAllStatesWithAccessibleControls() {
    _ = NSApplication.shared
    let (state, store) = raixisTestState(suite: "com.starixs.StarDive.raixis-card")
    defer { store.removePersistentDomain(forName: "com.starixs.StarDive.raixis-card") }
    let states: [(RaixisAccount.Status, Bool)] = [
        (.unchecked, false),
        (.signedOut, false),
        (.signingIn, false),
        (.signedIn(.init(email: "user@example.com", displayName: "User", credits: 88, creditDebt: 0)), false),
        (.signedIn(.init(email: "user@example.com", displayName: "User", credits: 88, creditDebt: 0)), true),
        (.signedIn(.init(email: "empty@example.com", displayName: "Empty", credits: 0, creditDebt: 5)), false),
        (.failed("network unavailable"), false),
    ]
    for (status, signingOut) in states {
        state.raixisStatus = status
        state.raixisSigningOut = signingOut
        OBAccessibilityLog.entries = []
        OBAccessibilityLog.recording = true
        let img: CGImage?
        do {
            defer { OBAccessibilityLog.recording = false }
            let r = ImageRenderer(content: RaixisSignInCard(state: state).frame(width: 480).environment(\.onboardingStatic, true))
            r.scale = 0.5
            img = r.cgImage
        }
        #expect(img != nil, "card did not render for \(status) signingOut=\(signingOut)")
        #expect(OBAccessibilityLog.entries.contains { $0.control }, "no controls for \(status)")
        for entry in OBAccessibilityLog.entries where entry.control {
            #expect(!entry.label.isEmpty && !(entry.hint ?? "").isEmpty, "missing label/hint in \(status)")
        }
    }
}

@MainActor
@Test func unifiedBuildOffersPeerChoiceInOnboardingAndSettings() async {
    let suite = "com.starixs.StarDive.raixis-peer-mode"
    KeychainStore.service = suite
    AppState.keyPresence.clear()
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    store.set("OpenRouter", forKey: "provider")
    store.set("anthropic/claude-haiku-5.5", forKey: "model")

    let state = AppState(store: store)
    state.keyIsSaved = { _ in false }
    state.raixisStatus = .signedOut
    state.agentAccounts = [.codex: .signedIn, .claude: .missing, .antigravity: .missing]

    // Persisted open-source provider is never forced to Raixis.
    #expect(state.provider == "OpenRouter")
    #expect(SettingsView.Pane.models.tabTitle == tr("模型与服务", "Models"))
    #expect(SettingsView.Pane.models.title == tr("模型与语音", "Models & Voice"))

    // 1. Open-source selected: both peer connection cards are shown alongside open-source providers.
    let openEntries = await spoken(.agent, state)
    let openLabels = openEntries.map(\.label)
    #expect(openLabels.contains(tr("接入方式，锐识账号", "Connection: Raixis account")))
    #expect(openLabels.contains(tr("接入方式，自有密钥或开源方式", "Connection: Own key or open-source")))
    #expect(openLabels.contains(tr("模型服务商，锐识 Dive", "Provider: Raixis Dive")))
    #expect(openLabels.contains(tr("其他模型", "Configure manually")))
    #expect(!openLabels.contains(tr("登录锐识账号", "Sign in with Raixis")))

    // 2. Raixis selected: both peer connection cards remain visible and Raixis sign-in card is shown.
    state.provider = RaixisAccount.providerName
    state.model = RaixisAccount.defaultModel
    let raixisEntries = await spoken(.agent, state)
    let raixisLabels = raixisEntries.map(\.label)
    #expect(raixisLabels.contains(tr("接入方式，锐识账号", "Connection: Raixis account")))
    #expect(raixisLabels.contains(tr("接入方式，自有密钥或开源方式", "Connection: Own key or open-source")))
    #expect(raixisLabels.contains(tr("登录锐识账号", "Sign in with Raixis")))
    #expect(!raixisLabels.contains(tr("其他模型", "Configure manually")))

    // 3. Settings > Models renders cleanly in both peer modes with the peer switcher.
    state.settingsPane = .models
    OBAccessibilityLog.entries = []
    OBAccessibilityLog.recording = true
    let raixisSettingsImg: CGImage?
    do {
        defer { OBAccessibilityLog.recording = false }
        let r = ImageRenderer(content: SettingsView(state: state).environment(\.onboardingStatic, true))
        r.scale = 0.25
        raixisSettingsImg = r.cgImage
    }
    #expect(raixisSettingsImg != nil)
    let raixisSettingsLabels = OBAccessibilityLog.entries.map(\.label)
    #expect(raixisSettingsLabels.contains(tr("登录锐识账号", "Sign in with Raixis")))
    #expect(raixisSettingsLabels.contains { $0.contains(tr("锐识账号", "Raixis account")) })
    #expect(raixisSettingsLabels.contains { $0.contains(tr("自有密钥 / 开源方式", "Own key / Open-source")) })

    state.provider = Doubao.name
    state.model = Doubao.model
    OBAccessibilityLog.entries = []
    OBAccessibilityLog.recording = true
    let openSettingsImg: CGImage?
    do {
        defer { OBAccessibilityLog.recording = false }
        let r = ImageRenderer(content: SettingsView(state: state).environment(\.onboardingStatic, true))
        r.scale = 0.25
        openSettingsImg = r.cgImage
    }
    #expect(openSettingsImg != nil)
    let openSettingsLabels = OBAccessibilityLog.entries.map(\.label)
    #expect(openSettingsLabels.contains(tr("管理方舟密钥", "Manage Ark keys")))
    #expect(openSettingsLabels.contains { $0.contains(tr("锐识账号", "Raixis account")) })
    #expect(openSettingsLabels.contains { $0.contains(tr("自有密钥 / 开源方式", "Own key / Open-source")) })
}

@MainActor
@Test func raixisNeverFallsBackToGoogleLiveEvenWhenDoubaoLiveIsFalse() {
    let suite = "com.starixs.StarDive.raixis-no-google-live"
    KeychainStore.service = suite
    AppState.keyPresence.clear()
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    store.set(RaixisAccount.providerName, forKey: "provider")
    store.set(RaixisAccount.defaultModel, forKey: "model")
    store.set(false, forKey: "doubaoLive")
    store.set("gemini-live:gemini-live-1", forKey: "liveProvider")

    let state = AppState(store: store)
    state.keyIsSaved = { _ in false }
    #expect(!state.doubaoLive)
    #expect(state.usesRaixis)
    #expect(state.usesDoubaoLive)
    #expect(state.selectedLiveProvider == "raixis:doubao-seed-2-2-turbo")
    let liveRecipients = state.recipients(includeLive: true)
    #expect(liveRecipients == ["Raixis (Doubao Seed)"])
    #expect(!liveRecipients.contains("Google"))

    // Privacy captureNote must also name Raixis, never Volcengine Ark.
    state.captureMode = .screen
    let settings = SettingsView(state: state)
    #expect(settings.captureNote.contains(tr("星图锐识", "Raixis")))
    #expect(!settings.captureNote.contains("Volcengine Ark"))
    #expect(!settings.captureNote.contains("火山方舟"))
}

@MainActor
@Test func backgroundRefreshCoalescesWhileExplicitRefreshRestarts() {
    let (state, store) = raixisTestState(suite: "com.starixs.StarDive.raixis-coalesce")
    defer { store.removePersistentDomain(forName: "com.starixs.StarDive.raixis-coalesce") }
    var starts = 0
    var cancels = 0
    var finishes: [(Int32?, Data, Data, Bool) -> Void] = []
    state.runRaixisCLI = { _, _, done in
        starts += 1
        finishes.append(done)
        return { cancels += 1 }
    }

    state.refreshRaixisAccount(showError: false)
    state.refreshRaixisAccount(showError: false)  // coalesced: must not cancel or respawn
    #expect(starts == 1)
    #expect(cancels == 0)

    // Explicit user refresh cancels the in-flight check and starts a fresh one.
    state.refreshRaixisAccount(showError: true)
    #expect(starts == 2)
    #expect(cancels == 1)

    let payload = #"{"ok": true, "authenticated": true, "email": "alice@example.com", "display_name": "Alice", "credits": 42}"#
    finishes[1](0, Data(payload.utf8), Data(), false)
    #expect(state.raixisStatus.isSignedIn)
}

@MainActor
@Test func runProcessCapturesOutputCapsBytesTimesOutAndCancelsCleanly() async {
    // 1. Normal stdout + stderr capture
    let normal: (Int32?, Data, Data, Bool) = await withCheckedContinuation { cont in
        _ = AppState.runProcess(
            executable: "/bin/sh",
            arguments: ["-c", "printf 'hello-out'; printf 'hello-err' >&2"],
            environment: ["PATH": "/bin:/usr/bin"],
            timeout: 5
        ) { code, out, err, timedOut in
            cont.resume(returning: (code, out, err, timedOut))
        }
    }
    #expect(normal.0 == 0)
    #expect(String(decoding: normal.1, as: UTF8.self) == "hello-out")
    #expect(String(decoding: normal.2, as: UTF8.self) == "hello-err")
    #expect(!normal.3)

    // 2. Output cap truncation (> byteLimit must still drain pipe cleanly without deadlock)
    let capped: (Int32?, Data, Data, Bool) = await withCheckedContinuation { cont in
        _ = AppState.runProcess(
            executable: "/bin/sh",
            arguments: ["-c", "dd if=/dev/zero bs=1024 count=96 2>/dev/null | tr '\\0' 'A'"],
            environment: ["PATH": "/bin:/usr/bin"],
            timeout: 5,
            byteLimit: 2048
        ) { code, out, err, timedOut in
            cont.resume(returning: (code, out, err, timedOut))
        }
    }
    #expect(capped.0 == 0)
    #expect(capped.1.count == 2048)
    #expect(!capped.3)

    // 3. Timeout terminates child and reports timedOut == true
    let timed: (Int32?, Data, Data, Bool) = await withCheckedContinuation { cont in
        _ = AppState.runProcess(
            executable: "/bin/sh",
            arguments: ["-c", "sleep 30"],
            environment: ["PATH": "/bin:/usr/bin"],
            timeout: 0.15
        ) { code, out, err, timedOut in
            cont.resume(returning: (code, out, err, timedOut))
        }
    }
    #expect(timed.3)

    // 4. Explicit cancel terminates child without reporting timedOut
    let cancelled: (Int32?, Data, Data, Bool) = await withCheckedContinuation { cont in
        let cancel = AppState.runProcess(
            executable: "/bin/sh",
            arguments: ["-c", "sleep 30"],
            environment: ["PATH": "/bin:/usr/bin"],
            timeout: 10
        ) { code, out, err, timedOut in
            cont.resume(returning: (code, out, err, timedOut))
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) { cancel() }
    }
    #expect(!cancelled.3)
    #expect(cancelled.0 != 0)
}

@MainActor
@Test func raixisJevLoginPreservesRealtimeAndWithholdsVendorKey() {
    let suite = "com.starixs.StarDive.raixis-jev"
    let (state, store) = raixisTestState(suite: suite)
    defer { store.removePersistentDomain(forName: suite) }
    state.provider = Doubao.name
    state.model = Doubao.model
    state.doubaoLive = true
    state.seedRealtime = true
    state.keyIsSaved = { _ in true }
    state.runRaixisCLI = { args, _, done in
        let json = args.first == "logout" ? #"{"ok":true,"logged_out":true}"#
            : #"{"ok":true,"authenticated":true,"jev_available":true}"#
        done(0, Data(json.utf8), Data(), false)
        return {}
    }
    state.signInRaixis(forJev: true)
    #expect(state.usesSeedRealtime && state.usesHostedJev)
    #expect(state.brainEnvironment["FREEFALL_JEV_GATEWAY"] == "raixis")
    #expect(!state.keyAccountsForBrain.contains(BrainLaunch.jevKey))
    #expect(state.recipients(includeLive: true).contains("Raixis (Jev)"))
    #expect(state.recipients(includeLive: true).contains("TypeSafe"))
    #expect(!state.recipients(includeLive: false).contains("Raixis (Jev)"))
    state.signOutRaixis()
    #expect(!state.usesHostedJev)
    #expect(state.usesSeedRealtime)
}
