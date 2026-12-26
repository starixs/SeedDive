import Foundation
import FreefallClient
import FreefallCore
import SwiftUI

/// The trusted `codex` and how it runs: trimmed environment, home folder.
struct CodexLaunch: Equatable {
    var codex: String
    var env: [String: String]
    var home: String
}

/// "Use my ChatGPT plan" for Settings and onboarding. Off by default: it is
/// on only while the provider is ChatGPT plan, which the user picks.
extension AppState {
    var useChatGPTPlan: Bool { edition.supportsChatGPTPlan && provider == ChatGPTPlan.providerName }

    func setUseChatGPTPlan(_ on: Bool) {
        if on && !edition.supportsChatGPTPlan { return }
        guard on != useChatGPTPlan else { return }
        if on {
            defaults.set(provider, forKey: "providerBeforeChatGPT")
            defaults.set(model, forKey: "modelBeforeChatGPT")
            provider = ChatGPTPlan.providerName
            model = BrainLaunch.provider(named: provider, edition: edition).defaultModel
        } else {
            // Never back to the Demo model: the user already chose a real one.
            let before = defaults.string(forKey: "providerBeforeChatGPT")
            provider = ModelChoice.providerAfterChatGPTOff(previous: before, edition: edition)
            model = (provider == before ? defaults.string(forKey: "modelBeforeChatGPT") : nil)
                ?? ModelChoice.preselectedModel(provider: provider, edition: edition)
        }
        brainSettingsChanged()
    }

    /// What the popover offers while the selected model cannot do real work
    /// (the Demo model, or a provider with no key): the ChatGPT plan when the
    /// Codex CLI is signed in, else a provider whose key is saved, else Settings.
    var modelOffer: ModelChoice.Offer? {
        ModelChoice.offer(provider: provider, chatgpt: edition.supportsChatGPTPlan ? chatgptSignIn : .missing,
                          keySaved: keyIsSaved, edition: edition)
    }

    /// The offer's button. Returns false when there is nothing to switch to
    /// (the caller opens Settings > Models). A new company gets the
    /// disclosure again before any frame goes to it (connect() waits for it).
    @discardableResult
    func acceptModelOffer() -> Bool {
        guard let name = modelOffer?.provider else { return false }
        if name == ChatGPTPlan.providerName {
            setUseChatGPTPlan(true)
        } else {
            provider = name
            model = ModelChoice.preselectedModel(provider: name, edition: edition)
            brainSettingsChanged()
        }
        if session == nil { connect() }
        return true
    }

    /// A key was saved for `account`. On the Demo model this selects that
    /// key's provider, so Demo never silently stays on; then the brain restarts.
    func keySaved(account: String) {
        AppState.keyPresence.clear()
        if let name = ModelChoice.providerAfterSavingKey(current: provider, account: account, edition: edition) {
            provider = name
            model = ModelChoice.preselectedModel(provider: name, edition: edition)
        }
        brainSettingsChanged()
    }

    /// A saved key was removed from the Keychain (e.g. switching an OpenAI-compatible endpoint to keyless).
    func keyRemoved(account: String) {
        AppState.keyPresence.clear()
        if let service = KeyCheck.provider(forKeyAccount: account, edition: edition) {
            invalidateModelDiscovery(for: service.name)
        }
        brainSettingsChanged()
    }

