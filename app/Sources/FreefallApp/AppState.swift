import AppKit
import AVFoundation
import Combine
import FreefallClient
import FreefallCore
import os
import Security

/// One executed line and its six clocks (ms), for the popover and History.
struct Step: Identifiable, Codable, Equatable {
    enum Status: String, Codable { case done, active, waiting, todo, failed }
    var id: String  // cmd_id
    var line: String
    var text: String  // localized action, without input values
    var status: Status
    var ok = true
    var via = ""
    var see: Double?, send: Double?, think: Double?, act: Double?, app: Double?, check: Double?
    var applicationName: String?
    var result: String?
    var waitedMs: Double?  // confirmation wait inside Act
    var totalMs: Double { [see, send, think, act, app, check].compactMap { $0 }.reduce(0, +) }
}

struct TaskRecord: Identifiable, Codable, Equatable {
    /// A UUID the app assigns when it first sees the task. Older history.json
    /// records kept the brain's task id here; they still load.
    var id: String
    /// "<brain session>/<task id>": the brain numbers tasks from 1 in every
    /// session, so the raw task id is not unique. Nil in older records.
    var run: String?
    var title: String
    var state: String  // active | queued | done | stopped | interrupted
    var started: Date
    var ended: Date?
    var mode: String
    var notes: [String] = []
    var steps: [Step] = []
    var approvals: [HistoryApproval]?
    var needsInput: Bool?
    /// Keep the decision and its immediate context on screen even when the
    /// remaining plan contains more steps than the small panel can show.
    var visibleActivitySteps: ArraySlice<Step> {
        let limit = 4
        guard state == "active",
              let center = steps.firstIndex(where: { $0.status == .waiting })
                ?? steps.firstIndex(where: { $0.status == .active }) else { return steps.suffix(limit) }
        let start = max(0, min(center - 2, steps.count - limit))
        return steps[start..<min(start + limit, steps.count)]
    }

    var duration: Double? {
        if let ended { return ended.timeIntervalSince(started) }
        return state == "active" ? Date().timeIntervalSince(started) : nil
    }
    var landed: Bool { state == "done" && needsInput != true }

    var historyStatus: (glyph: Step.Status, label: String) {
        switch state {
        case "active": return (.active, "In progress")
        case "queued": return (.todo, "Queued")
        case "done": return (.done, "Completed")
        case "stopped": return (.failed, "Stopped")
        case "interrupted": return (.failed, "Interrupted")
        default: return (.todo, "Unknown status")
        }
    }
}

/// A request waiting for the brain. A string literal is a typed request.
struct PendingText: Equatable, ExpressibleByStringLiteral {
    var text: String
    var replay = false
    var originalDraft: String?
    init(text: String, replay: Bool = false) {
        self.text = text
        self.replay = replay
    }
    init(stringLiteral value: String) { self.init(text: value) }
}

/// History bookkeeping: brain events land on the record of their own run.
enum TaskBook {
    static func run(session: String?, task: String) -> String { "\(session ?? "")/\(task)" }

    /// Applies a task update; a task first seen gets a new record (fresh
    /// UUID, start time and mode) even when an older run had the same task id.
    static func update(_ t: TaskUpdated, session: String?, mode: String, in tasks: inout [TaskRecord], now: Date = Date()) {
        let key = run(session: session, task: t.task_id)
        if let i = tasks.firstIndex(where: { $0.run == key }) {
            tasks[i].state = t.state
            tasks[i].needsInput = t.needs_input
            tasks[i].title = t.title
            if let n = t.notes { tasks[i].notes = n }
            if t.state == "done" || t.state == "stopped" { tasks[i].ended = tasks[i].ended ?? now }
        } else {
            let ended: Date? = t.state == "done" || t.state == "stopped" ? now : nil
            tasks.insert(TaskRecord(id: UUID().uuidString, run: key, title: t.title, state: t.state, started: now, ended: ended,
                                    mode: mode, notes: t.notes ?? [], needsInput: t.needs_input), at: 0)
        }
        tasks = retainingHistory(tasks, session: session)
    }

    /// Keep the newest 200 finished records and this session's unfinished
    /// runs. An unfinished record of an earlier session (the app or the brain
    /// quit mid-task) never finishes, so it counts toward the 200 like a
    /// finished one instead of staying forever.
    static func retainingHistory(_ tasks: [TaskRecord], session: String?) -> [TaskRecord] {
        let prefix = run(session: session, task: "")
        var kept = 0
        return tasks.filter { task in
            if task.state == "active" || task.state == "queued", task.run?.hasPrefix(prefix) ?? false { return true }
            kept += 1
            return kept <= 200
        }
    }

    /// A closed session cannot report its last task updates. Retire only
    /// its unfinished records. Task IDs are reused by the next connection.
    @discardableResult
    static func retire(session: String?, in tasks: inout [TaskRecord], now: Date = Date()) -> Bool {
        guard let session else { return false }
        let prefix = run(session: session, task: "")
        var changed = false
        for i in tasks.indices where tasks[i].run?.hasPrefix(prefix) == true
            && (tasks[i].state == "active" || tasks[i].state == "queued") {
            tasks[i].state = "stopped"
            tasks[i].ended = now
            changed = true
        }
        return changed
    }

    /// The active task of this session (never a stale record from history).
    static func activeIndex(session: String?, in tasks: [TaskRecord]) -> Int? {
        let prefix = run(session: session, task: "")
        return tasks.firstIndex { $0.state == "active" && ($0.run?.hasPrefix(prefix) ?? false) }
    }

    /// Records a finished command as a step of the active task, matching
    /// command ids within that record only.
    static func record(_ step: Step, session: String?, in tasks: inout [TaskRecord]) {
        guard let i = activeIndex(session: session, in: tasks) else { return }
        if let j = tasks[i].steps.firstIndex(where: { $0.id == step.id }) { tasks[i].steps[j] = step } else { tasks[i].steps.append(step) }
    }

    /// The step a clock report belongs to: command ids restart with each
    /// brain session, so only this session's records are searched.
    static func stepIndex(cmd: String, session: String?, in tasks: [TaskRecord]) -> (Int, Int)? {
        let prefix = run(session: session, task: "")
        for i in tasks.indices where tasks[i].run?.hasPrefix(prefix) ?? false {
            if let j = tasks[i].steps.firstIndex(where: { $0.id == cmd }) { return (i, j) }
        }
        return nil
    }
}

enum ConnectionStatus: Equatable { case off, connecting, connected, unreachable(String) }

/// The brain uses Listening between tasks even when the client microphone is closed.
struct MenuBarActivity {
    let label: BuddyState
    let microphoneOpen: Bool

    var displayLabel: BuddyState {
        guard label == .idle || label == .listening else { return label }
        return microphoneOpen ? .listening : .idle
    }

    var isActive: Bool {
        microphoneOpen || label == .thinking || label == .working || label == .waiting
    }
}

/// App-wide state. Settings persist in UserDefaults, history in Application
/// Support, API keys in the Keychain (never in files).
final class AppState: ObservableObject {
    /// Where settings persist. `--self-test` swaps in a throwaway suite before
    /// `shared` is first touched, so a test never changes the user's settings.
    /// Only the app's entry points set it. Tests pass their own store to
    /// `init(store:)` instead: tests run in parallel, and one that swapped this
    /// global changed the settings another test's AppState read.
    static var store = UserDefaults.standard
    /// Where task memory lives; `--self-test` points it at its own folder.
    static var memoryDirectory = MemoryStore.defaultDirectory
    static let shared = AppState(memory: MemoryStore(directory: memoryDirectory))

    @Published var mode: InputMode {
        didSet {
            defaults.set(mode.rawValue, forKey: "mode")
            if mode != oldValue {
                if singlePlatform { cancelCaptureInput() }
                endDoubaoLive()
                clearAwaitingTarget()
                lastFailedRequest = nil
            }
            if mode != oldValue, let active = session {
                retireCurrentSession()
                active.close()
                session = nil
                status = .off
                cancelFirstLook("Stopped: the mode changed.")
                // Live sends no request that would reconnect: without a new
                // session its open mic would stream to nothing.
                if live || (usesSeedModel && onboarded && !quietSessions) { connect() }
            }
        }
    }
    @Published var brainURL: String { didSet { if brainURL != oldValue { endDoubaoLive() }; defaults.set(brainURL, forKey: "brainURL") } }
    @Published var provider: String {
        willSet { if provider != newValue { endDoubaoLive(next: BrainLaunch.spec(provider: newValue, model: model, edition: edition)) } }
        didSet {
            defaults.set(provider, forKey: "provider")
            if !pickingFirstModel { providerPickedForMe = false }  // the user chose: never picked again
        }
    }
    @Published var model: String {
        willSet { if model != newValue { endDoubaoLive(next: BrainLaunch.spec(provider: provider, model: newValue, edition: edition)) } }
        didSet {
            defaults.set(model, forKey: "model")
            if !pickingFirstModel { providerPickedForMe = false }  // a typed model is kept at the next launch too
        }
    }
    /// Custom base URL for local OpenAI-compatible servers (Ollama, llama-server, LM Studio, vLLM).
    /// Empty falls back to FREEFALL_OLLAMA_BASE_URL / ~/.config/stardive/config.toml / http://127.0.0.1:11434/v1.
    @Published var localModelBaseURL: String {
        didSet { defaults.set(localModelBaseURL, forKey: "localModelBaseURL") }
    }
    /// The provider came from `ModelChoice.firstWorking`, not from the user,
    /// so a better one found later (a Codex sign-in, a pulled Ollama model)
    /// may replace it. Any choice the user makes clears it.
    var providerPickedForMe: Bool {
        get { defaults.object(forKey: "providerPickedForMe") as? Bool ?? false }
        set { defaults.set(newValue, forKey: "providerPickedForMe") }
    }
    var pickingFirstModel = false
    @Published var driveConsent: Bool { didSet { defaults.set(driveConsent, forKey: "driveConsent"); if !driveConsent && mode == .drive { mode = .background } } }
    /// Ask before sending, deleting, paying or entering credentials (default
    /// on). Off: StarDive asks only before quitting an app or closing a window
    /// or tab. Sent to the brain in session.create.
    @Published var confirmRisky: Bool { didSet { defaults.set(confirmRisky, forKey: "confirmRisky"); captureChanged(oldValue != confirmRisky) } }
    @Published var countdown: Int {
        didSet {
            let clamped = min(10, max(1, countdown))
            if clamped != countdown {
                countdown = clamped
                return
            }
            defaults.set(countdown, forKey: "countdown")
            session?.confirmCountdown = confirmationWait
        }
    }
    @Published var showBuddy: Bool { didSet { defaults.set(showBuddy, forKey: "showBuddy"); overlay.model.visible = showBuddy } }
    @Published var followCursor: Bool { didSet { defaults.set(followCursor, forKey: "followCursor"); overlay.model.followPointer = followCursor } }
    @Published var speed: Double { didSet { defaults.set(speed, forKey: "speed") } }
    @Published var letModelSeeFreefall: Bool {
        didSet {
            defaults.set(letModelSeeFreefall, forKey: "seeFreefall")
            captureChanged(captureMode == .screen && session != nil && oldValue != letModelSeeFreefall)
        }
    }
    /// Drawings (Settings > General): the model may draw on screen and
    /// see its own drawings in the frames (on by default).
    @Published var drawingOn: Bool {
        didSet { defaults.set(drawingOn, forKey: "drawingOn"); overlay.drawing.store.setPaused(!drawingOn) }
    }
    @Published var drawingsVisible: Bool {
        didSet {
            defaults.set(drawingsVisible, forKey: "drawingsVisible")
            overlay.drawing.setVisibleToModel(drawingsVisible)
            captureChanged(oldValue != drawingsVisible)
        }
    }
    @Published var onboarded: Bool { didSet { if onboarded != oldValue { endDoubaoLive() }; defaults.set(onboarded, forKey: "onboarded") } }
    /// `screen` (default): the whole display goes to the model. `app`: Private
    /// mode, only `privateApp`'s windows.
    @Published var captureMode: CaptureMode {
        didSet {
            defaults.set(captureMode.rawValue, forKey: "captureMode")
            if captureMode == .app { linkedDisplays = nil }
            if oldValue != captureMode {
                clearAwaitingTarget(restoreDraft: true)
                lastFailedRequest = nil
            }
            captureChanged(oldValue != captureMode)
        }
    }
    @Published var privateApp: String {
        didSet {
            defaults.set(privateApp, forKey: "privateApp")
            let changed = oldValue != privateApp && captureMode == .app
            let resumable = changed ? awaitingTargetRequest : nil
            if changed {
                clearAwaitingTarget()
                lastFailedRequest = nil
            }
            captureChanged(changed)
            if changed, !needsTarget, let request = resumable {
                resumeAwaitingTarget(request)
            }
        }
    }
    // Quartz display IDs can change across restarts.
    @Published var sharedDisplayID: UInt32? {
        didSet {
            if oldValue != sharedDisplayID, linkedDisplays?.foreground != sharedDisplayID { linkedDisplays = nil }
            captureChanged(oldValue != sharedDisplayID && captureMode == .screen)
        }
    }
    @Published private(set) var linkedDisplays: LinkedDisplays?
    @Published private(set) var reviewDisplays = false

    /// One explicit confirmation applies the whole selection and reconnects
    /// once. Pending input and Live consent never span a change of scope.
    func selectDisplays(_ layout: DisplayTopology, active: UInt32, references: [UInt32]) {
        guard captureMode == .screen, layout.roots[active] == active else { return }
        let next = LinkedDisplays(layout: layout, foreground: active, references: references)
        guard references.isEmpty || next != nil else { return }
        let changed = next != linkedDisplays || reviewDisplays || active != sharedDisplayID
        guard changed else { return }
        cancelCaptureInput()
        reviewDisplays = false
        linkedDisplays = next
        if sharedDisplayID != active { sharedDisplayID = active }
        else { captureChanged(true) }
    }
    /// The companies the user accepted in the disclosure (what StarDive
    /// sends, and to whom). Stored as a set, so turning Live on or switching
    /// the model to a company not in it asks again before any frame or audio
    /// goes there.
    @Published var consent: Disclosure.Consent {
        didSet {
            if consent != oldValue {
                cancelLiveStart()
                if live && usesSeedRealtime && !disclosureAccepted { endLive(notify: true) }
            }
            defaults.set(consent.stored, forKey: "disclosureRecipients")
        }
    }
    /// Live was asked for, but its company is not accepted yet: the
    /// disclosure names it, and accepting turns Live on.
    @Published var wantsLive = false
    /// Who receives data right now (with the Live model while Live is on or asked for).
    var recipientNames: String {
        if !SeedLanguage.chinese { return Disclosure.list(shownRecipients) }
        return shownRecipients.map(Self.recipientLabel).joined(separator: "、")
    }
    static func recipientLabel(_ name: String) -> String {
        if name == "Raixis" || name == "Raixis (Doubao Seed)" {
            return SeedLanguage.chinese ? "星图锐识" : "Raixis"
        }
        guard SeedLanguage.chinese else { return name }
        if name == "Raixis (Jev)" { return "锐识网关（Jev）" }
        if name == Disclosure.seedRealtimeRecipient { return "豆包语音（Seed-Realtime）" }
        if name == "Volcengine Ark (Doubao)" { return "火山方舟（豆包）" }
        if name == "Alibaba Cloud" { return "阿里云（千问）" }
        return name
    }
    var shownRecipients: [String] { recipients(includeLive: live || wantsLive || (needsDisclosure && automaticIslandVoice)) }
    /// Accepted, and the acceptance covers everyone who would receive data now.
    /// No frame is sent before this (connect() waits for it).
    var disclosureAccepted: Bool { consent.covers(shownRecipients) }
    /// Set when something wanted to connect before the disclosure was accepted.
    @Published var needsDisclosure = false {
        didSet { if needsDisclosure { cancelLiveStart() } }
    }
    /// Shows the disclosure window (set by the app delegate).
    var showDisclosure: () -> Void = {}

    @Published var autoStartBrain: Bool { didSet { if autoStartBrain != oldValue { endDoubaoLive() }; defaults.set(autoStartBrain, forKey: "autoStartBrain") } }
    /// Settings > Startup: check GitHub for a signed newer release once a day.
    /// Off by default: until it is on, or the user clicks "Check for Updates...",
    /// StarDive makes no update request. It only tells; it never downloads by itself.
    @Published var updateDaily: Bool { didSet { defaults.set(updateDaily, forKey: "updateDailyCheck") } }
    /// Set by the update controller: one line in the popover when the daily check found a release.
    @Published var updateNote: String?
    /// Told after each brain start (updates: two failures in a row offer the previous version).
    var brainHealth: (Bool) -> Void = { _ in }
    /// The popover's "Download…" on the update note (set by the app delegate).
    var openUpdate: () -> Void = {}
    /// "Voice stays on this Mac": speech-to-text on a local Whisper server (README: Voice that stays on your Mac).
    @Published var voiceLocal: Bool { didSet { if voiceLocal != oldValue { endDoubaoLive() }; defaults.set(voiceLocal, forKey: "voiceLocal") } }
    /// Spoken language, ISO 639-1 ("" = detect).
    @Published var voiceLanguage: String { didSet { defaults.set(voiceLanguage, forKey: "voiceLanguage") } }
    /// How much pointer motion counts as "you took control" in Drive and Dry-run.
    @Published var pointerTolerance: PointerTolerance {
        didSet {
            defaults.set(pointerTolerance.rawValue, forKey: "pointerTolerance")
            if pointerTolerance != oldValue, session != nil { connect() }  // the input tap reads it at session start
        }
    }

