import CryptoKit
import Foundation

public enum Doubao {
    public static let key = "ARK_API_KEY"
    public static let realtimeKey = "SEED_REALTIME_API_KEY"
    public static let name = "Doubao"
    public static let model = "coze-2-2-turbo-261215"
}

public enum Bailian {
    public static let key = "DASHSCOPE_API_KEY"
    public static let name = "Qwen (China)"
}

public enum OpenAICompatible {
    public static let name = "OpenAI Compatible"
    public static let vendor = "openai-compatible"
    public static let key = "OPENAI_COMPATIBLE_API_KEY"
    public static let defaultModel = ""
    public static let defaultBaseURL = "http://127.0.0.1:8000/v1"
}

/// Pure logic for starting the local brain from the app: which provider spec,
/// which keys, which command, and what to tell the user when it fails.
/// The process itself lives in FreefallClient/BrainProcess.swift.
public enum BrainLaunch {
    /// A provider the app offers, with the brain's vendor prefix and key name.
    public struct Provider: Equatable, Sendable {
        public let name: String  // shown in the UI and stored in UserDefaults
        public let vendor: String  // brain spec prefix
        public let keyAccount: String?  // Keychain account = env var name
        public let defaultModel: String
        public let keyHint: String  // where to get a key, plain words
        public let keyOptional: Bool
        /// Replays a fixed script without looking at the screen: dry run only.
        public var scripted: Bool { vendor == "fake" }

        public init(name: String, vendor: String, keyAccount: String?, defaultModel: String,
                    keyHint: String, keyOptional: Bool = false) {
            self.name = name
            self.vendor = vendor
            self.keyAccount = keyAccount
            self.defaultModel = defaultModel
            self.keyHint = keyHint
            self.keyOptional = keyOptional
        }
    }

    /// What a change of provider, model or key does to a running setup.
    public enum SettingsChange: Equatable, Sendable {
        /// Nothing is connected (first run): the next connect uses the new settings.
        case nothing
        /// A brain someone else started: reopen the session (re-applies the mode; Demo = dry run).
        case reconnect
        /// The brain the app started: stop it and start it again with the new model and keys.
        case restart
    }

    public static func settingsChange(brainRunning: Bool, sessionOpen: Bool) -> SettingsChange {
        if brainRunning { return .restart }
        return sessionOpen ? .reconnect : .nothing
    }

    public static let providers: [Provider] = [
        Provider(name: "OpenRouter", vendor: "openrouter", keyAccount: "OPENROUTER_API_KEY",
                 defaultModel: "anthropic/claude-haiku-5.5", keyHint: "One key for many models: openrouter.ai/keys"),
        Provider(name: "OpenAI", vendor: "openai", keyAccount: "OPENAI_API_KEY",
                 defaultModel: "gpt-6-luna", keyHint: "platform.openai.com/api-keys"),
        Provider(name: "Anthropic", vendor: "anthropic", keyAccount: "ANTHROPIC_API_KEY",
                 defaultModel: "claude-haiku-5-5", keyHint: "console.anthropic.com/settings/keys"),
        Provider(name: "Gemini", vendor: "gemini", keyAccount: "GEMINI_API_KEY",
                 defaultModel: "gemini-3.1-flash-lite", keyHint: "aistudio.google.com/apikey"),
        Provider(name: "Doubao", vendor: "ark", keyAccount: "ARK_API_KEY",
                 defaultModel: "coze-2-2-turbo-261215", keyHint: "Volcengine Ark (Beijing): console.volcengine.com/ark"),
        Provider(name: Bailian.name, vendor: "bailian", keyAccount: Bailian.key,
                 defaultModel: "qwen3-vl-plus", keyHint: "千问 AI 平台 · maas.qianwenaiapi.com"),
        Provider(name: "DeepSeek", vendor: "deepseek", keyAccount: "DEEPSEEK_API_KEY",
                 defaultModel: "deepseek-flash", keyHint: "platform.deepseek.com/api_keys"),
        Provider(name: OpenAICompatible.name, vendor: OpenAICompatible.vendor, keyAccount: OpenAICompatible.key,
                 defaultModel: OpenAICompatible.defaultModel,
                 keyHint: "Any OpenAI-compatible /v1 endpoint (API key optional)", keyOptional: true),
        Provider(name: "Local", vendor: "ollama", keyAccount: nil,
                 defaultModel: "qwen3-vl:4b-instruct", keyHint: "Runs on this Mac with Ollama, no key needed"),
        Provider(name: ChatGPTPlan.providerName, vendor: "chatgpt", keyAccount: nil,
                 defaultModel: "default", keyHint: "Uses your own Codex CLI (codex login), no API key"),
        Provider(name: RaixisAccount.providerName, vendor: "raixis", keyAccount: nil,
                 defaultModel: RaixisAccount.defaultModel, keyHint: "Sign in with your Raixis account (raixis.com)"),
        Provider(name: "Demo", vendor: "fake", keyAccount: nil,
                 defaultModel: "demo", keyHint: "A scripted model for a first look: no key, no network"),
    ]

