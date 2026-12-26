import AppKit
import FreefallClient
import FreefallCore

/// "Check for Updates..." and the opt-in daily check (design: src/freefall/update.py).
///
/// Flow: check (one GET, in the brain), then "StarDive X is available (you
/// have Y). Download?", download with progress in the menu (the brain checks
/// the signed manifest and SHA-256), stage and check the code signature, then
/// tr("重启并安装更新？", "Ready. Restart and install?"). Two confirmations; never during a task.
/// Nothing runs until the user clicks or turns the daily check on.
final class UpdateController: NSObject {
    enum Phase: Equatable {
        case idle
        case checking
        case available(UpdateCheck.Offer)
        case downloading(UpdateCheck.Offer, percent: Int)
        case staging(UpdateCheck.Offer)
        case ready(UpdateCheck.Offer, UpdateInstaller.Staged)
        case installing
    }

    let state: AppState
    let installer: UpdateInstaller
    let appURL: URL
    let current: String
    private(set) var phase: Phase = .idle {
        didSet {
            let update = {
                self.syncState()
                self.changed()
            }
            if Thread.isMainThread { update() } else { DispatchQueue.main.async(execute: update) }
        }
    }
    /// The menu item to keep current (title and action), set by the app delegate.
    var changed: () -> Void = {}
    /// Currently visible update alert window, if any; clicking the menu item brings it back to front.
    weak var activeAlertWindow: NSWindow?
    /// Injectable modal runner for tests; production builds run a floating NSAlert on the main RunLoop.
    var alertRunner: ((String, String, [String], Int?) -> NSApplication.ModalResponse)?
    /// Injectable relaunch hook for tests; production builds spawn open + terminate.
    var relauncher: (() -> Void)?
    private var timer: Timer?
    private var rollbackAfterCheck: String?
    private var rollbackPromptQueued = false
    private let work = DispatchQueue(label: "com.starixs.StarDive.update")

    /// The app's own folder; a dev or test run sets FREEFALL_UPDATE_PROFILE
    /// so it never touches the real one.
    static var profile: URL {
        if let p = ProcessInfo.processInfo.environment["FREEFALL_UPDATE_PROFILE"], p.hasPrefix("/") {
            return URL(fileURLWithPath: p)
        }
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("StarDive")
    }

    init(state: AppState, appURL: URL = Bundle.main.bundleURL,
         current: String = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "0.0.0",
         installer: UpdateInstaller? = nil) {
        self.state = state
        self.appURL = appURL
        self.current = current
        self.installer = installer ?? UpdateInstaller(profile: Self.profile)
        super.init()
        syncState()
    }

    /// Mirror current update action label, enabled state and rollback target into AppState
    /// so Settings buttons stay in lockstep with the menu bar item.
    func syncState() {
        let apply = {
            self.state.updateMenuTitle = self.menuTitle
            self.state.updateMenuEnabled = self.menuEnabled
            self.state.updateRollbackVersion = self.installer.rollbackVersion
        }
        if Thread.isMainThread { apply() } else { DispatchQueue.main.async(execute: apply) }
    }

    /// On launch: count the launch of a just-installed build, watch its brain,
    /// and start the daily timer (which does nothing while the setting is off).
    func start() {
        installer.recordLaunch(version: current)
        syncState()
        state.brainHealth = { [weak self] ok in self?.brainResult(ok: ok) }
        timer = Timer.scheduledTimer(withTimeInterval: 3600, repeats: true) { [weak self] _ in self?.dailyTick() }
        DispatchQueue.main.asyncAfter(deadline: .now() + 30) { [weak self] in self?.dailyTick() }
    }

    var lastCheck: Date? { state.defaults.object(forKey: "updateLastCheck") as? Date }

    func dailyTick() {
        guard phase == .idle,
              UpdateCheck.shouldCheck(.daily, dailyOptIn: state.updateDaily, lastCheck: lastCheck) else { return }
        check(.daily)
    }