    // Spoken replies (Settings > Voice).
    @Published var voiceOn: Bool {
        didSet {
            defaults.set(voiceOn, forKey: "voiceOn")
            speechChanged(wasEnabled: oldValue)
        }
    }
    @Published var voiceEngine: SpeechSettings.Engine { didSet { defaults.set(voiceEngine.rawValue, forKey: "voiceEngine"); speechChanged() } }
    @Published var voiceName: String { didSet { defaults.set(voiceName, forKey: "voiceName"); speechChanged() } }
    @Published var voiceRate: Double { didSet { defaults.set(voiceRate, forKey: "voiceRate"); speechChanged() } }

    /// The Live model's voice plays only with Speak replies on (opt-in, off by
    /// default) and never in a quiet session.
    var liveVoice: Bool { voiceOn && !quietSessions }

    var speechSettings: SpeechSettings {
        let engine: SpeechSettings.Engine = (singlePlatform || !edition.supportsOpenAI) ? .system : voiceEngine
        return SpeechSettings(enabled: voiceOn, engine: engine, voice: voiceName.isEmpty ? nil : voiceName, rate: voiceRate)
    }

    /// Ark learns whether to filter playback echoes at Live startup.
    func speechChanged(wasEnabled: Bool? = nil) {
        let wasSpeaking = session?.speaksDoubaoReplies
        applySpeechSettings()
        guard usesDoubaoLive, live || awaitingLiveStart || wantsLive else { return }
        // No session yet while waiting for a connection. The Ark voice
        // always uses the local engine, so only the toggle affects it.
        let changed = session == nil ? (wasEnabled != nil && wasEnabled != voiceOn && !quietSessions)
                                     : wasSpeaking != session?.speaksDoubaoReplies
        guard changed else { return }
        endDoubaoLive()
        let note = tr("朗读设置已更改，连续语音已关闭。准备好后请重新开启。",
                      "Spoken replies changed. Turn Live back on when ready.")
        overlay.model.say(note)
        if answer == nil && !waitingForDecision { showProblem(note) }
    }

    /// The running session keeps its engine; swap it for the new settings.
    private func applySpeechSettings() {
        session?.speakLive = liveVoice
        let allowOpenAI = edition.supportsOpenAI
        session?.setSpeech(speechSettings, key: { allowOpenAI ? KeychainStore.read(account: "OPENAI_API_KEY") : nil })
    }

    /// "Play a test reply" (onboarding and Settings > Voice): one fixed line in
    /// the picked voice. No microphone, no brain. The cloud voice sends only
    /// this line to OpenAI, and only with its key saved; otherwise it plays on this Mac.
    static let testReplyText = tr("你好，我是 StarDive。按住说话快捷键，告诉我你要做什么。", "Hi, I'm StarDive. Hold the talk keys and tell me what to do.")
    var testVoice: SpeechEngine?

    func playTestReply(_ text: String = AppState.testReplyText) {
        testVoice?.stop()
        var s = speechSettings
        s.enabled = true
        let allowOpenAI = edition.supportsOpenAI
        testVoice = Speech.make(s, openAIKey: { allowOpenAI ? KeychainStore.read(account: "OPENAI_API_KEY") : nil })
        testVoice?.speak(text)
    }

    /// Opens onboarding again (Settings > General). Set by the app delegate.
    var runOnboarding: () -> Void = {}

    /// Shortcuts, microphone and memory (one JSON value in UserDefaults).
    @Published var companion: CompanionSettings {
        didSet {
            if companion.microphoneUID != oldValue.microphoneUID { endDoubaoLive() }
            companion.save(to: defaults)
            if companion.talk != oldValue.talk || companion.stop != oldValue.stop || companion.open != oldValue.open {
                shortcutsChanged?()
            }
            if companion.memoryEnabled != oldValue.memoryEnabled { sendMemory() }
        }
    }
    /// Set by the app delegate: re-register the global shortcuts.
    var shortcutsChanged: (() -> Void)?
    /// A shortcut another app or macOS already holds, in plain words.
    @Published var shortcutNote: String?
    /// Why the open shortcut does not work on this Mac (set when shortcuts
    /// are registered); nil when it works. Settings and onboarding show it.
    @Published var openShortcutNote: String?
    /// The open shortcut, only when it works on this Mac.
    var workingOpenShortcut: Shortcut? { openShortcutNote == nil ? companion.open : nil }
    /// Set on the launch where a saved ⌃Space was changed to ⌃⇧Space.
    @Published var talkMovedNote: String?
    /// The latest answer StarDive gave in words (Copy / Insert).
    @Published var answer: String?
    @Published var answerNote: String?
    /// The card holds what went wrong (an error, a lost connection), not an
    /// answer: it says so and offers no Insert.
    @Published var answerIsProblem = false
    private(set) var inputProblem: InputReadiness.Problem?
    private(set) var problemPane: SettingsView.Pane?
    var problemSettingsPane: SettingsView.Pane {
        if arkCaptureIssue != nil { return .privacy }
        if answerIsProblem, let problem = inputProblem, problem.full == answer { return .privacy }
        if let problemPane { return problemPane }
        if inputProblem != nil { return .privacy }
        if menuBarMicWarning != nil { return .voice }
        return .general
    }
    var problemDescription: String? {
        guard answerIsProblem, let problem = inputProblem, problem.full == answer else { return answer }
        let message: String
        switch problem.id {
        case "screen-recording": message = "请在「系统设置 → 隐私与安全」中允许 StarDive 录制屏幕，然后重新打开 StarDive。"
        case "accessibility": message = "请在「系统设置 → 隐私与安全 → \(ControlPermission.chineseName())」中允许 StarDive。指令未发送。"
        case "microphone": message = "麦克风不可用。可以直接打字，或在「系统设置 → 隐私与安全」中检查麦克风权限。"
        default: return answer
        }
        return tr(message, problem.full)
    }
    /// Tries the brain again by itself after the connection drops.
    let reconnectPolicy = ReconnectPolicy()
    /// The try in progress after a drop; 0 when connected or not recovering.
    private(set) var reconnectAttempt = 0
    private var reconnectWork: DispatchWorkItem?
    let memory: MemoryStore
    let loginItem: LaunchAtLogin
    let microphones: AudioInputListing
    var pasteboard: PasteboardWriting = SystemPasteboard()

    @Published var status: ConnectionStatus = .off {
        didSet {
            if status != .connecting && status != .connected { cancelLiveStart() }
        }
    }
    @Published var label: BuddyState = .idle {
        didSet { if menuBarActivity.isActive { cancelLiveStart() } }
    }
    @Published var tasks: [TaskRecord] = [] {
        didSet { if awaitingLiveStart && current != nil { cancelLiveStart() } }
    }
    private var editedWhilePending = false
    @Published var draft = "" {
        didSet {
            if !draft.isEmpty { cancelLiveStart() }
            if !pendingText.isEmpty && draft != oldValue { editedWhilePending = true }
        }
    }
    @Published var listening = false
    @Published var turnProgress: TurnProgress = .idle
    var progressTimer: DispatchWorkItem?
    static let liveConfirmationSeconds = 30
    var confirmationWait: Double { Double(live ? Self.liveConfirmationSeconds : countdown) }
    @Published var live = false {
        didSet { session?.confirmCountdown = confirmationWait }
    }
    @Published var liveDetail: String?
    let speechModels = SpeechModels()
    /// The model that transcribes on this Mac (LocalSpeechModel id); "" = in the cloud.
    @Published var speechModel: String {
        didSet {
            guard speechModel != oldValue else { return }
            defaults.set(speechModel, forKey: "speechModel")
            if !speechModel.isEmpty && live { endLive(notify: true) }
            brainSettingsChanged()
        }
    }

    func installSpeechModel(_ id: String) {
        speechModels.install(id) { [weak self] in
            self?.speechModel = id
        }
    }
    @Published var liveProvider: String { didSet { if liveProvider != oldValue { cancelLiveStart() }; defaults.set(liveProvider, forKey: "liveProvider") } }
    /// A realtime stream needs its own opt-in. Never inherit it from the clip provider.
    @Published var realtimeOnWake: String? {
        didSet {
            if realtimeOnWake != oldValue { cancelLiveStart() }
            defaults.set(realtimeOnWake, forKey: "realtimeOnWake")
        }
    }
    /// Keep the previous realtime choice when leaving the Doubao planner.
    @Published var doubaoLive: Bool {
        willSet { if newValue != doubaoLive { endDoubaoLive(next: providerSpec) } }
        didSet { defaults.set(doubaoLive, forKey: "doubaoLive") }
    }
    @Published var seedRealtime: Bool {
        willSet { if newValue != seedRealtime { endDoubaoLive() } }
        didSet { defaults.set(seedRealtime, forKey: "seedRealtime") }
    }
    var usesSeedRealtime: Bool { usesArk && usesDoubaoLive && seedRealtime }
    var usesDoubaoLive: Bool { (usesRaixis || doubaoLive) && LiveProviders.isDoubao(providerSpec) }
    /// A pasted Live name in the desktop field disables Ark speech. Keep
    /// custom endpoints intact and require an explicit switch to streaming.
    var seedPlannerIssue: CompanionNotice? {
        guard usesArk else { return nil }
        let id = model.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard ["seedrealtime", "seed-realtime", "seed realtime", LiveProviders.seedRealtime].contains(id) else { return nil }
        return CompanionNotice(short: tr("Seed-Realtime 应在语音中选择", "Choose Seed-Realtime under Voice"),
            full: tr("Seed-Realtime 用于实时音视频。请在「模型与语音」恢复默认桌面模型，再选择「豆包实时音视频」。",
                     "Seed-Realtime is a voice service. In Models & Voice, restore the default desktop model and choose Doubao Live A/V."))
    }

    var missingSeedVoiceKey: Bool {
        // An external service owns its credentials. A local service may
        // still be waiting on the Keychain lock while it starts.
        usesSeedRealtime && autoStartBrain && BrainLaunch.localEndpoint(brainURL) != nil
            && !startingLocalService && !keyIsSaved(Doubao.realtimeKey)
    }

    func restoreSeedPlannerForLive() {
        guard let issue = seedPlannerIssue else { return }
        if answerIsProblem, answer == issue.full { answer = nil; answerIsProblem = false }
        model = Doubao.model
        seedRealtime = true
        doubaoLive = true
        if session == nil && !brainIsRunning() && onboarded {
            connect()
        } else {
            applyBrainSettings()
        }
    }

    var selectedLiveProvider: String {
        if provider == Bailian.name { return Bailian.live }
        if usesRaixis { return providerSpec }
        if usesSeedRealtime { return LiveProviders.seedRealtime }
        return usesDoubaoLive ? providerSpec : LiveProviders.forApp(liveProvider, edition: edition)
    }
    var usesRaixis: Bool { provider == RaixisAccount.providerName }
    var usesArk: Bool { provider == Doubao.name }
    var usesSeedModel: Bool { usesArk || usesRaixis }
    var singlePlatform: Bool { usesSeedModel || provider == Bailian.name }
    var needsRaixisSignIn: Bool {
        guard usesRaixis else { return false }
        switch raixisStatus {
        case .signedOut, .signingIn, .failed: return true
        case .unchecked, .signedIn: return false
        }
    }
    var needsTarget: Bool { captureMode == .app ? sharedApp == nil : reviewDisplays }
    @Published var arkFrameReady = false
    @Published var arkCaptureIssue: String? { didSet { if arkCaptureIssue != nil { cancelLiveStart() } } }
    @Published var liveReady = false
    @Published var micBars: Int?
    @Published var barDetail = ""
    @Published var settingsPane: SettingsView.Pane? = .general
    var showSettings: (SettingsView.Pane) -> Void = { _ in }
    var showHistory: () -> Void = {}
    var quitApp: () -> Void = {}
    var releaseCommandFocus: () -> Void = {}
    var dismissIsland: () -> Void = {}
    var arkPermissionNote: String? { disclosureAccepted ? nil : tr("请先确认画面和语音的数据去向。", "Confirm who receives your screen and voice first.") }
    func retryArkAccess() { barDetail = ""; connect() }
    @Published private(set) var pendingDecision: BuddyModel.Confirm?

    func decline(_ displayed: BuddyModel.Confirm) {
        guard let current = overlay.model.confirm, current.id == displayed.id,
              current.start == displayed.start else { return }
        overlay.model.answerConfirm(false)
    }

    /// Resolve only the request the person actually saw, using the original
    /// executor guard for synthetic input and the half-second settling period.
    func approve(_ displayed: BuddyModel.Confirm, source: BuddyModel.ConfirmSource) {
        guard source != .program, source != .voice, let current = overlay.model.confirm,
              current.id == displayed.id, current.start == displayed.start,
              current.remaining(at: BuddyModel.now) > 0 else { return }
        overlay.model.answerConfirm(true, source: source)
    }

    var canStop: Bool {
        current != nil || pendingDecision != nil || menuBarActivity.isActive || awaitingLiveStart || live || listening || wantsLive || !pendingText.isEmpty
    }

    var canReturnToGuide: Bool {
        (effectiveMode == .background || effectiveMode == .drive)
            && (current != nil || pendingDecision != nil || !pendingText.isEmpty || menuBarActivity.displayLabel == .working
                || menuBarActivity.displayLabel == .thinking || menuBarActivity.displayLabel == .waiting)
    }

    var waitingForDecision: Bool {
        pendingDecision != nil || (status == .connected &&
            (label == .waiting || current?.steps.contains { $0.ok && $0.status == .waiting } == true))
    }

    // A task label alone never authorizes an action.
    var decisionHint: String {
        tr("请在 Agent Island 中核对操作", "Review the request in Agent Island")
    }

    func useReplyAsDraft() {
        guard draft.isEmpty, !answerIsProblem, let answer, !answer.isEmpty else { return }
        draft = answer
    }

    func takeBackControl() {
        stop()
        mode = .guide
    }


    func retireCurrentSession() {
        if TaskBook.retire(session: brainSession, in: &tasks) {
            HistoryStore.shared.save(tasks, session: brainSession)
        }
        brainSession = nil
    }

    private var canRestoreDraft: Bool {
        // An empty binding can also mean the user cleared the field or is composing text.
        draft.isEmpty && !editedWhilePending && (NSApp?.keyWindow?.firstResponder as? NSTextView)?.hasMarkedText() != true
    }

    /// A request paused while the user picks a target app in Private mode;
    /// automatically resumed once `privateApp` is chosen (expires after 60 s).
    @Published var awaitingTargetRequest: PendingText?
    private var awaitingTargetTicket = UUID()
    /// Most recent failed or unsent user request in the current scope, for one-click retry.
    @Published var lastFailedRequest: String?
    private var userInitiatedStop = false

    var canRetryLastRequest: Bool {
        guard let req = lastFailedRequest, !req.isEmpty else { return false }
        return status == .connected && !needsTarget && !needsRaixisSignIn && !canStop
    }

    func retryLastFailedRequest() {
        guard let req = lastFailedRequest, !req.isEmpty else { return }
        lastFailedRequest = nil
        ask(req)
    }

    func clearAwaitingTarget(restoreDraft: Bool = false) {
        guard let pending = awaitingTargetRequest else { return }
        awaitingTargetTicket = UUID()
        awaitingTargetRequest = nil
        if restoreDraft, canRestoreDraft, !pending.replay {
            draft = pending.originalDraft ?? pending.text
        }
    }

    func expireAwaitingTarget(_ ticket: UUID) {
        guard awaitingTargetTicket == ticket, awaitingTargetRequest != nil else { return }
        clearAwaitingTarget(restoreDraft: true)
        showProblem(tr("等待选择应用超时，原指令已放回输入框。", "Timed out waiting for an app choice. Your draft was restored."), pane: .privacy)
    }

    private func resumeAwaitingTarget(_ request: PendingText) {
        if answerIsProblem && problemPane == .privacy {
            answer = nil
            answerIsProblem = false
            problemPane = nil
        }
        barDetail = ""
        if let session, status == .connected, disclosureAccepted, !usesSeedModel || arkFrameReady || quietSessions {
            _ = session.sendText(request.text, replay: request.replay)
            return
        }
        if usesSeedModel && !quietSessions && !firstLook {
            let ticket = pendingTicket
            DispatchQueue.main.asyncAfter(deadline: .now() + 15) { [weak self] in self?.expirePending(ticket) }
        }
        pendingText.append(request)
        if status != .connecting && (status != .connected || !disclosureAccepted) { connect() }
    }

    /// A pending request belongs to one sharing scope. An invisible or stalled
    /// window must never cause it to run much later when that window returns.
    func expirePending(_ ticket: UUID) {
        guard pendingTicket == ticket, !pendingText.isEmpty, usesSeedModel, !firstLook else { return }
        if let first = pendingText.first, !first.replay {
            lastFailedRequest = first.text
            if canRestoreDraft {
                draft = first.originalDraft ?? first.text
            }
        }
        pendingText.removeAll()
        arkCaptureIssue = "等待画面超时，指令未发送。请检查共享窗口后重试。"
    }

