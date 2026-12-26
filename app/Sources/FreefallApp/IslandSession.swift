import AppKit
import Combine
import FreefallClient
import FreefallCore

/// The renderer can receive information or a request from the local approval
/// controller. Neither captions nor text from the model can turn into controls.
enum IslandContent: Equatable {
    case text(String)
    case outline(title: String, items: [String], revision: UInt64)
    case annotations([DrawItem.ID])
    case approval(BuddyModel.Confirm)

    var canDecide: Bool {
        if case .approval = self { return true }
        return false
    }
}

/// Visual directional lean for an active approval (hover, arrow keys, or a
/// future gesture adapter). Leaning never grants permission on its own.
enum DecisionBias: Equatable {
    case none, decline, allow
}

/// Extension points for input adapters and continuously updated readers.
/// Nothing registers these providers in the client yet.
protocol IslandInputSource {
    func start(deliver: @escaping (IslandInput) -> Void)
    func stop()
}

enum IslandInput: Equatable {
    case invoke, beginSpeech, tapSpeech, endSpeech, edit, stop, dismiss
    case biasLeft, biasRight, clearBias
}

protocol IslandReadingSource {
    associatedtype Document
    func updates(for taskID: String) -> AsyncStream<IslandRevision<Document>>
}

struct IslandRevision<Document> {
    let taskID: String
    let revision: UInt64
    let document: Document

    func supersedes(_ prior: Self?, for currentTask: String) -> Bool {
        guard taskID == currentTask else { return false }
        guard let prior, prior.taskID == taskID else { return true }
        return revision > prior.revision
    }
}

enum IslandPhase: String {
    case hidden, invitation, ready, typing, listening, processing, working, approval, reply, finished, problem

    var size: CGSize {
        switch self {
        case .hidden: return .zero
        case .invitation: return .init(width: 316, height: 56)
        case .ready: return .init(width: 368, height: 58)
        case .typing: return .init(width: 456, height: 64)
        case .listening: return .init(width: 348, height: 58)
        case .processing, .working: return .init(width: 416, height: 64)
        case .approval: return .init(width: 486, height: 196)
        case .reply: return .init(width: 486, height: 268)
        case .problem: return .init(width: 456, height: 146)
        case .finished: return .init(width: 356, height: 58)
        }
    }

    var timeout: TimeInterval? {
        switch self {
        case .invitation: return 9
        case .ready: return 12
        case .finished: return 2.4
        case .reply: return 14
        case .problem: return nil
        default: return nil
        }
    }
}

/// One lifetime for the menu item, hotkeys, microphone and session callbacks.
/// Listening, queued work and approvals stay visible even without keyboard focus.
final class IslandSession: ObservableObject {
    let state: AppState
    @Published private(set) var phase: IslandPhase = .hidden
    @Published private(set) var content: IslandContent?
    @Published private(set) var completion = ""
    private(set) var completionSignal: IslandSignal = .idle
    @Published private(set) var heldToTalk = false
    @Published private(set) var decisionBias: DecisionBias = .none
    var overIsland: (CGPoint) -> Bool = { _ in false }
    var pointer: () -> CGPoint = { Displays.pointer }

    private var observations = Set<AnyCancellable>()
    private var timeoutSuppressed = false
    var isTimeoutSuppressed: Bool { timeoutSuppressed }
    private(set) var armedTimeout: TimeInterval?
    /// Quiet delay before a paused listening island automatically tucks away.
    var pausedDismissDelay: TimeInterval = 6
    var isMenuOpen: () -> Bool = { MainActor.assumeIsolated { SeedDropdownCoordinator.shared.isOpen } }
    private var panelSize: CGSize = .zero
    private var adapter: IslandInputSource?
    private var generation = UUID()

    /// Show Day-1 clickable starter tasks beneath the idle/typing pill until
    /// the user has completed 3 tasks or dismissed the row.
    var showsStarterRow: Bool {
        state.showsStarterCards
            && !state.needsRaixisSignIn
            && !state.live
            && !state.listeningPaused
            && (phase == .ready || phase == .typing || isPausedListeningPhase)
    }

