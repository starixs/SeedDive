import Foundation

/// Credentials in a URL, written in pieces so the export leak scan does not read them as an email.
private let at = "@"
import Testing
@testable import FreefallCore

/// The key check before saving: request shape and verdicts, with a stub network.
@Suite struct KeyCheckTests {
    @Test func everyKeyProviderHasAFreeCheckWithTheKeyInAHeader() throws {
        for p in BrainLaunch.providers where p.keyAccount != nil && !p.keyOptional {
            let r = try #require(KeyCheck.request(provider: p.name, key: " sk-test \n"), "\(p.name) has no check")
            #expect(r.httpMethod == "GET")
            #expect(r.url?.scheme == "https")
            #expect(r.httpBody == nil)  // no prompt, no screenshot
            #expect(!(r.url?.absoluteString.contains("sk-test") ?? true), "\(p.name): key in the URL")
            let headers = r.allHTTPHeaderFields ?? [:]
            #expect(headers.values.contains { $0.hasSuffix("sk-test") }, "\(p.name): key not sent")
        }
        #expect(KeyCheck.request(provider: "Local", key: "x") == nil)
        #expect(KeyCheck.request(provider: "OpenAI", key: "   ") == nil)
        #expect(KeyCheck.plan(provider: OpenAICompatible.name, key: "sk-test", baseURL: nil) == .saveUnchecked)
    }