    /// Restart (an update or a rollback) waits while anything is under way.
    /// The brain says Listening between tasks and Paused after Stop, so the
    /// label counts only Thinking, Working, Waiting for you and an open mic.
    /// Whatever the label says, and with the brain gone too: a confirmation
    /// still on screen, a request waiting for the brain, a command batch
    /// queued or running, a key or button held down. A task counts only while
    /// connected and only in this brain session: an earlier session that quit
    /// mid-task leaves its record "active" in history for good.
    var taskRunning: Bool {
        let activeTask = state.status == .connected && state.brainSession != nil
            && TaskBook.activeIndex(session: state.brainSession, in: state.tasks) != nil
        return state.recordingOrSaving || activeTask || state.menuBarActivity.isActive || state.overlay.model.confirm != nil
            || !state.pendingText.isEmpty || state.session?.inputUnfinished == true
    }

    var patchRoot: String {
        installer.profile.appendingPathComponent("brain-patches").path
    }

    func runner() -> UpdateCheck.Runner? {
        guard let cmd = try? BrainLaunch.pythonCommand(
            UpdateCheck.module, install: BrainProcess.readInstall(), bundlePath: appURL.path,
            uvCandidates: BrainProcess.uvCandidates, useBoot: false,
            exists: { FileManager.default.fileExists(atPath: $0) })
        else { return nil }
        return UpdateCheck.Runner(command: cmd)
    }

    // MARK: - Menu

    var menuTitle: String {
        switch phase {
        case .idle: return tr("检查更新…", "Check for Updates…")
        case .checking: return tr("正在检查更新…", "Checking for Updates…")
        case .available(let o):
            if o.isHotfix {
                return tr("快速更新到 StarDive \(o.version)…", "Quick Update to StarDive \(o.version)…")
            }
            return tr("下载 StarDive \(o.version)…", "Download StarDive \(o.version)…")
        case .downloading(let o, let pct): return tr("正在下载 StarDive \(o.version)… \(pct)%", "Downloading StarDive \(o.version)… \(pct)%")
        case .staging(let o): return tr("正在验证 StarDive \(o.version)…", "Verifying StarDive \(o.version)…")
        case .ready(let o, _): return tr("重启并安装 StarDive \(o.version)…", "Restart to Install StarDive \(o.version)…")
        case .installing: return tr("正在安装…", "Installing…")
        }
    }

    var menuEnabled: Bool {
        switch phase {
        case .checking, .downloading, .staging, .installing: return false
        default: return true
        }
    }

    /// The menu item's action: what the next step is depends on the phase.
    @objc func menuAction() {
        if focusActiveAlert() { return }
        switch phase {
        case .idle: check(.user)
        case .available(let o): askToDownload(o)
        case .ready(let o, let s): askToRestart(o, s)
        default: break
        }
    }

    @discardableResult
    func focusActiveAlert() -> Bool {
        guard let window = activeAlertWindow, window.isVisible else { return false }
        NSApp.activate(ignoringOtherApps: true)
        window.orderFrontRegardless()
        window.makeKeyAndOrderFront(nil)
        return true
    }

    @objc func rollbackAction() { askToRollback() }

    // MARK: - Steps

    func check(_ trigger: UpdateCheck.Trigger) {
        guard phase == .idle, UpdateCheck.shouldCheck(trigger, dailyOptIn: state.updateDaily, lastCheck: lastCheck) else { return }
        guard let r = runner() else {
            if trigger == .user { fail(BrainLaunch.notInstalledMessage, releases: nil) }
            return
        }
        phase = .checking
        let shellVersion = self.current
        let patchRoot = self.patchRoot
        work.async { [weak self] in
            let status = r.hotfixStatus(patchRoot: patchRoot)
            let effectiveCurrent: String
            if let v = status?.effective_version, !v.isEmpty, UpdateCheck.PatchVersion(v) != nil {
                effectiveCurrent = v
            } else {
                effectiveCurrent = shellVersion
            }
            let outcome = r.checkWithHotfix(current: effectiveCurrent, shellVersion: shellVersion, patchRoot: patchRoot)
            DispatchQueue.main.async {
                guard let self else { return }
                self.state.defaults.set(Date(), forKey: "updateLastCheck")
                self.phase = .idle
                self.handle(outcome, trigger: trigger)
                let deferred = self.rollbackAfterCheck
                self.rollbackAfterCheck = nil
                // A daily check is silent. Defer the question, never the decision.
                if trigger == .daily, let deferred, self.installer.rollbackVersion == deferred {
                    self.askToRollback()
                }
            }
        }
    }