    /// Reserve space for real controls first, then as many lines as are needed
    /// up to the reading limit. Longer text scrolls without moving the controls.
    var size: CGSize {
        var result = phase.size
        if phase == .ready && !state.automaticIslandVoice {
            // Account for longer mode names and custom shortcuts in the same row.
            let key = (state.companion.talk.display as NSString).size(withAttributes: [.font: NSFont.monospacedSystemFont(ofSize: 11.5, weight: .medium)]).width
            let mode = (state.mode.title as NSString).size(withAttributes: [.font: NSFont.systemFont(ofSize: 12, weight: .medium)]).width
            let hint = (tr("按住说话", "Hold") as NSString).size(withAttributes: [.font: NSFont.systemFont(ofSize: 14, weight: .medium)]).width
            result.width = min(500, max(result.width, ceil(237 + key + mode + hint)))
        } else if (phase == .listening || phase == .typing)
            && (state.live || state.usesUnifiedIsland) {
            result = CGSize(width: max(IslandPhase.listening.size.width, 412), height: IslandPhase.listening.size.height)
        }
        if showsStarterRow {
            result.width = max(result.width, 468)
            result.height += 40
        }
        let text: String
        switch content {
        case .approval(let decision): text = decision.summary
        case .text(let body) where phase == .reply || phase == .problem: text = body
        case .outline(let title, let items, _) where phase == .reply:
            text = ([title] + items).joined(separator: "\n")
        default: return result
        }
        let decision = phase == .approval
        let style = NSMutableParagraphStyle()
        style.lineSpacing = 4
        let font = NSFont.systemFont(ofSize: decision ? 17 : 14, weight: decision ? .semibold : .regular)
        let measured = (text as NSString).boundingRect(
            with: NSSize(width: result.width - 46, height: result.height),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            attributes: [.font: font, .paragraphStyle: style])
        let decisionHint: CGFloat = decision && state.live && state.pendingDecision?.voice != true ? 27 : 0
        let optionRow: CGFloat = phase == .reply && !state.questionOptions.isEmpty ? 40 : 0
        if phase == .reply && state.surfaceStore.ephemeralSurface != nil {
            result.height = min(340, max(172, ceil(measured.height) + 124))
            return result
        }
        let chrome: CGFloat = decision ? 126 + decisionHint : (phase == .reply ? 84 + optionRow : 114)
        result.height += decisionHint + optionRow
        result.height = min(result.height, max(decision ? 142 : 116 + optionRow, ceil(measured.height) + chrome))
        return result
    }

    /// An adapter has no route to grant permission. Discard late callbacks
    /// after replacing or stopping a device.
    func attach(_ input: IslandInputSource?) {
        generation = UUID()
        adapter?.stop()
        adapter = input
        let token = generation
        input?.start { [weak self] intent in
            DispatchQueue.main.async {
                guard let self, self.generation == token else { return }
                self.send(intent)
            }
        }
    }
    private var timer: DispatchWorkItem?
    private var settle: DispatchWorkItem?
    private var refreshQueued = false
    private var hovering = false
    private var editing = false
    private var presented = false
    private var invitation = false
    private var awaitingSpeech = false
    private var queuedTextTicket: UUID?
    private var replyTicket: UUID?
    var scheduleReplyTimeout: (DispatchWorkItem) -> Void = { work in
        DispatchQueue.main.asyncAfter(deadline: .now() + 8, execute: work)
    }
    private var latestAnswer: String?
    private var latestSurfaceID: String?
    private var latestTask: String?
    private var lastProblem: String?
    private var lastDecision: Double?
    private var annotations: [String] = []
    private var wasBusy = false
    var finishEditing: () -> Void = {}
    var focusDecision: () -> Void = {}
    @Published private(set) var decisionFocusRequest = 0
    var didChange: (IslandPhase) -> Void = { _ in }