    /// Look for the Codex CLI and ask it whether it is signed in. Runs only
    /// `codex login status`; its output becomes a category and is dropped.
    /// Codex's own credential files are never opened.
    func checkChatGPTPlan(then done: (() -> Void)? = nil) {
        guard edition.supportsChatGPTPlan else {
            chatgptSignIn = .missing
            done?()
            return
        }
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let result: ChatGPTPlan.SignIn
            if let launch = Self.codexLaunch() {
                result = Self.loginStatus(launch.codex, env: launch.env, home: launch.home)
            } else {
                result = .missing
            }
            DispatchQueue.main.async {
                self?.chatgptSignIn = result
                done?()
            }
        }
    }

    /// The trusted `codex` on this Mac and the trimmed environment it runs
    /// with (no keys, trusted PATH folders only); nil when it is not installed.
    static func codexLaunch() -> CodexLaunch? {
        let env = ProcessInfo.processInfo.environment
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let nvm = (try? FileManager.default.contentsOfDirectory(atPath: home + "/.nvm/versions/node"))?
            .map { "\(home)/.nvm/versions/node/\($0)/bin" } ?? []
        guard let codex = ChatGPTPlan.find(path: env["PATH"], home: home, explicit: env["FREEFALL_CODEX_BIN"],
                                           nvmBins: nvm, isTrusted: { ChatGPTPlan.trustedExecutable($0) }) else { return nil }
        return CodexLaunch(codex: codex, env: ChatGPTPlan.childEnvironment(env, codex: codex, home: home, nvmBins: nvm),
                           home: home)
    }

    // MARK: - Sign in with ChatGPT

    /// "Sign in with ChatGPT": runs `codex login` for the user (Codex opens
    /// its sign-in page in the browser and keeps its own sign-in; the app
    /// never sees a token), then reads `codex login status`. With a ChatGPT
    /// sign-in the ChatGPT plan is selected, or, when it already was, the
    /// brain restarts so the next request uses the new sign-in at once.
    func signInToChatGPT() {
        guard edition.supportsChatGPTPlan else { return }
        if case .waiting = chatgptSigningIn { return }
        guard let launch = findCodex() else {
            chatgptSignIn = .missing
            chatgptSigningIn = .failed(tr("未安装 Codex CLI，请先安装后再登录。", "The Codex CLI is not installed. Install it (github.com/openai/codex), then sign in here."))
            return
        }
        chatgptSigningIn = .waiting(page: nil)
        var cancelled = false
        var loginEnded = false
        var abandoned = false  // cancelled while only the status check ran
        let cancel = runCodexLogin(launch, { [weak self] page in
            guard let self, case .waiting = self.chatgptSigningIn else { return }
            self.chatgptSigningIn = .waiting(page: page)
        }, { [weak self] exitCode, timedOut in
            loginEnded = true
            guard let self, !abandoned else { return }
            self.checkCodexSignIn { [weak self] in
                guard let self, !abandoned else { return }
                self.cancelChatGPTSignIn = nil
                let after = self.chatgptSignIn
                if let why = ChatGPTPlan.signInFailure(exitCode: exitCode, timedOut: timedOut, cancelled: cancelled, after: after) {
                    self.chatgptSigningIn = .failed(why)
                    return
                }
                self.chatgptSigningIn = .idle
                self.useNewChatGPTSignIn()
            }
        })
        guard case .waiting = chatgptSigningIn else { return }  // it already ended
        cancelChatGPTSignIn = { [weak self] in
            cancelled = true
            guard loginEnded else { cancel(); return }
            // codex login is over and only `codex login status` runs, which may
            // hang: stop waiting for it now and ignore its late answer.
            abandoned = true
            self?.cancelChatGPTSignIn = nil
            self?.chatgptSigningIn = .failed(tr("已取消登录。", "Sign-in cancelled."))
        }
    }

    /// The sign-in worked: select the plan, or restart a brain already on it
    /// so the Codex app-server it keeps reads the new sign-in (public #1533).
    func useNewChatGPTSignIn() {
        if !agentAccounts.isEmpty { agentAccounts[.codex] = .signedIn }  // onboarding's list shows it at once
        if !useChatGPTPlan {
            setUseChatGPTPlan(true)
        } else if brainIsRunning() {
            restartBrainForNewSignIn()
        }
    }

    /// Runs `codex login` in the background with the trimmed environment,
    /// its output read only for the sign-in link (never kept), stopped
    /// after `ChatGPTPlan.signInTimeout`. The output buffer and flags are
    /// shared by the pipe reader, the timer and the exit handler, so they sit
    /// behind a lock; the last read never blocks, so a child that keeps the
    /// pipe open cannot hang the exit.
    static func codexLogin(_ launch: CodexLaunch, page: @escaping (URL) -> Void,
                           done: @escaping (Int32?, Bool) -> Void) -> () -> Void {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: launch.codex)
        p.arguments = ChatGPTPlan.signInArguments
        p.environment = launch.env
        p.currentDirectoryURL = URL(fileURLWithPath: launch.home)
        p.standardInput = FileHandle.nullDevice
        let out = Pipe()
        p.standardOutput = out
        p.standardError = out
        let state = LoginOutput()
        out.fileHandleForReading.readabilityHandler = { h in
            let chunk = h.availableData
            guard !chunk.isEmpty, let url = state.add(chunk) else { return }
            DispatchQueue.main.async { page(url) }
        }
        let timer = DispatchWorkItem { [weak p] in  // never keeps the process for the whole timeout
            guard let p, p.isRunning else { return }
            state.markTimedOut()
            stop(p)
        }
        p.terminationHandler = { proc in
            timer.cancel()
            out.fileHandleForReading.readabilityHandler = nil
            // Whatever it printed last (it may exit before the handler read it).
            let url = state.add(Self.readAvailable(out.fileHandleForReading), last: true)
            try? out.fileHandleForReading.close()
            let code = proc.terminationStatus
            let timedOut = state.timedOut
            DispatchQueue.main.async {
                if let url { page(url) }
                done(code, timedOut)
            }
        }
        do {
            try p.run()
        } catch {
            out.fileHandleForReading.readabilityHandler = nil
            try? out.fileHandleForReading.close()
            DispatchQueue.main.async { done(nil, false) }
            return {}
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + ChatGPTPlan.signInTimeout, execute: timer)
        return { stop(p) }
    }

    /// SIGTERM, then SIGKILL when the process still runs after `grace`
    /// seconds, so a Codex that ignores SIGTERM cannot keep running.
    static func stop(_ p: Process, grace: TimeInterval = 3) {
        guard p.isRunning else { return }
        p.terminate()
        let pid = p.processIdentifier
        DispatchQueue.global().asyncAfter(deadline: .now() + grace) {
            if p.isRunning { kill(pid, SIGKILL) }
        }
    }

    /// What is in the pipe now, at most 8 KB, without waiting for its end.
    static func readAvailable(_ h: FileHandle, limit: Int = 8 * 1024) -> Data {
        let fd = h.fileDescriptor
        let flags = fcntl(fd, F_GETFL)
        guard flags >= 0, fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 else { return Data() }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while data.count < limit {
            let n = read(fd, &buffer, min(buffer.count, limit - data.count))
            if n <= 0 { break }  // end, nothing more yet (EAGAIN), or an error
            data.append(buffer, count: n)
        }
        return data
    }

    /// Onboarding's agent page: run every agent CLI's own status command at
    /// once (`codex login status`, `claude auth status`, `agy login --status`),
    /// each with its own deadline. Only categories are kept; no credential
    /// file of any of them is opened. Codex's answer also updates the ChatGPT plan state.
    func checkAgentAccounts() {
        guard edition.supportsLocalAgentAccounts else {
            agentAccounts = [:]
            return
        }
        let id = beginAgentAccountCheck()
        let report: @Sendable (AgentCLI, AgentAccount) -> Void = { [weak self] cli, account in
            DispatchQueue.main.async { [weak self] in self?.receiveAgentAccount(account, for: cli, check: id) }
        }
        DispatchQueue.global(qos: .userInitiated).async {
            let env = ProcessInfo.processInfo.environment
            let home = FileManager.default.homeDirectoryForCurrentUser.path
            let nvm = (try? FileManager.default.contentsOfDirectory(atPath: home + "/.nvm/versions/node"))?
                .map { "\(home)/.nvm/versions/node/\($0)/bin" } ?? []
            _ = AgentAccounts.detect(env: env, home: home, nvmBins: nvm, onResult: report)
        }
    }

    func beginAgentAccountCheck() -> UUID {
        let id = UUID()
        agentAccountCheckID = id
        agentAccounts = Dictionary(uniqueKeysWithValues: AgentCLI.allCases.map { ($0, AgentAccount.checking) })
        return id
    }

    /// A new check or a completed sign-in supersedes the older probe.
    func receiveAgentAccount(_ account: AgentAccount, for cli: AgentCLI, check id: UUID) {
        guard id == agentAccountCheckID, agentAccounts[cli] == .checking else { return }
        agentAccounts[cli] = account
        guard cli == .codex else { return }
        switch account {
        case .signedIn: chatgptSignIn = .chatgpt
        case .apiKeyOnly: chatgptSignIn = .apiKey
        case .signedOut: chatgptSignIn = .signedOut
        case .missing: chatgptSignIn = .missing
        default: chatgptSignIn = .unknown
        }
    }

    private static func loginStatus(_ codex: String, env: [String: String], home: String) -> ChatGPTPlan.SignIn {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: codex)
        p.arguments = ["login", "status"]
        p.environment = env  // trimmed: no keys, trusted PATH folders only
        p.currentDirectoryURL = URL(fileURLWithPath: home)
        let out = Pipe()
        p.standardOutput = out
        p.standardError = out
        p.standardInput = FileHandle.nullDevice
        do { try p.run() } catch { return .unknown }
        let deadline = Date().addingTimeInterval(10)
        while p.isRunning && Date() < deadline { Thread.sleep(forTimeInterval: 0.05) }
        if p.isRunning { stop(p); return .unknown }
        let text = String(decoding: out.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        return ChatGPTPlan.classify(exitCode: p.terminationStatus, output: text)
    }
}