    func cancelCaptureInput() {
        progress(.idle)
        cancelLiveStart()
        if let decision = pendingDecision { decline(decision) }
        pendingText.removeAll()
        wantsLive = false
        if live { endLive(notify: usesSeedRealtime) }
        if listening {
            listening = false
            mic.stop()
            endAudioCapture()
            overlay.model.setMicLevel(0)
        }
    }
    /// One line about the brain: who runs it, or what went wrong, in plain words.
    @Published var brainNote: String?
    /// "Use my ChatGPT plan": is the user's Codex CLI there and signed in (category only).
    @Published var chatgptSignIn: ChatGPTPlan.SignIn = .unchecked
    /// Raixis account status (`stardive whoami --json` / `login --json` / `logout --json`).
    @Published var raixisStatus: RaixisAccount.Status = .unchecked
    @Published var raixisSigningOut = false
    private var raixisSignInCancel: (() -> Void)?
    private var raixisRefreshCancel: (() -> Void)?
    private var raixisSignOutCancel: (() -> Void)?
    private var raixisOpToken = UUID()
    /// Runs a `stardive` CLI auth subcommand off the main thread; replaced in tests.
    lazy var runRaixisCLI: ([String], TimeInterval, @escaping (Int32?, Data, Data, Bool) -> Void) -> () -> Void = {
        arguments, timeout, done in
        AppState.runBrainTool(arguments: arguments, timeout: timeout, done: done)
    }
    /// Onboarding's "Signed in on this Mac": each agent CLI's own status check (category only).
    @Published var agentAccounts: [AgentCLI: AgentAccount] = [:]
    /// The onboarding page a first run left off on (`OnboardingStep.key`), so a
    /// relaunch (macOS asks to quit and reopen after Screen Recording) resumes there.
    var onboardingResumeStep: String? {
        get { defaults.string(forKey: "onboardingStep") }
        set { defaults.set(newValue, forKey: "onboardingStep") }
    }
    /// The first-run dry run: nil = not run, else what happened.
    @Published var demo: DemoState = .idle
    /// The first look (onboarding's agent page): running now. While it is,
    /// sessions capture nothing and the brain runs the Demo model with no key.
    var firstLook = false
    /// What the first look did, for the agent page.
    @Published var firstLookState: DemoState = .idle
    /// Milliseconds from the button to the task's end, shown on the agent page.
    @Published var firstLookMS: Int?
    var firstLookTaskID: String?
    var firstLookStarted: TimeInterval?

    enum DemoState: Equatable { case idle, running, done(planned: Int, said: String), failed(String) }

    let defaults: UserDefaults
    let edition: AppEdition
    let overlay = OverlayController()
    let brain = BrainProcess()
    /// Keychain read for the brain we start; `--self-test` reads nothing.
    var brainKeys: ([String]) -> [String: String] = { KeychainStore.keys(for: $0) }
    /// The account names saved in the Keychain (no values); `--self-test` lists none.
    var savedKeyAccounts: () -> [String] = { KeychainStore.accounts() }
    /// Is a key saved for this account (existence only); `--shot` answers without the Keychain.
    var keyIsSaved: (String) -> Bool = { AppState.keyPresence.has($0) }
    /// Remembered for a few seconds: the popover's model card asks on every redraw.
    static let keyPresence = KeyPresence(lookup: { KeychainStore.has(account: $0) })
    /// This app's own grants, read without prompting; replaced in tests.
    var readPermissions: () -> InputReadiness.Permissions = { PermissionsModel.current }
    /// Models Ollama has pulled on this Mac (loopback only, no proxy); replaced in tests.
    lazy var listOllamaModels: (@escaping ([String]) -> Void) -> Void = { [unowned self] done in
        AppState.pulledOllamaModels(baseURL: self.localBaseURL, done: done)
    }
    /// `codex login status` into `chatgptSignIn`; replaced in tests (no process runs).
    lazy var checkCodexSignIn: (@escaping () -> Void) -> Void = { [unowned self] done in
        self.checkChatGPTPlan(then: done)
    }
    /// "Sign in with ChatGPT": where `codex login` stands.
    @Published var chatgptSigningIn: ChatGPTPlan.SignInProgress = .idle
    var cancelChatGPTSignIn: (() -> Void)?
    /// Runs `codex login`; replaced in tests (no process, no browser). Calls
    /// `page` with a sign-in link it printed and `done(exit code, timed out)`
    /// on the main queue; returns a cancel action.
    lazy var runCodexLogin: (CodexLaunch, @escaping (URL) -> Void, @escaping (Int32?, Bool) -> Void) -> () -> Void
        = { launch, page, done in AppState.codexLogin(launch, page: page, done: done) }
    /// Where `codex` is and what it runs with; nil when it is not installed. Replaced in tests.
    lazy var findCodex: () -> CodexLaunch? = { AppState.codexLaunch() }
    /// Restart our brain so its Codex app-server reads a new sign-in; replaced in tests.
    lazy var restartBrainForNewSignIn: () -> Void = { [unowned self] in
        DispatchQueue.global().async { [self] in
            brain.stop()
            DispatchQueue.main.async { self.connect() }  // connect() still waits for the disclosure
        }
    }
    /// Writes what the app found for `stardive-client doctor`; replaced in tests so no file is written.
    var recordReadiness: (InputReadiness.Status) -> Void = { InputReadiness.write($0) }
    /// `--self-test` sessions: no screen capture (plain gray frames instead),
    /// no input tap, no target preview and no voice, so its dry run asks for no
    /// permission, records nothing, draws nothing on screen and stays silent.
    var quietSessions = false
    private(set) var pendingTicket = UUID()
    @Published var pendingText: [PendingText] = [] {
        didSet {
            if pendingText.isEmpty {
                pendingTicket = UUID()
                editedWhilePending = false
            } else { cancelLiveStart() }
        }
    }
    var forcedMode: InputMode?
    var session: ClientSession?
    let mic: any MicrophoneStreaming
    var audioSeq: UInt32 = 0
    /// Monotonic clock for the microphone arrival watchdog; replaced in tests.
    var audioClock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    /// Runs repeated audio arrival checks while capture is active; returns a
    /// cancel function. Replaced in tests so no timer runs.
    var startAudioWatch: (@escaping () -> Void) -> () -> Void = { tick in
        let timer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { _ in tick() }
        return { timer.invalidate() }
    }
    private var audioWatch = MicrophoneAudioWatch()
    private let audioWatchLock = NSLock()
    private var stopAudioWatch: (() -> Void)?
    private var audioGeneration = 0
    /// Set only by a fresh Live acknowledgement for the current capture.
    /// The mic callback reads it under audioWatchLock.
    private weak var doubaoAudioSession: ClientSession?
    private weak var talkSession: ClientSession?
    @Published private var audioWarningShowing = false
    static let noAudioWarning = tr("未收到麦克风音频", "No microphone audio")
    var confirmStarted: [String: Date] = [:]
    /// The brain session task and command ids belong to (set on connect).
    var brainSession: String?

    /// `store`: where settings persist (default: `AppState.store`, read once here).
    init(store: UserDefaults = AppState.store, memory: MemoryStore = MemoryStore(),
         loginItem: LaunchAtLogin = LaunchAtLogin(), microphones: AudioInputListing = CoreAudioInputs(),
         mic: any MicrophoneStreaming = MicStreamer(), edition: AppEdition = .current) {
        self.defaults = store
        self.edition = edition
        self.memory = memory
        self.loginItem = loginItem
        self.microphones = microphones
        self.mic = mic
        let d = store
        // Not ⌃Space on a Mac where macOS switches the input source on it: the
        // default, and a saved ⌃Space once (the popover says so). Sample and
        // self-test settings keep the plain default.
        var talkMoved = false
        if d === UserDefaults.standard {
            let loaded = CompanionSettings.load(from: d, symbolicHotKeys: AppState.symbolicHotKeys,
                                                keyboardSources: AppState.keyboardSources)
            companion = loaded.settings
            talkMoved = loaded.moved
        } else {
            companion = CompanionSettings.load(from: d)
        }
        mode = InputMode(rawValue: d.string(forKey: "mode") ?? "") ?? .background
        brainURL = d.string(forKey: "brainURL") ?? StarDive.defaultBrainURL
        localModelBaseURL = d.string(forKey: "localModelBaseURL") ?? ""
        let initialProvider: String
        if let saved = d.string(forKey: "provider") {
            let normalized = saved == "Doubao (Ark)" ? Doubao.name : saved
            if edition.allows(providerName: normalized) {
                initialProvider = normalized
                model = d.string(forKey: "model") ?? BrainLaunch.provider(named: normalized, edition: edition).defaultModel
            } else {
                let fallback = edition.fallbackProvider
                let fallbackModel = ModelChoice.preselectedModel(provider: fallback, edition: edition)
                initialProvider = fallback
                model = fallbackModel
                d.set(fallback, forKey: "provider")
                d.set(fallbackModel, forKey: "model")
            }
        } else if Self.existingInstall(d) {
            if edition.supportsOpenAI {
                // An install from before the first-model pick saved the provider
                // only when it changed: its implicit choice was OpenAI. Keep it
                // (and save it), so the consent it gave names the same company.
                let kept = d.string(forKey: "model") ?? "gpt-6-luna"
                initialProvider = "OpenAI"
                model = kept
                d.set("OpenAI", forKey: "provider")
                d.set(kept, forKey: "model")
            } else {
                let fallback = edition.fallbackProvider
                let fallbackModel = ModelChoice.preselectedModel(provider: fallback, edition: edition)
                initialProvider = fallback
                model = fallbackModel
                d.set(fallback, forKey: "provider")
                d.set(fallbackModel, forKey: "model")
            }
        } else {
            // Never chosen: the first model that works with what is already on
            // this Mac (saved keys now; the Codex and Ollama checks refine it
            // in pickFirstModel). Nothing is sent before the disclosure names
            // this provider's company.
            let first = ModelChoice.firstWorking(keySaved: { AppState.keyPresence.has($0) }, chatgpt: .unchecked,
                                                 ollamaModels: [], edition: edition)
            initialProvider = first.provider
            model = first.model
            // didSet does not run in init: save the pick, or the next launch
            // would see an existing install and fall back to OpenAI.
            d.set(first.provider, forKey: "provider")
            d.set(first.model, forKey: "model")
            d.set(true, forKey: "providerPickedForMe")
        }
        provider = initialProvider
        driveConsent = d.bool(forKey: "driveConsent")
        confirmRisky = d.object(forKey: "confirmRisky") as? Bool ?? true
        let storedCountdown = d.object(forKey: "countdown") as? Int ?? 3
        countdown = min(10, max(1, storedCountdown))
        showBuddy = d.object(forKey: "showBuddy") as? Bool ?? true
        followCursor = d.object(forKey: "followCursor") as? Bool ?? true
        speed = d.object(forKey: "speed") as? Double ?? 0.5
        letModelSeeFreefall = d.bool(forKey: "seeFreefall")
        drawingOn = d.object(forKey: "drawingOn") as? Bool ?? true
        drawingsVisible = d.object(forKey: "drawingsVisible") as? Bool ?? true
        onboarded = d.bool(forKey: "onboarded")
        captureMode = CaptureMode(rawValue: d.string(forKey: "captureMode") ?? "") ?? .defaultMode
        privateApp = d.string(forKey: "privateApp") ?? ""
        consent = Disclosure.Consent()
        speechModel = LocalSpeechModel.named(d.string(forKey: "speechModel"))?.id ?? ""
        liveProvider = LiveProviders.forApp(d.string(forKey: "liveProvider"), edition: edition)
        realtimeOnWake = d.string(forKey: "realtimeOnWake")
        seedRealtime = edition.allows(providerName: Doubao.name) ? d.bool(forKey: "seedRealtime") : false
        doubaoLive = d.object(forKey: "doubaoLive") as? Bool ?? (initialProvider == RaixisAccount.providerName)
        autoStartBrain = d.object(forKey: "autoStartBrain") as? Bool ?? true
        updateDaily = d.bool(forKey: "updateDailyCheck")  // off unless turned on
        voiceLocal = d.bool(forKey: "voiceLocal")
        voiceLanguage = d.string(forKey: "voiceLanguage") ?? ""
        // Answers are written on screen; speaking them is opt-in (off until turned on).
        voiceOn = d.object(forKey: "voiceOn") as? Bool ?? false
        let storedEngine = SpeechSettings.Engine(rawValue: d.string(forKey: "voiceEngine") ?? "") ?? .system  // cloud is opt-in
        voiceEngine = (!edition.supportsOpenAI && storedEngine == .openai) ? .system : storedEngine
        voiceName = d.string(forKey: "voiceName") ?? ""
        voiceRate = d.object(forKey: "voiceRate") as? Double ?? 0.5
        pointerTolerance = PointerTolerance(rawValue: d.string(forKey: "pointerTolerance") ?? "") ?? .standard
        tasks = HistoryStore.shared.loadForLaunch()
        // Before the set existed a plain flag was stored. An old `true`
        // counts as accepted for the current recipients (Live off): turning
        // Live on, or a new company, asks again.
        consent = Disclosure.Consent.load(stored: d.stringArray(forKey: "disclosureRecipients"),
                                          legacyAccepted: d.bool(forKey: "disclosureAccepted"),
                                          legacyRecipients: { self.recipients(includeLive: false) })
        if d.object(forKey: "disclosureAccepted") != nil {
            d.set(consent.stored, forKey: "disclosureRecipients")
            d.removeObject(forKey: "disclosureAccepted")
        }
        if talkMoved { talkMovedNote = SystemShortcuts.movedNote() }
        // Follow decisions only, without refreshing every window at pointer frame rate.
        overlay.model.$confirm.removeDuplicates()
            .handleEvents(receiveOutput: { [weak self] decision in
                if decision != nil { self?.cancelLiveStart() }
            })
            .assign(to: &$pendingDecision)
        overlay.drawing.setVisibleToModel(drawingsVisible)
        if !drawingOn { overlay.drawing.store.setPaused(true) }
    }

    /// macOS's own shortcut table and enabled keyboards (read-only preferences).
    static var symbolicHotKeys: [String: Any]? {
        UserDefaults(suiteName: "com.apple.symbolichotkeys")?.dictionary(forKey: "AppleSymbolicHotKeys")
    }
    static var keyboardSources: Int {
        SystemShortcuts.keyboardSources(
            UserDefaults(suiteName: "com.apple.HIToolbox")?.array(forKey: "AppleEnabledInputSources") as? [[String: Any]])
    }

    /// Internal `--self-test` offline smoke check uses the scripted Demo model
    /// while normal user launches stay strictly on Raixis.
    private var selfTestDemo: Bool { quietSessions && provider == "Demo" }

    var providerSpec: String {
        selfTestDemo ? "fake:demo" : BrainLaunch.spec(provider: provider, model: model, edition: edition)
    }

    /// Voice flags for the brain we start (a brain someone else runs keeps its own).
    /// The voice is set to stay on this Mac: the Whisper server or a speech
    /// model downloaded in Settings > Voice. Live sends audio to its model, so it stays off.
    var voiceKeptLocal: Bool { voiceLocal || !speechModel.isEmpty }
    var brainArguments: [String] {
        let args = BrainLaunch.Voice(local: voiceLocal, language: voiceLanguage, model: speechModel).serveArguments
        return (selfTestDemo || firstLook) ? args + ["--self-test"] : args
    }

    /// What the connected brain says about its speech-to-text
    /// (`session.created.voice_local`); nil before it says so or for an older brain.
    @Published var brainReportsVoiceLocal: Bool?
    /// A same-service override can change the planner without changing the disclosure.
    private var reportedPlanner: String?
    /// The planner, safety check and speech-to-text the connected brain
    /// reported (`session.created`; speech-to-text only when it leaves the
    /// Mac). A brain the app did not start can use other companies than the
    /// settings say, so the disclosure names these too (public #1250).
    @Published var brainReportsSpecs: [String] = []

    /// True only when the connected brain reported that the voice stays on
    /// this Mac: what the disclosure says, and what drops the Live model's
    /// company from the recipients. The setting alone never counts.
    var voiceStaysLocal: Bool { BrainLaunch.Voice.staysLocal(brainReported: brainReportsVoiceLocal) }

    /// Turning on local speech ends Live before we restart our brain.
    func setVoiceLocal(_ on: Bool) {
        voiceLocal = on
        if on && live { endLive(notify: true) }
        brainSettingsChanged()
    }

    // MARK: - What leaves the Mac

    /// Who receives data: the model's company, the Live model's (only while
    /// Live is on), OpenAI when its key is saved (speech-to-text and the
    /// safety check), and whoever the connected brain reported it uses.
    func recipients(includeLive: Bool) -> [String] {
        Disclosure.recipients(provider: provider, model: model, liveProvider: includeLive ? selectedLiveProvider : nil,
                              openAIKey: edition.supportsOpenAI && !singlePlatform && KeychainStore.has(account: "OPENAI_API_KEY"), localBaseURL: localBaseURL,
                              voiceLocal: voiceStaysLocal, decider: singlePlatform ? nil : deciderSpec,
                              brainSpecs: brainReportsSpecs + (includeLive && usesJev ? jevRecipients : []),
                              baseURL: { self.brainBaseURL(vendor: $0) })
    }

    /// Normalized custom local model base URL from UI settings, or nil when blank/invalid.
    var configuredLocalModelBaseURL: String? {
        let trimmed = localModelBaseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, let u = URL(string: trimmed),
              let scheme = u.scheme?.lowercased(), ["http", "https"].contains(scheme),
              let host = u.host, !host.isEmpty else { return nil }
        return trimmed
    }

    /// Extra non-secret environment variables passed to the brain this app starts.
    var brainEnvironment: [String: String] {
        var env: [String: String] = [:]
        if usesHostedJev { env["FREEFALL_JEV_GATEWAY"] = "raixis" }
        if provider == "Local", let url = configuredLocalModelBaseURL {
            env["FREEFALL_OLLAMA_BASE_URL"] = url
        }
        return env
    }

    /// Where the Local (Ollama / llama-server / LM Studio) model runs, as the brain will read it.
    var localBaseURL: String? { configuredLocalModelBaseURL ?? brainBaseURL(vendor: "ollama") }