    init(state: AppState, preview: IslandPhase? = nil) {
        self.state = state
        if let preview {
            phase = preview
            if preview == .approval, let c = state.pendingDecision { content = .approval(c) }
            else if let text = state.answer { content = .text(text) }
            return
        }
        state.fallbackToTypingForMissingMicrophone = { [weak self] in
            guard let self else { return }
            self.presented = true
            self.invitation = false
            self.editing = true
            self.refresh()
        }
        state.onEscapePause = { [weak self] in
            guard let self else { return }
            if self.editing {
                self.editing = false
                self.finishEditing()
            }
            self.invitation = false
            self.cancelWait()
            self.schedule()
        }
        state.objectWillChange.sink { [weak self] _ in self?.schedule() }.store(in: &observations)
        state.surfaceStore.$ephemeralSurface.sink { [weak self] _ in self?.schedule() }.store(in: &observations)
        let model = state.overlay.model
        model.$state.removeDuplicates().sink { [weak self] _ in self?.schedule() }.store(in: &observations)
        // DrawingStore also publishes a 60 Hz clock. Only real board changes
        // are relevant to the island. Placement and erasure stay in the store.
        state.overlay.drawing.store.$board.sink { [weak self] board in
            let marks = board.items.filter { $0.spec.shape != .answer }.map(\.id)
            if self?.annotations != marks { self?.annotations = marks; self?.schedule() }
        }.store(in: &observations)
    }

    deinit { timer?.cancel(); settle?.cancel(); adapter?.stop() }

    func invite() {
        guard state.onboarded, phase == .hidden else { return }
        if !state.usesUnifiedIsland { invitation = true }
        presented = true
        refresh()
    }

    func send(_ input: IslandInput) {
        if input == .endSpeech && (!state.onboarded || state.pendingDecision != nil) {
            state.discardListening()
            refresh()
            return
        }
        guard state.onboarded else { return }
        if state.pendingDecision != nil && input != .stop {
            if input == .biasLeft { decisionBias = .decline; return }
            if input == .biasRight { decisionBias = .allow; return }
            if input == .clearBias { decisionBias = .none; return }
            refresh()
            if input == .invoke || input == .edit {
                focusDecision()
                decisionFocusRequest &+= 1
            }
            return
        }
        if state.needsRaixisSignIn, [.invoke, .edit, .beginSpeech, .tapSpeech].contains(input) {
            invitation = false
            presented = true
            editing = false
            finishEditing()
            refresh()
            return
        }
        switch input {
        case .biasLeft, .biasRight, .clearBias:
            decisionBias = .none
            return
        case .invoke:
            invitation = false
            presented = true
            if phase == .hidden || phase == .invitation {
                if !state.answerIsProblem { state.answer = nil }
                editing = !state.automaticIslandVoice && !state.draft.isEmpty && state.answer == nil
                completion = ""
                latestAnswer = state.answer
            }
            if !editing, !awaitingSpeech {
                if state.listeningPaused && state.canResumeFromInvoke {
                    state.clearListeningPause()
                }
                if state.canInvokeLive {
                    if !state.hasAvailableMicrophone() {
                        editing = state.answer == nil
                    } else {
                        prepareRequest()
                        if !state.invokeLive(fallbackWhenNoMicrophone: true) {
                            editing = true
                        }
                    }
                }
            }
        case .edit:
            state.cancelLiveStart()
            presented = true
            invitation = false
            editing = true
        case .tapSpeech where state.usesUnifiedIsland:
            toggleLive()
            return
        case .beginSpeech, .tapSpeech:
            state.cancelLiveStart()
            if state.live {
                if input == .beginSpeech { state.session?.stopSpeaking() }
                return
            }
            guard state.usesPushToTalkShortcut, !state.listening else { return }
            heldToTalk = input == .beginSpeech
            prepareRequest()
            state.startListening()
            if !state.listening && !state.live && !state.barDetail.isEmpty && state.answer == nil {
                state.showProblem(state.barDetail)
            }
        case .endSpeech:
            guard state.listening else { return }
            state.stopListening()
            if !state.answerIsProblem { waitForReply() }
        case .stop:
            state.stop()
            cancelWait()
            editing = false
            finishEditing()
            invitation = false
            let keepVisible = state.live || (state.listeningPaused && state.usesUnifiedIsland)
            presented = keepVisible
            wasBusy = false
            latestTask = nil
            completion = ""
            set(keepVisible ? .listening : .hidden)
            return
        case .dismiss:
            state.cancelLiveStart()
            guard !state.canStop, !state.waitingForDecision else { return }
            state.surfaceStore.dismissEphemeral()
            editing = false
            finishEditing()
            cancelWait()
            presented = false
            invitation = false
            set(.hidden)
            return
        }
        refresh()
    }