extension ChatGPTPlan.SignIn {
    var displaySummary: String {
        guard SeedLanguage.chinese else { return summary }
        switch self {
        case .unchecked: return "正在检查 Codex CLI…"
        case .missing: return "未找到 Codex CLI。安装后在终端运行 codex login。"
        case .chatgpt: return "已通过 Codex 登录 ChatGPT。"
        case .apiKey: return "Codex 当前使用 API 密钥。请用 ChatGPT 账号登录以使用订阅。"
        case .signedOut: return "Codex 尚未登录。请用 ChatGPT 账号登录以使用订阅。"
        case .unknown: return "无法确认 Codex 的登录状态。"
        }
    }
}

struct ChatGPTPlanRow: View {
    @ObservedObject var state: AppState
    @Environment(\.onboardingStatic) var preview
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            PreferenceSwitch(tr("使用 ChatGPT 订阅", "Use my ChatGPT plan"),
                             tr("通过已登录的 Codex CLI 进行规划。无需单独的 API 密钥，StarDive 不会读取登录凭据。", ChatGPTPlan.explainer),
                             Binding(get: { state.useChatGPTPlan }, set: { state.setUseChatGPTPlan($0) }))
                .disabled(!state.useChatGPTPlan && !state.chatgptSignIn.usable)
            SeedCard(padding: 12, fill: P.elevated) {
                HStack(spacing: 12) {
                    StatusTag(
                        text: state.chatgptSignIn.usable ? tr("已登录", "Signed in") : tr("未就绪", "Not ready"),
                        color: state.chatgptSignIn.usable ? P.success : P.ink2,
                        symbol: state.chatgptSignIn.usable ? "checkmark" : nil,
                        pillFill: state.chatgptSignIn.usable ? P.positive : P.quiet
                    )
                    PreferenceHint(state.chatgptSignIn.displaySummary)
                    Spacer()
                    Button(tr("重新检查", "Check again")) { state.checkChatGPTPlan() }.buttonStyle(SeedActionLink()).fixedSize()
                }
            }
            ChatGPTSignInControls(state: state)
        }.onAppear { if !preview && state.chatgptSignIn == .unchecked { state.checkChatGPTPlan() } }
    }
}