    /// What the connected brain says its safety checker is
    /// (`session.created.decider`); nil before it says so.
    @Published var brainReportsDecider: String?

    /// The safety checker: what the connected brain reported, else what the
    /// brain the app starts will read (environment, then its config file).
    var deciderSpec: String? {
        if let reported = brainReportsDecider { return reported }
        return Disclosure.deciderSpec(env: ProcessInfo.processInfo.environment, configText: brainConfigText)
    }

    var brainConfigText: String? {
        let config = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/stardive/config.toml")
        return try? String(contentsOf: config, encoding: .utf8)
    }

    /// A vendor's custom base URL as the brain will read it (environment, then
    /// its config file); nil for the company's own API. The onboarding key
    /// check sends the key there, as the brain will.
    func brainBaseURL(vendor: String) -> String? {
        if vendor == "ark" || vendor == "bailian" || vendor == "raixis" { return nil }
        return Disclosure.baseURL(vendor: vendor, env: ProcessInfo.processInfo.environment, configText: brainConfigText)
    }

    /// Who receives per-app notes (the planner only), named like the disclosure.
    var notesRecipient: String? {
        Disclosure.notesRecipient(provider: provider, model: model, localBaseURL: localBaseURL)
    }

    var disclosureText: String {
        if usesSeedRealtime && !voiceStaysLocal && shownRecipients.contains(Disclosure.seedRealtimeRecipient) {
            let tasks = tr("火山方舟接收桌面任务所需的画面、控件文字和指令。豆包语音按需接收控件名称、位置和操作结果。",
                           "Ark receives screen content, control text and task instructions. Doubao Voice can request control names, positions and action results.")
            let memory = companion.memoryEnabled
                ? tr("近期任务和偏好摘要会随规划请求发送。", "Planning requests include recent tasks and preferences.") : ""
            return [seedRealtimeNote, tasks, memory].filter { !$0.isEmpty }.joined(separator: SeedLanguage.chinese ? "" : " ")
        }
        if SeedLanguage.chinese {
            if shownRecipients.isEmpty {
                return "StarDive 仅在这台 Mac 上处理屏幕、语音和应用文字。"
                    + (companion.memoryEnabled ? "最近任务和偏好保存在本机。" : "")
            }
            let services = recipientNames
            let audio = voiceStaysLocal ? "语音留在本机，转写文字会随指令发送。"
                : usesSeedRealtime ? "按住说话会发送录音。实时音视频单独授权。"
                : usesDoubaoLive ? (usesRaixis ? "唤起小岛即开始倾听，停顿后按句发给星图锐识。" : "唤起小岛即开始倾听，停顿后按句发给火山方舟。")
                : "使用云端语音时也会发送录音。"
            return "StarDive 会把所选画面、控件文字和指令发给\(services)。\(audio)"
                + (companion.memoryEnabled ? "已开启记忆，近期任务和偏好摘要也会随请求发送。" : "")
        }
        return Disclosure.firstRun(recipients: shownRecipients, voiceLocal: voiceStaysLocal, memoryOn: companion.memoryEnabled)
    }

    /// The app Private mode shares, nil when none is picked.
    var sharedApp: String? {
        let name = privateApp.trimmingCharacters(in: .whitespacesAndNewlines)
        return name.isEmpty ? nil : name
    }

    var menuBarActivity: MenuBarActivity {
        MenuBarActivity(label: status == .connected ? label : .idle, microphoneOpen: listening || live)
    }

    func observeMenuBar(_ changed: @escaping () -> Void) -> AnyCancellable {
        $status.combineLatest($live, $captureMode, $privateApp)
            .combineLatest($label, $listening, $audioWarningShowing.removeDuplicates())
            .sink { _ in changed() }
    }

    /// The microphone is still open during a stall. Replace only the resting
    /// Listening label, keeping the active indicator and any task or confirmation.
    var menuBarMicWarning: String? {
        guard audioWarningShowing, status == .connected, menuBarActivity.displayLabel == .listening else { return nil }
        return Self.noAudioWarning
    }

    var menuBarAccessibilityLabel: String {
        // A reconnect can leave the mic open. Don't announce Listening during a stall.
        if status != .connected && audioWarningShowing { return "StarDive" }
        let label = menuBarActivity.displayLabel
        let word = menuBarMicWarning ?? (label == .idle ? "" : label.localizedWord)
        let name = word.isEmpty ? "StarDive" : "StarDive, \(word)"
        return status == .connected ? "\(name). \(sendingText)" : name
    }

    /// The streaming indicator line, while connected.
    var sendingText: String {
        if captureMode == .screen, reviewDisplays { return tr("请重新确认共享显示器", "Review the shared displays") }
        if SeedLanguage.chinese {
            if needsTarget { return "请选择要共享的应用" }
            let scope = sharingScope
            let recipients = recipients(includeLive: live)
            if recipients.isEmpty { return "\(scope)，仅在本机处理" }
            let target = recipients.map(Self.recipientLabel).joined(separator: "、")
            let when = menuBarActivity.isActive ? "正在发送给" : "请求时发送给"
            return "\(scope)，\(when)\(target)" + (voiceStaysLocal ? "。语音留在本机" : "")
        }
        let indicator = Disclosure.indicator(capture: captureMode, targetApp: sharedApp, recipients: recipients(includeLive: live),
                             active: menuBarActivity.isActive, voiceLocal: voiceStaysLocal)
        return linkedDisplays == nil ? indicator : "\(sharingScope) · \(indicator)"
    }

    /// Apps Private mode can share: running apps with a Dock icon, not StarDive.
    static func shareableApps() -> [String] {
        let own = ProcessInfo.processInfo.processIdentifier
        let names = NSWorkspace.shared.runningApplications
            .filter { $0.activationPolicy == .regular && $0.processIdentifier != own }
            .compactMap(\.localizedName)
        return Array(Set(names)).sorted { $0.localizedCaseInsensitiveCompare($1) == .orderedAscending }
    }

    /// A capture change takes effect on a fresh session.
    func captureChanged(_ changed: Bool) {
        guard changed else { return }
        if singlePlatform { cancelCaptureInput() }
        endDoubaoLive()
        guard session != nil || (usesSeedModel && onboarded && !quietSessions) else { return }
        connect()
    }

    func acceptDisclosure() {
        let wanted = needsDisclosure  // something tried to connect before
        let liveWanted = wantsLive
        consent.accept(shownRecipients)
        needsDisclosure = false
        wantsLive = false
        if liveWanted {
            setLive(true)  // connects too when needed
        } else if wanted || !pendingText.isEmpty || demo == .running {
            connect()
        }
    }

    /// Shown under the disclosure when it comes back: the companies added
    /// since the user last agreed (nil on the first run).
    var disclosureNewLine: String? {
        guard consent.accepted != nil else { return nil }
        let new = consent.unaccepted(shownRecipients)
        if SeedLanguage.chinese && !new.isEmpty { return "本次新增接收方为" + new.map(Self.recipientLabel).joined(separator: "、") }
        return Disclosure.newRecipientsLine(new)
    }

    var menuBarTitle: String {
        if captureMode == .screen, reviewDisplays { return tr("共享已暂停", "Sharing paused") }
        if SeedLanguage.chinese {
            if needsTarget { return "未选择共享应用" }
            let scope = captureMode == .screen ? "屏幕" : (sharedApp ?? "")
            let to = recipients(includeLive: live).map(Self.recipientLabel).joined(separator: "、")
            if to.isEmpty { return "仅限本机" }
            return menuBarActivity.isActive ? "\(scope) → \(to)" : "请求时发送给\(to)"
        }
        return Disclosure.menuBarTitle(capture: captureMode, targetApp: sharedApp, recipients: recipients(includeLive: live),
                                active: menuBarActivity.isActive)
    }

    /// What the session gets: Demo forces dry run whatever the mode switch says.
    var effectiveMode: InputMode {
        BrainLaunch.effectiveMode(requested: forcedMode ?? mode, provider: provider, driveConsent: driveConsent)
    }

    /// Keychain accounts handed to the brain we start, as environment variables
    /// of that process only: the selected provider's, the Live model's, and
    /// OpenAI's (speech-to-text, safety checker). Read only for our own brain.
    var usesHostedJev: Bool {
        usesSeedRealtime && autoStartBrain && BrainLaunch.localEndpoint(brainURL) != nil
            && defaults.bool(forKey: RaixisAccount.jevPreference)
    }
    var usesJev: Bool { usesHostedJev || (!RaixisAccount.testGateway && usesSeedRealtime && keyIsSaved(BrainLaunch.jevKey)) }
    private var jevRecipients: [String] {
        usesHostedJev ? ["raixis-jev:jev-latest", "jev:jev-latest"] : ["jev:jev-latest"]
    }

    var keyAccountsForBrain: [String] {
        if usesArk && !usesDoubaoLive && seedRealtime { return [Doubao.key] }
        return BrainLaunch.brainKeyAccounts(provider: provider, liveProvider: selectedLiveProvider, edition: edition)
            + (usesJev && !usesHostedJev ? [BrainLaunch.jevKey] : [])
    }

    /// What to say when the app uses a brain it did not start.
    var externalBrainNote: String {
        let account = BrainLaunch.provider(named: provider, edition: edition).keyAccount
        return BrainLaunch.externalBrainNote(brainURL: brainURL, provider: provider,
                                             keySaved: account.map { KeychainStore.has(account: $0) } ?? false)
    }

    /// Checks this app's own permissions for a request, records what it found
    /// for `stardive-client doctor`, and returns the problem that stops the request.
    /// `--self-test` sessions use gray frames and ask for nothing, so nothing stops them.
    func checkReadiness(for input: InputReadiness.Input, record: Bool = true) -> InputReadiness.Problem? {
        let permissions = currentPermissions()
        if record { recordStatus(permissions) }
        guard !quietSessions else { return nil }
        inputProblem = InputReadiness.blocking(permissions, for: input)
        return inputProblem
    }

    /// The grants macOS reports, plus whether this session's capture just
    /// delivered a real frame: the Screen Recording preflight can say no
    /// while capture works, and a frame is the better evidence.
    func currentPermissions(now: Date = Date()) -> InputReadiness.Permissions {
        var p = readPermissions()
        p.screenFramesSeen = InputReadiness.framesSeen(lastFrame: session?.lastScreenFrameAt, now: now)
        return p
    }

    // Security.framework can hold its process-wide lock while asking macOS
    // for access. Even an attributes-only lookup would block the UI there.
    var startingLocalService: Bool {
        status == .connecting && autoStartBrain && session == nil && !quietSessions
    }

    /// Writes the status file `stardive-client doctor` reads (no keys, no text).
    func recordStatus(_ permissions: InputReadiness.Permissions? = nil) {
        // Until the worker returns, keep the last truthful snapshot.
        guard !startingLocalService else { return }
        let account = BrainLaunch.provider(named: provider, edition: edition).keyAccount
        let key = account.map { keyIsSaved($0) ? "saved" : "missing" } ?? "not-needed"
        recordReadiness(InputReadiness.Status(checkedAt: Date(), appPath: Bundle.main.bundlePath,
                                              permissions: permissions ?? currentPermissions(), provider: provider,
                                              modelKey: key, talkShortcutProblem: shortcutNote))
    }

    /// Plain-words check before a real run: does the picked provider have a key?
    var missingKey: String? {
        if selfTestDemo { return nil }
        let p = BrainLaunch.provider(named: provider, edition: edition)
        guard let account = p.keyAccount, !KeychainStore.has(account: account) else { return nil }
        return "\(p.name) needs a key. Paste it in Settings > Models."
    }

    var current: TaskRecord? { tasks.first { $0.state == "active" } }
    var recent: [TaskRecord] { Array(tasks.filter { $0.state != "active" }.prefix(3)) }

    // MARK: - Session

    private var connectionAttempt = UUID()

    /// Start the local brain if needed (and allowed), then open the session.
    func connect() {
        if captureMode == .screen, reviewDisplays, !firstLook { return }
        if usesSeedRealtime && live { endLive(notify: true) }
        cancelLiveStart()
        arkFrameReady = false
        liveReady = false
        arkCaptureIssue = nil
        reconnectWork?.cancel()  // a connect now replaces a scheduled retry
        reconnectWork = nil
        let attempt = UUID()
        connectionAttempt = attempt
        retireCurrentSession()
        session?.close()
        session = nil
        reportedPlanner = nil
        brainReportsVoiceLocal = nil  // the next brain says for itself
        brainReportsSpecs = []
        brainReportsDecider = nil
        if !firstLook, let issue = seedPlannerIssue {
            status = .unreachable(issue.full)
            brainNote = issue.full
            failPending(issue.full)
            endLiveWithoutSession()
            return
        }
        // Nothing is captured or sent before the user accepted the disclosure.
        // The first look is the one exception: it captures nothing, its brain
        // runs the Demo model with no keys on this Mac (OnboardingFlow.firstLookAllowed).
        guard disclosureAccepted || firstLook else {
            status = .off
            needsDisclosure = true
            showDisclosure()
            return
        }
        if usesSeedModel && !quietSessions && !firstLook && onboarded {
            if needsTarget || needsRaixisSignIn { status = .off; return }
        }
        guard let url = BrainLaunch.sessionURL(brainURL) else {
            let why = tr("请在「设置 → 运行服务」填写有效的地址：本机支持 ws://，远程服务必须使用加密的 wss://。",
                         "Enter a valid ws:// (local) or wss:// (remote) address in Settings > Brain.")
            status = .unreachable(why)
            brainNote = why
            failPending(why)
            endLiveWithoutSession()
            return
        }
        if firstLook, !OnboardingFlow.firstLookAllowed(autoStartBrain: autoStartBrain, brainURL: url.absoluteString,
                                                       sessionOpen: false) {
            status = .off
            failPending("The first look needs StarDive to start its own brain on this Mac (Settings > Brain).")
            return
        }
        status = .connecting
        guard autoStartBrain, BrainLaunch.localEndpoint(url.absoluteString) != nil else {
            brainNote = brain.running ? nil : externalBrainNote  // keys are never pushed to a brain we did not start
            openSession(at: url)
            return
        }
        brainNote = brain.running ? nil : "Starting the brain"
        ensureBrain(url.absoluteString) { [weak self] outcome in
            // A newer connect() owns the session now; this completion is stale.
            guard let self, self.connectionAttempt == attempt else { return }
            if case .failed = outcome { self.brainHealth(false) } else if outcome == .started { self.brainHealth(true) }
            switch outcome {
            case .started:
                self.brainNote = self.brain.movedNote  // nil unless another program held the port
                self.openSession(at: url)
            case .alreadyRunning where !self.brain.running:
                // Something this app did not start holds the brain's port: it
                // could be another user's process or a sandboxed app, so it
                // gets no session. A brain the user runs
                // on purpose works with "Start the brain automatically" off.
                let why = BrainLaunch.foreignListenerNote(url: url.absoluteString)
                self.brainNote = why
                self.status = .unreachable(why)
                self.failPending(why)
                self.endLiveWithoutSession()
            case .alreadyRunning:
                self.brainNote = nil
                self.openSession(at: url)
            case .failed(let why):
                self.brainNote = why
                self.status = .unreachable(why)
                self.failPending(why)
                self.endLiveWithoutSession()
                if self.reconnectAttempt > 0 { self.recover(after: why) }  // a retry that failed: the next one
            }
        }
    }

    /// Starts the brain we own (or finds one running), then calls `done` on
    /// the main queue; replaced in tests so no real brain starts.
    lazy var ensureBrain: (String, @escaping (BrainProcess.Outcome) -> Void) -> Void = { [unowned self] url, done in
        let accounts = self.brainAccounts
        let read = self.brainKeys
        self.brain.ensure(brainURL: url, providerSpec: self.brainProviderSpec, arguments: self.brainArguments,
                          environment: self.brainEnvironment, keys: { read(accounts) }, done: done)
    }

    /// No session can open (the brain did not start, for example after a
    /// mode change reconnected Live): Live turns off and closes the mic
    /// instead of showing Listening with audio going nowhere.
    private func endLiveWithoutSession() {
        guard live else { return }
        endLive(notify: false)
        overlay.model.showError("No brain to talk to: Live is off")
    }

    /// A key or the model changed: restart the brain we started so it picks them up.
    func brainSettingsChanged() {
        endDoubaoLive()
        // Before the consent (a brain left from the first look), never connect:
        // connect() would ask for the disclosure, and accepting it would start
        // a capturing session before the permissions page. Stop the brain; the
        // first connect after the consent starts it with the chosen model.
        if !disclosureAccepted && !firstLook {
            if let active = session {
                cancelCaptureInput()
                active.userStop()
                retireCurrentSession()
                active.close()
                session = nil
                status = .off
                arkFrameReady = false
                if onboarded { needsDisclosure = true; showDisclosure() }
            }
            if brainIsRunning() { stopOwnBrain() }
            return
        }
        switch BrainLaunch.settingsChange(brainRunning: brainIsRunning(), sessionOpen: session != nil) {
        case .nothing:
            return
        case .reconnect:
            connect()  // re-apply the effective mode (Demo = dry run)
        case .restart:
            DispatchQueue.global().async { [self] in
                brain.stop()
                DispatchQueue.main.async { self.connect() }
            }
        }
    }

    /// Is the brain this app started running; replaced in tests.
    lazy var brainIsRunning: () -> Bool = { [unowned self] in self.brain.running }
    /// Stops the brain this app started, off the main thread; replaced in tests.
    lazy var stopOwnBrain: () -> Void = { [unowned self] in
        DispatchQueue.global().async { self.brain.stop() }
    }

