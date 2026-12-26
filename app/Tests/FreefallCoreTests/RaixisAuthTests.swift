import Foundation
import Testing
@testable import FreefallCore

@Suite struct RaixisAuthTests {
    @Test func raixisSkydiveRequiresAnExactStringArray() throws {
        let model = "qwen3.8-omni-flash-realtime"
        func status(_ models: String, legacy: String = "false") throws -> RaixisAccount.Status {
            let data = Data("""
            {"ok":true,"logged_in":true,"credits":7,"realtime_available":\(legacy),"realtime_models":\(models)}
            """.utf8)
            let profile = try #require(RaixisAccount.Profile.parse(data))
            #expect(profile.credits == 7)
            return .signedIn(profile)
        }
        let valid = #"["other","\#(model)"]"#
        #expect(try status(valid).realtimeProvider == LiveProviders.raixisSkydive)
        #expect(try status(valid, legacy: "1").realtimeProvider == LiveProviders.raixisSkydive)
        for bad in ["null", "{}", "[]", #""\#(model)""#, #"["\#(model)",1]"#, #"["\#(model) "]"#] {
            #expect(try status(bad).realtimeProvider == nil)
            #expect(try status(bad, legacy: "true").realtimeProvider == LiveProviders.raixisRealtime)
        }
        #expect(Disclosure.recipient(spec: LiveProviders.raixisSkydive) == Disclosure.raixisSkydiveRecipient)
        #expect(!LiveProviders.isSeedStream(LiveProviders.raixisSkydive))
    }

    @Test func raixisProviderDefinitionAndOpenRouterCompatibility() {
        let raixis = BrainLaunch.provider(named: RaixisAccount.providerName)
        #expect(raixis.name == "Raixis")
        #expect(raixis.vendor == "raixis")
        #expect(raixis.defaultModel == "doubao-seed-2-2-turbo")
        #expect(raixis.keyAccount == nil)
        #expect(!raixis.scripted)
        #expect(BrainLaunch.spec(provider: RaixisAccount.providerName, model: "") == "raixis:doubao-seed-2-2-turbo")
        // Unknown providers must continue to fall back to providers[0] ("OpenRouter").
        #expect(BrainLaunch.providers.first?.name == "OpenRouter")
        #expect(BrainLaunch.provider(named: "nonexistent-provider").name == "OpenRouter")
        // Official AppEdition also permits Raixis.
        #expect(AppEdition.official.allows(provider: raixis))
        #expect(AppEdition.official.allows(providerName: RaixisAccount.providerName))
    }

    @Test func officialEditionShowsOnlyRaixisWhileOpenSourceRetainsAllProviders() {
        #expect(!RaixisAccount.officialRaixisOnly)
        #expect(RaixisAccount.isRaixisOnly(edition: .official) == true)
        #expect(RaixisAccount.isRaixisOnly(edition: .openSource) == false)

        let officialVisible = RaixisAccount.visibleProviders(edition: .official)
        #expect(officialVisible.map(\.name) == [RaixisAccount.providerName])
        #expect(RaixisAccount.openSourceProviders(edition: .official).isEmpty)

        let visible = RaixisAccount.visibleProviders(edition: .openSource)
        #expect(visible.first?.name != RaixisAccount.providerName)
        #expect(visible.last?.name == RaixisAccount.providerName)
        let names = Set(visible.map(\.name))
        #expect(names.contains("Doubao"))
        #expect(names.contains("OpenRouter"))
        #expect(names.contains("OpenAI"))
        #expect(names.contains(OpenAICompatible.name))
        #expect(names.contains(ChatGPTPlan.providerName))
        #expect(names.contains("Local"))
        #expect(names.contains("Demo"))
        #expect(visible.count == BrainLaunch.providers.count)

        let openSource = RaixisAccount.openSourceProviders(edition: .openSource)
        #expect(!openSource.contains { $0.name == RaixisAccount.providerName })
        #expect(openSource.count == BrainLaunch.providers.count - 1)
        #expect(openSource.contains { $0.name == "OpenAI" })
        #expect(openSource.contains { $0.name == OpenAICompatible.name })
        #expect(openSource.contains { $0.name == ChatGPTPlan.providerName })
        #expect(openSource.contains { $0.name == "Doubao" })
    }