/// "Sign in with ChatGPT" and what happens next, for Settings and onboarding.
/// Shown only while Codex is installed and not signed in with ChatGPT, or
/// while a sign-in runs or just failed.
struct ChatGPTSignInControls: View {
    @ObservedObject var state: AppState

    var body: some View {
        switch state.chatgptSigningIn {
        case .waiting(let page):
            SeedCard(padding: 12, fill: P.tint, border: P.accent.opacity(0.25)) {
                VStack(alignment: .leading, spacing: 10) {
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small)
                        Text(tr("请在 Codex 打开的浏览器页面完成登录。", "Finish signing in on the page Codex opened in your browser."))
                            .font(T.callout).foregroundStyle(P.ink)
                        Spacer()
                        Button(tr("取消", "Cancel")) { state.cancelChatGPTSignIn?() }.buttonStyle(SeedSecondaryButton())
                    }
                    if let page {
                        Button(tr("打开登录页", "No page opened? Open the sign-in page")) { NSWorkspace.shared.open(page) }
                            .buttonStyle(SeedActionLink())
                            .help(page.absoluteString)
                    }
                }
            }
        case .failed(let why):
            SeedCard(padding: 12, fill: P.negative, border: P.danger.opacity(0.32)) {
                HStack(spacing: 12) {
                    Text(why).font(T.callout).foregroundStyle(P.danger).fixedSize(horizontal: false, vertical: true)
                    Spacer()
                    if state.chatgptSignIn != .missing {
                        Button(tr("重试", "Try again")) { state.signInToChatGPT() }.buttonStyle(SeedSecondaryButton())
                    }
                }
            }
        case .idle:
            if state.chatgptSignIn.canSignIn {
                Button(tr("使用 ChatGPT 登录", "Sign in with ChatGPT")) { state.signInToChatGPT() }
                    .buttonStyle(SeedSecondaryButton())
                    .help(tr("运行 codex login 完成登录后切换到 ChatGPT 订阅。登录信息由 Codex 保管。", "Run codex login and switch to your ChatGPT plan. Codex keeps your sign-in."))
            }
        }
    }
}

/// `codex login`'s output while it runs: the last 8 KB, searched for the
/// sign-in link, which is offered once. Thread-safe.
final class LoginOutput: @unchecked Sendable {
    private let lock = NSLock()
    private var seen = ""
    private var offered = false
    private var didTimeOut = false

    /// Adds output; returns the sign-in link the first time one appears.
    /// While codex runs only finished lines are searched, so a link cut
    /// between two reads is never offered half; `last` searches the rest.
    func add(_ chunk: Data, last: Bool = false) -> URL? {
        lock.lock()
        defer { lock.unlock() }
        guard !offered else { return nil }
        seen = String((seen + String(decoding: chunk, as: UTF8.self)).suffix(8 * 1024))
        let lines = last ? Substring(seen) : seen[..<(seen.lastIndex(where: \.isNewline) ?? seen.startIndex)]
        guard let url = ChatGPTPlan.signInPage(in: String(lines)) else { return nil }
        offered = true
        seen = ""
        return url
    }

    func markTimedOut() {
        lock.lock()
        didTimeOut = true
        lock.unlock()
    }

    var timedOut: Bool {
        lock.lock()
        defer { lock.unlock() }
        return didTimeOut
    }
}