    /// Applies a provider or model change; replaced in tests to count calls.
    lazy var applyBrainSettings: () -> Void = { [unowned self] in self.brainSettingsChanged() }

    /// Onboarding's model cards. On Run onboarding again while connected, the
    /// running brain and session switch to the new model at once, so frames
    /// never keep going to the old company while the menu bar names the new
    /// one; on a first run nothing is connected yet and nothing else happens.
    /// ChatGPT plan restarts through `setUseChatGPTPlan`.
    func chooseModel(_ name: String) {
        guard edition.allows(providerName: name) else { return }
        providerPickedForMe = false  // the user chose, even the card the app had picked
        if name == ChatGPTPlan.providerName { setUseChatGPTPlan(true); return }
        guard provider != name else { return }
        if name == "Demo" {
            useDemoModel()
        } else {
            provider = name
            if (name == Doubao.name || name == RaixisAccount.providerName) && defaults.object(forKey: "doubaoLive") == nil { doubaoLive = true }
            model = ModelChoice.preselectedModel(provider: name, edition: edition)
        }
        applyBrainSettings()
    }

    func failPending(_ why: String) {
        let unsent = pendingText.filter { !$0.replay }
        let restore = canRestoreDraft
        pendingText.removeAll()
        if firstLook {
            firstLookState = .failed(why)
            endFirstLook()
            return
        }
        if demo == .running {
            demo = .failed(why)
            forcedMode = nil  // the next session uses the mode the user picked
        } else if !unsent.isEmpty {
            lastFailedRequest = unsent.last?.text
            if restore { draft = unsent.map { $0.originalDraft ?? $0.text }.joined(separator: "\n") }
            showProblem(tr("指令未发送。", "Request not sent. ") + why)
        }
    }

    func openSession(at url: URL) {
        session?.close()
        session = nil
        var cfg = SessionConfig()
        if let own = brain.ownerConnection(for: url) {
            // Only the brain this app started, at the address it bound.
            cfg.brainURL = own.url
            cfg.ownerToken = own.token
        } else if autoStartBrain, BrainLaunch.localEndpoint(url.absoluteString) != nil {
            // Auto-start on and a local address, but no brain of ours to prove
            // itself (it exited, or never started): never fall back to a
            // session without the proof.
            let why = BrainLaunch.ownBrainMissingNote
            brainNote = why
            status = .unreachable(why)
            failPending(why)
            endLiveWithoutSession()
            if reconnectAttempt > 0 { recover(after: why) }
            return
        } else {
            cfg.brainURL = url
        }
        cfg.mode = effectiveMode
        cfg.driveConsent = driveConsent
        cfg.captureMode = captureMode
        cfg.sharedDisplayID = sharedDisplayID
        cfg.linkedDisplays = captureMode == .screen ? linkedDisplays : nil
        cfg.targetApp = captureMode == .app ? sharedApp : nil  // Private mode: input and capture stay in that app
        cfg.confirmations = confirmRisky
        cfg.seedDirect = true
        cfg.seedJev = usesJev
        cfg.confirmCountdown = confirmationWait
        cfg.captureEnabled = disclosureAccepted
        cfg.pointerTolerance = pointerTolerance
        cfg.capture.includeOwnWindows = letModelSeeFreefall
        cfg.drawingsVisible = drawingsVisible
        overlay.drawing.setVisibleToModel(drawingsVisible)
        cfg.speakLive = liveVoice
        cfg.speech = speechSettings
        // Read only when the cloud voice is picked; it stays in this process.
        let allowOpenAI = edition.supportsOpenAI
        cfg.speechKey = { allowOpenAI ? KeychainStore.read(account: "OPENAI_API_KEY") : nil }
        // Push to talk's last path: Apple's speech, on this Mac only.
        cfg.onDeviceSpeech = AppleOnDeviceSpeech()
        cfg.speechLocale = SpeechFallback.locale(voiceLanguage: voiceLanguage)
        if quietSessions || firstLook {
            cfg = Self.withoutCapture(cfg, drawOnScreen: !quietSessions)
        }
        let s = ClientSession(config: cfg, overlay: overlay)
        wire(s)
        status = .connecting
        session = s
        s.start()
    }

    /// What the app does with a session's events. Separate from opening it,
    /// so tests can drive a session that never connects anywhere.
    func wire(_ s: ClientSession) {
        s.confirmCountdown = confirmationWait
        s.events.connected = { [weak self, weak s] created in
            guard let self, let s, self.session === s else { return }
            self.status = .connected
            self.brainSession = created.session
            self.reportedPlanner = created.provider
            self.brainReportsVoiceLocal = created.voice_local
            self.brainReportsDecider = created.decider
            // An older brain reports its planner and checker but not `stt`:
            // its speech-to-text is named as unknown unless the voice stays here.
            let reportsJobs = created.provider != nil || created.decider != nil
            let stt = created.voice_local == true
                ? nil : created.stt ?? (reportsJobs ? Disclosure.unknownSpeechSpec : nil)
            self.brainReportsSpecs = [created.provider, created.decider, stt].compactMap { $0 }
            // The brain sends screen, text or audio to a company the user
            // has not accepted (a hand-started brain with a key in its shell,
            // or a safety checker set outside the config file the app reads):
            // close before anything is sent, and ask with that company named.
            // Queued requests wait for the answer.
            guard self.disclosureAccepted else {
                s.close()
                self.session = nil
                self.status = .off
                if self.live { self.endLive(notify: false) }
                self.needsDisclosure = true
                self.showDisclosure()
                return
            }
            self.rememberedTaskIDs.removeAll()
            if !self.firstLook { self.sendMemory() }  // before any queued request, so its plan gets it
            if !self.usesSeedModel || self.quietSessions || self.firstLook {
                let queued = self.pendingText
                self.pendingText.removeAll()
                queued.forEach { self.session?.sendText($0.text, replay: $0.replay) }
            }
            if self.reconnectAttempt > 0 {  // back after a drop: say so
                self.reconnectAttempt = 0
                self.notify(.reconnected, state: .done)
            }
            // Recheck the model and speech settings reported by a replacement brain.
            if self.live, let refusal = self.doubaoLiveRefusal {
                self.endLive(notify: false)
                self.notify(refusal, state: .error)
            } else if self.live && !self.voiceKeptLocal && !self.voiceStaysLocal {
                s.startLive(provider: self.selectedLiveProvider)
            } else if self.live {
                self.endLive(notify: false)
            }
            self.resumeLiveStart()
        }
        s.events.disconnected = { [weak self, weak s] why in
            // A session we closed on purpose (reconnect, demo) reports late; ignore it.
            guard let self, let s, self.session === s else { return }
            // Only a connection that was up, or a retry, recovers by itself:
            // a session refused before it opened (Drive without Input
            // Monitoring) would only fail again.
            let lost = self.status == .connected || self.reconnectAttempt > 0
            self.retireCurrentSession()
            self.arkFrameReady = false
            self.status = .unreachable(why)
            self.failPending(why)
            self.cancelCaptureInput()
            if lost { self.recover(after: why) }
        }
        s.events.frame = { [weak self, weak s] _ in
            guard let self, let s, self.session === s, self.usesSeedModel, !self.arkFrameReady else { return }
            self.arkFrameReady = true
            if self.barDetail == "画面就绪后，请再次开启麦克风。" || self.barDetail == "画面尚未就绪，请稍后再按住说话。" {
                if self.answerIsProblem && self.answer == self.barDetail { self.answer = nil }
                self.barDetail = ""
            }
            if self.answerIsProblem, let issue = self.arkCaptureIssue, self.answer?.hasPrefix(issue) == true {
                self.answer = nil
            }
            self.arkCaptureIssue = nil
            guard self.disclosureAccepted else { return }
            self.resumeLiveStart()
            let requests = self.pendingText
            self.pendingText.removeAll()
            requests.forEach { s.sendText($0.text, replay: $0.replay) }
        }
        s.events.willMoveCapture = { [weak self, weak s] in
            guard let self, let s, self.session === s else { return }
            self.cancelCaptureInput()
            self.arkFrameReady = false
            self.barDetail = "窗口已跨屏，上次任务已停止。请核对新画面后再下达指令。"
        }
        s.events.sharingEnded = { [weak self, weak s] reason in
            guard let self, let s, self.session === s else { return }
            self.retireCurrentSession()
            self.session = nil
            self.cancelCaptureInput()
            self.arkFrameReady = false
            self.linkedDisplays = nil
            self.reviewDisplays = true
            self.status = .off
            self.barDetail = reason == "display_handshake"
                ? tr("多屏联动需要新版内置服务。请检查设置后重新选择。", "Use the updated built-in service, then select displays again.")
                : tr("显示器布局已变化或采集已中断。请在隐私设置中重新确认共享范围。",
                     "The display layout changed or capture stopped. Review sharing in Privacy.")
            self.showProblem(self.barDetail, pane: .privacy)
        }
        s.events.displayMatches = { [weak self, weak s] ids in
            guard let self, let s, self.session === s, let selection = self.linkedDisplays else { return }
            let names = ids.compactMap { id in selection.sources.firstIndex(of: id).map { String($0 + 1) } }
            if names.count > 1 {
                self.barDetail = tr("多块屏幕匹配，请指定屏号（\(names.joined(separator: "、"))）",
                                    "Multiple matches. Specify a screen (\(names.joined(separator: ", "))).")
            } else if let n = names.first, ids.first != selection.foreground {
                self.barDetail = tr("第 \(n) 屏是只读参考屏。如需操作，请在隐私设置中切换操作屏。",
                                    "Screen \(n) is read-only. Change the input screen in Privacy to act there.")
            }
        }
        s.events.stoppedInput = { [weak self, weak s] in
            guard let self, let s, self.session === s else { return }
            self.cancelCaptureInput()
        }
        s.events.liveState = { [weak self, weak s] l in
            guard let self, let s, self.session === s else { return }
            let matched = l.on && self.live && (!self.usesDoubaoLive || l.provider == self.selectedLiveProvider)
            self.liveReady = matched
            if self.live && self.usesDoubaoLive {
                self.audioWatchLock.lock()
                self.doubaoAudioSession = matched ? s : nil
                self.audioWatchLock.unlock()
            }
            if matched && self.usesSeedRealtime {
                self.liveDetail = tr("豆包实时音视频传输中", "Streaming screen and audio to Doubao Voice")
            } else if l.on && LiveProviders.isDoubao(l.provider) {
                self.liveDetail = self.usesRaixis
                    ? tr("星图锐识正在按句听写", "Raixis: speak, then pause")
                    : tr("锐识 Dive 正在按句听写", "Raixis Dive: speak, then pause")
            } else {
                self.liveDetail = l.error ?? l.provider.map { "\($0.split(separator: ":").last ?? "")，\(Int((l.fps ?? 1).rounded())) fps" }
            }
            if !l.on && self.live {
                self.endLive(notify: false)
                // endLive clears the overlay. Keep Doubao's refusal visible.
                if self.usesDoubaoLive, let reason = l.error, !reason.isEmpty {
                    let short = self.usesRaixis ? tr("连续语音已关闭", "Hands-free voice is off") : "Doubao Live is off"
                    self.notify(CompanionNotice(short: short, full: reason), state: .error, pane: .voice)
                }
            }
        }
        var writtenTask: String?
        s.events.guide = { [weak self, weak s] mark in
            guard let self, let s, self.session === s else { return }
            guard mark.kind == "answer", let text = mark.label else { return }
            if s.overlay?.drawing.store.items.contains(where: { $0.spec.shape == .answer && $0.spec.text == text }) == true {
                writtenTask = self.current?.id
                self.answer = nil
                self.answerIsProblem = false
            } else { self.showAnswer(text) }
        }
        s.events.say = { [weak self, weak s] text in
            guard let self, let s, self.session === s else { return }
            self.demoSaid = text
            if self.usesSeedModel { self.barDetail = text }
            // Keep the full written answer when a short spoken summary follows.
            if let writtenTask, writtenTask == self.current?.id { return }
            if s.presentSpokenAnswer(text) {
                self.answer = nil
                self.answerIsProblem = false
            } else { self.showAnswer(text) }
        }
        // Live text is cumulative. Keep it visible on the island even when
        // playback is disabled, without starting a second system voice.
        var partialReply: String?
        s.events.liveTranscript = { [weak self, weak s] line in
            guard let self, let s, self.session === s, self.live, self.liveReady, self.usesSeedRealtime,
                  line.role == "agent", !self.answerIsProblem else { return }
            self.showAnswer(line.text)
            partialReply = line.final == true ? nil : self.answer
        }
        s.events.liveActivity = { [weak self, weak s] activity in
            guard let self, let s, self.session === s, self.live, self.usesSeedModel else { return }
            if self.usesSeedRealtime && activity.who == "agent" {
                if activity.interrupted == true, let partialReply, self.answer == partialReply, !self.answerIsProblem {
                    self.answer = nil
                }
                partialReply = nil
                return
            }
            guard activity.who == "user" else { return }
            if activity.active { self.answer = nil; self.progress(.idle) }
            self.barDetail = activity.active ? "正在听你说…" : "正在理解语音和当前画面…"
        }
        s.events.label = { [weak self, weak s] l in
            guard let self, let s, self.session === s else { return }
            self.label = BuddyState(label: l.label)
            switch self.label {
            case .paused: self.progress(.idle)
            case .thinking where self.turnProgress != .failedStep: self.progress(.thinking)
            case .listening, .idle:
                if self.turnProgress == .working || self.turnProgress == .thinking || self.turnProgress == .waiting {
                    self.progress(.idle)
                }
            default: break
            }
            if self.label == .listening && ["正在听你说…", "正在理解语音和当前画面…"].contains(self.barDetail) {
                self.barDetail = ""
            }
        }
        // The companion shows the brain's resting Listening only while the
        // mic is open; the stall stop (`checkMicrophoneAudio`) closes it too.
        s.microphoneOpen = { [weak self] in self.map { $0.listening || $0.live } ?? false }
        s.events.task = { [weak self, weak s] t in
            guard let self, let s, self.session === s else { return }
            self.taskUpdated(t)
        }
        var pending: HistoryDecision?
        s.events.confirmationShown = { [weak self, weak s] request in
            guard let self, let s, self.session === s else { return }
            pending = HistoryDecision(request, session: self.brainSession, tasks: self.tasks)
        }
        s.events.confirmationAnswered = { [weak self, weak s] id, approved in
            guard let self, let s, self.session === s, pending?.id == id else { return }
            defer { pending = nil }
            if pending?.resolve(approved, session: self.brainSession, tasks: &self.tasks) == true {
                HistoryStore.shared.save(self.tasks, session: self.brainSession)
            }
        }
        s.events.commandBegan = { [weak self, weak s] _ in
            guard let self, let s, self.session === s else { return }
            self.progress(.working)
        }
        s.events.commandDone = { [weak self, weak s] c, out in
            guard let s, self?.session === s else { return }
            if c.line.hasPrefix("type ") { self?.insertFinished(ok: out.ok, dryRun: c.mode == InputMode.dryRun.rawValue) }
            self?.commandDone(c, out)
        }
        s.events.error = { [weak self, weak s] e in
            guard let self, let s, self.session === s else { return }
            if self.usesSeedModel {
                if e.code == "capture_start" { self.arkCaptureIssue = e.message }
                self.barDetail = self.voiceErrorNotice(for: e)?.short ?? e.message
            }
            self.onSessionError(e)
        }
        s.events.clock = { [weak self, weak s] c in
            guard let s, self?.session === s else { return }
            self?.clock(c)
        }
        s.events.log = { NSLog("StarDive: %@", $0) }
    }

    private static let voiceErrorCodes: Set<String> = ["audio", "audio_busy", "audio_empty"]

    func voiceErrorNotice(for e: ErrorEvent, chineseUI: Bool = SeedLanguage.chinese) -> CompanionNotice? {
        guard e.code == "audio" else { return nil }
        let msg = e.message.trimmingCharacters(in: .whitespacesAndNewlines)
        guard msg.caseInsensitiveCompare("No speech heard") == .orderedSame else { return nil }
        let short = chineseUI ? "未识别到语音" : "No speech heard"
        let full = chineseUI
            ? "未识别到语音。请靠近麦克风重试，或在「设置 → 语音」中检查麦克风与转写模型。"
            : "No speech heard. Speak closer to the mic, or check your microphone and speech model in Settings > Voice."
        return CompanionNotice(short: short, full: full)
    }

    private func onSessionError(_ e: ErrorEvent) {
        if e.code == "insert" || e.code == "bad_event" { self.insertFinished(ok: false, dryRun: false) }
        let pane: SettingsView.Pane? = Self.voiceErrorCodes.contains(e.code) ? .voice : nil
        if let notice = voiceErrorNotice(for: e) {
            overlay.model.showError(notice.short)
            showProblem(notice.full, pane: .voice)
            return
        }
        // A brief notice can temporarily cover a previous answer via the
        // observed overlay state. Preserve that answer for copying afterwards.
        let n = CompanionNotice.error(code: e.code, message: e.message)
        if n.full != n.short || answer == nil {
            showProblem(n.full, pane: pane)
        } else {
            problemPane = pane
        }
    }

