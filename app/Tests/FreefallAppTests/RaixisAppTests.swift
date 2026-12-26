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
    store.set(RaixisAccount.providerName, forKey: "provider")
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
    #expect(state.recipients(includeLive: true) == ["Raixis"])
    #expect(AppState.recipientLabel("Raixis") == (SeedLanguage.chinese ? "星图锐识" : "Raixis"))
    #expect(AppState.recipientLabel("Raixis (Doubao Seed)") == (SeedLanguage.chinese ? "星图锐识" : "Raixis"))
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
    #expect(state.liveDetail == tr("星图锐识正在按句听写", "Raixis: speak, then pause"))

    let refusal = "Local speech is on. Hands-free voice sends a voice clip to Raixis after you pause."
    session.handle(Envelope(type: EventType.liveState, ts: 2, data: [
        "on": false, "provider": .string("raixis:doubao-seed-2-2-turbo"), "error": .string(refusal)
    ]))
    #expect(!state.live)
    #expect(state.overlay.model.state == .error && state.overlay.model.labelText == tr("连续语音已关闭", "Hands-free voice is off"))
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
    #expect(island.content == .text(tr("请先登录锐识账号后再使用 StarDive。", "Sign in with your Raixis account to use StarDive.")))

    // Rendering the signed-out, signing-in, and failed island views must succeed cleanly.
    for status in [RaixisAccount.Status.signedOut, .signingIn, .failed("sign-in error")] {
        state.raixisStatus = status
        island.refresh()
        #expect(island.phase == .problem)
        let r = ImageRenderer(content: AgentIsland(session: island).environment(\.onboardingStatic, true))
        r.scale = 0.5
        #expect(r.cgImage != nil, "island failed to render for \(status)")
    }

    // Once signed in, the island transitions out of sign-in problem state cleanly
    // onto the unified paused listening bar (legacy .ready screen is retired).
    state.raixisStatus = .signedIn(.init(email: "alice@example.com", displayName: "Alice", credits: 42))
    #expect(!state.needsRaixisSignIn)
    island.refresh()
    #expect(island.phase == .listening && !state.live)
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
@Test func officialBuildShowsRaixisOnlyWhileOpenSourceRetainsPeerChoice() async {
    let suite = "com.starixs.StarDive.raixis-peer-mode"
    KeychainStore.service = suite
    AppState.keyPresence.clear()
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    store.set("OpenRouter", forKey: "provider")
    store.set("anthropic/claude-haiku-5.5", forKey: "model")

    // 1. Official build migrates OpenRouter to Raixis and exposes Raixis sign-in only.
    let official = AppState(store: store, edition: .official)
    official.keyIsSaved = { _ in false }
    official.raixisStatus = .signedOut
    official.agentAccounts = [.codex: .signedIn, .claude: .missing, .antigravity: .missing]
    #expect(official.provider == RaixisAccount.providerName)

    let officialEntries = await spoken(.agent, official)
    let officialLabels = officialEntries.map(\.label)
    #expect(officialLabels.contains(tr("登录锐识账号", "Sign in to Raixis")))
    #expect(officialLabels.contains(tr("登录 / 注册锐识账号", "Sign in / Sign up with Raixis")))
    #expect(!officialLabels.contains(tr("继续", "Continue")))
    #expect(!officialLabels.contains(tr("接入方式，自有密钥或本地模型", "Connection: API key or local model")))
    #expect(!officialLabels.contains(tr("其他模型", "Configure manually")))
    #expect(SettingsView.Pane.models.title(edition: .official) == tr("账号与语音", "Account & Voice"))
    #expect(SettingsView.Pane.about.title(edition: .official) == tr("关于", "About"))
    #expect(SettingsView.Pane.models.title(edition: .openSource) == tr("模型与语音", "Models & Voice"))
    #expect(SettingsView.Pane.about.title(edition: .openSource) == tr("高级与关于", "Advanced & About"))

    official.settingsPane = .models
    OBAccessibilityLog.entries = []
    OBAccessibilityLog.recording = true
    let officialSettingsImg: CGImage?
    do {
        defer { OBAccessibilityLog.recording = false }
        let r = ImageRenderer(content: SettingsView(state: official).environment(\.onboardingStatic, true))
        r.scale = 0.25
        officialSettingsImg = r.cgImage
    }
    #expect(officialSettingsImg != nil)
    let officialSettingsLabels = OBAccessibilityLog.entries.map(\.label)
    #expect(officialSettingsLabels.contains(tr("登录 / 注册锐识账号", "Sign in / Sign up with Raixis")))
    #expect(!officialSettingsLabels.contains { $0.contains(tr("自有密钥 / 本地模型", "API key / Local model")) })
    #expect(!officialSettingsLabels.contains(tr("管理方舟密钥", "Manage Ark keys")))

    // 2. A source build exposes the connection switcher without a marker.
    let ossStore = UserDefaults(suiteName: suite + ".oss")!
    ossStore.removePersistentDomain(forName: suite + ".oss")
    defer { ossStore.removePersistentDomain(forName: suite + ".oss") }
    ossStore.set("OpenRouter", forKey: "provider")
    ossStore.set("anthropic/claude-haiku-5.5", forKey: "model")
    let state = AppState(store: ossStore)
    state.keyIsSaved = { _ in false }
    state.raixisStatus = .signedOut
    state.agentAccounts = [.codex: .signedIn, .claude: .missing, .antigravity: .missing]
    #expect(state.provider == "OpenRouter")

    let openLabels = await spoken(.agent, state).map(\.label)
    let customLabel = tr("接入方式，自有密钥或本地模型", "Connection: API key or local model")
    let raixisLabel = tr("接入方式，锐识账号（可选）", "Connection: Raixis account (optional)")
    #expect(openLabels.contains(customLabel))
    #expect(openLabels.contains(raixisLabel))
    #expect(openLabels.firstIndex(of: customLabel)! < openLabels.firstIndex(of: raixisLabel)!)
    #expect(openLabels.contains(tr("其他模型", "Configure manually")))
    #expect(RaixisAccount.visibleProviders(edition: .openSource).last?.name == RaixisAccount.providerName)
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
    #expect(liveRecipients == ["Raixis"])
    #expect(!liveRecipients.contains("Google"))

    // Privacy captureNote and voice speech note must name Raixis, never Volcengine Ark or Doubao Seed.
    state.captureMode = .screen
    let settings = SettingsView(state: state)
    #expect(settings.captureNote.contains(tr("星图锐识", "Raixis")))
    #expect(!settings.captureNote.contains("Volcengine Ark"))
    #expect(!settings.captureNote.contains("火山方舟"))
    #expect(!settings.captureNote.contains("豆包"))
    #expect(!settings.cloudSpeechNote.contains("豆包"))
    #expect(!settings.cloudSpeechNote.contains("Doubao"))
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

    // 5. Large stdin written to an immediately-exiting child must not crash on SIGPIPE (F_SETNOSIGPIPE)
    let brokenPipe: (Int32?, Data, Data, Bool) = await withCheckedContinuation { cont in
        _ = AppState.runProcess(
            executable: "/bin/sh",
            arguments: ["-c", "exit 0"],
            environment: ["PATH": "/bin:/usr/bin"],
            stdin: Data(repeating: 0x41, count: 256 * 1024),
            timeout: 5
        ) { code, out, err, timedOut in
            cont.resume(returning: (code, out, err, timedOut))
        }
    }
    #expect(brokenPipe.0 == 0)
    #expect(!brokenPipe.3)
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

@MainActor
@Test func raixisCloudTranscriptionNoteFollowsTheCurrentSession() {
    let suite = "com.starixs.StarDive.raixis-speech-off"
    let (state, store) = raixisTestState(suite: suite)
    defer { store.removePersistentDomain(forName: suite) }
    state.companion.memoryEnabled = false
    state.consent = Disclosure.Consent(accepted: ["Raixis"])
    state.scheduleReconnect = { _, _ in }
    let section = SpeechRecognitionSection(state: state)
    let normal = section.note
    let disabled = tr("“按住说话”的云端转写", "Cloud transcription for push to talk is off")
    func replaceSession() -> ClientSession {
        let client = ClientSession(config: SessionConfig())
        state.wire(client)
        state.session = client
        return client
    }

    let pending = replaceSession()
    let first = replaceSession()
    first.events.connected(SessionCreated(session: "first", provider: state.providerSpec, decider: "local",
                                          stt: "off", voice_local: false))
    #expect(section.note.contains(disabled))
    #expect(state.doubaoLiveRefusal == nil && state.recipients(includeLive: true) == ["Raixis"])

    // The transport can change before the next status or report arrives.
    let next = replaceSession()
    #expect(section.note == normal)
    state.status = .connecting
    pending.events.connected(SessionCreated(session: "late", stt: "off", voice_local: false))
    #expect(state.status == .connecting && section.note == normal)
    next.events.connected(SessionCreated(session: "older-service"))
    #expect(state.status == .connected && section.note == normal)

    let last = replaceSession()
    last.events.connected(SessionCreated(session: "last", provider: state.providerSpec, decider: "local",
                                         stt: " OFF :fixture", voice_local: false))
    #expect(section.note.contains(disabled))
    state.draft = "fixture"
    last.events.disconnected("fixture")
    #expect(state.status == .unreachable("fixture") && section.note == normal)
}

@MainActor
private func collectAccessibilityText(_ view: NSView) -> [String] {
    var out: [String] = []
    func visit(_ node: AnyObject) {
        if let s = node.accessibilityLabel?(), !s.isEmpty { out.append(s) }
        if let s = node.accessibilityTitle?(), !s.isEmpty { out.append(s) }
        if let ax = node as? NSAccessibilityElement, let s = ax.accessibilityValue() as? String, !s.isEmpty {
            out.append(s)
        } else if let obj = node as? NSObject, obj.responds(to: #selector(NSAccessibilityElement.accessibilityValue)),
                  let s = obj.perform(#selector(NSAccessibilityElement.accessibilityValue))?.takeUnretainedValue() as? String,
                  !s.isEmpty {
            out.append(s)
        }
        for child in node.accessibilityChildren?() ?? [] { visit(child as AnyObject) }
    }
    visit(view)
    return out
}

@MainActor
@Test func officialBuildDropsLocalTranscriptionEntryAndIgnoresStoredLocalSpeech() {
    _ = NSApplication.shared
    let suite = "com.starixs.StarDive.official-no-local-stt"
    KeychainStore.service = suite
    AppState.keyPresence.clear()
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    store.set("sensevoice:small", forKey: "speechModel")
    store.set(true, forKey: "voiceLocal")

    let official = AppState(store: store, edition: .official)
    official.keyIsSaved = { _ in false }
    official.applyBrainSettings = {}
    official.raixisStatus = .signedIn(.init(
        email: "demo@example.com",
        displayName: "Demo",
        credits: 100,
        skydiveAvailable: true
    ))

    #expect(official.speechModel.isEmpty)
    #expect(!official.voiceLocal)
    #expect(!official.voiceKeptLocal)
    #expect(!official.brainArguments.contains("--stt"))
    #expect(official.hostedSkydive && official.usesSkydive)
    #expect(official.doubaoLiveRefusal == nil)

    var brainRestarts = 0
    var shortcutRefreshes = 0
    official.brainIsRunning = { true }
    official.stopOwnBrain = { brainRestarts += 1 }
    official.shortcutsChanged = { shortcutRefreshes += 1 }
    official.speechModel = "sensevoice:small"
    official.voiceLocal = true
    official.setVoiceLocal(true)
    official.installSpeechModel("sensevoice:small")
    #expect(official.speechModel.isEmpty && !official.voiceLocal && !official.voiceKeptLocal)
    #expect(brainRestarts == 0 && shortcutRefreshes == 0)
    #expect(official.doubaoLiveRefusal == nil)
    #expect(store.string(forKey: "speechModel") == "sensevoice:small")
    #expect(store.bool(forKey: "voiceLocal"))

    official.settingsPane = .voice
    let officialHost = NSHostingView(
        rootView: VStack { SettingsView(state: official).voice }
            .environment(\.accessibilityEnabled, true)
            .environment(\.onboardingStatic, true)
            .frame(width: 620, height: 1400)
    )
    officialHost.frame = CGRect(x: 0, y: 0, width: 620, height: 1400)
    officialHost.layoutSubtreeIfNeeded()
    let officialText = collectAccessibilityText(officialHost)
    #expect(officialText.contains { $0.contains(tr("千问实时语音", "Qwen Live")) })
    #expect(!officialText.contains { $0.contains(tr("本机离线转写", "On-device transcription")) })
    #expect(!officialText.contains { $0.contains(tr("转写模型", "Speech recognition")) && $0 != tr("语音识别", "Speech recognition") })
    #expect(!officialText.contains { $0.contains("SenseVoice") })
    #expect(!officialText.contains { $0.contains(tr("本机 Whisper", "local Whisper")) })

    // Open-source edition retains persisted local transcription and Settings > Voice entry.
    let oss = AppState(store: store, edition: .openSource)
    oss.keyIsSaved = { _ in false }
    oss.applyBrainSettings = {}
    #expect(oss.speechModel == "sensevoice:small")
    #expect(oss.voiceLocal)
    #expect(oss.voiceKeptLocal)
    #expect(oss.brainArguments.contains("--stt"))
    oss.settingsPane = .voice
    let ossHost = NSHostingView(
        rootView: VStack { SettingsView(state: oss).voice }
            .environment(\.accessibilityEnabled, true)
            .environment(\.onboardingStatic, true)
            .frame(width: 620, height: 1600)
    )
    ossHost.frame = CGRect(x: 0, y: 0, width: 620, height: 1600)
    ossHost.layoutSubtreeIfNeeded()
    let ossText = collectAccessibilityText(ossHost)
    #expect(ossText.contains { $0.contains("SenseVoice") })
    #expect(ossText.contains { $0.contains(tr("本机 Whisper", "local Whisper")) })
}

@MainActor
@Test func expiredFirstRequestDoesNotConsumeActivationReport() {
    let suite = "com.starixs.StarDive.raixis-funnel-queued"
    let (state, store) = raixisTestState(suite: suite)
    defer { store.removePersistentDomain(forName: suite) }
    state.onboarded = true
    state.quietSessions = true
    state.status = .connecting
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .denied) }
    state.recordReadiness = { _ in }
    state.raixisStatus = .signedIn(.init(email: "test@example.com", displayName: "Sample", credits: 30))
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    var calls: [[String]] = []
    state.runRaixisCLI = { args, _, done in
        calls.append(args)
        done(0, Data(), Data(), false)
        return {}
    }
    state.draft = "Pending"
    state.ask(state.draft)
    #expect(state.pendingText.count == 1)
    state.expirePending(state.pendingTicket)
    #expect(state.pendingText.isEmpty && state.draft == "Pending")
    #expect(calls.isEmpty)
    state.reportActivationFunnel("first_command_sent", mode: state.mode.rawValue)
    #expect(calls == [["funnel", "first_command_sent", "--mode", state.mode.rawValue, "--json"]])
}

@MainActor
@Test func activationFunnelDeduplicatesPerAccountAndRetriesAfterFailure() {
    let (state, store) = raixisTestState(suite: "com.starixs.StarDive.raixis-funnel")
    defer { store.removePersistentDomain(forName: "com.starixs.StarDive.raixis-funnel") }
    state.raixisStatus = .signedIn(.init(email: "alice@example.com", displayName: "Alice", credits: 30))

    var calls: [[String]] = []
    var shouldFail = true
    state.runRaixisCLI = { args, _, done in
        calls.append(args)
        done(shouldFail ? 3 : 0, Data(), Data(), false)
        return {}
    }

    // Transient failure must not permanently mark stage reported.
    state.reportActivationFunnel("permissions_granted")
    #expect(calls == [["funnel", "permissions_granted", "--json"]])

    shouldFail = false
    state.reportActivationFunnel("permissions_granted")
    state.reportActivationFunnel("permissions_granted")  // deduplicated after success
    #expect(calls == [
        ["funnel", "permissions_granted", "--json"],
        ["funnel", "permissions_granted", "--json"],
    ])

    state.reportActivationFunnel("share_selected", mode: "background")
    #expect(calls.last == ["funnel", "share_selected", "--mode", "background", "--json"])
}