    func handle(_ outcome: UpdateCheck.Outcome, trigger: UpdateCheck.Trigger) {
        switch UpdateCheck.next(after: outcome, trigger: trigger) {
        case .askToDownload:
            if case .available(let o) = outcome {
                phase = .available(o)
                askToDownload(o)
            }
        case .notifyOnly:
            if case .available(let o) = outcome {
                phase = .available(o)
                state.updateNote = tr("发现 StarDive \(o.version)，当前版本为 \(o.current)。", "StarDive \(o.version) is available (you have \(o.current)).")
            }
        case .tellUser(let words):
            switch outcome {
            case .noKey(_, let u): tell(words, releases: u)
            case .failed(_, let u): fail(words, releases: u)
            default: tell(words, releases: nil)
            }
        case .stayQuiet:
            break
        }
    }

    func askToDownload(_ o: UpdateCheck.Offer) {
        state.updateNote = nil
        let sizeText = ByteCountFormatter.string(fromByteCount: o.asset.size, countStyle: .file)
        let sourceText: String
        switch o.source {
        case "starixs-oss", "starixs":
            sourceText = tr("将从国内官方镜像下载 \(sizeText)。", "\(sizeText) from Starixs mirror. ")
        case "github":
            sourceText = tr("将从 GitHub 下载 \(sizeText)。", "\(sizeText) from GitHub. ")
        default:
            sourceText = tr("将下载 \(sizeText)。", "\(sizeText) download. ")
        }
        if o.isHotfix {
            presentAlert(tr("快速更新到 StarDive \(o.version)？当前版本为 \(o.current)。", "Quick update to StarDive \(o.version)? (You have \(o.current).)"),
                         sourceText
                         + tr("仅更新本机核心服务，无需重装应用或重新授权，几秒即可生效。", "Updates the local service only — no reinstall or permission re-prompt needed."),
                         buttons: [tr("立即更新", "Update now"), tr("稍后", "Later"), tr("更新说明", "Release notes")]) { [weak self] a in
                guard let self else { return }
                switch a {
                case .alertFirstButtonReturn:
                    if case .waitForTask(let why) = UpdateCheck.installGate(taskRunning: self.taskRunning) {
                        self.tell(why, releases: nil)
                        return
                    }
                    self.applyHotfix(o)
                case .alertThirdButtonReturn:
                    if let u = o.notesURL.flatMap({ UpdateCheck.validatedURL($0.absoluteString) }) {
                        NSWorkspace.shared.open(u)
                    }
                default: break
                }
            }
            return
        }
        let editionNote = state.edition == .openSource
            ? tr("安装后将切换到需要锐识账号的官方版。要继续使用自有密钥或本地模型，请从源码重新构建。",
                 "The official release requires Raixis sign-in. Rebuild from source to keep using your own keys or local models.")
            : ""
        presentAlert(tr("下载 StarDive \(o.version)？当前版本为 \(o.current)。", "StarDive \(o.version) is available (you have \(o.current)). Download?"),
                     sourceText
                     + tr("支持断点续传，安装前会验证更新签名。", "Supports resuming. StarDive verifies the signature before installation. ")
                     + editionNote,
                     buttons: [tr("下载", "Download"), tr("稍后", "Later"), tr("更新说明", "Release notes")]) { [weak self] a in
            switch a {
            case .alertFirstButtonReturn: self?.download(o)
            case .alertThirdButtonReturn:
                if let u = o.notesURL.flatMap({ UpdateCheck.validatedURL($0.absoluteString) }) {
                    NSWorkspace.shared.open(u)
                }
            default: break  // Later: stays in the menu as "Download StarDive X…"
            }
        }
    }