    /// `replay`: History's "Replay in Dry-run". The title may have been written
    /// by the model or the Live model, so the brain starts it as a model task
    /// (origin "model") and it never becomes a remembered task or preference.
    func ask(_ text: String, replay: Bool = false, references: GuidePoints? = nil) {
        cancelLiveStart()
        userInitiatedStop = false
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        lastFailedRequest = nil
        clearAwaitingTarget()
        // Name a missing permission now, instead of sending a request no frame can follow.
        if let problem = checkReadiness(for: .typed) {
            notify(CompanionNotice(short: problem.short, full: problem.full), state: .error)
            return  // the draft stays, so the request can be sent again once it is fixed
        }
        if needsTarget {
            guard references == nil else { showProblem(Self.pointingExpired); return }
            var request = PendingText(text: t, replay: replay)
            if !replay {
                if text == draft && text != t { request.originalDraft = text }
                draft = ""
                editedWhilePending = false
            }
            let ticket = UUID()
            awaitingTargetTicket = ticket
            awaitingTargetRequest = request
            DispatchQueue.main.asyncAfter(deadline: .now() + 60) { [weak self] in self?.expireAwaitingTarget(ticket) }
            showProblem(
                tr("请先选择要共享的应用，选定后将自动继续当前指令。", "Choose an app to share first. Your request will continue automatically once selected."),
                pane: .privacy
            )
            showSettings(.privacy)
            return
        }
        if usesSeedModel {
            barDetail = ""
            releaseCommandFocus()
        }
        if let session, status == .connected, disclosureAccepted, !usesSeedModel || arkFrameReady || quietSessions {
            guard session.sendText(t, replay: replay, references: references) else {
                showProblem(Self.pointingExpired)
                return
            }
            if !replay { draft = "" }
        } else {
            guard references == nil else { showProblem(Self.pointingExpired); return }
            // Sent once the session is up (the brain may take a few seconds to start).
            if usesSeedModel && !quietSessions && !firstLook {
                guard pendingText.isEmpty else {
                    barDetail = "上一条指令仍在等待画面。要改口请先停止。"
                    return
                }
                let ticket = pendingTicket
                DispatchQueue.main.asyncAfter(deadline: .now() + 15) { [weak self] in self?.expirePending(ticket) }
            }
            // Connection may fail synchronously. Clear before connecting so
            // failPending can restore an unsent request without losing new edits.
            var request = PendingText(text: t, replay: replay)
            if !replay {
                if text == draft && text != t { request.originalDraft = text }
                draft = ""
                editedWhilePending = false
            }
            pendingText.append(request)
            if status != .connecting && (status != .connected || !disclosureAccepted) { connect() }
        }
    }

    // MARK: - First-run dry run

    var demoSaid = ""
    var demoTaskID: String?

    /// Onboarding's "Use the Demo model": retained for internal `--self-test`
    /// and open-source library callers; user-facing official builds stay on Raixis.
    func useDemoModel() {
        guard quietSessions || edition.allows(providerName: "Demo") else { return }
        provider = "Demo"
        model = BrainLaunch.provider(named: "Demo", edition: .openSource).defaultModel
    }

    /// A safe first run: a dry-run session (nothing is posted to any app) with
    /// the picked model, or the scripted Demo model when no key is set.
    func runDemo() {
        if let missing = missingKey {
            demo = .failed(missing + " Or go back and pick the Demo model.")
            return
        }
        demo = .running
        demoInstant = false
        demoSaid = ""
        demoTaskID = nil
        forcedMode = .dryRun
        pendingText = ["Find the most obvious button on screen and say what it does. Dry run: do not change anything."]
        connect()
    }

    /// The first value moment, before any key: an instant command in a dry
    /// run. The brain matches "scroll down" before any model call, so it
    /// works with no model key and makes no network call.
    var demoInstant = false
    static let instantDemoText = "scroll down"

    func runInstantDemo() {
        demo = .running
        demoInstant = true
        demoSaid = ""
        demoTaskID = nil
        forcedMode = .dryRun
        pendingText = [PendingText(text: Self.instantDemoText)]
        connect()
    }

    // MARK: - First look (agent page, before the disclosure)

    /// Offered when the app can start its own brain on this Mac and nothing is connected.
    var firstLookAvailable: Bool {
        !RaixisAccount.isRaixisOnly(edition: edition)
            && OnboardingFlow.firstLookAllowed(autoStartBrain: autoStartBrain, brainURL: brainURL, sessionOpen: session != nil)
    }

    /// Keychain accounts read for the brain we start: none during the first look.
    var brainAccounts: [String] { firstLook ? [] : keyAccountsForBrain }

    /// The model spec the brain we start gets: the Demo model during the first look.
    var brainProviderSpec: String {
        firstLook ? BrainLaunch.spec(provider: OnboardingFlow.firstLookProvider, model: "", edition: .openSource) : providerSpec
    }

    /// A session that captures nothing: plain gray frames, no input tap, no
    /// voice and no Keychain read. `drawOnScreen`: the companion may still
    /// show where it would act (the first look); the self-test draws nothing.
    static func withoutCapture(_ base: SessionConfig, drawOnScreen: Bool) -> SessionConfig {
        var cfg = base
        cfg.linkedDisplays = nil
        cfg.captureEnabled = false
        cfg.blankFrames = true
        cfg.inputTap = false
        cfg.previewTargets = drawOnScreen && base.previewTargets
        cfg.speakLive = false
        cfg.speech = nil  // silent: no spoken `say`, no Keychain read for a cloud voice
        cfg.speechKey = { nil }
        cfg.onDeviceSpeech = nil
        return cfg
    }

    /// "See it work first": "scroll down" as a dry run, before any key,
    /// consent or permission. The brain matches it before any model call.
    func runFirstLook() {
        guard firstLookAvailable, !firstLook else { return }
        firstLook = true
        firstLookState = .running
        firstLookMS = nil
        firstLookTaskID = nil
        firstLookStarted = audioClock()
        forcedMode = .dryRun
        pendingText = [PendingText(text: Self.instantDemoText)]
        connect()
    }

    /// Closes the first look's session, and stops its brain while the consent
    /// is not given. After the consent the next connect restarts the brain
    /// with the chosen model and its keys (BrainProcess.ensure restarts on a
    /// new model spec or new keys).
    func endFirstLook() {
        firstLook = false
        forcedMode = nil
        pendingText.removeAll()
        session?.close()
        session = nil
        status = .off
        // No Demo brain stays behind before the consent; after it, the next
        // connect restarts the brain with the chosen model anyway.
        if !disclosureAccepted && brainIsRunning() { stopOwnBrain() }
    }

    /// Called from task updates; finishes the demo and returns to the chosen mode.
    func demoProgress(_ t: TaskUpdated) {
        if firstLook {
            if firstLookTaskID == nil { firstLookTaskID = t.task_id }
            guard t.task_id == firstLookTaskID, t.state == "done" || t.state == "stopped" else { return }
            firstLookMS = firstLookStarted.map { Int(((audioClock() - $0) * 1000).rounded()) }
            firstLookState = t.state == "done" ? .done(planned: 0, said: "")
                : .failed(t.notes?.last ?? "The first look stopped before it finished.")
            endFirstLook()
            return
        }
        guard demo == .running else { return }
        if demoTaskID == nil { demoTaskID = t.task_id }
        guard t.task_id == demoTaskID, t.state == "done" || t.state == "stopped" else { return }
        let key = TaskBook.run(session: brainSession, task: t.task_id)
        let planned = tasks.first { $0.run == key }?.steps.count ?? 0
        demo = t.state == "done" ? .done(planned: planned, said: demoSaid)
            : .failed(t.notes?.last ?? "The dry run stopped before it finished.")
        forcedMode = nil
        connect()
    }

    func stop() {
        userInitiatedStop = true
        clearAwaitingTarget()
        lastFailedRequest = nil
        cancelCaptureInput()
        pendingText.removeAll()  // a request still waiting for the brain is dropped too
        session?.userStop()
        cancelFirstLook("Stopped before it finished.")
    }

    /// Ends a first look that did not finish (Stop, a mode change).
    func cancelFirstLook(_ why: String) {
        guard firstLook else { return }
        firstLookState = .failed(why)
        endFirstLook()
    }

    // MARK: - Microphone audio arrival

    /// Starts the watchdog for one capture run and wires the mic callbacks to
    /// that run's generation, so a late callback from an earlier run is ignored.
    private func beginAudioCapture(requiresLive: Bool) {
        let waitForDoubao = requiresLive && usesDoubaoLive
        let isSeedPTT = usesSeedModel && !requiresLive
        audioWarningShowing = false
        audioWatchLock.lock()
        audioGeneration &+= 1
        let gen = audioGeneration
        doubaoAudioSession = nil
        talkSession = isSeedPTT ? session : nil
        audioWatch.start(now: audioClock())
        audioWatchLock.unlock()
        mic.onLevel = { [weak self] lv in
            DispatchQueue.main.async {
                guard let self, self.audioGeneration == gen else { return }
                self.overlay.model.setMicLevel(lv)
                let bars = min(5, max(0, Int(ceil((lv.isFinite ? min(1, max(0, lv)) : 0) * 7))))
                if self.micBars != bars { self.micBars = bars }
            }
        }
        mic.onChunk = { [weak self] c in
            guard let self else { return }
            self.audioWatchLock.lock()
            let current = self.audioGeneration
            let accepted = self.doubaoAudioSession
            self.audioWatchLock.unlock()
            guard current == gen else { return }
            if waitForDoubao {
                // Local PCM proves the mic is working even before Live is ready.
                // Never queue pre-ack audio for a later run or for push to talk.
                let capturedAt = BuddyModel.now
                self.noteAudio(gen, at: self.audioClock())
                guard let accepted else { return }
                DispatchQueue.main.async { [weak self, weak accepted] in
                    guard let self, let accepted, self.live, self.audioGeneration == gen,
                          self.session === accepted, self.doubaoAudioSession === accepted else { return }
                    self.audioSeq &+= 1
                    accepted.sendLiveMicrophone(c, seq: self.audioSeq, capturedAt: capturedAt)
                }
                return
            }
            if isSeedPTT {
                // Finish a packet before endAudio even if the main thread is busy.
                self.audioWatchLock.lock()
                if self.audioGeneration == gen, let target = self.talkSession {
                    self.audioSeq &+= 1
                    target.sendAudio(c, seq: self.audioSeq)
                }
                self.audioWatchLock.unlock()
            } else {
                if requiresLive && !self.live { return }
                self.audioSeq &+= 1
                self.session?.sendAudio(c, seq: self.audioSeq)
            }
            self.noteAudio(gen, at: self.audioClock())
        }
        stopAudioWatch?()
        stopAudioWatch = startAudioWatch { [weak self] in self?.checkMicrophoneAudio() }
    }

    private func endAudioCapture() {
        micBars = nil
        liveReady = false
        stopAudioWatch?()
        stopAudioWatch = nil
        audioWarningShowing = false
        audioWatchLock.lock()
        audioGeneration &+= 1
        doubaoAudioSession = nil
        talkSession = nil
        audioWatch.stop()
        audioWatchLock.unlock()
    }

    private func noteAudio(_ gen: Int, at t: TimeInterval) {
        audioWatchLock.lock()
        let recovered = gen == audioGeneration ? audioWatch.pcm(now: t) : false
        audioWatchLock.unlock()
        guard recovered else { return }
        if Thread.isMainThread {
            clearAudioWarning()
        } else {
            DispatchQueue.main.async { [weak self] in self?.clearAudioWarning() }
        }
    }

    /// The pill may show the warning, or Idle once the overlay's 4 s error
    /// reset ran, or Listening: in any of these the mic is the news.
    /// Never over a pending confirmation (leaving Waiting answers it no) or
    /// the agent's own Thinking or Working.
    private var pillShowsMicState: Bool {
        let m = overlay.model
        return m.state == .idle || m.state == .listening || (m.state == .error && m.labelText == Self.noAudioWarning)
    }

    private func clearAudioWarning() {
        guard audioWarningShowing else { return }
        audioWarningShowing = false
        if listening || live, pillShowsMicState {
            overlay.model.set(state: .listening)
        }
    }

    /// No PCM for this long (the warning came at `MicrophoneAudioWatch`'s
    /// 2 s, then 10 s more): the capture is stopped, with a clear message.
    static let micStopAfter: TimeInterval = MicrophoneAudioWatch.defaultTimeout + 10
    static let liveMicStopped = "Microphone stopped: Live is off"
    static let talkMicStopped = "Microphone stopped: no sound"

    /// Called while capture is active: warns once no PCM arrived for the
    /// watchdog's timeout, keeps the warning on the pill while the stall goes
    /// on (the overlay clears errors after 4 s), and after `micStopAfter`
    /// without PCM stops: Live ends, push to talk stops listening. Quiet
    /// audio still delivers PCM, so it stays healthy.
    func checkMicrophoneAudio() {
        guard listening || live else { return }
        let now = audioClock()
        audioWatchLock.lock()
        let stalled = audioWatch.check(now: now)
        let stalledFor = audioWatch.stalledFor(now: now)
        audioWatchLock.unlock()
        if let stalledFor, stalledFor >= Self.micStopAfter {
            if live {
                endLive(notify: true)
                overlay.model.showError(Self.liveMicStopped)
            } else {
                stopListening()
                overlay.model.showError(Self.talkMicStopped)
            }
            return
        }
        // The first warning too waits for a free pill: over Waiting it would
        // answer the pending confirmation no. Once the pill is free, the next
        // check shows it (audioWarningShowing is set either way).
        if stalled { audioWarningShowing = true }
        if audioWarningShowing, stalledFor != nil, pillShowsMicState, overlay.model.labelText != Self.noAudioWarning {
            overlay.model.showError(Self.noAudioWarning)
        }
    }

    // MARK: - Live

    var seedRealtimeNote: String {
        let extra = usesJev ? tr("TypeSafe Jev 会按需接收插话转写、目标描述、控件或所选画面，用于判断插话、定位和核对结果。", "TypeSafe Jev may receive interruption transcripts, target descriptions, controls or the shared view to identify requests, locate targets and verify results. ") : ""
        let relay = usesHostedJev ? tr("锐识网关转发以下判断请求。", "Raixis relays Jev requests. ") : ""
        return relay + extra + tr("唤起小岛后，即使不说话，也会持续向豆包语音发送所选画面和麦克风声音。点「停止」或连按两次 Esc 结束传输。",
           "Summoning the island streams your selected screen and microphone audio to Doubao Voice even while silent. Click Stop or press Esc twice to end streaming.")
    }

    var liveAudioNote: String {
        if usesSeedRealtime { return seedRealtimeNote }
        return usesDoubaoLive
            ? (usesRaixis
               ? tr("连续语音会在停顿后向星图锐识发送录音片段。", "Hands-free voice sends a voice clip to Raixis after you pause.")
               : tr("豆包连续语音会在停顿后向火山方舟发送录音片段。", "Doubao Live would send a voice clip to Volcengine Ark after you pause."))
            : tr("连续语音会向模型实时传输音频。", "Live would stream your voice to its model.")
    }

    /// Check the connected brain too. It may use a different Ark endpoint
    /// or keep speech local even when both app settings are off.
    var doubaoLiveRefusal: CompanionNotice? {
        if let issue = seedPlannerIssue { return issue }
        if usesArk && doubaoLive && seedRealtime,
           !LiveProviders.isDoubao(providerSpec) || (status == .connected && reportedPlanner != providerSpec) {
            return CompanionNotice(short: tr("豆包实时音视频已关闭", "Doubao Live is off"),
                full: tr("豆包实时音视频需要服务确认使用所选方舟桌面模型。",
                         "Doubao Voice requires the service to confirm the selected Ark planner."))
        }
        guard usesDoubaoLive else { return nil }
        if status == .connected, let reportedPlanner, reportedPlanner != providerSpec {
            if usesRaixis {
                return CompanionNotice(short: tr("连续语音已关闭", "Hands-free voice is off"),
                                       full: tr("本机服务当前使用了其他模型，请重启服务或重新登录后再开启连续语音。",
                                                "The local service is using a different model. Restart the service or sign in to Raixis again to use hands-free voice."))
            }
            return CompanionNotice(short: tr("豆包连续语音已关闭", "Doubao Live is off"),
                                   full: tr("服务当前使用了其他模型。豆包连续语音要求规划和语音使用同一锐识 Dive 模型或方舟接入点。请检查 config.toml 或 FREEFALL_PROVIDER。",
                                            "The connected service uses another model. Doubao Live needs the same Raixis Dive model or Ark endpoint for both planning and voice. Check config.toml or FREEFALL_PROVIDER."))
        }
        if status == .connected, usesSeedRealtime, brainIsRunning(), missingSeedVoiceKey {
            return CompanionNotice(short: tr("缺少 Seed-Realtime 密钥", "Missing Seed-Realtime key"),
                full: tr("请在「模型与服务 → API 密钥 → 密钥归属」选择「豆包语音（Seed-Realtime）」并保存语音密钥。方舟密钥用于桌面规划。",
                         "In Models → API keys → Key for, choose Doubao Voice (Seed-Realtime) and save the voice key. The Ark key is for desktop planning."))
        }
        guard voiceKeptLocal || voiceStaysLocal else { return nil }
        let short: String
        let action: String
        if SeedLanguage.chinese {
            if voiceKeptLocal {
                let modelName = LocalSpeechModel.named(speechModel)?.name ?? "本机转写"
                short = "\(modelName) 已启用，连续语音关闭"
                var changes: [String] = []
                if !speechModel.isEmpty { changes.append("把转写模型改为云端") }
                if voiceLocal { changes.append("关闭本机 Whisper 服务") }
                action = "若要使用连续语音，请在语音设置中\(changes.joined(separator: "，并"))。"
            } else {
                short = "服务仅允许本机转写，连续语音关闭"
                action = "若要使用连续语音，请通过 --stt 或 config.toml 启用云端转写。"
            }
            return CompanionNotice(short: short, full: action + liveAudioNote)
        }
        if voiceKeptLocal {
            let name = LocalSpeechModel.named(speechModel)?.name
            short = name.map { "\($0) keeps Live off" } ?? "Voice stays on this Mac. Live is off"
            var changes: [String] = []
            if !speechModel.isEmpty { changes.append("choose Cloud for Speech recognition") }
            if voiceLocal { changes.append("turn off Voice stays on this Mac") }
            action = "To use Live, \(changes.joined(separator: " and ")) in Settings > Voice."
        } else {
            short = "The brain keeps voice local. Live is off"
            action = "To use Live, select cloud speech with --stt or set stt in the brain's config.toml."
        }
        return CompanionNotice(short: short, full: "\(action) \(liveAudioNote)")
    }