    func toggleEditing() {
        if editing {
            editing = false
            finishEditing()
            refresh()
        } else {
            send(.edit)
        }
    }

    func toggleLive() {
        wakeOrToggleVoice()
    }

    /// Unified voice toggle (Left Shift + Z or mic button):
    /// - idle/hidden -> summon island & open mic
    /// - active voice -> mute mic only (keeps running task; discards unfinished idle audio)
    /// - muted -> unmute mic only (never interrupts or restarts a running task)
    func wakeOrToggleVoice() {
        if state.live || state.awaitingLiveStart {
            state.pauseListening(keepTask: true)
        } else if state.needsRaixisSignIn {
            invitation = false
            presented = true
            editing = false
            finishEditing()
        } else {
            guard state.onboarded, !state.listening, !state.waitingForDecision, !state.wantsLive else { return }
            heldToTalk = false
            if !state.hasActiveTask { prepareRequest() }
            state.setLive(true)
        }
        refresh()
    }

    func submit() {
        let request = state.draft
        guard !request.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              state.pendingDecision == nil else { return }
        prepareRequest()
        let ticket = UUID()
        state.submitText(request, feedbackTicket: ticket)
        if state.sentTextTicket == ticket { waitForReply(ticket: ticket) }
        else if state.pendingText.last?.feedbackTicket == ticket || state.awaitingTargetRequest?.feedbackTicket == ticket {
            queuedTextTicket = ticket
        } else if !state.draft.isEmpty && state.answer == nil { editing = true }
        refresh()
    }

    var canRunStarter: Bool {
        showsStarterRow && state.pendingDecision == nil && state.draft.isEmpty
    }

    func runStarter(_ prompt: String) {
        guard canRunStarter else { return }
        state.draft = prompt
        submit()
    }

    var textWaitLabel: String? {
        guard phase == .processing, state.turnProgress == .idle,
              let ticket = replyTicket ?? queuedTextTicket else { return nil }
        if ticket == state.sentTextTicket { return tr("等待回复", "Waiting for a reply") }
        guard !state.pendingText.isEmpty else { return nil }
        if state.status == .connecting { return tr("正在连接", "Connecting") }
        if state.status == .connected && state.usesSeedModel && !state.arkFrameReady {
            return tr("等待画面", "Waiting for the screen")
        }
        return nil
    }

    private func prepareRequest() {
        state.progress(.idle)
        presented = true
        editing = false
        invitation = false
        finishEditing()
        cancelWait()
        completion = ""
        latestAnswer = nil
        latestSurfaceID = nil
        lastProblem = nil
        state.surfaceStore.dismissEphemeral()
        state.answer = nil
        state.answerIsProblem = false
        state.barDetail = ""
    }

    private func waitForReply(ticket: UUID? = nil) {
        cancelWait()
        replyTicket = ticket
        awaitingSpeech = true
        let end = DispatchWorkItem { [weak self] in
            guard let self, awaitingSpeech, replyTicket == ticket else { return }
            awaitingSpeech = false
            if ticket == nil && !state.canStop && state.answer == nil && state.arkCaptureIssue == nil {
                state.showProblem(tr("还没收到回音，请先检查连接。", "No response yet. Check your connection."))
            }
            refresh()
        }
        settle = end
        scheduleReplyTimeout(end)
    }