    func applyHotfix(_ o: UpdateCheck.Offer) {
        guard let r = runner() else { return fail(BrainLaunch.notInstalledMessage, releases: nil) }
        phase = .downloading(o, percent: 0)
        let shellVersion = self.current
        let patchRoot = self.patchRoot
        work.async { [weak self] in
            let outcome = r.applyHotfix(current: o.current, shellVersion: shellVersion, patchRoot: patchRoot) { done, total in
                let pct = Int(done * 100 / max(total, 1))
                DispatchQueue.main.async {
                    guard let self, case .downloading(let o2, let old) = self.phase, old != pct else { return }
                    self.phase = .downloading(o2, percent: pct)
                }
            }
            DispatchQueue.main.async {
                guard let self else { return }
                guard case .applied(let got) = outcome else {
                    self.phase = .idle
                    if case .failed(let why, let u) = outcome { self.fail(why, releases: u ?? o.releasesURL) }
                    else { self.fail(UpdateCheck.unreadable, releases: o.releasesURL) }
                    return
                }
                if case .waitForTask = UpdateCheck.installGate(taskRunning: self.taskRunning) {
                    self.phase = .idle
                    self.state.updateNote = tr("StarDive \(got.version) 核心更新已验证，将在当前任务结束后生效。",
                                               "StarDive \(got.version) quick update is verified and will activate after the current task.")
                    self.tell(self.state.updateNote ?? "", releases: nil)
                    return
                }
                self.phase = .installing
                self.detachSessionForRestart()
                let brain = self.state.brain
                self.work.async { [weak self] in
                    brain.stop()
                    DispatchQueue.main.async {
                        guard let self else { return }
                        self.phase = .idle
                        self.state.updateNote = tr("已更新到 StarDive \(got.version)。", "Updated to StarDive \(got.version).")
                        self.state.connect()
                    }
                }
            }
        }
    }

    func download(_ o: UpdateCheck.Offer) {
        guard let r = runner() else { return fail(BrainLaunch.notInstalledMessage, releases: nil) }
        phase = .downloading(o, percent: 0)
        let dir = installer.updatesDir.path, current = self.current, app = appURL, installer = self.installer
        work.async { [weak self] in
            let outcome = r.download(current: current, to: dir) { done, total in
                let pct = Int(done * 100 / max(total, 1))
                DispatchQueue.main.async {
                    guard let self, case .downloading(let o2, let old) = self.phase, old != pct else { return }
                    self.phase = .downloading(o2, percent: pct)
                }
            }
            guard case .downloaded(let got) = outcome, let path = got.path else {
                DispatchQueue.main.async {
                    self?.phase = .idle
                    if case .failed(let why, let u) = outcome { self?.fail(why, releases: u ?? o.releasesURL) }
                    else { self?.fail(UpdateCheck.unreadable, releases: o.releasesURL) }
                }
                return
            }
            DispatchQueue.main.async { [weak self] in
                self?.phase = .staging(got)
            }
            let staged: Result<UpdateInstaller.Staged, Error> = Result {
                try installer.stage(dmg: URL(fileURLWithPath: path), runningApp: app, expectedVersion: got.version,
                                    manifestTeamID: got.asset.teamID)
            }
            try? FileManager.default.removeItem(atPath: path)  // the DMG is not needed once staged
            DispatchQueue.main.async {
                guard let self else { return }
                switch staged {
                case .success(let s):
                    self.phase = .ready(got, s)
                    self.askToRestart(got, s)
                case .failure(let e):
                    self.phase = .idle
                    self.fail((e as? UpdateInstall.Failure)?.message ?? e.localizedDescription, releases: got.releasesURL)
                }
            }
        }
    }

    func askToRestart(_ o: UpdateCheck.Offer, _ s: UpdateInstaller.Staged) {
        var info = tr("StarDive \(o.version) 已下载并验证。应用将退出并重新打开。", "StarDive \(o.version) is downloaded and verified. StarDive quits and opens again.")
        if let note = s.note { info += "\n\n" + note }
        presentAlert(tr("重启并安装更新？", "Ready. Restart and install?"), info, buttons: [tr("重启", "Restart"), tr("稍后", "Later")], safeDefault: 1) { [weak self] a in
            guard let self, a == .alertFirstButtonReturn else { return }
            if case .waitForTask(let why) = UpdateCheck.installGate(taskRunning: self.taskRunning) {
                self.tell(why, releases: nil)
                return
            }
            self.install(s)
        }
    }

    /// Stop active audio/capture and detach the session before swapping the bundle
    /// off the main thread so `applicationWillTerminate` does not close it twice.
    private func detachSessionForRestart() {
        state.cancelLiveStart()
        if state.live { state.endLive(notify: false) }
        if state.listening { state.discardListening() }
        let session = state.session
        state.session = nil
        session?.close()
    }