    /// Providers enabled for `edition`. Open-source builds keep all entries;
    /// official packages offer Raixis only.
    public static func providers(for edition: AppEdition) -> [Provider] {
        providers.filter { edition.allows(provider: $0) }
    }

    /// Every Keychain account the app can store (Settings > Models > API keys).
    public static let jevKey = "TYPESAFE_API_KEY"
    public static var keyAccounts: [String] { providers.compactMap(\.keyAccount) + [Doubao.realtimeKey, jevKey] }

    /// Keychain accounts exposed in Settings > Models > API keys for `edition`.
    public static func keyAccounts(for edition: AppEdition) -> [String] {
        if RaixisAccount.isRaixisOnly(edition: edition) { return [] }
        return providers(for: edition).compactMap(\.keyAccount) + [Doubao.realtimeKey, jevKey]
    }

    /// Hosted planners may use an OpenAI key for separately configured speech
    /// or checks. The local planner needs only a separately selected Live key.
    public static func brainKeyAccounts(provider name: String, liveProvider: String,
                                        edition: AppEdition = .openSource) -> [String] {
        let selected = provider(named: name, edition: edition)
        if selected.vendor == "raixis" { return [] }
        if selected.vendor == "bailian" { return [Bailian.key] }
        if selected.vendor == "ark", liveProvider == LiveProviders.seedRealtime { return [Doubao.key, Doubao.realtimeKey] }
        if selected.vendor == "ark", LiveProviders.isDoubao(liveProvider) { return [Doubao.key] }
        let liveVendor = liveProvider.split(separator: ":").first.map { $0.lowercased() } ?? ""
        let liveKeyMap: [String: String] = edition.supportsOpenAI
            ? ["qwen-direct": Bailian.key,
               "gemini-live": "GEMINI_API_KEY", "gemini": "GEMINI_API_KEY", "gemini-duplex": "GEMINI_API_KEY",
               "openai-realtime": "OPENAI_API_KEY", "realtime": "OPENAI_API_KEY", "openai": "OPENAI_API_KEY"]
            : ["gemini-live": "GEMINI_API_KEY", "gemini": "GEMINI_API_KEY", "gemini-duplex": "GEMINI_API_KEY"]
        let liveKey = liveKeyMap[liveVendor]
        if selected.vendor == "ollama" { return liveKey.map { [$0] } ?? [] }
        if selected.vendor == OpenAICompatible.vendor {
            var out: [String] = []
            for a in [selected.keyAccount, liveKey].compactMap({ $0 }) where !out.contains(a) {
                out.append(a)
            }
            return out
        }
        let extraOpenAI: String? = (edition.supportsOpenAI && selected.vendor != "ark") ? "OPENAI_API_KEY" : nil
        var out: [String] = []
        for a in [selected.keyAccount, liveKey, extraOpenAI].compactMap({ $0 }) where !out.contains(a) {
            out.append(a)
        }
        return out
    }

    /// A model API key the app's own environment may carry (exported in a
    /// shell the app was opened from, or set with launchctl): any `*_API_KEY`
    /// and every Keychain account name, in any case (public #1220).
    static func isInheritedAPIKeyEnv(_ name: String) -> Bool {
        let upper = name.uppercased()
        return upper.hasSuffix("_API_KEY")
            || keyAccounts.contains(upper)
            || upper == "RAIXIS_ACCESS_TOKEN"
            || upper == "FREEFALL_RAIXIS_TEST"
            || upper.hasPrefix("STARDIVE_RAIXIS_")
            || upper.hasPrefix("SEEDDIVE_RAIXIS_")
    }

    /// Environment for the brain the app starts: the app's own environment
    /// without inherited model API keys (public #1220: the app names only the
    /// companies whose key is saved in it, so only those keys may reach its
    /// brain), plus the Keychain keys (child process only; never arguments,
    /// files or the WebSocket), plus the key names (never values) so the brain
    /// can say where its key came from, plus the exit-with-app switch: the
    /// brain quits when the app closes its stdin, so a crashed app never
    /// leaves a brain with stale keys behind. A brain started by hand keeps
    /// its own environment; this is only the app's launch.
    public static let appBaseURLsEnv = "FREEFALL_APP_BASE_URLS"