    private func endDoubaoLive(next: String? = nil) {
        cancelLiveStart()
        // Never switch an open mic into or out of the clip route on a settings change.
        let nextIsRaixisLive = next?.lowercased().hasPrefix("raixis:") == true && LiveProviders.isDoubao(next)
        guard usesDoubaoLive || ((doubaoLive || nextIsRaixisLive) && LiveProviders.isDoubao(next)) else { return }
        wantsLive = false
        if live { endLive(notify: true) }
    }

    // Only an explicit island invocation can arm this. A new connection,
    // disclosure or user action must never inherit permission to start audio.
    @Published private var liveStartDeadline: TimeInterval?
    var awaitingLiveStart: Bool { liveStartDeadline != nil }
    private var liveStartTimeout: DispatchWorkItem?

    func cancelLiveStart() {
        guard awaitingLiveStart else { return }
        liveStartTimeout?.cancel()
        liveStartTimeout = nil
        liveStartDeadline = nil
    }

    /// Set by `IslandSession`: when an automatic-voice wake cannot open a
    /// microphone because none is attached, open the typing box instead.
    var fallbackToTypingForMissingMicrophone: (() -> Void)?

    func hasAvailableMicrophone() -> Bool {
        mic.deviceID = chosenMicrophone
        return mic.hasInputDevice
    }

    func microphoneFailureMessage(_ error: Error) -> String {
        guard let startError = error as? MicStreamer.StartError else {
            return "Microphone unavailable"
        }
        switch startError {
        case .requested:
            return tr("请先允许麦克风权限后再试。", startError.message)
        case .permission:
            return tr("请在系统设置中检查麦克风权限。", startError.message)
        case .noInputDevice:
            return tr("未检测到麦克风，可直接打字。", "No microphone found. Type instead.")
        case .unavailable:
            return tr("麦克风暂不可用，可直接打字。", "Microphone unavailable. Type your request instead.")
        }
    }

    var canInvokeLive: Bool {
        onboarded && !firstLook && automaticIslandVoice && !canStop && !waitingForDecision && !needsRaixisSignIn
    }

    /// Returns false when automatic voice wake could not start because no
    /// microphone is available and the caller asked to fall back to typing.
    @discardableResult
    func invokeLive(fallbackWhenNoMicrophone: Bool = false) -> Bool {
        guard canInvokeLive else { return true }
        if fallbackWhenNoMicrophone, !hasAvailableMicrophone() {
            return false
        }
        if let refusal = doubaoLiveRefusal { notify(refusal, state: .error, pane: .voice); return true }
        guard !needsTarget else { showSettings(.privacy); return true }
        guard consent.covers(recipients(includeLive: true)) else {
            needsDisclosure = true
            showDisclosure()
            return true
        }
        if status == .connected, session != nil, !usesSeedModel || arkFrameReady, arkCaptureIssue == nil {
            return setLive(true, silentWhenNoMicrophone: fallbackWhenNoMicrophone) != .noInputDevice
        }
        // The local service may be holding the Keychain lock. Leave the
        // doctor snapshot to setLive's final check after connection.
        if let problem = checkReadiness(for: .spoken, record: false) {
            notify(CompanionNotice(short: problem.short, full: problem.full), state: .error)
            return true
        }
        if status != .connected && status != .connecting { connect() }
        guard status == .connected || status == .connecting, arkCaptureIssue == nil else { return true }
        let delay: TimeInterval = 8
        liveStartDeadline = audioClock() + delay
        let timeout = DispatchWorkItem { [weak self] in self?.expireLiveStart() }
        liveStartTimeout = timeout
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: timeout)
        return true
    }

    private func expireLiveStart() {
        guard awaitingLiveStart else { return }
        cancelLiveStart()
        showProblem(tr("等待连接或画面超时，请重新唤起。", "Connection or screen timed out. Invoke again."))
    }

    private func resumeLiveStart() {
        guard let deadline = liveStartDeadline else { return }
        guard audioClock() < deadline else { expireLiveStart(); return }
        guard status == .connected, !usesSeedModel || arkFrameReady else { return }
        cancelLiveStart()
        guard canInvokeLive, !needsTarget, arkCaptureIssue == nil,
              consent.covers(recipients(includeLive: true)) else { return }
        if setLive(true, silentWhenNoMicrophone: true) == .noInputDevice {
            fallbackToTypingForMissingMicrophone?()
        }
    }

    private enum LiveStartResult { case unchanged, started, failed, noInputDevice }

    /// Live on: the mic streams continuously to the brain, which watches
    /// the screen and acts through the same safety gate and modes.
    func setLive(_ on: Bool) {
        _ = setLive(on, silentWhenNoMicrophone: false)
    }

    @discardableResult
    private func setLive(_ on: Bool, silentWhenNoMicrophone: Bool) -> LiveStartResult {
        cancelLiveStart()
        if on == live { return .unchanged }
        if !on { wantsLive = false; endLive(notify: true); return .unchanged }
        // Both streams and clips send audio off this Mac. Refuse before consent.
        if let refusal = doubaoLiveRefusal {
            wantsLive = false
            notify(refusal, state: .error, pane: .voice)
            return .failed
        }
        if voiceKeptLocal || voiceStaysLocal {
            wantsLive = false
            notify(.liveRefused(model: LocalSpeechModel.named(speechModel), whisperServer: voiceLocal), state: .error, pane: .voice)
            return .failed
        }
        // The Live model's company must be in what the user accepted; if it
        // is new, ask first (accepting turns Live on). No audio or frame before.
        guard consent.covers(recipients(includeLive: true)) else {
            wantsLive = true
            needsDisclosure = true
            showDisclosure()
            return .failed
        }
        if (usesDoubaoLive || automaticIslandVoice) && onboarded, let problem = checkReadiness(for: .spoken) {
            notify(CompanionNotice(short: problem.short, full: problem.full), state: .error)
            return .failed
        }
        if usesSeedModel && onboarded && !quietSessions && (status != .connected || !arkFrameReady) {
            if needsTarget { showSettings(.privacy) }
            else if status != .connecting && status != .connected { connect() }
            barDetail = "画面就绪后，请再次开启麦克风。"
            showProblem(barDetail)
            return .failed
        }
        if listening { stopListening() }
        mic.deviceID = chosenMicrophone
        beginAudioCapture(requiresLive: true)
        do { try mic.start() } catch {
            endAudioCapture()
            if silentWhenNoMicrophone, (error as? MicStreamer.StartError) == .noInputDevice {
                return .noInputDevice
            }
            problemPane = Self.microphoneFailurePane(error)
            overlay.model.showError(microphoneFailureMessage(error))
            return .failed
        }
        live = true
        liveDetail = "Starting"
        if let session, status == .connected { session.startLive(provider: selectedLiveProvider) } else if status != .connecting { connect() }
        overlay.model.set(state: .listening)
        return .started
    }

    func endLive(notify: Bool) {
        guard live else { return }
        live = false
        liveDetail = nil
        mic.stop()
        endAudioCapture()
        if notify { session?.stopLive() }
        overlay.model.setMicLevel(0)
        overlay.model.set(state: .idle)
    }

    /// Push to talk: hold ⌃Space. In Live mode the mic is already open.
    func startListening() {
        cancelLiveStart()
        session?.stopSpeaking()  // the talk shortcut silences StarDive at once
        guard !listening, !live else { return }
        if let issue = seedPlannerIssue { notify(issue, state: .error); return }
        guard disclosureAccepted else { needsDisclosure = true; showDisclosure(); return }
        // A denied microphone records silence: say so instead of showing Listening.
        if let problem = checkReadiness(for: .spoken) {
            notify(CompanionNotice(short: problem.short, full: problem.full), state: .error)
            return
        }
        if usesSeedModel && !quietSessions && (status != .connected || session == nil || !arkFrameReady) {
            if needsTarget { showSettings(.privacy) }
            else if status != .connecting && status != .connected { connect() }
            barDetail = "画面尚未就绪，请稍后再按住说话。"
            return
        }
        if session == nil || status != .connected { connect() }
        session?.resumeInput()
        mic.deviceID = chosenMicrophone
        session?.beginTalk()
        beginAudioCapture(requiresLive: false)
        do {
            try mic.start()
            listening = true
            overlay.model.set(state: .listening)
        } catch {
            endAudioCapture()
            problemPane = Self.microphoneFailurePane(error)
            overlay.model.showError(microphoneFailureMessage(error))
        }
    }

    static var pointingExpired: String {
        tr("共享画面已变，位置没有送出。请在同一画面重新指一次。", "The shared view changed. Point again within the same view.")
    }

    func discardListening() {
        guard listening, !live else { return }
        mic.stop()
        endAudioCapture()
        listening = false
        session?.discardAudio()
    }

    func stopListening(references: GuidePoints? = nil) {
        guard listening, !live else { return }
        mic.stop()
        endAudioCapture()
        listening = false
        if session?.endAudio(references: references) == false {
            showProblem(Self.pointingExpired)
            return
        }
        overlay.model.set(state: .thinking)
    }

    // MARK: - Companion: microphone, answer, memory

    /// The saved microphone when it is connected; nil = system default.
    var chosenMicrophone: UInt32? {
        guard companion.microphoneUID != nil else { return nil }
        return MicrophoneChoice.resolve(uid: companion.microphoneUID, in: microphones.inputDevices())?.id
    }

    private static func microphoneFailurePane(_ error: Error) -> SettingsView.Pane {
        switch error as? MicStreamer.StartError {
        case .requested, .permission: return .privacy
        default: return .voice
        }
    }

    func showAnswer(_ text: String) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty, forcedMode == nil else { return }  // the first-run dry run shows its own result
        inputProblem = nil
        problemPane = nil
        answer = t
        answerNote = nil
        answerIsProblem = false
    }

    /// What went wrong, in full, in the answer card ("What happened").
    func showProblem(_ text: String, pane: SettingsView.Pane? = nil) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        problemPane = pane
        answer = t
        answerNote = nil
        answerIsProblem = true
    }

    /// The companion says it in a few words (40 characters at most), the
    /// bubble next to it and the card say it in full.
    func notify(_ n: CompanionNotice, state: BuddyState, pane: SettingsView.Pane? = nil) {
        overlay.model.set(state: state, text: n.short)
        overlay.model.say(n.full)
        showProblem(n.full, pane: pane)
    }

    /// The connection dropped: say so, and try again by itself on the
    /// policy's schedule. After the last try it says it gave up, and the
    /// next request (or Settings) tries again.
    func recover(after why: String) {
        guard disclosureAccepted else {
            reconnectAttempt = 0
            return
        }
        reconnectAttempt += 1
        guard let delay = reconnectPolicy.delay(before: reconnectAttempt) else {
            reconnectAttempt = 0
            notify(.gaveUp(reason: why, tries: reconnectPolicy.tries), state: .error)
            return
        }
        notify(.reconnecting(reason: why, attempt: reconnectAttempt, of: reconnectPolicy.tries), state: .error)
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.reconnectAttempt > 0 else { return }
            self.connect()
        }
        reconnectWork = work
        scheduleReconnect(delay, work)
    }

    /// Runs a retry after its delay; replaced in tests so it runs at once.
    lazy var scheduleReconnect: (Double, DispatchWorkItem) -> Void = { delay, work in
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }

    @discardableResult
    func copyAnswer() -> Bool {
        guard let answer else { return false }
        let copied = AnswerActions.copy(answer, to: pasteboard)
        answerNote = copied ? tr("已复制", "Copied") : tr("复制失败", "Could not copy")
        return copied
    }

    /// Type the answer into the focused field of the app the user was in.
    /// The brain runs it as a `type` command through the safety gate, in the
    /// current mode (Dry run only shows it). The popover closes first so
    /// focus goes back to that app.
    func insertAnswer(after delay: TimeInterval = 0.35) {
        guard let answer else { return }
        guard let session, status == .connected else {
            answerNote = "Not connected to the brain."
            return
        }
        NSApp.deactivate()
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self, self.session === session else { return }
            self.insertPending = session.insertAnswer(answer)
            self.answerNote = self.insertPending ? "Inserting" : "Nothing to insert"
        }
    }

    /// An Insert waits for its `type` command or for the brain's error.
    var insertPending = false

    func insertFinished(ok: Bool, dryRun: Bool) {
        guard insertPending else { return }
        insertPending = false
        answerNote = !ok ? "Insert did not run" : dryRun ? "Dry run: planned, nothing typed" : "Inserted"
    }

    /// Task ids of this session already in memory (ids restart per brain session).
    var rememberedTaskIDs = Set<String>()

    func remember(task: String) {
        memory.record(task: task)
        sendMemory()
    }

    /// The planner context for the brain: the memory when on, else "".
    var memoryContext: String { companion.memoryEnabled ? memory.context() : "" }

    func sendMemory() {
        guard status == .connected else { return }
        session?.setMemory(memoryContext)
    }

    func clearMemory() {
        try? memory.clear()
        sendMemory()
        objectWillChange.send()
    }

    @discardableResult
    func addMemoryPreference(_ text: String) -> Bool {
        guard memory.addPreference(text) else { return false }
        sendMemory()
        objectWillChange.send()
        return true
    }

    func removeMemoryPreference(id: String) {
        guard memory.removePreference(id: id) else { return }
        sendMemory()
        objectWillChange.send()
    }

    func removeMemoryTask(id: String) {
        guard memory.removeTask(id: id) else { return }
        sendMemory()
        objectWillChange.send()
    }

    // MARK: - Task bookkeeping

    func taskUpdated(_ t: TaskUpdated) {
        let key = TaskBook.run(session: brainSession, task: t.task_id)
        let wasCurrent = current?.run == key
        if t.state == "active" && !wasCurrent {
            userInitiatedStop = false
            if turnProgress != .working { progress(.thinking) }
        } else if t.state == "done" && wasCurrent {
            lastFailedRequest = nil
            progress(t.needs_input == true ? .question : .done)
        } else if t.state == "stopped" && wasCurrent {
            if !userInitiatedStop && t.startedByUser && !t.title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                lastFailedRequest = t.title
            }
            userInitiatedStop = false
            progress(.idle)
        } else if t.state == "queued" && current == nil {
            progress(.waiting)
        }
        var history = t
        history.title = HistoryText.clean(t.title)
        history.notes = t.notes?.map(HistoryText.clean)
        TaskBook.update(history, session: brainSession, mode: effectiveMode.rawValue, in: &tasks)
        // Task ids restart with each brain session; this set is cleared on connect.
        if MemoryPolicy.remembers(t, memoryOn: companion.memoryEnabled, firstRun: forcedMode != nil),
           rememberedTaskIDs.insert(t.task_id).inserted {
            remember(task: t.title)
        }
        HistoryStore.shared.save(tasks, session: brainSession)
        demoProgress(t)
    }

    func commandDone(_ c: WireCommand, _ out: ExecOutcome) {
        if !out.ok {
            progress(.failedStep)
        } else if turnProgress == .working {
            progress(current == nil ? .idle : .thinking)
        }
        var s = Step.executed(c, out)
        if let w = confirmStarted.removeValue(forKey: c.cmd_id) { s.waitedMs = Date().timeIntervalSince(w) * 1000 }
        TaskBook.record(s, session: brainSession, in: &tasks)
        HistoryStore.shared.save(tasks, session: brainSession, coalesceClocks: true)
    }

    func clock(_ c: ClockReport) {
        guard let (i, j) = TaskBook.stepIndex(cmd: c.cmd_id, session: brainSession, in: tasks) else { return }
        tasks[i].steps[j].see = c.obs
        tasks[i].steps[j].send = c.net
        tasks[i].steps[j].think = c.inf
        tasks[i].steps[j].act = c.disp
        tasks[i].steps[j].app = c.app
        tasks[i].steps[j].check = c.fb
        HistoryStore.shared.save(tasks, session: brainSession, coalesceClocks: true)
    }

    // MARK: - Raixis account

    private func clearJevGateway() {
        let wasHosted = usesHostedJev
        defaults.removeObject(forKey: RaixisAccount.jevPreference)
        if wasHosted { applyBrainSettings() }
    }

    /// Checks saved Raixis credentials via `stardive whoami --json`.
    func refreshRaixisAccount(showError: Bool = false) {
        guard raixisStatus != .signingIn, !raixisSigningOut, raixisSignOutCancel == nil else { return }
        if !showError && raixisRefreshCancel != nil { return }
        raixisRefreshCancel?()
        raixisRefreshCancel = nil
        let token = UUID()
        raixisOpToken = token
        var finished = false
        let cancel = runRaixisCLI(["whoami", "--json"], 25) { [weak self] code, stdout, stderr, timedOut in
            finished = true
            guard let self, self.raixisOpToken == token else { return }
            self.raixisRefreshCancel = nil
            if let profile = RaixisAccount.Profile.parse(stdout) {
                self.raixisStatus = .signedIn(profile)
                let previous = self.usesHostedJev
                self.defaults.set(profile.jevAvailable, forKey: RaixisAccount.jevPreference)
                if previous != self.usesHostedJev { self.applyBrainSettings() }
                return
            }
            let err = RaixisAccount.parseError(stdout) ?? RaixisAccount.parseError(stderr)
            if timedOut {
                if showError {
                    self.raixisStatus = .failed(tr("查询锐识账号超时，请重试。", "Checking Raixis account timed out. Please try again."))
                } else if !self.raixisStatus.isSignedIn {
                    self.raixisStatus = .signedOut
                }
                return
            }
            if RaixisAccount.isNotSignedInError(err) || (code == 3 && !showError && err == nil) {
                self.raixisStatus = .signedOut
                self.clearJevGateway()
                return
            }
            if showError {
                self.raixisStatus = .failed(err ?? tr("无法获取锐识账号信息，请重试。", "Could not load Raixis account status. Please try again."))
            } else if !self.raixisStatus.isSignedIn {
                self.raixisStatus = .signedOut
            }
        }
        if !finished && raixisOpToken == token {
            raixisRefreshCancel = cancel
        }
    }

    /// Starts browser PKCE login via `stardive login --json`.
    func signInRaixis(forJev: Bool = false) {
        guard raixisStatus != .signingIn, !raixisSigningOut else { return }
        raixisRefreshCancel?()
        raixisRefreshCancel = nil
        let token = UUID()
        raixisOpToken = token
        raixisStatus = .signingIn
        var finished = false
        let cancel = runRaixisCLI(["login", "--json"], 310) { [weak self] _, stdout, stderr, timedOut in
            finished = true
            guard let self, self.raixisOpToken == token else { return }
            self.raixisSignInCancel = nil
            if let profile = RaixisAccount.Profile.parse(stdout) {
                self.raixisStatus = .signedIn(profile)
                self.defaults.set(profile.jevAvailable, forKey: RaixisAccount.jevPreference)
                if !forJev {
                    self.providerPickedForMe = false
                    self.provider = RaixisAccount.providerName
                    self.model = RaixisAccount.defaultModel
                    if self.defaults.object(forKey: "doubaoLive") == nil { self.doubaoLive = true }
                }
                self.applyBrainSettings()
                if self.onboarded && self.disclosureAccepted && !self.quietSessions
                    && self.session == nil && !self.brainIsRunning() {
                    self.connect()
                }
                return
            }
            if timedOut {
                self.raixisStatus = .failed(tr("登录超时，请重试。", "Sign-in timed out. Please try again."))
                return
            }
            let err = RaixisAccount.parseError(stdout) ?? RaixisAccount.parseError(stderr)
                ?? tr("登录未完成，请重试。", "Sign-in did not finish. Please try again.")
            self.raixisStatus = .failed(err)
        }
        if !finished && raixisOpToken == token {
            raixisSignInCancel = cancel
        }
    }

    /// Cancels an in-flight `stardive login --json` process without disrupting an active refresh or logout.
    func cancelRaixisSignIn() {
        let wasSigningIn = (raixisStatus == .signingIn)
        guard wasSigningIn || raixisSignInCancel != nil else { return }
        raixisOpToken = UUID()
        raixisSignInCancel?()
        raixisSignInCancel = nil
        if wasSigningIn { raixisStatus = .signedOut }
    }

    /// Cancels an in-flight background `stardive whoami --json` check on app termination.
    func cancelRaixisRefresh() {
        guard raixisRefreshCancel != nil else { return }
        raixisRefreshCancel?()
        raixisRefreshCancel = nil
    }

    /// Signs out via `stardive logout --json` and stops any active Raixis brain/session/reconnect.
    func signOutRaixis() {
        guard !raixisSigningOut else { return }
        raixisSignInCancel?()
        raixisSignInCancel = nil
        raixisRefreshCancel?()
        raixisRefreshCancel = nil
        let token = UUID()
        raixisOpToken = token
        raixisSigningOut = true
        var finished = false
        let cancel = runRaixisCLI(["logout", "--json"], 35) { [weak self] code, stdout, stderr, timedOut in
            finished = true
            guard let self, self.raixisOpToken == token else { return }
            self.raixisSignOutCancel = nil
            self.raixisSigningOut = false
            let err = RaixisAccount.parseError(stdout) ?? RaixisAccount.parseError(stderr)
            let succeeded = !timedOut && code == 0 && RaixisAccount.parseLogoutSucceeded(stdout)
            let alreadySignedOut = !timedOut && RaixisAccount.isNotSignedInError(err)
            guard succeeded || alreadySignedOut else {
                let why = timedOut
                    ? tr("退出锐识账号超时，请重试。", "Signing out of Raixis timed out. Please try again.")
                    : (err ?? tr("退出锐识账号失败，请重试。", "Could not sign out of Raixis. Please try again."))
                self.raixisStatus = .failed(why)
                return
            }
            self.raixisStatus = .signedOut
            self.clearJevGateway()
            if self.usesRaixis {
                self.reconnectWork?.cancel()
                self.reconnectWork = nil
                self.reconnectAttempt = 0
                self.connectionAttempt = UUID()
                self.cancelCaptureInput()
                if let active = self.session {
                    active.userStop()
                    self.retireCurrentSession()
                    active.close()
                    self.session = nil
                }
                self.status = .off
                self.arkFrameReady = false
                self.dismissIsland()
                if self.brainIsRunning() { self.stopOwnBrain() }
            }
        }
        if !finished && raixisOpToken == token {
            raixisSignOutCancel = cancel
        }
    }

    private final class ProcessIOState: @unchecked Sendable {
        var outData = Data()
        var errData = Data()
        var outClosed = false
        var errClosed = false
        var outDone = false
        var errDone = false
        var exited = false
        var exitCode: Int32?
        var timedOut = false
        var delivered = false
        var outSource: DispatchSourceRead?
        var errSource: DispatchSourceRead?
        var timer: DispatchWorkItem?
    }

    private static func drainNonBlocking(fd: Int32, into data: inout Data, limit: Int) -> Bool {
        var buf = [UInt8](repeating: 0, count: 4096)
        while true {
            let n = Darwin.read(fd, &buf, buf.count)
            if n > 0 {
                let room = max(0, limit - data.count)
                if room > 0 { data.append(buf, count: min(n, room)) }
            } else if n == 0 {
                return true
            } else {
                let err = errno
                if err == EINTR { continue }
                if err == EAGAIN || err == EWOULDBLOCK { return false }
                return true
            }
        }
    }

    /// Runs a `stardive` CLI subcommand asynchronously using the bundled or installed brain Python.
    /// Returns a cancel closure that terminates the subprocess cleanly.
    static func runBrainTool(arguments: [String], timeout: TimeInterval,
                             done: @escaping (Int32?, Data, Data, Bool) -> Void) -> () -> Void {
        let cmd: BrainLaunch.Command
        do {
            cmd = try BrainProcess.tool(arguments)
        } catch {
            DispatchQueue.main.async { done(nil, Data(), Data(BrainLaunch.notInstalledMessage.utf8), false) }
            return {}
        }
        return runProcess(
            executable: cmd.executable,
            arguments: cmd.arguments,
            environment: RaixisAccount.cliEnvironment(base: ProcessInfo.processInfo.environment),
            timeout: timeout,
            done: done
        )
    }

    /// Race-free subprocess runner using serial `DispatchSourceRead`s on one `ioQueue`:
    /// drains stdout/stderr non-blockingly without EOF spin, caps buffered memory while
    /// keeping pipes drained, closes each `FileHandle` exactly once in its cancel handler,
    /// and delivers `(exitCode, stdout, stderr, timedOut)` on the main queue.
    static func runProcess(executable: String, arguments: [String], environment: [String: String]?,
                           timeout: TimeInterval, byteLimit: Int = 64 * 1024,
                           done: @escaping (Int32?, Data, Data, Bool) -> Void) -> () -> Void {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: executable)
        p.arguments = arguments
        if let environment { p.environment = environment }
        p.standardInput = FileHandle.nullDevice
        let out = Pipe()
        let err = Pipe()
        p.standardOutput = out
        p.standardError = err

        let outFH = out.fileHandleForReading
        let errFH = err.fileHandleForReading
        let outFD = outFH.fileDescriptor
        let errFD = errFH.fileDescriptor
        for fd in [outFD, errFD] {
            let flags = fcntl(fd, F_GETFL)
            if flags >= 0 { _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK) }
        }

        let ioQueue = DispatchQueue(label: "com.starixs.StarDive.tool-io")
        let state = ProcessIOState()

        func maybeFinish() {
            guard !state.delivered, state.exited, state.outDone, state.errDone else { return }
            state.delivered = true
            let code = state.exitCode
            let stdout = state.outData
            let stderr = state.errData
            let timedOut = state.timedOut
            state.outSource = nil
            state.errSource = nil
            state.timer = nil
            DispatchQueue.main.async { done(code, stdout, stderr, timedOut) }
        }

        let outSource = DispatchSource.makeReadSource(fileDescriptor: outFD, queue: ioQueue)
        outSource.setEventHandler {
            guard !state.outClosed else { return }
            if Self.drainNonBlocking(fd: outFD, into: &state.outData, limit: byteLimit) {
                state.outClosed = true
                outSource.cancel()
            }
        }
        outSource.setCancelHandler {
            try? outFH.close()
            state.outDone = true
            maybeFinish()
        }

        let errSource = DispatchSource.makeReadSource(fileDescriptor: errFD, queue: ioQueue)
        errSource.setEventHandler {
            guard !state.errClosed else { return }
            if Self.drainNonBlocking(fd: errFD, into: &state.errData, limit: byteLimit) {
                state.errClosed = true
                errSource.cancel()
            }
        }
        errSource.setCancelHandler {
            try? errFH.close()
            state.errDone = true
            maybeFinish()
        }

        state.outSource = outSource
        state.errSource = errSource
        outSource.resume()
        errSource.resume()

        p.terminationHandler = { proc in
            let code = proc.terminationStatus
            ioQueue.async {
                state.timer?.cancel()
                state.timer = nil
                state.exited = true
                state.exitCode = code
                if !state.outClosed {
                    _ = Self.drainNonBlocking(fd: outFD, into: &state.outData, limit: byteLimit)
                    state.outClosed = true
                    outSource.cancel()
                }
                if !state.errClosed {
                    _ = Self.drainNonBlocking(fd: errFD, into: &state.errData, limit: byteLimit)
                    state.errClosed = true
                    errSource.cancel()
                }
                maybeFinish()
            }
        }

        do {
            try p.run()
        } catch {
            try? out.fileHandleForWriting.close()
            try? err.fileHandleForWriting.close()
            ioQueue.async {
                state.delivered = true
                if !state.outClosed { state.outClosed = true; outSource.cancel() }
                if !state.errClosed { state.errClosed = true; errSource.cancel() }
            }
            DispatchQueue.main.async { done(nil, Data(), Data(error.localizedDescription.utf8), false) }
            return {}
        }

        try? out.fileHandleForWriting.close()
        try? err.fileHandleForWriting.close()

        let timer = DispatchWorkItem { [weak p] in
            guard !state.exited, let p, p.isRunning else { return }
            state.timedOut = true
            AppState.stop(p)
        }
        ioQueue.async {
            guard !state.exited else { return }
            state.timer = timer
            ioQueue.asyncAfter(deadline: .now() + timeout, execute: timer)
        }
        return { AppState.stop(p) }
    }
}