    func install(_ s: UpdateInstaller.Staged) {
        guard phase != .installing, !state.recordingOrSaving else { return }
        guard !appURL.path.contains("/AppTranslocation/") else {
            return fail(tr("当前使用系统临时副本。请将 StarDive 移到应用程序文件夹，从那里打开后重试。", "Move StarDive to Applications, open it there and try again."), releases: nil)
        }
        phase = .installing
        detachSessionForRestart()
        let brain = state.brain
        let installer = self.installer
        let app = appURL
        work.async { [weak self] in
            brain.stop()
            let outcome: Result<Void, Error> = Result {
                _ = try installer.install(s, runningApp: app)
            }
            if case .failure = outcome {
                installer.cleanDownloads(runningApp: app)
            }
            DispatchQueue.main.async {
                guard let self else { return }
                switch outcome {
                case .success:
                    self.relaunch()
                case .failure(let error):
                    self.phase = .idle
                    self.state.connect()  // nothing changed: bring the session back
                    self.fail((error as? UpdateInstall.Failure)?.message ?? error.localizedDescription, releases: nil)
                }
            }
        }
    }

    /// Open the app again once this process has exited, so the new build
    /// never meets this one's brain or shortcuts, then quit.
    func relaunch() {
        if let relauncher { relauncher(); return }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", "while kill -0 \"$1\" 2>/dev/null; do sleep 0.2; done; /usr/bin/open \"$2\"", "sh",
                       String(ProcessInfo.processInfo.processIdentifier), appURL.path]
        try? p.run()
        NSApp.terminate(nil)
    }

    // MARK: - Rollback

    func brainResult(ok: Bool) {
        let health = installer.recordBrain(ok: ok, version: current)
        syncState()
        if case .offerRollback(let version) = health {
            changed()
            if phase == .checking {
                rollbackAfterCheck = version
            } else if installer.rollbackVersion == version {
                askToRollback()
            }
        }
        guard let r = runner() else { return }
        let patchRoot = self.patchRoot
        let bundled = self.current
        work.async { [weak self] in
            guard let health = r.recordHotfixHealth(ok: ok, patchRoot: patchRoot),
                  health.status == "rolled_back" else { return }
            DispatchQueue.main.async {
                guard let self else { return }
                self.state.updateNote = tr("小版本更新未能正常启动，已自动回退到内置版本 \(bundled)。",
                                           "The quick update could not start and was reverted to \(bundled).")
                if !self.taskRunning {
                    self.detachSessionForRestart()
                    let brain = self.state.brain
                    self.work.async { [weak self] in
                        brain.stop()
                        DispatchQueue.main.async { self?.state.connect() }
                    }
                }
            }
        }
    }

    func askToRollback() {
        guard menuEnabled, let old = installer.rollbackVersion else { return }
        presentAlert(tr("返回 StarDive \(old)？", "Go back to StarDive \(old)?"),
                     tr("StarDive \(current) 的本机服务已连续两次无法启动。回退会恢复上个版本。", "The local service failed to start twice. Going back restores your previous version."),
                     buttons: [tr("返回 \(old)", "Go back to \(old)"), tr("保留 \(current)", "Keep \(current)")], safeDefault: 1, rollbackVersion: old) { [weak self] a in
            guard let self, a == .alertFirstButtonReturn else { return }
            if case .waitForTask(let why) = UpdateCheck.installGate(taskRunning: self.taskRunning) { return self.tell(why, releases: nil) }
            self.rollback(to: old)
        }
    }

    private func rollback(to offered: String) {
        // A nested modal run loop can deliver check results or a healthy launch.
        guard menuEnabled, !state.recordingOrSaving, installer.rollbackVersion == offered else { return }
        guard !appURL.path.contains("/AppTranslocation/") else {
            return fail(tr("当前使用系统临时副本。请将 StarDive 移到应用程序文件夹，从那里打开后重试。", "Move StarDive to Applications, open it there and try again."), releases: nil)
        }
        phase = .installing
        detachSessionForRestart()
        let brain = state.brain
        let installer = self.installer
        let app = appURL
        work.async { [weak self] in
            brain.stop()
            let outcome: Result<Void, Error> = Result {
                try installer.rollback(runningApp: app)
            }
            DispatchQueue.main.async {
                guard let self else { return }
                switch outcome {
                case .success:
                    self.relaunch()
                case .failure(let error):
                    self.phase = .idle
                    self.state.connect()
                    self.fail((error as? UpdateInstall.Failure)?.message ?? error.localizedDescription, releases: nil)
                }
            }
        }
    }

    // MARK: - Words

    func fail(_ words: String, releases: URL?) {
        let safeReleases = releases.flatMap { UpdateCheck.validatedURL($0.absoluteString) }
        presentAlert(tr("StarDive 更新失败", "StarDive could not update"), words, buttons: safeReleases == nil ? [tr("好", "OK")] : [tr("好", "OK"), tr("查看发布记录", "View releases")]) { response in
            if response == .alertSecondButtonReturn, let safeReleases {
                NSWorkspace.shared.open(safeReleases)
            }
        }
    }

    func tell(_ words: String, releases: URL?) {
        let safeReleases = releases.flatMap { UpdateCheck.validatedURL($0.absoluteString) }
        presentAlert(words, "", buttons: safeReleases == nil ? [tr("好", "OK")] : [tr("好", "OK"), tr("查看发布记录", "View releases")]) { response in
            if response == .alertSecondButtonReturn, let safeReleases {
                NSWorkspace.shared.open(safeReleases)
            }
        }
    }

    /// Configures an update dialog so an accessory menu-bar app's alert cannot be buried behind normal windows
    /// or stranded on another Space.
    static func configureAlertWindow(_ window: NSWindow) {
        window.level = .floating
        window.collectionBehavior.insert([.moveToActiveSpace, .fullScreenAuxiliary])
    }

    /// Schedules the modal alert on the main RunLoop outside `DispatchQueue.main` draining.
    /// Running `NSAlert.runModal()` synchronously inside `DispatchQueue.main.async` locks the serial main GCD queue
    /// for the lifetime of the modal loop, stalling every subsequent `DispatchQueue.main.async` callback (such as
    /// later update checks) if the dialog sits behind another window.
    func presentAlert(_ title: String, _ info: String, buttons: [String], safeDefault: Int? = nil,
                      rollbackVersion: String? = nil,
                      completion: @escaping (NSApplication.ModalResponse) -> Void = { _ in }) {
        if rollbackVersion != nil {
            guard !rollbackPromptQueued else { return }
            rollbackPromptQueued = true
        }
        CFRunLoopPerformBlock(CFRunLoopGetMain(), CFRunLoopMode.defaultMode.rawValue) { [weak self] in
            guard let self else { return }
            defer { if rollbackVersion != nil { self.rollbackPromptQueued = false } }
            if let rollbackVersion {
                guard self.menuEnabled, self.installer.rollbackVersion == rollbackVersion else { return }
            }
            if self.focusActiveAlert() { return }
            let response = self.alertRunner?(title, info, buttons, safeDefault)
                ?? self.runFloatingAlert(title, info, buttons: buttons, safeDefault: safeDefault)
            completion(response)
        }
        CFRunLoopWakeUp(CFRunLoopGetMain())
    }

    @discardableResult
    /// `safeDefault`: the index of the button that Return presses. The
    /// Restart and Go back dialogs open on their own, so a stray Return must
    /// answer Later / Keep, never the action. Later / Keep also has focus, so Space
    /// presses it too: the action needs a click.
    func runFloatingAlert(_ title: String, _ info: String, buttons: [String], safeDefault: Int? = nil) -> NSApplication.ModalResponse {
        NSApp.activate(ignoringOtherApps: true)
        let a = NSAlert()
        a.icon = NSApp.applicationIconImage
        a.messageText = title
        a.informativeText = info
        for b in buttons { a.addButton(withTitle: b) }
        if let i = safeDefault, a.buttons.indices.contains(i) {
            for b in a.buttons { b.keyEquivalent = "" }
            a.buttons[i].keyEquivalent = "\r"
            a.window.initialFirstResponder = a.buttons[i]
        }
        Self.configureAlertWindow(a.window)
        activeAlertWindow = a.window
        defer { activeAlertWindow = nil }
        return a.runModal()
    }
}