    public static func baseURLEnvName(forVendor vendor: String) -> String {
        "FREEFALL_\(vendor.uppercased().replacingOccurrences(of: "-", with: "_"))_BASE_URL"
    }

    private static let strictAllowedBaseEnv: Set<String> = [
        "HOME", "PATH", "SHELL", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
    ]

    private static let generalAllowedBaseEnv: Set<String> = strictAllowedBaseEnv.union([
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
        "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
    ])

    private static func isAllowedInheritedEnv(_ name: String, strict: Bool) -> Bool {
        guard !isInheritedAPIKeyEnv(name), name != ownerTokenEnv, name != appBaseURLsEnv else {
            return false
        }
        if strict {
            return strictAllowedBaseEnv.contains(name)
        }
        if generalAllowedBaseEnv.contains(name) { return true }
        // Retain non-secret FREEFALL_* configuration variables for open-source/dev
        // setups (including the explicitly documented pointer-server setting
        // `FREEFALL_DEXTER_KEY`), while excluding ambient secrets and secret-like
        // `FREEFALL_*_TOKEN` / `_SECRET` / `_KEY` variables.
        guard name.hasPrefix("FREEFALL_") else { return false }
        if name == "FREEFALL_DEXTER_KEY" { return true }
        let upper = name.uppercased()
        return !upper.hasSuffix("_TOKEN") && !upper.hasSuffix("_SECRET") && !upper.hasSuffix("_KEY")
    }