final class HistoryStore: Sendable {
    static let shared = HistoryStore(url: URL.applicationSupportDirectory.appending(path: "StarDive/history.json"))
    /// Off for `--self-test` and screenshots, before AppState is constructed.
    static var enabled: Bool {
        get { shared.isEnabled }
        set { shared.isEnabled = newValue }
    }

    private struct State {
        var enabled = true
        var pending: (tasks: [TaskRecord], session: String?)?
        var deadline: DispatchTime?
    }

    // Only exchange snapshots under the lock. Even with a slow disk there is
    // at most one in-flight write and one newer snapshot, never a queue of copies.
    private let state = OSAllocatedUnfairLock(initialState: State())
    private let writer = DispatchQueue(label: "com.starixs.StarDive.history", qos: .utility)
    private let timer: DispatchSourceTimer
    private let window: DispatchTimeInterval
    private let url: URL
    private let write: @Sendable (Data, URL) throws -> Void

    init(url: URL, window: DispatchTimeInterval = .milliseconds(250),
         write: @escaping @Sendable (Data, URL) throws -> Void = { try HistoryStore.writeFile($0, to: $1) }) {
        self.url = url
        self.window = window
        self.write = write
        timer = DispatchSource.makeTimerSource(queue: writer)
        timer.setEventHandler { [weak self] in _ = self?.writePending(flushing: false) }
        timer.activate()
    }

    var isEnabled: Bool {
        get { state.withLock { $0.enabled } }
        set {
            state.withLock {
                $0.enabled = newValue
                if !newValue {
                    $0.pending = nil
                    $0.deadline = nil
                    timer.schedule(deadline: .distantFuture)
                }
            }
            if !newValue { writer.sync {} } // Drain any write already in flight.
        }
    }

    /// An old process cannot finish these records. Leave the end time unknown.
    func loadForLaunch() -> [TaskRecord] {
        var tasks = load()
        for i in tasks.indices {
            if tasks[i].state == "active" || tasks[i].state == "queued" { tasks[i].state = "interrupted" }
            tasks[i].title = HistoryText.clean(tasks[i].title)
            tasks[i].notes = tasks[i].notes.map(HistoryText.clean)
            // Old steps duplicated typed values in both line and display text.
            // Leave their clocks and status intact when the history is saved again.
            for j in tasks[i].steps.indices {
                let action = HistoryAction(line: tasks[i].steps[j].line)
                if action == .type {
                    tasks[i].steps[j].line = action.rawValue
                    tasks[i].steps[j].text = action.title
                }
            }
        }
        return tasks
    }

    func load() -> [TaskRecord] {
        writer.sync {
            guard isEnabled, let data = try? Data(contentsOf: url) else { return [] }
            return (try? JSONDecoder().decode([TaskRecord].self, from: data)) ?? []
        }
    }

    func save(_ tasks: [TaskRecord], session: String?, coalesceClocks: Bool = false) {
        state.withLock {
            guard $0.enabled else { return }
            $0.pending = (tasks, session)
            guard !tasks.isEmpty else { return } // Cleared synchronously below.
            // Task updates can advance the first clock's deadline, never postpone it.
            let deadline = coalesceClocks ? DispatchTime.now() + window : .now()
            if let scheduled = $0.deadline, scheduled <= deadline { return }
            $0.deadline = deadline
            timer.schedule(deadline: deadline)
        }
        if tasks.isEmpty { flush() } // Clear is a barrier, including for an older in-flight write.
    }

    /// AppKit won't wait for an asynchronous termination callback.
    @discardableResult func flush() -> Bool { writer.sync { writePending(flushing: true) } }

    private func writePending(flushing: Bool) -> Bool {
        let snapshot = state.withLock { state in
            if flushing && state.deadline != nil { timer.schedule(deadline: .distantFuture) }
            defer { state.pending = nil; state.deadline = nil }
            return state.pending
        }
        guard let snapshot else { return true }
        do {
            let retained = TaskBook.retainingHistory(snapshot.tasks, session: snapshot.session)
            try write(JSONEncoder().encode(retained), url)
            return true
        } catch {
            // Retry on the next flush unless a newer save or disable superseded it.
            state.withLock { if $0.enabled && $0.pending == nil { $0.pending = snapshot } }
            NSLog("StarDive: could not save history") // Never log the path, task or encoding error.
            return false
        }
    }

    static func writeFile(_ data: Data, to url: URL) throws {
        let dir = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        // Commands can contain typed text. Keep even the staging file private
        // and replace the previous JSON only after a successful write and close.
        let temp = dir.appendingPathComponent(".history-\(UUID().uuidString)").path
        let fd = open(temp, O_CREAT | O_EXCL | O_WRONLY | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw CocoaError(.fileWriteUnknown) }
        defer { unlink(temp) }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        try file.write(contentsOf: data)
        try file.close()
        guard rename(temp, url.path) == 0 else { throw CocoaError(.fileWriteUnknown) }
    }
}

/// Permission checks; none of these prompt.
final class PermissionsModel: ObservableObject {
    @Published var screen = CGPreflightScreenCaptureAccess()
    @Published var accessibility = AXIsProcessTrusted()
    // Microphone state lives in MicrophonePermission (FreefallClient/Audio.swift).
    private var timer: Timer?

    func poll() {
        stopPolling()
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.refresh() }
    }
    func stopPolling() {
        timer?.invalidate()
        timer = nil
    }
    func refresh() {
        screen = CGPreflightScreenCaptureAccess()
        accessibility = AXIsProcessTrusted()
    }
    /// This app's grants as `InputReadiness` reads them (no prompt).
    static var current: InputReadiness.Permissions {
        let mic: InputReadiness.Microphone = switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: .allowed
        case .denied: .denied
        case .restricted: .restricted
        default: .notAsked
        }
        return InputReadiness.Permissions(screenRecording: CGPreflightScreenCaptureAccess(),
                                          accessibility: AXIsProcessTrusted(), microphone: mic)
    }
    /// Accessibility, Screen Recording and Microphone are all allowed (no prompt).
    static var allGranted: Bool {
        AXIsProcessTrusted() && CGPreflightScreenCaptureAccess()
            && AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
    }
    static func open(_ pane: String, forcePrompt: Bool = false) {
        PermissionActions.openSettings(for: pane, forcePrompt: forcePrompt)
    }
}