    @Test func disclosureNamesRaixisRecipient() {
        #expect(Disclosure.company(vendor: "raixis") == "Raixis")
        #expect(Disclosure.company(vendor: "RAIXIS") == "Raixis")
        #expect(Disclosure.recipient(spec: "raixis:doubao-seed-2-2-turbo") == "Raixis")
        #expect(Disclosure.recipient(spec: "structured:raixis:doubao-seed-2-2-turbo") == "Raixis")
        let recipients = Disclosure.recipients(
            provider: RaixisAccount.providerName,
            model: RaixisAccount.defaultModel,
            liveProvider: "raixis:doubao-seed-2-2-turbo",
            openAIKey: false
        )
        #expect(recipients == ["Raixis"])

        // Existing installs that accepted the previous recipient name stay accepted.
        let migrated = Disclosure.Consent.load(stored: ["Raixis (Doubao Seed)"], legacyAccepted: false, legacyRecipients: { [] })
        #expect(migrated.covers(["Raixis"]))
    }

    @Test func raixisHandsNoAPIKeysAndStripsChildEnvironment() {
        #expect(BrainLaunch.brainKeyAccounts(provider: RaixisAccount.providerName, liveProvider: "raixis:doubao-seed-2-2-turbo") == [])
        #expect(BrainLaunch.brainKeyAccounts(provider: RaixisAccount.providerName, liveProvider: LiveProviders.appDefault) == [])
        #expect(BrainLaunch.brainKeyAccounts(provider: RaixisAccount.providerName, liveProvider: "openai-realtime:gpt-realtime") == [])

        let base = [
            "HOME": "/Users/Shared/tester",
            "PATH": "/usr/bin:/bin",
            "OPENAI_API_KEY": "sk-inherited-openai",
            "ARK_API_KEY": "inherited-ark",
            "RAIXIS_ACCESS_TOKEN": "inherited-raixis-token",
            "STARDIVE_RAIXIS_API_BASE": "https://evil.example",
            "SEEDDIVE_RAIXIS_API_BASE": "https://evil.example",
            "FREEFALL_PROVIDER": "openai:gpt-6-luna",
            "HTTP_PROXY": "http://127.0.0.1:8888",
        ]
        let env = BrainLaunch.childEnvironment(
            base: base,
            keys: ["OPENAI_API_KEY": "sk-from-keychain", "ARK_API_KEY": "ark-from-keychain"],
            ownerToken: "abcdef0123456789",
            providerSpec: "raixis:doubao-seed-2-2-turbo"
        )
        #expect(env["HOME"] == "/Users/Shared/tester")
        #expect(env["PATH"] == "/usr/bin:/bin")
        #expect(env["OPENAI_API_KEY"] == nil)
        #expect(env["ARK_API_KEY"] == nil)
        #expect(env["RAIXIS_ACCESS_TOKEN"] == nil)
        #expect(env["STARDIVE_RAIXIS_API_BASE"] == nil)
        #expect(env["SEEDDIVE_RAIXIS_API_BASE"] == nil)
        #expect(env["FREEFALL_PROVIDER"] == nil)
        #expect(env["HTTP_PROXY"] == nil)
        #expect(env["FREEFALL_APP_KEYS"] == "")
        #expect(env["FREEFALL_EXIT_WITH_APP"] == "1")
        #expect(env[BrainLaunch.ownerTokenEnv] == "abcdef0123456789")

        // Inherited Raixis secrets/overrides are also stripped for non-raixis providers.
        let other = BrainLaunch.childEnvironment(base: base, keys: [:], providerSpec: "openai:gpt-6-luna")
        #expect(other["RAIXIS_ACCESS_TOKEN"] == nil)
        #expect(other["STARDIVE_RAIXIS_API_BASE"] == nil)
        #expect(other["SEEDDIVE_RAIXIS_API_BASE"] == nil)
    }