    private func cancelWait() {
        queuedTextTicket = nil
        replyTicket = nil
        awaitingSpeech = false
        settle?.cancel()
        settle = nil
    }

    func hover(_ inside: Bool) {
        hovering = inside
        if inside { timer?.cancel() } else { armTimeout() }
    }

    private var shouldSuppressTimeout: Bool {
        state.canStop || (phase == .reply && (state.turnProgress == .question || state.surfaceStore.ephemeralSurface != nil))
    }

    private var isPausedListeningPhase: Bool {
        phase == .listening && state.usesUnifiedIsland
            && !state.live && !state.listening && !state.awaitingLiveStart
    }

    private var currentTimeout: TimeInterval? {
        if isPausedListeningPhase { return pausedDismissDelay }
        return phase.timeout
    }

    private func armTimeout() {
        timer?.cancel()
        timer = nil
        timeoutSuppressed = shouldSuppressTimeout
        let delay = currentTimeout
        armedTimeout = delay
        guard !hovering, let delay, !timeoutSuppressed else { return }
        let timeout = DispatchWorkItem { [weak self] in
            guard let self else { return }
            if self.isMenuOpen() {
                self.armTimeout()
                return
            }
            self.send(.dismiss)
        }
        timer = timeout
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: timeout)
    }

    private func schedule() {
        guard !refreshQueued else { return }
        refreshQueued = true
        DispatchQueue.main.async { [weak self] in
            self?.refreshQueued = false
            self?.refresh()
        }
    }

    private func set(_ next: IslandPhase, _ payload: IslandContent? = nil) {
        let changed = phase != next
        let replaced = content != payload
        guard changed || replaced else {
            if (next == .ready || next == .reply || next == .typing || next == .listening) && panelSize != size {
                panelSize = size
                didChange(next)
            }
            if timeoutSuppressed != shouldSuppressTimeout || armedTimeout != currentTimeout { armTimeout() }
            return
        }
        let oldSize = size
        if replaced { content = payload }
        if changed {
            phase = next
            state.setIslandTyping(next == .typing)
            if next != .approval { decisionBias = .none }
            if next == .hidden { hovering = false }
        }
        if changed || size != oldSize { panelSize = size; didChange(next) }
        armTimeout()
    }

    /// Resolve the real session after a batch of Published changes. No elapsed
    /// timer, transcript, prior task or view model can manufacture a success.
    func refresh() {
        guard state.onboarded, !state.firstLook else { set(.hidden); return }
        if let decision = state.pendingDecision {
            if lastDecision != decision.start { finishEditing(); lastDecision = decision.start; decisionBias = .none }
            presented = true
            invitation = false
            cancelWait()
            set(.approval, .approval(decision))
            return
        }
        let choosingTarget = queuedTextTicket != nil && queuedTextTicket == state.awaitingTargetRequest?.feedbackTicket
        let stillQueued = queuedTextTicket != nil && state.pendingText.contains { $0.feedbackTicket == queuedTextTicket }
        if let queuedTextTicket, !choosingTarget, !stillQueued {
            if queuedTextTicket == state.sentTextTicket { waitForReply(ticket: queuedTextTicket) }
            else { cancelWait() }
        }
        if let replyTicket, replyTicket != state.sentTextTicket { cancelWait() }
        let activity = state.menuBarActivity.displayLabel
        let current = state.current
        if let current {
            latestTask = current.id
            cancelWait()
        }
        let running = current != nil || activity == .working || state.waitingForDecision
        let thinking = activity == .thinking || !state.pendingText.isEmpty
        let speech = state.live || state.listening || state.awaitingLiveStart
        let busy = running || thinking || speech
        let freshAnswer = state.answer != nil && state.answer != latestAnswer
        let activeSurface = state.surfaceStore.ephemeralSurface
        let freshSurface = activeSurface != nil && activeSurface?.id != latestSurfaceID
        let model = state.overlay.model
        let error = model.state == .error ? model.labelText : nil
        let newError = error != nil && error != lastProblem
        lastProblem = error
        let result = (freshAnswer && !state.answerIsProblem) || freshSurface
        let failureDuringUse = (freshAnswer || newError) && (wasBusy || (presented && !invitation))
        if result || failureDuringUse || busy {
            presented = true
            invitation = false
        }
        // Picking an app and a previous frame timeout do not answer a new queued request.
        if (freshAnswer && !choosingTarget) || freshSurface || newError || running ||
            activity == .thinking || (state.arkCaptureIssue != nil && !stillQueued) {
            cancelWait()
        }
        if running || thinking { completion = "" }
        if state.answer == nil { latestAnswer = nil }
        if freshAnswer { latestAnswer = state.answer }
        if activeSurface == nil { latestSurfaceID = nil }
        if freshSurface { latestSurfaceID = activeSurface?.id }
        // A continuous microphone can outlive many turns. Consume each
        // result now, so muting later cannot replay the previous task.
        if wasBusy && !running && !thinking, let id = latestTask,
           let task = state.tasks.first(where: { $0.id == id }), task.state != "active" {
            completionSignal = task.historySignal
            completion = speech ? "" : task.statusTitle
            latestTask = nil
        }
        wasBusy = busy
        guard presented else { set(.hidden); return }
        if state.needsRaixisSignIn && !running && !thinking {
            let prompt: String
            switch state.raixisStatus {
            case .signingIn:
                prompt = tr("请在浏览器中完成锐识账号登录授权…", "Finish signing in to Raixis in your browser…")
            case .failed(let why):
                prompt = why
            case .signedOut, .unchecked, .signedIn:
                prompt = tr("请先登录锐识账号后再使用 StarDive。", "Sign in with your Raixis account to use StarDive.")
            }
            set(.problem, .text(prompt))
            return
        }
        if invitation { set(.invitation); return }
        if state.listening || state.awaitingLiveStart { set(.listening); return }
        if editing && !running && !thinking { set(.typing); return }
        if case .unreachable(let reason) = state.status, !running && !thinking {
            set(.problem, .text(state.answerIsProblem ? state.answer ?? reason : reason))
            return
        }
        if let issue = state.arkCaptureIssue, !issue.isEmpty, !running && !thinking {
            let text: String = switch issue {
            case ScreenCapturer.needsScreenRecording: AppState.screenPermissionMessage
            case ScreenCapturer.sharingStopped: AppState.screenStoppedMessage
            default: issue
            }
            set(.problem, .text(text))
            return
        }
        if state.answerIsProblem, let message = state.problemDescription { set(.problem, .text(message)); return }
        if let error, !error.isEmpty { set(.problem, .text(error)); return }
        if running || thinking {
            if state.turnProgress == .thinking && !state.waitingForDecision {
                set(.processing)
            } else if let step = current?.steps.last(where: { $0.status != .todo }) {
                set(.working, .text(step.displayText))
            } else if !annotations.isEmpty {
                set(.working, .annotations(annotations))
            } else {
                set(running ? .working : .processing)
            }
            return
        }
        if let surface = state.surfaceStore.ephemeralSurface {
            set(.reply, .text(surface.surface.fallbackText))
        } else if let answer = state.answer, !answer.isEmpty {
            set(.reply, .text(answer))
        } else if replyTicket != nil {
            // Keep this hint local so late progress or a real error can replace it.
            if awaitingSpeech { set(.processing) }
            else { set(.problem, .text(tr("暂未收到回复，请稍候。", "No reply yet. Please wait."))) }
        } else if state.live {
            set(.listening)
        } else if awaitingSpeech {
            set(.processing)
        } else if state.usesUnifiedIsland {
            set(.listening)
        } else if !completion.isEmpty {
            set(.finished, .text(completion))
        } else {
            set(.ready)
        }
    }
}