@MainActor
@Test func starterCardsTaskCompletionMemoryAccuracyAndAccountRefresh() {
    let suite = "com.starixs.StarDive.raixis-stage2-stage3"
    let scratch = FileManager.default.temporaryDirectory.appendingPathComponent("stardive-mem-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: scratch)
        UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite)
    }
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    store.set(RaixisAccount.providerName, forKey: "provider")
    let mem = MemoryStore(directory: scratch)
    let state = AppState(store: store, memory: mem)
    state.keyIsSaved = { _ in false }
    state.applyBrainSettings = {}
    state.onboarded = true
    state.status = .connected
    // Legacy accounts (no onboarding unlock plan and no timed credits) must never see starter cards.
    state.raixisStatus = .signedIn(.init(email: "legacy@example.com", displayName: "Legacy", credits: 100))
    #expect(!state.showsStarterCards)

    // New user who already made >=3 valid calls elsewhere also does not see starter cards.
    state.raixisStatus = .signedIn(.init(
        email: "active@example.com",
        displayName: "ActiveNew",
        credits: 50,
        timedCredits: 20,
        onboardingUnlock: .init(
            status: "active",
            totalUnlockable: 70,
            unlockedCredits: 20,
            remainingCredits: 50,
            unlockedStage: 1,
            totalStages: 4,
            activeDays: 1,
            totalValidCalls: 3,
            nextStage: 2,
            nextRewardCredits: 15
        )
    ))
    #expect(!state.showsStarterCards)

    state.raixisStatus = .signedIn(.init(
        email: "new@example.com",
        displayName: "NewUser",
        credits: 30,
        timedCredits: 30,
        onboardingUnlock: .init(
            status: "active",
            totalUnlockable: 70,
            unlockedCredits: 0,
            remainingCredits: 70,
            unlockedStage: 0,
            totalStages: 4,
            activeDays: 0,
            totalValidCalls: 0,
            nextStage: 1,
            nextRewardCredits: 20
        )
    ))

    var cliCalls: [[String]] = []
    state.runRaixisCLI = { args, _, done in
        cliCalls.append(args)
        if args.first == "whoami" {
            done(0, Data(#"{"ok":true,"authenticated":true,"email":"new@example.com","credits":50,"timed_credits":30}"#.utf8), Data(), false)
        } else {
            done(0, Data(#"{"ok":true,"stage":"first_command_sent","recorded":true}"#.utf8), Data(), false)
        }
        return {}
    }

    // Starter row shows on Day 1 for Raixis and expands island height cleanly.
    #expect(state.showsStarterCards)
    let island = IslandSession(state: state)
    island.send(.edit)
    #expect(island.phase == .typing)
    #expect(island.showsStarterRow)
    #expect(island.canRunStarter)
    state.draft = "Unsent draft"
    #expect(!island.canRunStarter)
    island.runStarter("Sample suggestion")
    #expect(state.draft == "Unsent draft")
    #expect(cliCalls.isEmpty)
    state.draft = ""
    #expect(island.canRunStarter)
    let expandedSize = island.size
    #expect(expandedSize.width >= 468)
    #expect(expandedSize.height >= IslandPhase.listening.size.height + 38)

    // Active and stopped user tasks must NOT be saved to memory or trigger credit refresh.
    state.taskUpdated(TaskUpdated(taskID: "t1", state: "active", title: "记住：不要存未完成偏好", origin: "user"))
    #expect(mem.contents.isEmpty)
    state.taskUpdated(TaskUpdated(taskID: "t1", state: "stopped", title: "记住：不要存未完成偏好", origin: "user"))
    #expect(mem.contents.isEmpty)
    #expect(state.completedUserTaskCount == 0)
    #expect(!cliCalls.contains { $0.first == "whoami" })

    // Completed user task IS saved to memory and triggers silent credit refresh.
    state.taskUpdated(TaskUpdated(taskID: "t2", state: "done", title: "记住：默认用中文总结", origin: "user"))
    #expect(mem.contents.tasks.map(\.text) == ["记住：默认用中文总结"])
    #expect(mem.contents.preferences.map(\.text) == ["默认用中文总结"])
    #expect(state.completedUserTaskCount == 1)
    #expect(cliCalls.contains { $0 == ["whoami", "--json"] })

    // Editing a preference in place updates MemoryStore cleanly.
    let prefID = mem.contents.preferences.first!.id
    #expect(state.updateMemoryPreference(id: prefID, text: "默认用三点总结"))
    #expect(mem.contents.preferences.map(\.text) == ["默认用三点总结"])

    // Dismissing starter cards shrinks the island back cleanly.
    state.dismissStarterCards()
    #expect(!state.showsStarterCards)
    #expect(!island.showsStarterRow)
    #expect(island.size.height < expandedSize.height)

    // RaixisSignInCard renders timed credits & unlock progress card cleanly.
    let host = NSHostingView(
        rootView: RaixisSignInCard(state: state)
            .environment(\.accessibilityEnabled, true)
            .environment(\.onboardingStatic, true)
            .frame(width: 600, height: 320)
    )
    host.frame = CGRect(x: 0, y: 0, width: 600, height: 320)
    host.layoutSubtreeIfNeeded()
    let texts = collectAccessibilityText(host)
    #expect(texts.contains { $0.contains("30") })
}