    @Test func profileParsesValidCLIJSONAndValidatesRechargeURL() {
        let json = """
        {
          "ok": true,
          "authenticated": true,
          "user_id": "u_123",
          "email": "alice@example.com",
          "display_name": "Alice",
          "tier": "pro",
          "credits": 88,
          "permanent_credits": 88,
          "subscription_credits": 0,
          "credit_debt": 0,
          "default_model": "doubao-seed-2-2-turbo",
          "models": ["doubao-seed-2-2-turbo"],
          "recharge_url": "https://www.raixis.com/recharge?tab=credits&from=stardive"
        }
        """
        let profile = RaixisAccount.Profile.parse(Data(json.utf8))
        #expect(profile == RaixisAccount.Profile(
            email: "alice@example.com",
            displayName: "Alice",
            credits: 88,
            creditDebt: 0,
            rechargeURL: URL(string: "https://www.raixis.com/recharge?tab=credits&from=stardive")!
        ))

        // Accepts logged_in: true, valid subdomains, explicit :443 port, and trailing DNS dot.
        let loggedInJSON = #"{"ok": true, "logged_in": true, "email": "bob@example.com", "credits": 12, "credit_debt": 3, "recharge_url": "https://app.raixis.com:443/billing"}"#
        let loggedIn = RaixisAccount.Profile.parse(Data(loggedInJSON.utf8))
        #expect(loggedIn?.email == "bob@example.com")
        #expect(loggedIn?.displayName == "")
        #expect(loggedIn?.credits == 12)
        #expect(loggedIn?.creditDebt == 3)
        #expect(loggedIn?.rechargeURL == URL(string: "https://app.raixis.com:443/billing")!)
        #expect(RaixisAccount.validatedRechargeURL("https://www.raixis.com./recharge") == URL(string: "https://www.raixis.com./recharge")!)
        #expect(RaixisAccount.validatedRechargeURL("https://raixis.com/recharge") == URL(string: "https://raixis.com/recharge")!)

        // Rejects ok: false or authenticated: false
        #expect(RaixisAccount.Profile.parse(Data(#"{"ok": false, "authenticated": false, "error": "not signed in"}"#.utf8)) == nil)
        #expect(RaixisAccount.Profile.parse(Data(#"{"ok": true, "authenticated": false}"#.utf8)) == nil)
        #expect(RaixisAccount.Profile.parse(Data(#"{"ok": false, "authenticated": true}"#.utf8)) == nil)
        #expect(RaixisAccount.Profile.parse(Data("not json".utf8)) == nil)

        // Falls back to RaixisAccount.rechargeURL for missing, non-HTTPS, percent-encoded, invalid-label, non-443, or untrusted URLs.
        let userinfoURL = "https://attacker" + "@www.raixis.com/recharge"
        let unsafeURLs = [
            "",
            "http://www.raixis.com/recharge",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://evil-raixis.com/recharge",
            "https://raixis.com.evil.com/recharge",
            "https://.raixis.com/recharge",
            "https://..raixis.com/recharge",
            "https://a..raixis.com/recharge",
            "https://-bad.raixis.com/recharge",
            "https://bad-.raixis.com/recharge",
            "https://bad_host.raixis.com/recharge",
            "https://evil.com%2f.raixis.com/recharge",
            "https://evil.com%23.raixis.com/recharge",
            "https://evil.com%3f.raixis.com/recharge",
            "https://evil.com%40.raixis.com/recharge",
            "https://www.raixis.com%2e/recharge",
            "https://www.raixis.com:8443/recharge",
            userinfoURL,
        ]
        for bad in unsafeURLs {
            let payload = #"{"ok": true, "authenticated": true, "email": "alice@example.com", "credits": 5, "recharge_url": "\#(bad)"}"#
            let parsed = RaixisAccount.Profile.parse(Data(payload.utf8))
            #expect(parsed?.rechargeURL == RaixisAccount.rechargeURL, "unsafe URL should fall back: \(bad)")
        }

        let missingURLPayload = #"{"ok": true, "authenticated": true, "email": "alice@example.com", "credits": 5}"#
        #expect(RaixisAccount.Profile.parse(Data(missingURLPayload.utf8))?.rechargeURL == RaixisAccount.rechargeURL)

        // Safe integer conversion: fractional doubles truncate cleanly, out-of-range doubles return nil without trapping.
        let fractionalPayload = #"{"ok": true, "authenticated": true, "email": "alice@example.com", "credits": 88.9, "credit_debt": 0.0}"#
        #expect(RaixisAccount.Profile.parse(Data(fractionalPayload.utf8))?.credits == 88)
        let overflowPayload = #"{"ok": true, "authenticated": true, "email": "alice@example.com", "credits": 1e30}"#
        #expect(RaixisAccount.Profile.parse(Data(overflowPayload.utf8)) == nil)
        let negOverflowPayload = #"{"ok": true, "authenticated": true, "email": "alice@example.com", "credit_debt": -1e30}"#
        #expect(RaixisAccount.Profile.parse(Data(negOverflowPayload.utf8)) == nil)
    }

    @Test func profileLabelFallbackChain() {
        #expect(RaixisAccount.Profile(email: "alice@example.com", displayName: " Alice ", credits: 1).label == "Alice")
        #expect(RaixisAccount.Profile(email: " alice@example.com ", displayName: "   ", credits: 1).label == "alice@example.com")
        #expect(RaixisAccount.Profile(email: "  ", displayName: "", credits: 1).label == RaixisAccount.providerName)
    }

    @Test func parseLogoutSucceededChecksExplicitJSONContract() {
        #expect(RaixisAccount.parseLogoutSucceeded(Data(#"{"ok": true, "authenticated": false, "logged_out": true}"#.utf8)))
        #expect(!RaixisAccount.parseLogoutSucceeded(Data(#"{"ok": true, "logged_out": false}"#.utf8)))
        #expect(!RaixisAccount.parseLogoutSucceeded(Data(#"{"ok": false, "logged_out": true}"#.utf8)))
        #expect(!RaixisAccount.parseLogoutSucceeded(Data("not json".utf8)))
        #expect(!RaixisAccount.parseLogoutSucceeded(Data()))
    }

    @Test func cliEnvironmentStripsOverridesAndInheritedKeysSymmetrically() {
        let env = RaixisAccount.cliEnvironment(base: [
            "HOME": "/Users/Shared/tester",
            "PATH": "/usr/bin:/bin",
            "USER": "tester",
            "RAIXIS_ACCESS_TOKEN": "shell-override-token",
            "STARDIVE_RAIXIS_API_BASE": "https://staging.example",
            "SEEDDIVE_RAIXIS_API_BASE": "https://staging.example",
            "OPENAI_API_KEY": "sk-inherited",
            "ARK_API_KEY": "ark-inherited",
            "FREEFALL_PROVIDER": "openai:gpt-6-luna",
        ])
        #expect(env["HOME"] == "/Users/Shared/tester")
        #expect(env["PATH"] == "/usr/bin:/bin")
        #expect(env["USER"] == "tester")
        #expect(env["PYTHONUNBUFFERED"] == "1")
        #expect(env["RAIXIS_ACCESS_TOKEN"] == nil)
        #expect(env["STARDIVE_RAIXIS_API_BASE"] == nil)
        #expect(env["SEEDDIVE_RAIXIS_API_BASE"] == nil)
        #expect(env["OPENAI_API_KEY"] == nil)
        #expect(env["ARK_API_KEY"] == nil)
        #expect(env["FREEFALL_PROVIDER"] == nil)
        #expect(env["FREEFALL_EXIT_WITH_APP"] == nil)
        #expect(env["FREEFALL_APP_KEYS"] == nil)
    }

    @Test func parseErrorExtractsSafeMessagesAndClassifiesSignedOut() {
        let failedJSON = #"{"ok": false, "authenticated": false, "error": "not signed in to Raixis; run `stardive login`"}"#
        let err = RaixisAccount.parseError(Data(failedJSON.utf8))
        #expect(err == "not signed in to Raixis; run `stardive login`")
        #expect(RaixisAccount.isNotSignedInError(err))

        // Redacts bearer tokens if any appear in raw error output
        let leakyJSON = #"{"ok": false, "error": "auth failed: Bearer secret_token_1234567890"}"#
        let scrubbed = RaixisAccount.parseError(Data(leakyJSON.utf8))
        #expect(scrubbed?.contains("secret_token_1234567890") == false)
        #expect(scrubbed?.contains("Bearer [redacted]") == true)

        // Falls back gracefully on non-JSON plain text
        #expect(RaixisAccount.parseError(Data("network unreachable\n".utf8)) == "network unreachable")
        #expect(RaixisAccount.parseError(Data("   \n ".utf8)) == nil)
        #expect(!RaixisAccount.isNotSignedInError("network unreachable"))
    }

    @Test func liveProvidersRecognizesRaixisDoubaoSeedAndCoze() {
        #expect(LiveProviders.isDoubao("raixis:doubao-seed-2-2-turbo"))
        #expect(LiveProviders.isDoubao("raixis:doubao-seed-2-2-turbo-261215"))
        #expect(LiveProviders.isDoubao("raixis:coze-2-2-turbo-261215"))
        #expect(LiveProviders.isDoubao("raixis:ep-20261220-abc123"))
        #expect(!LiveProviders.isDoubao("raixis:doubao-pro-32k"))
        #expect(!LiveProviders.isDoubao("raixis:"))
        #expect(LiveProviders.isDoubao(LiveProviders.doubao))
        #expect(LiveProviders.isDoubao("ark:coze-2-2-turbo-261215"))
        #expect(LiveProviders.isDoubao("ark:ep-20261220-abc123"))
        #expect(!LiveProviders.isDoubao("openai:gpt-6-luna"))
    }

    @Test func statusSignedInHelper() {
        let profile = RaixisAccount.Profile(email: "alice@example.com", displayName: "A", credits: 10)
        #expect(!RaixisAccount.Status.unchecked.isSignedIn)
        #expect(!RaixisAccount.Status.signedOut.isSignedIn)
        #expect(!RaixisAccount.Status.signingIn.isSignedIn)
        #expect(!RaixisAccount.Status.failed("boom").isSignedIn)
        #expect(RaixisAccount.Status.signedIn(profile).isSignedIn)
    }

    @Test func profileParsesTimedCreditsAndOnboardingUnlockSafely() throws {
        let json = """
        {
          "ok": true,
          "authenticated": true,
          "email": "new@example.com",
          "display_name": "NewUser",
          "credits": 50,
          "timed_credits": 30,
          "timed_credits_expires_at": "2027-01-02T00:00:00Z",
          "onboarding_unlock": {
            "status": "active",
            "total_unlockable": 70,
            "unlocked_credits": 20,
            "remaining_credits": 50,
            "unlocked_stage": 1,
            "total_stages": 4,
            "active_days": 1,
            "total_valid_calls": 2,
            "next_stage": 2,
            "next_reward_credits": 15,
            "next_requirement": "再累计 1 个使用日",
            "expires_at": "2027-01-09T00:00:00Z"
          }
        }
        """
        let profile = try #require(RaixisAccount.Profile.parse(Data(json.utf8)))
        #expect(profile.timedCredits == 30)
        #expect(profile.timedCreditsExpiresAt == "2027-01-02T00:00:00Z")
        let unlock = try #require(profile.onboardingUnlock)
        #expect(unlock.isActive)
        #expect(unlock.totalUnlockable == 70)
        #expect(unlock.unlockedCredits == 20)
        #expect(unlock.remainingCredits == 50)
        #expect(unlock.nextStage == 2)
        #expect(unlock.nextRewardCredits == 15)

        // Malformed optional unlock fields must never invalidate login.
        let malformed = Data(#"{"ok":true,"authenticated":true,"credits":10,"timed_credits":"bad","onboarding_unlock":123}"#.utf8)
        let parsed = try #require(RaixisAccount.Profile.parse(malformed))
        #expect(parsed.credits == 10)
        #expect(parsed.timedCredits == 0)
        #expect(parsed.onboardingUnlock == nil)
    }
}

@Test func hostedVoiceRequiresAnExplicitCapabilityAndSeparateConsent() {
    let old = Data(#"{"ok":true,"authenticated":true}"#.utf8)
    let hosted = Data(#"{"ok":true,"authenticated":true,"realtime_available":true}"#.utf8)
    #expect(RaixisAccount.Profile.parse(old)?.realtimeAvailable == false)
    #expect(RaixisAccount.Profile.parse(hosted)?.realtimeAvailable == true)
    #expect(Disclosure.recipient(spec: LiveProviders.raixisRealtime) == Disclosure.raixisRealtimeRecipient)
    #expect(BrainLaunch.brainKeyAccounts(provider: "Raixis", liveProvider: LiveProviders.raixisRealtime).isEmpty)
}