    public static func childEnvironment(base: [String: String], keys: [String: String],
                                        ownerToken: String? = nil, providerSpec: String = "",
                                        extraEnv: [String: String] = [:], edition: AppEdition = .current) -> [String: String] {
        let strict = edition == .official
            || providerSpec.hasPrefix("bailian:")
            || providerSpec.hasPrefix("ark:")
            || providerSpec.hasPrefix("raixis:")
        var env = base.filter { isAllowedInheritedEnv($0.key, strict: strict) }
        if providerSpec.hasPrefix("bailian:") { env["FREEFALL_BAILIAN_PLATFORM"] = "qianwen" }
        let given = edition == .official || providerSpec.hasPrefix("raixis:") ? [:] : keys.filter { !$0.value.isEmpty }
        for (k, v) in given { env[k] = v }
        for (k, v) in extraEnv where !v.isEmpty && !isInheritedAPIKeyEnv(k) && k != ownerTokenEnv {
            if edition == .official && (k == appBaseURLsEnv || k.uppercased().hasSuffix("_BASE_URL")) {
                continue
            }
            env[k] = v
        }
        // Derive policy from the bundle even when the child uses a development
        // interpreter. Shell and per-model settings cannot select the edition.
        env["STARDIVE_EDITION"] = edition.rawValue
        if let ownerToken { env[ownerTokenEnv] = ownerToken }
        env["FREEFALL_APP_KEYS"] = given.keys.sorted().joined(separator: ",")
        if RaixisAccount.testGateway { env["FREEFALL_RAIXIS_TEST"] = "1" }
        env["FREEFALL_EXIT_WITH_APP"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        return env
    }

    /// The brain reads its owner token from here once at start and removes
    /// it from its environment (public #958).
    public static let ownerTokenEnv = "FREEFALL_OWNER_TOKEN"

    /// A fresh owner token for each brain the app starts: 32 random bytes
    /// as hex. The app sends it in session.create so the brain knows the
    /// session is the app that started it, the only client whose Drive
    /// consent, confirmations and Live provider count as the user's
    /// settings. Kept in memory only: never in arguments, files or logs.
    public static func newOwnerToken() -> String {
        var rng = SystemRandomNumberGenerator()  // the system CSPRNG
        return (0..<32).map { _ in String(format: "%02x", UInt8.random(in: 0...255, using: &rng)) }.joined()
    }

    /// Who signs an owner proof. The two labels keep the app's proof from
    /// being replayed as the brain's (src/freefall/server/__init__.py).
    public enum OwnerRole: String, Sendable {
        case app = "freefall owner app\n"
        case brain = "freefall owner brain\n"
    }

    /// hex HMAC-SHA256(token, role + nonce). The token never crosses the
    /// socket: the app sends a fresh nonce and its proof in session.create,
    /// and opens nothing to a brain whose session.created lacks the brain's.
    public static func ownerProof(token: String, role: OwnerRole, nonce: String) -> String {
        let mac = HMAC<SHA256>.authenticationCode(for: Data((role.rawValue + nonce).utf8),
                                                  using: SymmetricKey(data: Data(token.utf8)))
        return mac.map { String(format: "%02x", $0) }.joined()
    }

    public static let serviceSettingsPath = tr("设置 → 高级与关于 → 运行服务", "Settings > Advanced & About > Desktop service")

    /// What the app says when another program holds the port of the brain it
    /// would start. That program gets no session.
    public static func foreignListenerNote(url: String) -> String {
        let place = localEndpoint(url).map { tr("端口 \($0.port)", "port \($0.port)") } ?? tr("服务端口", "the service port")
        return tr(
            "另一个程序启动的 StarDive 服务正在使用\(place)，本应用未连接。请退出该服务。"
                + "若要使用自己启动的服务，请在「\(serviceSettingsPath)」关闭「自动启动本机服务」。",
            "Another program started the StarDive service on \(place), so StarDive did not connect. "
                + "Quit that service. To use a service you started yourself, turn off “Start the local service automatically” "
                + "in \(serviceSettingsPath).")
    }

    /// Report only the ports that fit in the fallback search.
    public static func portsTakenMessage(port: Int, count: Int) -> String {
        let command = "lsof -nP -iTCP:\(port) -sTCP:LISTEN"
        let occupied: String
        if port == 65535 {
            occupied = tr("端口 65535 已被占用", "Port 65535 is in use")
        } else if count > 65535 - port {
            occupied = tr("端口 \(port) 至 65535 均已被占用", "Ports \(port) through 65535 are in use")
        } else {
            occupied = tr("端口 \(port) 和之后的 \(count) 个端口正被其他程序占用",
                          "Port \(port) and the next \(count) are used by other programs")
        }
        let quit = port == 65535 ? "退出该程序" : "退出其中一个程序"
        return tr(
            "\(occupied)，StarDive 无法启动运行服务。"
                + "请用 \(command) 查看占用情况并\(quit)，或在「\(serviceSettingsPath)」更改端口。",
            "\(occupied), so StarDive's desktop service could not start. "
                + "Run \(command) to see which program to quit, or set another port in \(serviceSettingsPath).")
    }

    /// What the app says when auto-start is on but the brain it started is
    /// not there to prove itself; it opens no session then.
    public static let ownBrainMissingNote = tr(
        "StarDive 启动的服务已停止，应用未连接。请重试。若要使用自己启动的服务，请在「\(serviceSettingsPath)」关闭「自动启动本机服务」。",
        "The service StarDive started is not running, so StarDive did not connect. Retry, "
            + "or to use a service you started yourself, turn off “Start the local service automatically” in \(serviceSettingsPath).")

    /// Constant-time comparison of two proofs.
    public static func proofsMatch(_ a: String, _ b: String) -> Bool {
        let x = Array(a.utf8), y = Array(b.utf8)
        guard x.count == y.count else { return false }
        return zip(x, y).reduce(UInt8(0)) { $0 | ($1.0 ^ $1.1) } == 0
    }

    /// In-memory fingerprint of the keys a brain was started with, so a
    /// changed key restarts it. Hasher is seeded per process; never persisted.
    public static func fingerprint(_ keys: [String: String]) -> Int {
        var h = Hasher()
        for (k, v) in keys.filter({ !$0.value.isEmpty }).sorted(by: { $0.key < $1.key }) {
            h.combine(k)
            h.combine(v)
        }
        return h.finalize()
    }

    /// Plain words when the app talks to a brain it did not start: keys saved
    /// in the app are not pushed to it.
    public static func externalBrainNote(brainURL: String, provider name: String, keySaved: Bool) -> String {
        let p = provider(named: name)
        var note = tr("正在连接外部服务 \(brainURL)。", "Using the brain already running at \(brainURL).")
        if let account = p.keyAccount, keySaved {
            note += tr("应用内保存的 \(p.name) 密钥不会同步给外部服务，外部服务需自行配置 \(account)。",
                       " Your \(p.name) key is saved in StarDive, but this brain was started outside the app and uses its own environment (\(account)).")
        }
        return note
    }

    /// Auth schemes beyond Bearer and Basic (src/freefall/redact.py
    /// `_AUTH_SCHEMES`): after `Authorization:` the token is the word after
    /// the scheme.
    static let authSchemes = #"(?:Token|ApiKey|API-Key|OAuth|Digest|Negotiate|Hawk|Mutual|HOBA|MAC|HMAC|AWS4-HMAC-SHA256|SCRAM-SHA-[0-9]+)"#

    /// The same shapes as the brain's `redact.py` `_PATTERNS`, plus Groq
    /// (`gsk_`), xAI (`xai-`), GitHub (`ghp_`/`github_pat_`), AWS (`AKIA`),
    /// cookies, and OAuth/password secrets: (pattern, template, case-insensitive).
    static let redactPatterns: [(String, String, Bool)] = [
        (#"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{6,}"#, "$1 [redacted]", true),
        (#"(authorization"?\s*[:=]\s*"?"# + authSchemes + #"\s+)[^\s"',;&}]{6,}"#, "$1[redacted]", true),
        (#"(authorization"?\s*[:=]\s*"?)(?!\s*(?:(?:Bearer|Basic)|"# + authSchemes + #")\b)[^\r\n"']+"#,
         "$1[redacted]", true),
        (#"(\b(?:set-cookie|cookie)"?\s*[:=]\s*"?)[^\r\n"']+"#, "$1[redacted]", true),
        (#"([?&;](?:key|api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|owner[_-]?token|client[_-]?secret|password|passwd|token|secret|sig|signature"#
            + #"|x-amz-signature|x-amz-security-token|x-amz-credential|x-goog-signature|x-goog-credential)=)"#
            + #"[^&\s"'<>]+"#, "$1[redacted]", true),
        (#"((?:x-goog-api-key|x-api-key|api[_-]?key|access[_-]?token|authorization)"?\s*[:=]\s*"?)"#
            + #"(?!Bearer\b|Basic\b|"# + authSchemes + #"\b)[^\s"',;&}]{6,}"#, "$1[redacted]", true),
        (#"(\b(?:refresh[_-]?token|id[_-]?token|owner[_-]?token|client[_-]?secret|password|passwd)"?\s*[:=]\s*"?)[^\s"',;&}\r\n]+"#,
         "$1[redacted]", true),
        (#"(\btoken"?\s*[:=]\s*"?)[^\s"',;&}\r\n]{6,}"#, "$1[redacted]", true),
        (#"(\b(?:signature|accountkey|sharedaccesskey|sharedaccesssignature)"?\s*=\s*"?)[^\s"',;&}]{6,}"#,
         "$1[redacted]", true),
        (#"\bsk-[A-Za-z0-9_\-]{8,}"#, "[redacted]", false),
        (#"\bgsk_[A-Za-z0-9]{16,}"#, "[redacted]", false),
        (#"\bxai-[A-Za-z0-9]{16,}"#, "[redacted]", false),
        (#"\bxox[abposr]-[A-Za-z0-9\-]{8,}"#, "[redacted]", false),
        (#"\bvck_[A-Za-z0-9_\-]{16,}"#, "[redacted]", false),
        (#"\bgh[pousr]_[A-Za-z0-9_]{20,}"#, "[redacted]", false),
        (#"\bgithub_pat_[A-Za-z0-9_]{20,}"#, "[redacted]", false),
        (#"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"#, "[redacted]", false),
        (#"\bAIza[0-9A-Za-z_\-]{30,}"#, "[redacted]", false),
        (#"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"#, "[redacted]", false),
    ]

    // Cache only immutable rules, never the matched text or caller-supplied secrets.
    private static let redactions = redactPatterns.map { pattern, replacement, insensitive in
        let regex = try? NSRegularExpression(pattern: pattern, options: insensitive ? .caseInsensitive : [])
        return (pattern, replacement, insensitive, regex)
    }

    /// user:password@ in a URL (a proxy URL in a connection error): from the
    /// first "://" to the last "@" of the whitespace-free token, as the
    /// brain does (the password may hold "/" or "@"). The host stays.
    static func scrubURLCredentials(_ text: String) -> String {
        guard text.contains("://") else { return text }
        var out = ""
        var token = ""
        func flush() {
            if let scheme = token.range(of: "://"), let at = token.range(of: "@", options: .backwards),
               at.lowerBound > scheme.upperBound {
                out += token[..<scheme.upperBound] + "[redacted]" + token[at.lowerBound...]
            } else {
                out += token
            }
            token = ""
        }
        for ch in text {
            if ch.isWhitespace {
                flush()
                out.append(ch)
            } else {
                token.append(ch)
            }
        }
        flush()
        return out
    }

    /// Scrub key values and common token shapes from text shown in the UI or
    /// copied into a report. `secrets` are replaced longest first, so a key
    /// that starts with a shorter one never leaves its tail visible.
    public static func redact(_ text: String, secrets: [String]) -> String {
        var t = text
        for s in Set(secrets).filter({ $0.count >= 8 }).sorted(by: { $0.count > $1.count }) {
            t = t.replacingOccurrences(of: s, with: "[redacted]")
        }
        t = scrubURLCredentials(t)
        for (p, r, ci, regex) in redactions {
            if let regex {
                let range = NSRange(location: 0, length: t.utf16.count)
                t = regex.stringByReplacingMatches(in: t, range: range, withTemplate: r)
            } else {
                t = t.replacingOccurrences(of: p, with: r, options: ci ? [.regularExpression, .caseInsensitive] : .regularExpression)
            }
        }
        return t
    }

    /// Every Keychain account a key may be saved under: each provider's, the
    /// Live models' and any other the app stored (`stored`, read from the
    /// Keychain). A report scrubs them all: an older brain log may come from
    /// another provider than the one selected now.
    public static func everyKeyAccount(stored: [String]) -> [String] {
        var out: [String] = []
        let known = keyAccounts + ["GEMINI_API_KEY", "OPENAI_API_KEY"]
        for a in known + stored where !a.isEmpty && !out.contains(a) { out.append(a) }
        return out
    }

    public static func provider(named name: String, edition: AppEdition = .openSource) -> Provider {
        if name == "Doubao (Ark)" { return provider(named: Doubao.name, edition: edition) }
        let available = providers(for: edition)
        if !edition.allows(providerName: name) {
            return available.first { $0.name.lowercased() == edition.fallbackProvider.lowercased() } ?? available[0]
        }
        return available.first { $0.name.lowercased() == name.lowercased() }
            ?? available.first { $0.name.lowercased() == edition.fallbackProvider.lowercased() }
            ?? available[0]
    }

    /// What to run once before the Local model works: the exact `ollama pull`
    /// for the model that will be used (the default when the field is empty).
    /// StarDive never downloads it, so the onboarding names the command.
    public static func localPullHint(model: String) -> String {
        let m = model.trimmingCharacters(in: .whitespacesAndNewlines)
        let local = provider(named: "Local")
        let name = m.isEmpty ? local.defaultModel : m
        let size = name == local.defaultModel ? " (a 3.3 GB download)" : ""
        return "Ollama on this Mac. No key, no cloud. Install Ollama, then run ollama pull \(name) once in "
            + "Terminal\(size). StarDive never downloads it for you."
    }

    /// "OpenRouter" + "google/gemini-3.1-flash-lite" -> "openrouter:google/gemini-3.1-flash-lite".
    public static func spec(provider name: String, model: String, edition: AppEdition = .openSource) -> String {
        let p = provider(named: name, edition: edition)
        if !edition.allows(providerName: name) { return "\(p.vendor):\(p.defaultModel)" }
        let m = model.trimmingCharacters(in: .whitespacesAndNewlines)
        return "\(p.vendor):\(m.isEmpty ? p.defaultModel : m)"
    }

    /// An absolute WebSocket endpoint from the app's Brain settings.
    /// Plain `ws://` is allowed only for loopback addresses on this Mac; remote
    /// brains must use TLS (`wss://`) so frames, text and audio are never sent in cleartext.
    public static func sessionURL(_ value: String) -> URL? {
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(), ["ws", "wss"].contains(scheme),
              let host = components.host, !host.isEmpty,
              components.fragment == nil,
              components.port.map({ (1...65535).contains($0) }) ?? true
        else { return nil }
        if scheme == "ws" {
            let bare = host.hasSuffix(".") ? String(host.dropLast()) : host
            guard Disclosure.isLoopback(host: bare) else { return nil }
        }
        return components.url
    }

    /// Host and port when the brain URL points at this Mac (the only case the app starts a brain).
    public static func localEndpoint(_ urlString: String) -> (host: String, port: Int)? {
        guard let u = URL(string: urlString), let host = u.host?.lowercased(),
              ["127.0.0.1", "localhost", "::1"].contains(host) else { return nil }
        return (host == "localhost" ? "127.0.0.1" : host, u.port ?? 8765)
    }

    /// Where `make app` / `scripts/install.sh` recorded the brain.
    public struct Install: Codable, Equatable, Sendable {
        public var python: String?
        public var root: String?
        public init(python: String? = nil, root: String? = nil) {
            self.python = python
            self.root = root
        }
    }

    public struct Command: Equatable, Sendable {
        public var executable: String
        public var arguments: [String]
        /// True for the brain shipped inside StarDive.app (the DMG build).
        public var bundled = false
    }

    /// The brain shipped inside StarDive.app by scripts/build_dmg.sh: a
    /// relocatable CPython with the pinned brain in its site-packages.
    public static let bundledBrainDir = "Contents/Resources/brain"
    public static func bundledPython(bundlePath: String) -> String {
        bundlePath + "/" + bundledBrainDir + "/python/bin/python3"
    }
    /// Stdlib-only bootstrapper shipped next to the bundled Python so verified
    /// brain hotfixes load from the user's private folder without mutating the
    /// signed `.app` bundle.
    public static func bundledBoot(bundlePath: String) -> String {
        bundlePath + "/" + bundledBrainDir + "/boot.py"
    }

    /// Flags for the bundled interpreter: -I isolates it from the user's
    /// Python (no PYTHON* variables, user site-packages or current folder on
    /// the path), -B never writes bytecode into the signed bundle (it ships
    /// compiled), -u keeps the log unbuffered (-I ignores PYTHONUNBUFFERED).
    public static let bundledFlags = ["-I", "-B", "-u"]

    public enum LaunchError: Error, Equatable {
        case notInstalled
    }

    /// The repo root when the app runs from `<root>/app/build/StarDive.app`.
    public static func rootNextTo(bundlePath: String) -> String {
        URL(fileURLWithPath: bundlePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().path
    }

    /// Voice settings for the brain the app starts. `local` keeps the audio on
    /// this Mac: speech-to-text goes to a Whisper server on 127.0.0.1 (the
    /// brain refuses any other host). `language` is an ISO 639-1 code, "" =
    /// detect. Command and setting names stay English whatever it is.
    public struct Voice: Equatable, Sendable {
        public var local: Bool
        public var language: String
        /// A speech model the brain runs on this Mac (LocalSpeechModel id),
        /// "" = none. When set it is the speech-to-text, whatever `local` says.
        public var model: String
        public init(local: Bool = false, language: String = "", model: String = "") {
            self.local = local
            self.language = language
            self.model = model
        }

        public static let localSTT = "whisper-local"
        public static let localURL = "http://127.0.0.1:8178/v1"

        /// Shown in Settings > Voice; English names, codes as Whisper takes them.
        public static let languages: [(code: String, name: String)] = [
            ("", "Detect automatically"), ("en", "English"), ("es", "Spanish"), ("fr", "French"),
            ("de", "German"), ("pt", "Portuguese (Brazil)"), ("ar", "Arabic"), ("hi", "Hindi"),
            ("zh", "Chinese"), ("ja", "Japanese"), ("ko", "Korean"), ("ru", "Russian"),
        ]

        /// Extra `serve` arguments. Only known codes pass, so a stored value
        /// can never inject another flag.
        public var serveArguments: [String] {
            var out: [String] = []
            if let m = LocalSpeechModel.named(model) {
                out += ["--stt", m.id]  // a speech model the brain runs itself
            } else if local {
                out += ["--stt", Self.localSTT]
            }
            if Self.languages.contains(where: { $0.code == language && !$0.code.isEmpty }) {
                out += ["--stt-language", language]
            }
            return out
        }

        /// Whether the disclosure may say "your voice stays on this Mac" and
        /// leave out the Live model's company. The setting alone is not
        /// enough (a brain someone else started ignores it, and our own may
        /// not have restarted yet): true only when the connected brain
        /// reported local speech-to-text (`session.created.voice_local`).
        /// Before it reports, or for an older brain, false.
        public static func staysLocal(brainReported: Bool?) -> Bool { brainReported == true }
    }

    /// Pick the command: the brain bundled in the app (DMG build), then the
    /// recorded venv Python, then the venv next to the app, then `uv run` in
    /// the repo. `exists` is injected for tests. The model goes as
    /// `--app-provider`: a model the user's config file names for the same
    /// service wins over the app's default (public #1276).
    public static func command(install: Install?, bundlePath: String, uvCandidates: [String],
                               host: String, port: Int, providerSpec: String, extraArguments: [String] = [],
                               patchRoot: String? = nil, exists: (String) -> Bool) throws -> Command {
        let serve = ["-m", "freefall.cli", "serve", "--host", host, "--port", String(port), "--app-provider", providerSpec]
            + extraArguments
        return try pythonCommand(serve, install: install, bundlePath: bundlePath, uvCandidates: uvCandidates,
                                 useBoot: true, patchRoot: patchRoot, exists: exists)
    }

    /// Any `stardive-client` subcommand (Settings > Voice runs `speech-model`), with the
    /// same Python as the brain: the one bundled in the app first.
    public static func tool(install: Install?, bundlePath: String, uvCandidates: [String], arguments: [String],
                            patchRoot: String? = nil, exists: (String) -> Bool) throws -> Command {
        try pythonCommand(["-m", "freefall.cli"] + arguments, install: install, bundlePath: bundlePath,
                          uvCandidates: uvCandidates, useBoot: true, patchRoot: patchRoot, exists: exists)
    }

    /// The same interpreter search for any `python ARGS` (the updater runs
    /// `-m freefall.cli update ...` with `useBoot: false` so it always uses the
    /// immutable bundled interpreter).
    public static func pythonCommand(_ pythonArguments: [String], install: Install?, bundlePath: String,
                                     uvCandidates: [String], useBoot: Bool = true, patchRoot: String? = nil,
                                     exists: (String) -> Bool) throws -> Command {
        let cli = pythonArguments
        let bundled = bundledPython(bundlePath: bundlePath)
        if exists(bundled) {
            let boot = bundledBoot(bundlePath: bundlePath)
            if useBoot && exists(boot) {
                var bootArgs = [boot]
                if let patchRoot, !patchRoot.isEmpty {
                    bootArgs += ["--patch-root", patchRoot]
                }
                return Command(executable: bundled, arguments: bundledFlags + bootArgs + cli, bundled: true)
            }
            return Command(executable: bundled, arguments: bundledFlags + cli, bundled: true)
        }
        let nearRoot = rootNextTo(bundlePath: bundlePath)
        let roots = [install?.root, nearRoot].compactMap { $0 }.filter { exists($0 + "/pyproject.toml") }
        let pythons = [install?.python] + roots.map { $0 + "/.venv/bin/python" }
        if let py = pythons.compactMap({ $0 }).first(where: exists) {
            return Command(executable: py, arguments: cli)
        }
        if let root = roots.first, let uv = uvCandidates.first(where: exists) {
            return Command(executable: uv, arguments: ["run", "--quiet", "--project", root, "python"] + cli)
        }
        throw LaunchError.notInstalled
    }

    public static let notInstalledMessage = tr(
        "未找到 StarDive 内置运行服务，请重新下载安装包或执行 make app。",
        "StarDive could not find its brain. In the StarDive folder, run: make app"
    )

    /// Turn the tail of the brain's log into one plain sentence. `bundled`:
    /// the brain shipped inside the app, so the fix is a fresh download, not
    /// `make app`.
    public static func explain(logTail: String, port: Int, bundled: Bool = false) -> String {
        let t = logTail
        if bundled && (t.contains("No module named") || t.contains("ModuleNotFoundError")
            || t.contains("Library not loaded") || t.contains("code signature")) {
            return tr("StarDive 内置服务已损坏，请重新下载并替换应用。",
                      "StarDive's built-in brain is damaged. Download StarDive again and replace the app.")
        }
        if t.contains("No module named") || t.contains("ModuleNotFoundError") {
            return tr("运行服务的 Python 环境不完整，请在项目目录运行 make app。",
                      "The brain's Python setup is incomplete. In the StarDive folder, run: make app")
        }
        if t.contains("already in use") || t.contains("Address already in use") || t.contains("Errno 48") {
            return tr("端口 \(port) 已被其他程序占用，请退出占用程序或在「\(serviceSettingsPath)」切换端口。",
                      "Port \(port) is taken by another program. Quit it, or change the brain URL in Settings.")
        }
        if t.contains("must be private") {
            return tr("目录 ~/.stardive 权限过宽，请运行 chmod 700 ~/.stardive。",
                      "The folder ~/.stardive is shared with other users. Run: chmod 700 ~/.stardive")
        }
        if t.contains("requires a different Python") || t.contains("SyntaxError") {
            return tr("运行服务需要 Python 3.11 或更高版本，请运行 make app。",
                      "The brain needs Python 3.11 or newer. Run: make app")
        }
        let last = t.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }.last { !$0.isEmpty }
        if let last, !last.isEmpty {
            return tr("本机服务已退出，请查看 ~/Library/Logs/StarDive/brain.log。",
                      "The brain stopped: \(last.prefix(160))")
        }
        return tr("本机服务未能启动，请查看 ~/Library/Logs/StarDive/brain.log。",
                  "The brain did not start. See ~/Library/Logs/StarDive/brain.log")
    }
}