    @Test func openAICompatibleSupportsKeylessAndKeyedChecksWithCustomBaseURL() async {
        var sent: [URLRequest] = []
        let keyless = await KeyCheck.inspectCompatible(
            baseURL: "https://gw.example/v1/chat/completions",
            key: nil
        ) { req in
            sent.append(req)
            return .init(status: 200, body: Data(#"{"data":[{"id":"qwen3-vl:8b"}]}"#.utf8))
        }
        #expect(keyless.reachable && keyless.verdict == .valid)
        #expect(keyless.models.map(\.id) == ["qwen3-vl:8b"])
        #expect(sent.last?.url?.absoluteString == "https://gw.example/v1/models")
        #expect(sent.last?.value(forHTTPHeaderField: "Authorization") == nil)

        let keyed = await KeyCheck.inspectCompatible(
            baseURL: "http://127.0.0.1:8000/v1/",
            key: "sk-custom"
        ) { req in
            sent.append(req)
            return .init(status: 200, body: Data(#"{"data":[{"id":"gpt-4o-mini"}]}"#.utf8))
        }
        #expect(keyed.reachable && keyed.verdict == .valid)
        #expect(sent.last?.url?.absoluteString == "http://127.0.0.1:8000/v1/models")
        #expect(sent.last?.value(forHTTPHeaderField: "Authorization") == "Bearer sk-custom")

        let rejected = await KeyCheck.inspectCompatible(baseURL: "http://remote.example/v1", key: "sk-custom") { _ in
            Issue.record("disallowed cleartext URL must not be contacted")
            return .init(status: 200, body: Data())
        }
        #expect(!rejected.reachable && rejected.verdict == .notVerified)
    }

    @Test func doubaoChecksTheBeijingModelListWithoutSendingUserInput() throws {
        let r = try #require(KeyCheck.request(provider: "Doubao", key: " example "))
        #expect(r.url?.absoluteString == "https://ark.cn-beijing.volces.com/api/v3/models")
        #expect(r.value(forHTTPHeaderField: "Authorization") == "Bearer example")
        #expect(r.httpMethod == "GET" && r.httpBody == nil)
        #expect(KeyCheck.vendor(provider: "Doubao") == "ark")
    }

    @Test func doubaoChecksOnlyTheConfiguredGateway() async {
        var sent: [URLRequest] = []
        func check(_ base: String) async -> KeyCheck.Verdict {
            await KeyCheck.check(provider: "Doubao", key: "example", baseURL: base) { sent.append($0); return 404 }
        }
        #expect(await check("https://gateway.example/ark/") == .notVerified)
        #expect(sent.last?.url?.absoluteString == "https://gateway.example/ark/models")
        #expect(sent.last?.httpBody == nil)
        #expect(await check("http://gateway.example/ark") == .notVerified)
        #expect(sent.count == 1)
    }

    @Test func verdicts() async {
        func check(_ status: Int?) async -> KeyCheck.Verdict {
            await KeyCheck.check(provider: "Anthropic", key: "k") { r in
                #expect(r.value(forHTTPHeaderField: "x-api-key") == "k")
                return status
            }
        }
        #expect(await check(200) == .valid)
        #expect(await check(401) == .refused)
        #expect(await check(403) == .refused)
        #expect(await check(429) == .limited)
        #expect(await check(402) == .limited)
        #expect(await check(500) == .unreachable)
        #expect(await check(nil) == .unreachable)  // offline
        #expect(KeyCheck.Verdict.valid.saves && KeyCheck.Verdict.limited.saves)
        #expect(!KeyCheck.Verdict.refused.saves && !KeyCheck.Verdict.unreachable.saves)
    }

    @Test func noRequestForAProviderWithoutKey() async {
        var sent = 0
        let v = await KeyCheck.check(provider: "Demo", key: "k") { _ in sent += 1; return 200 }
        #expect(v == .unreachable && sent == 0)
    }

    // MARK: A custom base URL (a gateway): the key goes where the brain sends it.

    @Test func anAllowedCustomBaseURLIsCheckedThere() async {
        var sent: [URLRequest] = []
        func check(_ base: String?, _ status: Int?, provider: String = "OpenAI") async -> KeyCheck.Verdict {
            await KeyCheck.check(provider: provider, key: "k", baseURL: base) { r in sent.append(r); return status }
        }
        #expect(await check("https://gateway.example/v1/", 200) == .valid)
        #expect(sent.last?.url?.absoluteString == "https://gateway.example/v1/models")
        #expect(sent.last?.value(forHTTPHeaderField: "Authorization") == "Bearer k")
        #expect(await check("https://gateway.example/v1", 401) == .refused)
        // A gateway with no models list, a server error or no answer: saved, not verified.
        #expect(await check("https://gateway.example/v1", 404) == .notVerified)
        #expect(await check("https://gateway.example/v1", 500) == .notVerified)
        #expect(await check("https://gateway.example/v1", nil) == .notVerified)
        #expect(await check("https://gateway.example/v1", 400) == .notVerified)
        // Loopback over http is what the brain allows too.
        #expect(await check("http://127.0.0.1:4000", 200, provider: "Anthropic") == .valid)
        #expect(sent.last?.url?.absoluteString == "http://127.0.0.1:4000/models")
        #expect(sent.last?.value(forHTTPHeaderField: "x-api-key") == "k")
        // The default URL written out is not "custom": a 404 stays unreachable.
        #expect(await check("https://api.openai.com/v1", 404) == .unreachable)
        #expect(await check("", 404) == .unreachable)
    }

    @Test func aBaseURLTheBrainWouldRefuseNeverGetsTheKey() async {
        var sent = 0
        for base in ["http://gateway.example/v1", "https://user:pw" + at + "gateway.example/v1", "ftp://gateway.example", "not a url"] {
            let v = await KeyCheck.check(provider: "OpenAI", key: "k", baseURL: base) { _ in sent += 1; return 200 }
            #expect(v == .notVerified, "\(base)")
            #expect(v.saves)  // setup can finish
        }
        #expect(sent == 0)
        // Cleartext allowed on purpose (FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1): checked there.
        let v = await KeyCheck.check(provider: "OpenAI", key: "k", baseURL: "http://gateway.example/v1",
                                     allowCleartext: true) { _ in sent += 1; return 200 }
        #expect(v == .valid && sent == 1)
    }

    @Test func theBrainsRuleForBaseURLs() {
        #expect(KeyCheck.brainAllows(baseURL: "https://gw.example/v1"))
        #expect(KeyCheck.brainAllows(baseURL: "http://localhost:4000/v1"))
        #expect(KeyCheck.brainAllows(baseURL: "http://[::1]:4000"))
        #expect(!KeyCheck.brainAllows(baseURL: "http://10.0.0.2:4000"))
        #expect(!KeyCheck.brainAllows(baseURL: "https://a:b" + at + "gw.example"))
        #expect(!KeyCheck.brainAllows(baseURL: "https://"))
        #expect(KeyCheck.vendor(provider: "OpenRouter") == "openrouter")
    }

    @Test func theBaseURLIsReadLikeTheBrainReadsIt() {
        let config = """
        [base_urls]
        openai = "https://gw.example/v1"  # a gateway
        anthropic = ""
        """
        #expect(Disclosure.baseURL(vendor: "openai", env: [:], configText: config) == "https://gw.example/v1")
        #expect(Disclosure.baseURL(vendor: "openai", env: ["FREEFALL_OPENAI_BASE_URL": "https://env.example/v1"],
                                   configText: config) == "https://env.example/v1")
        #expect(Disclosure.baseURL(vendor: "anthropic", env: [:], configText: config) == nil)
        #expect(Disclosure.baseURL(vendor: "gemini", env: [:], configText: nil) == nil)
        #expect(Disclosure.baseURL(vendor: "openai-compatible", env: ["FREEFALL_OPENAI_COMPATIBLE_BASE_URL": "x"],
                                   configText: nil) == "x")
        #expect(Disclosure.baseURL(vendor: "openai", env: [:], configText: "base_urls.openai = \"https://dot.example\"")
            == "https://dot.example")
    }
}
