import AppKit
import Foundation
import FreefallCore

protocol LiveVoiceOutput: AnyObject {
    func play(_ pcm: Data)
    func flush()
}

extension VoicePlayer: LiveVoiceOutput {}

public struct SessionConfig {
    public var brainURL = URL(string: StarDive.defaultBrainURL)!
    /// Foreground (`drive`, default) or Background (`background`).
    public var mode: InputMode = .defaultMode
    /// Internal-only non-OS poster for `--self-test` / offline demo sessions
    /// where `captureEnabled == false`. Never sent on the wire.
    public var recordInputOnly = false
    /// The owner token of the brain the app started (BrainProcess), proved
    /// (never sent) in session.create so that brain honors the user's Drive
    /// consent, confirmations and Live provider, and required back from it
    /// before anything else leaves the app. nil for any other brain: there
    /// the brain's own settings decide and this client can only be stricter.
    public var ownerToken: String?
    public var targetApp: String?
    /// `screen` (default): stream the whole display. `app`: Private mode.
    public var captureMode: CaptureMode = .defaultMode
    public var sharedDisplayID: UInt32?
    public var linkedDisplays: LinkedDisplays?
    /// Ask before spending money or deleting in local Mac user tasks.
    public var confirmations = true
    public var seedDirect = false
    public var seedJev = false
    /// How long the confirmation pill waits before answering no. The brain's
    /// countdown is a backstop (it keeps the request open longer); Settings
    /// picks this shorter one. 10 matches the old hard cap.
    public var confirmCountdown: Double = 10
    public var capture = CaptureOptions()
    /// Private mode with a target app: frames, element tables, AX answers and
    /// the reported frontmost app stay limited to that app.
    public var isPrivate: Bool { captureMode.guardsFrames(targetApp: targetApp) }
    public var captureEnabled = true
    /// Without an overlay (stardive-client), confirmations are answered by this policy.
    public var autoConfirm: Bool? = nil
    public var staleMs: Double = 1500
    /// Show a static target during safety review.
    public var previewTargets = true
    /// Stop a running command when the user touches the mouse or keyboard.
    /// nil = by mode: on for drive (foreground), off for background (the user
    /// keeps working while StarDive acts inside another app; Esc twice still
    /// stops everything).
    public var interruptOnUserInput: Bool? = nil
    public var interruptsOnInput: Bool { interruptOnUserInput ?? (mode == .drive) }
    /// How much pointer motion counts as a takeover (Settings > Safety).
    /// Applies in Drive and Dry-run; Background keeps Standard.
    public var pointerTolerance: PointerTolerance = .standard
    public var takeoverTolerance: PointerTolerance { pointerTolerance.effective(for: mode) }
    /// Live mode: play the agent's voice (brain -> client PCM). Off for stardive-client.
    public var speakLive = false
    /// This client streams the microphone (the app). The command-line client
    /// streams none, so its overlay never shows Listening: Live sees the
    /// screen there but hears nothing (public #1182).
    public var sendsMicrophone = true
    /// Spoken `say` lines (Settings > Voice). nil = silent (stardive-client default).
    public var speech: SpeechSettings?
    /// The OpenAI key for the optional cloud voice, read only when it is picked.
    public var speechKey: () -> String? = { nil }
    /// Push to talk's last speech path (OnDeviceSpeech.swift): nil = none
    /// (stardive-client). The app passes Apple's on-device recognizer.
    public var onDeviceSpeech: OnDeviceRecognizer?
    /// The language Apple's on-device speech listens for.
    public var speechLocale: Locale = .current
    /// Install the listen-only takeover tap. Drive always installs it; only
    /// the app's `--self-test` (a dry run) turns it off, so the test never
    /// asks for Input Monitoring.
    public var inputTap = true
    /// With capture off: send a plain gray frame twice a second instead of
    /// the screen. Only the app's `--self-test` uses it, with the scripted
    /// Demo model (which never looks at the frame), so the test proves the
    /// brain and the session without recording anything.
    public var blankFrames = false
    /// The model sees its own drawings in the frames (Settings > Drawings,
    /// off by default to prevent annotations from contaminating model frames).
    /// Full-screen capture only: Private mode frames never hold the drawing layer.
    public var drawingsVisible = false
    public init() {}
}

/// Where an overlay mark (annotation, pointer, answer card) was shown, in global points.
public struct OverlayMark: Equatable, Sendable {
    public var kind: String  // point | clear | a draw shape (box, circle, arrow, step, answer...)
    public var point: CGPoint?
    public var rect: CGRect?
    public var label: String?
    public init(kind: String, point: CGPoint? = nil, rect: CGRect? = nil, label: String? = nil) {
        self.kind = kind
        self.point = point
        self.rect = rect
        self.label = label
    }
}

/// What the UI (or stardive-client) hears about. All callbacks run on the main queue.
public struct SessionEvents {
    public var log: (String) -> Void = { _ in }
    public var connected: (SessionCreated) -> Void = { _ in }
    public var disconnected: (String) -> Void = { _ in }
    public var label: (LabelUpdated) -> Void = { _ in }
    public var task: (TaskUpdated) -> Void = { _ in }
    public var clock: (ClockReport) -> Void = { _ in }
    public var say: (String) -> Void = { _ in }
    /// Structured clarification question with optional clickable choices (`say` with `kind == "question"`).
    public var sayQuestion: ((String, [String]) -> Void)?
    /// Finder labels belong only in the local UI, never in speech or CLI logs.
    public var directoryClarification: ((String) -> Void)?
    public var error: (ErrorEvent) -> Void = { _ in }
    /// Local capture only. A remote error message is never permission evidence.
    public var captureInterrupted: (ScreenCaptureInterruption) -> Void = { _ in }
    /// Local overlay only. Policy replies never represent a user decision.
    public var confirmationShown: (ConfirmRequest) -> Void = { _ in }
    /// Declarative micro-surface created/updated by the brain (`ui.surface`).
    public var uiSurface: (UISurface) -> Void = { _ in }
    /// Explicit micro-surface close signal (`ui.surface.close`).
    public var uiSurfaceClose: (UISurfaceClose) -> Void = { _ in }
    public var confirmationAnswered: (String, Bool) -> Void = { _, _ in }
    public var commandBegan: (WireCommand) -> Void = { _ in }
    public var commandDone: (WireCommand, ExecOutcome) -> Void = { _, _ in }
    public var safety: (SafetyEvent, Bool) -> Void = { _, _ in }  // (event, finished)
    public var willMoveCapture: () -> Void = {}
    public var sharingEnded: (String) -> Void = { _ in }
    public var displayMatches: ([UInt32]) -> Void = { _ in }
    public var stopTaskRequested: (() -> Void)?
    public var stoppedInput: () -> Void = {}
    public var frame: (CapturedFrame) -> Void = { _ in }
    public var liveState: (LiveState) -> Void = { _ in }
    public var skydiveStopped: () -> Void = {}
    public var drainingTaskChanged: (Bool) -> Void = { _ in }
    public var liveTranscript: (LiveTranscript) -> Void = { _ in }
    public var liveActivity: (LiveActivity) -> Void = { _ in }
    public var axQuery: (AXQuery, Int, Double) -> Void = { _, _, _ in }  // (query, elements, ms)
    /// A point or ink line was shown on the overlay.
    public var overlayMark: (OverlayMark) -> Void = { _ in }
    public init() {}
}

/// The client half of PROTOCOL.md: streams frames up, runs commands down,
/// acknowledges every line, NACKs on user input, releases held input on stop.
public final class ClientSession {
    public let config: SessionConfig
    /// Pill timeout, copied from `config` so Settings can change it on the
    /// session that is already open.
    public var confirmCountdown: Double
    /// Live voice playback, copied from `config` so turning spoken replies off
    /// in Settings silences the session that is already open.
    public var speakLive: Bool { didSet { if oldValue, !speakLive { flushVoice() } } }
    public var events = SessionEvents()
    public let clock = SessionClock()
    /// Pure-memory five-gate client final-review fence executed before OS input
    /// dispatch and screen annotation rendering.
    public let finalReviewGate = FinalReviewGate()
    public let executor: Executor
    public let connection: BrainConnection
    public let overlay: OverlayController?
    public private(set) var sessionID: String?
    public private(set) var busy = false
    public private(set) var stopped = false {
        didSet { if !stopped { announcedStopHint = false } }
    }
    private var announcedStopHint = false
    private var planning = false
    private enum SeedReply { case idle, active, playbackCanceled, takingOver, interrupted, manual }
    private var seedReply = SeedReply.idle
    private var awaitingManualInput = false
    private static let seedPCMBytesPerSecond = 24_000.0 * 2
    private var playbackEcho = PlaybackEcho()
    private var seedAudioUntil = 0.0
    private var effectiveLiveProvider: String? { live?.provider ?? drainingLiveProvider }
    private var seedLive: Bool { LiveProviders.isSeedStream(effectiveLiveProvider) }
    // Hosted voice submits planner tasks. The presence of an open mic cannot
    // turn a planned folder gesture into an unchecked coordinate command.
    private var hostedVoice: Bool { effectiveLiveProvider == LiveProviders.raixisRealtime }
    private var seedActions: Bool { seedLive && !(hostedVoice && activeTaskID != nil) }
    private var liveBlocked: Bool {
        seedReply == .takingOver || seedReply == .interrupted || pendingLiveStops.contains {
            $0 == LiveProviders.seedRealtime || LiveProviders.isSkydive($0)
        }
    }
    private var seedResponding: Bool {
        seedLive && overlay?.model.confirm == nil && (seedReply == .active || clock.now() < seedAudioUntil)
    }
    private var canAskManuallyAfterInterrupt: Bool {
        seedLive && seedReply == .interrupted && overlay != nil
    }
    private var ordinaryTakeover = false
    private var takeoverPending: Bool { ordinaryTakeover || liveBlocked }
    var acceptsTakeover: Bool {
        config.interruptsOnInput && !takeoverPending && !stopped &&
            (planning || seedResponding || busy || !executor.held.isEmpty)
    }
    private var _capturer: ScreenCapturer?
    var capturer: ScreenCapturer? {
        get { generationLock.withLock { _capturer } }
        set { generationLock.withLock { _capturer = newValue } }
    }
    /// Thread-safe snapshot of the current capture's bound target process identity.
    /// Background queues (`work`, `axWork`) must read this instead of touching `capturer` unlocked.
    var boundSnapshot: ProcessIdentity? {
        let current = generationLock.withLock { _capturer }
        return current?.bound
    }
    var logger: ClientLogStore = .shared
    var linkedCapture: LinkedDisplayCapture?
    private var waitingForDisplay: UUID?
    var inventory: () -> DisplayTopology? = Displays.inventory
    var beginLinkedCapture: (LinkedDisplayCapture) -> Void = { $0.start() }
    var linkedSelection: LinkedDisplays? {
        guard config.captureEnabled, config.captureMode == .screen, config.targetApp == nil,
              config.capture.targetApp == nil, config.ownerToken?.isEmpty == false,
              let selection = config.linkedDisplays, selection.foreground == config.sharedDisplayID
        else { return nil }
        return selection
    }
    var tap: UserInputTap?
    private var _history: FrameHistory
    var history: FrameHistory {
        get { generationLock.withLock { _history } }
        set { generationLock.withLock { _history = newValue } }
    }
    var frames: [UInt32: Mapping] = [:]
    var latest: Mapping?
    /// Changes on every stop. A command checks it on the executor queue right
    /// before it runs, and `halt` changes it before it waits on that queue,
    /// so a command still queued when the user stops never posts input.
    private var generation: UUID {
        get { generationLock.withLock { _generation } }
        set { generationLock.withLock { _generation = newValue } }
    }
    private var _generation = UUID()
    /// Pending hardware takeover / emergency-stop tokens recorded synchronously
    /// on the `CGEventTap` thread before the main-thread `halt` runs.
    private var _pendingTakeoverTokens: Set<UUID> = []
    private var _emergencyStopPending = false
    var hasPendingTakeoverStop: Bool {
        generationLock.withLock { !_pendingTakeoverTokens.isEmpty || _emergencyStopPending }
    }
    // Listening also halts input. Only a cancelled or superseded recording invalidates speech.
    private var speechGeneration: UUID {
        get { generationLock.withLock { _speechGeneration } }
        set { generationLock.withLock { _speechGeneration = newValue } }
    }
    private var _speechGeneration = UUID()
    private let generationLock = NSLock()

    func backend(for command: WireCommand) -> Executor? {
        guard !stopped, command.mode == config.mode.rawValue else { return nil }
        return executor
    }

    var queue: [WireCommand] = []
    var inFlight: WireCommand?
    /// Input this session started and has not finished: a command queued or
    /// running, or a key or mouse button still held. Stop clears all of it.
    public var inputUnfinished: Bool { inFlight != nil || !queue.isEmpty || !executor.held.isEmpty }
    let work = DispatchQueue(label: "com.starixs.StarDive.exec")
    let axWork = DispatchQueue(label: "com.starixs.StarDive.ax")
    public private(set) var live: LiveState? {
        didSet {
            if skipsElementTables { retireElementTables() }
            syncSkydiveSampling()
        }
    }
    // The brain processes these controls in order. Each tracked Live
    // request ends with one off, even when startup itself was refused.
    private var requestedLiveProvider: String?
    private var pendingLiveStops: [String] = []
    /// Provider of a live agent whose mic was paused (`live.stop keep_task=true`)
    /// while its already running task continues executing to completion.
    private var drainingLiveProvider: String?
    /// True once the brain explicitly declared `live.state(on: false, task_active: true)`,
    /// so intermediate `Listening` labels clear one-shot click/held state without ending
    /// the draining session before `live.state(on: false, task_active: false)`.
    private var drainingExplicit = false
    /// Remembered briefly after an audio-only pause so an in-flight `Working`
    /// label arriving immediately after `stopLive(keepTask: true)` keeps
    /// Skydive/Seed execution semantics (`LocalAXGuard`, `after_click`, ink).
    private var lastAudioPausedProvider: String?
    private var pendingAudioPauses: [String] = []
    public var hasDrainingLive: Bool { drainingLiveProvider != nil }
    public var hasExplicitDrainingTask: Bool { drainingLiveProvider != nil && drainingExplicit }

    private func setDraining(provider: String?, explicit: Bool) {
        let wasExplicit = hasExplicitDrainingTask
        drainingLiveProvider = provider
        drainingExplicit = provider != nil && explicit
        syncSkydiveSampling()
        let isExplicit = hasExplicitDrainingTask
        if isExplicit != wasExplicit {
            events.drainingTaskChanged(isExplicit)
        }
    }
    // Sequence numbers only. Never keep approval audio or reuse it across cards.
    private var decisionAudio: Set<UInt32> = []
    /// Whether the app's microphone is capturing right now (push to talk
    /// held, or Live on). The app owns the microphone, so it answers; nil
    /// counts Live alone. Read on the main thread, where brain events land.
    public var microphoneOpen: (() -> Bool)?
    lazy var voice: any LiveVoiceOutput = VoicePlayer()
    private var reports = ClientStateReports()
    // Reports are sampled every 500 ms. An earlier focus is a hint only
    // for one sampling interval plus scheduling slack.
    static let focusHintLifetime = 0.75
    var lastFocusReadAt: Double?
    var lastFocus: (role: String, title: String, context: String)? {
        didSet { lastFocusReadAt = lastFocus == nil ? nil : clock.now() }
    }
    var lastFocusAfter: String?  // the last command run when `lastFocus` was read
    var seenCmds = SeenCommands()  // each cmd_id runs once per session
    var readingFocus = false
    var stateTimer: Timer?
    /// The brain answered session.created and, for the brain the app
    /// started, proved it holds the owner token. Until then nothing leaves
    /// this client but session.create, and nothing the brain sends runs.
    private var _brainVerified = false
    var brainVerified: Bool {
        get { generationLock.withLock { _brainVerified } }
        set { generationLock.withLock { _brainVerified = newValue } }
    }
    /// The owner proof the brain must send back (nil: no owner token, any brain).
    var expectedBrainProof: String?
    /// Events, frames, audio and state may go to the brain, and its events
    /// run. With an owner token only once the brain proved it; a brain the
    /// user chose (no token) as before, though capture still waits for
    /// session.created.
    var mayTalk: Bool { brainVerified || config.ownerToken == nil }

    /// Speaks `say` lines; nil = silent. Replaceable (tests use a fake).
    public var speaker: SpeechEngine?

    /// For a drawing at a point: the window under it (the drawing follows it)
    /// and the password fields of the app to check (frames only). Tests
    /// replace it so they never read the real screen.
    public var drawLookup: (_ at: CGPoint, _ pid: pid_t?, _ window: Bool) -> (window: (id: UInt32, origin: CGPoint, pid: pid_t)?, fields: [CGRect]) = { p, pid, window in
        let win = window ? DrawOverlayController.window(at: p) : nil
        let owner = pid ?? win?.pid
        return (win, owner.map { SecureFields.rects(pid: $0) } ?? [])
    }

    private var hasActiveLiveWork: Bool {
        planning || busy || inputUnfinished || activeTaskID != nil || seedResponding || overlay?.model.confirm != nil
    }
    private var skydive: Bool { LiveProviders.isSkydive(effectiveLiveProvider) }
    private var skydiveSamplingActive: Bool {
        guard config.linkedDisplays == nil && !closed else { return false }
        if LiveProviders.isSkydive(live?.provider) { return true }
        return LiveProviders.isSkydive(drainingLiveProvider) && (drainingExplicit || hasActiveLiveWork)
    }
    // Paused typed Qwen turns use the same direct bridge without opening
    // a live microphone. Epoch and sensitive intent travel on the command.
    private func needsDirectReview(_ cmd: WireCommand) -> Bool {
        skydive || cmd.epoch != nil || cmd.sensitive_intent == true
    }

    private func syncSkydiveSampling() {
        guard config.linkedDisplays == nil else { return }
        capturer?.setSkydiveSampling(skydiveSamplingActive)
    }
    private struct DragReview: Equatable, Sendable {
        let source: AXReadOutcome
        let destination: AXReadOutcome
        let receiver: ProcessIdentity?

        var sourceRisk: String? {
            source.snapshot.flatMap { LocalAXGuard.matchRiskKeyword(in: $0, forReturnSubmit: false) }
        }

        var destinationRisk: String? {
            destination.snapshot.flatMap { LocalAXGuard.matchRiskKeyword(in: $0, forReturnSubmit: false) }
        }

        /// An unavailable endpoint must never hide a known risk at the other end.
        var reviewOutcome: AXReadOutcome {
            if sourceRisk != nil { return source }
            if destinationRisk != nil { return destination }
            if source.isFailure { return source }
            if destination.isFailure || LocalAXGuard.isGenericOrEmpty(destination.snapshot) { return destination }
            return source
        }

        var riskSummary: String? {
            let risks = [sourceRisk, destinationRisk].compactMap { $0 }
            guard !risks.isEmpty else { return nil }
            let labels = risks.joined(separator: " / ")
            return tr("拖拽起点或终点涉及「\(labels)」，确认拖拽吗？",
                      "The drag source or destination involves “\(labels)”. Confirm this drag?")
        }
    }

    private struct PendingConfirmApproval: Sendable {
        let token: String
        let command: Command
        let mode: InputMode
        let heldKeys: Set<String>
        let line: String
        let displayID: UInt32?
        let folder: WireCommand.ElementRef?
        let globalPoint: CGPoint?
        let dropPoint: CGPoint?
        let surface: UUID
        let recipient: ProcessIdentity?
        let snapshot: AXTargetSnapshot?
        let drag: DragReview?
        let isClick: Bool
        let createdAt: Double

        func isCurrent(at now: Double, mode: InputMode, surface: UUID) -> Bool {
            self.mode == mode && self.surface == surface && (0...300.0).contains(now - createdAt)
        }

        /// Coordinates can be rescaled for a new frame. Button, multiplicity
        /// and gesture must remain exactly as they were during review.
        func matchesGesture(_ attempted: Command) -> Bool {
            switch (command, attempted) {
            case let (.click(_, _, button, count), .click(_, _, nextButton, nextCount)):
                return button == nextButton && count == nextCount
            case let (.holdMouse(button), .holdMouse(nextButton)):
                return button == nextButton
            case (.double, .double), (.drag, .drag):
                return true
            default:
                return false
            }
        }

        func matchesPoints(_ point: CGPoint?, drop: CGPoint?) -> Bool {
            guard let point, let globalPoint, hypot(point.x - globalPoint.x, point.y - globalPoint.y) <= 2.5 else {
                return false
            }
            guard let drop, let dropPoint else { return drop == nil && dropPoint == nil }
            return hypot(drop.x - dropPoint.x, drop.y - dropPoint.y) <= 2.5
        }
    }
    private var _pendingConfirmApproval: PendingConfirmApproval?
    private var pendingConfirmApproval: PendingConfirmApproval? {
        get { generationLock.withLock { _pendingConfirmApproval } }
        set { generationLock.withLock { _pendingConfirmApproval = newValue } }
    }
    private var localReview: (id: String, resolve: (Bool) -> Void)?
    var readClickOutcome: (CGPoint) -> AXReadOutcome = LocalAXGuard.systemAXReadOutcome
    var readAppClickOutcome: (pid_t, CGPoint) -> AXReadOutcome = LocalAXGuard.appAXReadOutcome
    var readFocusedOutcome: () -> AXReadOutcome = LocalAXGuard.systemFocusedOutcome
    var readAppFocusedOutcome: (pid_t) -> AXReadOutcome = LocalAXGuard.appFocusedOutcome
    var readClickTarget: (CGPoint) -> AXTargetSnapshot? = LocalAXGuard.systemAXRead {
        didSet {
            let reader = readClickTarget
            readClickOutcome = { reader($0).map(AXReadOutcome.resolved) ?? .empty }
        }
    }
    var readAppClickTarget: (pid_t, CGPoint) -> AXTargetSnapshot? = LocalAXGuard.appAXRead {
        didSet {
            let reader = readAppClickTarget
            readAppClickOutcome = { reader($0, $1).map(AXReadOutcome.resolved) ?? .empty }
        }
    }
    var readFocusedTarget: () -> AXTargetSnapshot? = LocalAXGuard.systemFocusedTarget {
        didSet {
            let reader = readFocusedTarget
            readFocusedOutcome = { reader().map(AXReadOutcome.resolved) ?? .empty }
        }
    }
    var readAppFocusedTarget: (pid_t) -> AXTargetSnapshot? = LocalAXGuard.appFocusedTarget {
        didSet {
            let reader = readAppFocusedTarget
            readAppFocusedOutcome = { reader($0).map(AXReadOutcome.resolved) ?? .empty }
        }
    }

    public convenience init(config: SessionConfig, overlay: OverlayController? = nil) {
        self.init(config: config, overlay: overlay, poster: nil)
    }

    init(config: SessionConfig, overlay: OverlayController?, poster: EventPoster?) {
        self.config = config
        confirmCountdown = config.confirmCountdown
        speakLive = config.speakLive
        self.overlay = overlay
        executor = Executor(mode: config.mode, targetApp: config.targetApp,
                            poster: poster ?? (config.recordInputOnly ? RecordingPoster() : nil), clock: clock)
        executor.linkedDisplay = config.linkedDisplays?.geometries.first
        executor.restrictClicksToTarget = config.captureMode.restrictsClicks(targetApp: config.targetApp)
        connection = BrainConnection(url: config.brainURL)
        _history = FrameHistory(staleMs: config.staleMs)
        let browser: () -> URL? = { [weak self] in
            guard let self, let target = self.config.targetApp else { return nil }
            let bound = self.boundSnapshot
            guard !self.config.isPrivate || bound != nil,
                  let bundle = AXSearch.app(target: target, bound: bound)?.bundleURL?.standardizedFileURL else { return nil }
            // Only an app registered for both web schemes, never an arbitrary URL handler.
            for scheme in ["https", "http"] {
                guard let sample = URL(string: "\(scheme)://example.com"),
                      NSWorkspace.shared.urlsForApplications(toOpen: sample).contains(where: { $0.standardizedFileURL == bundle })
                else { return nil }
            }
            return bundle
        }
        executor.targetBrowser = browser
        // Private Drive types only while the app capture is bound to is in front.
        executor.boundTarget = { [weak self] in
            guard let self, self.config.isPrivate else { return nil }
            return self.boundSnapshot
        }
        if let s = config.speech { setSpeech(s, key: config.speechKey) }
    }

    /// Swap the voice (Settings > Voice changed): stops the old one first.
    public func setSpeech(_ settings: SpeechSettings?, key: () -> String?) {
        speaker?.stop()
        speaker = settings.flatMap { Speech.make($0, openAIKey: key) }
        if let cloud = speaker as? OpenAISpeech {
            cloud.onError = { [weak self] m in DispatchQueue.main.async { self?.events.log(m) } }
        }
    }

    /// Ark can hear a reply only when the Mac will actually read it aloud.
    /// A missing cloud key can cause a local fallback.
    public var speaksDoubaoReplies: Bool {
        speakLive && speaker != nil && !(speaker is OpenAISpeech)
    }

    /// Silence now (talk shortcut, Esc). Queued lines are dropped too.
    public func stopSpeaking() { speaker?.stop() }

    /// One Esc: stop talking and wipe the drawings (the brain hears it).
    /// Esc twice still stops everything.
    func escapePressed() {
        stopSpeaking()
        overlay?.model.clearInk()
        overlay?.drawing.store.clear(byUser: true)
    }

    /// What this client tells the brain it can do.
    var capabilities: [String] {
        var c = StarDive.capabilities
        if supportsScreenDirectory {
            c.append("ax.controls")
            if overlay != nil { c.append("ax.controls.confirm") }
        }
        if config.onDeviceSpeech != nil { c.append("audio.fallback_id") }
        if supportsSingleWindow { c.append("input.single_window") }
        if supportsScreenDirectory { c += ["ax.directory", "ax.directory.local", "ax.directory.window"] }
        if config.captureEnabled && config.linkedDisplays == nil { c += ["frame.inspect", "vision.tile_grid"] }
        if config.seedDirect { c.append("seed.direct") }
        if config.seedJev { c.append("seed.jev") }
        if linkedSelection != nil { c += ["live.shared-displays", "screen.segments.v1"] }
        if overlay != nil {
            c.append("draw")
            c.append("ink.norm1000")
            c.append("ui.surface.v1")
            c.append("ui.pinned.v1")
            if config.drawingsVisible && config.captureMode == .screen && !config.isPrivate { c.append("draw.visible") }
        }
        return c
    }

    private var supportsSingleWindow: Bool {
        config.mode == .background && config.captureEnabled && config.isPrivate && config.linkedDisplays == nil
            && config.targetApp?.isEmpty == false
            && (config.capture.targetApp == nil || config.capture.targetApp == config.targetApp)
    }

    // MARK: - Lifecycle

    public func start() {
        KeyboardLayout.shared.warmUp()
        start(installTap: { $0.start() }) {
            connection.connect()
            bindOverlay()
            installCrashRelease()
        }
    }

    /// Keep the actual session callbacks testable without installing an
    /// OS event tap, connecting a socket, or requesting permissions.
    func start(installTap: (UserInputTap) -> Bool, ready: () -> Void) {
        connection.onOpen = { [weak self] in self?.opened() }
        connection.onEvent = { [weak self] in self?.handle($0) }
        connection.onMedia = { [weak self] in self?.receiveMedia($0) }
        connection.onClose = { [weak self] why in
            self?.events.disconnected(why)
            self?.close()
        }
        // Connect only after the takeover tap is installed in real drive mode.
        // Recording-only modes (--self-test, firstLook) never inject real input.
        let requiresDriveTap = config.mode == .drive && !config.recordInputOnly
        if config.inputTap || requiresDriveTap {
            let t = UserInputTap(clock: clock)
            t.tolerance = config.takeoverTolerance
            t.agentBusy = { [weak self] in self?.acceptsTakeover ?? false }
            t.onDecision = { [weak self] d, input in
                self?.handleTapDecision(d, input)
            }
            t.onEscape = { [weak self] in
                DispatchQueue.main.async { self?.escapePressed() }
            }
            if !installTap(t) {
                if requiresDriveTap {
                    events.disconnected("Drive requires Input Monitoring")
                    return
                }
                events.log("input tap unavailable; user takeover detection is off")
            }
            tap = t
        } else {
            events.log("input tap off for this session")
        }
        ready()
    }

    private func flushVoice() {
        seedAudioUntil = 0
        playbackEcho = PlaybackEcho()
        voice.flush()
    }

    func receiveMedia(_ frame: MediaFrame) {
        guard mayTalk, frame.kind == .voice, !liveBlocked, seedReply != .manual, seedReply != .playbackCanceled,
              live != nil, !skydive, speakLive, !stopped,
              overlay?.model.confirm?.voice != true else { return }
        if seedLive {
            seedAudioUntil = max(clock.now(), seedAudioUntil) + Double(frame.payload.count) / Self.seedPCMBytesPerSecond
            playbackEcho.append(frame.payload, at: BuddyModel.now)
        }
        voice.play(frame.payload)
    }

    func bindOverlay() {
        overlay?.model.onStop = { [weak self] in
            guard let self else { return }
            if let stop = self.events.stopTaskRequested { stop() }
            else { self.userStop() }
        }
        overlay?.model.onLog = { [weak self] line in self?.events.log(line) }
        overlay?.model.onConfirm = { [weak self] id, ok in
            self?.decisionAudio.removeAll()
            self?.events.confirmationAnswered(id, ok)
            if let self, let review = self.localReview, review.id == id {
                self.localReview = nil
                review.resolve(ok)
                return
            }
            self?.send(EventType.confirmReply, ConfirmReply(confirmID: id, approved: ok))
        }
        overlay?.drawing.store.hasDrawingTask = { [weak self] in self?.activeTaskID != nil }
        overlay?.drawing.store.onEvent = { [weak self] e in
            guard let self, !self.stopped else { return }
            self.send(EventType.drawEvent, e)
        }
    }

    public func close() {
        pendingMuteModifierWork?.cancel()
        pendingMuteModifierWork = nil
        exemptReleaseCapWork?.cancel()
        exemptReleaseCapWork = nil
        exemptShortcutAwaitingModifierRelease = false
        muteModifierHoldActive = false
        muteModifierSuppressedUntil = 0
        closed = true
        canDiscardAudio = false
        captureEpoch = UUID()
        tableEpoch = UUID()
        stopped = true
        invalidateTalk()
        linkedCapture?.stop()
        linkedCapture = nil
        Self.clearCurrentIf(self)
        if live != nil { flushVoice() }
        setDraining(provider: nil, explicit: false)
        lastAudioPausedProvider = nil
        pendingAudioPauses.removeAll()
        if seedLive {
            live = nil
            awaitingManualInput = false
            seedReply = .idle
        } else if skydive {
            live = nil
        }
        connection.onMedia = nil
        connection.onEvent = nil
        connection.onOpen = nil
        connection.onClose = nil
        halt(nack: nil)
        stopCaptureRetries()
        capturing = true  // no more retries
        capturer?.stop()
        // Electron apps and browsers asked for their accessibility tree go
        // back as they were: here, not on a capture restart inside the session.
        if capturer != nil { SecureFieldMask.restoreManualAccessibility() }
        tap?.stop()
        stateTimer?.invalidate()
        blankTimer?.invalidate()
        connection.close()
    }

    func opened() {
        if config.linkedDisplays != nil {
            guard let selected = linkedSelection else {
                endDisplaySharing("display_handshake")
                return
            }
            guard inventory() == selected.layout else {
                endDisplaySharing("display_changed")
                return
            }
        }
        let displays = (linkedSelection?.geometries ?? Displays.all()).map(Displays.info)
        let create = SessionCreate(displays: displays, mode: config.mode, inputBackend: executor.inputBackend, targetApp: config.targetApp,
                                   capture: config.captureMode, confirmations: config.confirmations, capabilities: capabilities)
        var data = (try? JSONValue.from(create)) ?? [:]
        if case .object(var o) = data {
            if let token = config.ownerToken {
                // Prove the token without sending it, and ask the brain to prove it too.
                let nonce = BrainLaunch.newOwnerToken()
                o["owner_nonce"] = .string(nonce)
                o["owner_proof"] = .string(BrainLaunch.ownerProof(token: token, role: .app, nonce: nonce))
                expectedBrainProof = BrainLaunch.ownerProof(token: token, role: .brain, nonce: nonce)
            }
            data = .object(o)
        }
        connection.send(Envelope(type: EventType.sessionCreate, ts: clock.now(), data: data))
        events.log("connected to brain, mode \(config.mode.rawValue)")
        // A listener that never answers session.created gets nothing either;
        // the session ends instead of waiting forever.
        DispatchQueue.main.asyncAfter(deadline: .now() + createdTimeout) { [weak self] in
            guard let self, !self.brainVerified, !self.stopped else { return }
            self.events.log("no session.created in time; closing")
            self.events.disconnected(Self.noAnswer)
            self.close()
        }
    }

    /// How long the brain has to answer session.create.
    var createdTimeout: Double = 10
    public static let noAnswer = "The brain did not answer in time, so nothing was sent to it."

    /// session.created arrived. The brain the app started must prove it holds
    /// the owner token first; anything else listening on its port gets no
    /// frame, no state and no input.
    func created(_ c: SessionCreated) -> Bool {
        if let expected = expectedBrainProof {
            guard let proof = c.owner_proof, BrainLaunch.proofsMatch(proof, expected) else {
                events.log("brain did not prove it is the one this app started; closing")
                overlay?.model.showError("Another program answered as the brain")
                events.disconnected(Self.unverifiedBrain)
                close()
                return false
            }
        }
        if config.linkedDisplays != nil {
            guard let selection = linkedSelection, expectedBrainProof != nil, c.display_segments == true,
                  inventory() == selection.layout else {
                endDisplaySharing("display_handshake")
                return false
            }
        }
        brainVerified = true
        canDiscardAudio = c.discard_audio == true
        requiresAudioEndID = c.speech_fallback_id == true
        if let selected = linkedSelection {
            startLinkedCapture(selected)
            guard linkedCapture != nil else { return false }
        } else if config.captureEnabled {
            startCapture()
        } else if config.blankFrames {
            startBlankFrames()
        }
        stateTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in self?.publishState() }
        return true
    }

    public static let unverifiedBrain = "Another program is answering on the brain's port and could not prove it is the brain StarDive started. Nothing was sent to it."

    func startLinkedCapture(_ selection: LinkedDisplays) {
        permissionFrames.reset(at: clock.now())
        let group = LinkedDisplayCapture(selection, options: configCapture(), clock: clock)
        linkedCapture = group
        group.inventory = inventory
        group.write = { [weak self, weak group] packet, done in
            guard let self, let group, self.linkedCapture === group, self.mayTalk, !self.stopped else {
                done(false)
                return
            }
            self.connection.send(media: packet, completion: done)
        }
        group.foreground = { [weak self, weak group] frame in
            guard let self, let group, self.linkedCapture === group, !self.stopped else { return }
            self.noteScreenFrame(frame)
            self.recordFrame(frame)
        }
        group.onHold = { [weak self, weak group] why, since in
            guard let self, let group, self.linkedCapture === group else { return }
            if why != nil {
                if self.inputUnfinished { self.halt(nack: .userInput) }
                self.clearLinkedHistory()
            }
            self.heldFrames(why, since: since)
        }
        group.onMatches = { [weak self, weak group] ids in
            if group?.needsScreenChoice == true { self?.events.displayMatches(ids) }
        }
        group.onTargetReady = { [weak self, weak group] in
            guard let self, let group, self.linkedCapture === group, self.waitingForDisplay != nil else { return }
            self.pump()
        }
        group.onFailure = { [weak self] code in self?.endDisplaySharing(code) }
        capturing = true
        beginLinkedCapture(group)
        capturer = group.active
    }

    func clearLinkedHistory() {
        invalidateSharedSurface()
        linkedFocusPID = nil
        lastFocus = nil
        latest = nil
        frames.removeAll()
        history = FrameHistory(staleMs: config.staleMs)
        retireElementTables()
    }

    func endDisplaySharing(_ code: String) {
        clearLinkedHistory()
        events.log("capture: " + code)
        close()
        events.sharingEnded(code)
    }

    /// A capturer for this session. A restart (Private mode retry) continues
    /// the numbering: the brain refuses a frame whose seq is not above the
    /// last one it has.
    private var captureEpoch = UUID()
    private var canDiscardAudio = false
    private var requiresAudioEndID = false
    private var pendingEscapeID: String?
    private var _surfaceEpoch = UUID()
    private var invalidThrough: UInt32?
    private var surfaceEpoch: UUID { generationLock.withLock { _surfaceEpoch } }

    private func invalidateSharedSurface(_ epoch: UUID = UUID()) {
        windowProofs.removeAll()
        lastFocus = nil
        lastFocusAfter = nil
        linkedFocusPID = nil
        reports.discardRead()
        invalidThrough = history.latest?.seq
        generationLock.withLock {
            _surfaceEpoch = epoch
            _pendingConfirmApproval = nil
        }
        if skydive { overlay?.model.clearInk() }
    }

    private var tableEpoch = UUID()
    private var linkedFocusPID: pid_t?

    func newCapturer() -> ScreenCapturer {
        let epoch = UUID()
        captureEpoch = epoch
        invalidateSharedSurface(epoch)
        let c = ScreenCapturer(options: configCapture(), clock: clock) { [weak self] f in
            DispatchQueue.main.async {
                guard let self, self.captureEpoch == epoch, let source = self.capturer else { return }
                guard !self.screensAsleep else { return }
                // Compare the actual crop to current Quartz geometry. The
                // capture worker may already be retargeting a private window.
                let topology = self.inventory()
                let screens = topology?.geometries ?? []
                guard let screen = screens.first(where: { $0.id == f.display.id }),
                      ScreenCapturer.validRegion(f.display, capturedOn: screen, active: screens),
                      self.config.isPrivate || (source.options.displayID == f.display.id && screen == f.display) else {
                    if self.config.isPrivate {
                        self.retireDisplay()
                    } else if topology == nil || topology?.members[f.display.id]?.sleeping == true {
                        // Lid close / display sleep / mid-reconfiguration: drop this
                        // late frame and let captureStopped + screensWoke recover.
                        return
                    } else {
                        self.endDisplaySharing("display_changed")
                    }
                    return
                }
                self.noteScreenFrame(f)
                self.sendFrame(f)
            }
        }
        c.willMoveCapture = { [weak self, weak c] in
            DispatchQueue.main.async {
                guard let self, let c, self.capturer === c, !c.stopped else { return }
                self.retireDisplay()
            }
        }
        c.seq = max(c.seq, lastFrameSeq)
        if skydiveSamplingActive { c.setSkydiveSampling(true) }
        return c
    }

    func startCapture() {
        permissionFrames.reset(at: clock.now())
        let c = newCapturer()
        c.onLog = { [weak self] m in DispatchQueue.main.async { self?.events.log(m) } }
        c.onHold = { [weak self] why, since in
            DispatchQueue.main.async { self?.heldFrames(why, since: since) }
        }
        c.onError = { [weak self] e in
            DispatchQueue.main.async {
                self?.events.log(e)
                if e.contains("target app exited") { self?.capturing = false }
                if e == ScreenCapturer.needsAccessibility {
                    self?.overlay?.model.showError(CompanionNotice.screenHold(SecureFieldMask.Hold.noAccess.rawValue).short)
                    self?.events.error(ErrorEvent(code: "accessibility", message: e))
                }
            }
        }
        c.onStop = { [weak self, weak c] error in
            DispatchQueue.main.async {
                guard let self, let c else { return }
                self.captureStopped(c, error: error)
            }
        }
        cancelCaptureRestart()  // this start replaces it (Private mode's own retry)
        capturer = c
        capturing = true
        Task {
            do { try await c.start() } catch {
                await MainActor.run {
                    self.captureStartFailed(c, error: error, permitted: c.options.preflight())
                }
            }
        }
        watchTargetApp()
        watchScreens()
    }

    /// `close()` ran. Unlike `stopped`, which the user's Stop and Escape set
    /// too, it never clears.
    private var closed = false

    /// Restarts since the system stopped capture, until a frame gets through;
    /// sets the next one's delay.
    var captureRestarts = 0
    var captureRestart: DispatchWorkItem?
    /// The displays sleep, screen is locked, or fast-user-switch session is inactive:
    /// capture cannot run until all three clear.
    var displayAsleep = false
    var screenLocked = false
    var sessionInactive = false
    var screensAsleep: Bool {
        get { displayAsleep || screenLocked || sessionInactive }
        set {
            if newValue {
                displayAsleep = true
            } else {
                displayAsleep = false
                screenLocked = false
                sessionInactive = false
            }
        }
    }
    static let screenLockedNotification = Notification.Name("com.apple.screenIsLocked")
    static let screenUnlockedNotification = Notification.Name("com.apple.screenIsUnlocked")
    private var wakeRestartScheduled = false
    private var screenObservers: [NSObjectProtocol] = []
    private var screenObserverCenter: NotificationCenter?
    private var screenLockObservers: [NSObjectProtocol] = []
    private var screenDistributedCenter: NotificationCenter?

    deinit {
        stopCaptureRetries()
    }

    /// One second after the first stop in a row, doubling up to 30 seconds.
    static func captureRestartDelay(after restarts: Int) -> TimeInterval {
        min(30, pow(2, Double(min(restarts, 5))))
    }

    /// The system stopped a running capture: its display went to sleep, was
    /// unplugged, or was replaced (a closed MacBook puts a stand-in display in
    /// place of a sleeping monitor). Without a restart the brain keeps the
    /// last frame for good and the model acts on a picture of the lock
    /// screen.
    func captureStopped(_ source: ScreenCapturer, error: Error? = nil) {
        guard restartsCapture(source) else { return }
        if let error, ScreenCaptureInterruption.reason(for: error) != nil {
            captureStartFailed(source, error: error, permitted: false)
            return
        }
        guard captureRestart == nil else { return }
        let errNote = error.map { nsErrorSummary($0) } ?? "none"
        if screensAsleep {
            capturing = false
            captureRestarts = max(captureRestarts, 1)
            logger.log(.capture, "capture stopped while screen unavailable error=\(errNote); waiting for wake/unlock")
            events.log("capture: waiting for the displays to wake")
            return
        }
        logger.log(.capture, level: .warning, "capture stopped by system error=\(errNote)")
        scheduleCaptureRestart(of: source, why: "capture: stopped by the system")
    }

    private func nsErrorSummary(_ error: Error) -> String {
        let ns = error as NSError
        return "\(ns.domain)(\(ns.code))"
    }

    /// A restart runs while the session is open and `source` is still its
    /// capture. The user's Stop pauses input, not capture: a restart goes
    /// ahead during it, so the user resumes onto the current screen.
    func restartsCapture(_ source: ScreenCapturer) -> Bool {
        // The source can stop locally after scheduling, for example on target exit.
        !closed && config.captureEnabled && config.linkedDisplays == nil && capturer === source && !source.stopped
    }

    func cancelCaptureRestart() {
        captureRestart?.cancel()
        captureRestart = nil
        wakeRestartScheduled = false
    }

    private func stopCaptureRetries() {
        cancelCaptureRestart()
        appObservers.forEach { NSWorkspace.shared.notificationCenter.removeObserver($0) }
        appObservers.removeAll()
        let center = screenObserverCenter ?? NSWorkspace.shared.notificationCenter
        screenObservers.forEach { center.removeObserver($0) }
        screenObservers.removeAll()
        screenObserverCenter = nil
        if let dist = screenDistributedCenter {
            screenLockObservers.forEach { dist.removeObserver($0) }
            screenLockObservers.removeAll()
            screenDistributedCenter = nil
        }
    }

    /// A frame got through: the last interruption is over, and the next one
    /// starts from the shortest wait and may report its failure again. Not
    /// while a restart waits: that frame is the stopped stream's last one,
    /// and forgetting the stop would make a failed restart give up.
    func captureRecovered() {
        guard captureRestart == nil else { return }
        captureRestarts = 0
        lastCaptureFailure = nil
    }

    /// Restart the same sharing scope once the display system has settled.
    /// Each try in a row waits longer unless `delay` says otherwise.
    /// A newer schedule replaces a waiting one.
    func scheduleCaptureRestart(of source: ScreenCapturer, after delay: TimeInterval? = nil, why: String) {
        guard restartsCapture(source) else { return }
        cancelCaptureRestart()
        let wait = delay ?? Self.captureRestartDelay(after: captureRestarts)
        captureRestarts += 1
        logger.log(.capture, "capture restart scheduled attempt=\(captureRestarts) delay_s=\(Int(wait)) reason=\(why)")
        events.log("\(why); restarting in \(Int(wait)) s")
        let work = DispatchWorkItem { [weak self, weak source] in
            guard let self else { return }
            self.captureRestart = nil
            guard let source, self.connection.isOpen, self.restartsCapture(source) else { return }
            source.stop()
            self.startCapture()
        }
        captureRestart = work
        DispatchQueue.main.asyncAfter(deadline: .now() + wait, execute: work)
    }

    /// A restart while the displays sleep, the screen is locked, or the user
    /// session is inactive fails (there is nothing to capture), and the system
    /// stops no stream when they recover. Track each gate separately and only
    /// restart once all three have cleared.
    func watchScreens(
        center: NotificationCenter = NSWorkspace.shared.notificationCenter,
        distributedCenter: NotificationCenter? = nil
    ) {
        guard screenObservers.isEmpty else { return }
        screenObserverCenter = center
        screenObservers = [
            center.addObserver(forName: NSWorkspace.screensDidSleepNotification, object: nil, queue: .main) { [weak self] _ in
                self?.displayDidSleep()
            },
            center.addObserver(forName: NSWorkspace.willSleepNotification, object: nil, queue: .main) { [weak self] _ in
                self?.displayDidSleep()
            },
            center.addObserver(forName: NSWorkspace.sessionDidResignActiveNotification, object: nil, queue: .main) { [weak self] _ in
                self?.sessionDidResignActive()
            },
            center.addObserver(forName: NSWorkspace.screensDidWakeNotification, object: nil, queue: .main) { [weak self] _ in
                self?.displayDidWake()
            },
            center.addObserver(forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { [weak self] _ in
                self?.displayDidWake()
            },
            center.addObserver(forName: NSWorkspace.sessionDidBecomeActiveNotification, object: nil, queue: .main) { [weak self] _ in
                self?.sessionDidBecomeActive()
            },
        ]
        if let dist = distributedCenter ?? (center === NSWorkspace.shared.notificationCenter ? DistributedNotificationCenter.default() : nil) {
            screenDistributedCenter = dist
            screenLockObservers = [
                dist.addObserver(forName: Self.screenLockedNotification, object: nil, queue: .main) { [weak self] _ in
                    self?.screenDidLock()
                },
                dist.addObserver(forName: Self.screenUnlockedNotification, object: nil, queue: .main) { [weak self] _ in
                    self?.screenDidUnlock()
                },
            ]
        }
    }

    private func displayDidSleep() {
        displayAsleep = true
        logger.log(.session, "system display sleep (displayAsleep=true)")
        pauseForScreenUnavailable()
    }

    private func displayDidWake() {
        displayAsleep = false
        logger.log(.session, "system display wake (displayAsleep=false screensAsleep=\(screensAsleep))")
        if !screensAsleep { screensWoke() }
    }

    private func screenDidLock() {
        screenLocked = true
        logger.log(.session, "system screen locked (screenLocked=true)")
        pauseForScreenUnavailable()
    }

    private func screenDidUnlock() {
        screenLocked = false
        logger.log(.session, "system screen unlocked (screenLocked=false screensAsleep=\(screensAsleep))")
        if !screensAsleep { screensWoke() }
    }

    private func sessionDidResignActive() {
        sessionInactive = true
        logger.log(.session, "system user session resigned active (sessionInactive=true)")
        pauseForScreenUnavailable()
    }

    private func sessionDidBecomeActive() {
        sessionInactive = false
        logger.log(.session, "system user session became active (sessionInactive=false screensAsleep=\(screensAsleep))")
        if !screensAsleep { screensWoke() }
    }

    /// Displays or the Mac entered sleep, screen lock, or inactive session:
    /// drop late frames, halt any in-flight input commands so held keys/buttons
    /// are released, and defer any pending capture restart until all gates clear.
    private func pauseForScreenUnavailable() {
        wakeRestartScheduled = false
        if captureRestart != nil {
            cancelCaptureRestart()
            capturing = false
        }
        if inFlight != nil || !queue.isEmpty || !executor.held.isEmpty {
            halt(nack: .userInput)
        }
    }

    func screensSlept() {
        displayDidSleep()
    }

    /// The displays woke (and neither screen lock nor inactive session remains):
    /// a capture the system stopped, waiting or failed, starts again after a
    /// second, not after its next wait.
    func screensWoke() {
        displayAsleep = false
        guard !screensAsleep else { return }
        guard captureRestarts > 0, captureRestart != nil || !capturing, let c = capturer else { return }
        if captureRestart != nil && wakeRestartScheduled { return }
        scheduleCaptureRestart(of: c, after: 1, why: "capture: the displays woke")
        wakeRestartScheduled = captureRestart != nil
    }

    private var lastCaptureFailure: String?

    /// The socket can be healthy even when capture never produced a frame.
    /// Keep system error text and private app names out of the overlay.
    func captureStartFailed(_ source: ScreenCapturer, error: Error, permitted: Bool) {
        guard capturer === source, !source.stopped else { return }
        capturing = false
        let cause = error as NSError
        let message: String
        let interruption = ScreenCaptureInterruption.reason(for: error) ?? (permitted ? nil : .permission)
        if let interruption {
            // Opening System Settings itself can trigger a private-app retry.
            // Wait for an explicit reconnect, even if preflight still says yes.
            stopCaptureRetries()
            captureRestarts = 0
            captureEpoch = UUID()
            source.stop()
            lastScreenFrameAt = nil
            clearLinkedHistory()
            message = interruption.message
        } else if cause.domain == "StarDive", cause.code == 2 {
            message = source.options.targetApp == nil ? "Choose an app to share" : "Show the shared app's window"
        } else {
            message = "Screen capture failed. Try reconnecting."
        }
        logger.log(.capture, level: .error,
                   "capture start failed domain=\(cause.domain) code=\(cause.code) permitted=\(permitted) restarts=\(captureRestarts) interruption=\(interruption?.sharingCode ?? "none")")
        events.log("capture failed: \(cause.domain) (\(cause.code))")
        if captureRestarts > 0, permitted, !closed {
            // Restarting after a system stop: the display may sleep or not be
            // back yet. Try again instead of reporting what the user cannot
            // fix, and report only after about a minute of tries.
            if screensAsleep {
                events.log("capture: waiting for the displays to wake")
                return
            }
            scheduleCaptureRestart(of: source, why: "capture: restart failed")
            guard captureRestarts > 6 else { return }
        }
        // Launching any app can trigger a retry in Private mode.
        guard lastCaptureFailure != message else { return }
        lastCaptureFailure = message
        overlay?.model.showError(message)
        events.error(ErrorEvent(code: "capture_start", message: message))
        if let interruption { events.captureInterrupted(interruption) }
    }

    /// False when target-app capture refused (app not on screen yet) or the
    /// bound process exited.
    var capturing = false
    var appObservers: [NSObjectProtocol] = []

    /// Private mode: when the target app launches (or relaunches) after the
    /// session started, or the user switches Space, try capture again. Each
    /// start() binds to the new process instance (pid + start time) from scratch.
    func watchTargetApp() {
        guard config.isPrivate, appObservers.isEmpty else { return }
        let ws = NSWorkspace.shared.notificationCenter
        let retry: (Notification) -> Void = { [weak self] _ in
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                guard let self, !self.appObservers.isEmpty, self.connection.isOpen, !self.capturing else { return }
                self.capturer?.stop()
                self.events.log("capture: retrying target app")
                self.startCapture()
            }
        }
        appObservers = [
            ws.addObserver(forName: NSWorkspace.didLaunchApplicationNotification, object: nil, queue: .main, using: retry),
            ws.addObserver(forName: NSWorkspace.activeSpaceDidChangeNotification, object: nil, queue: .main, using: retry),
        ]
    }

    private var recordingDisplay: UInt32?

    /// A manual recorder and this session must make a single pointer-screen
    /// choice, including when the recorder starts before the first frame.
    public func pinDisplayForRecording() -> UInt32? {
        guard config.captureEnabled, config.captureMode == .screen, config.linkedDisplays == nil else { return nil }
        recordingDisplay = configCapture().displayID
        return recordingDisplay
    }

    func configCapture(pointerDisplay: () -> UInt32? = { Displays.containing(Displays.pointer)?.id }) -> CaptureOptions {
        var o = config.capture
        if o.targetApp == nil { o.targetApp = config.targetApp }
        o.mode = config.captureMode
        if o.mode == .screen {
            // “Pointer screen at start” selects once. A restart must wait for
            // that display if missing, even if the pointer moved during sleep.
            o.displayID = config.sharedDisplayID ?? capturer?.options.displayID ?? recordingDisplay ?? pointerDisplay() ?? o.displayID
        }
        return o
    }

    // MARK: - Outgoing

    func send<T: Encodable>(_ type: String, _ payload: T, id: String = Envelope.newID()) {
        guard mayTalk, let data = try? JSONValue.from(payload) else { return }
        connection.send(Envelope(type: type, id: id, session: sessionID, ts: clock.now(), data: data))
    }

    /// Keep the upstream in-place stream retarget. Retire the audio, commands,
    /// projections and AX reads bound to the old display before the next frame.
    func retireDisplay() {
        events.willMoveCapture()
        userStop()
        frames.removeAll()
        latest = nil
        retireElementTables()
        overlay?.model.showError("窗口已跨屏，请在新画面就绪后重试")
    }

    private func retireElementTables() {
        directoryOptions.removeAll()
        visibleControls = nil
        controlToken = nil
        windowProofs.removeAll()
        tableEpoch = UUID()
        tables.removeAll()
        lastTable = nil
        pendingElements = nil
    }

    private func resumeManualInput() {
        resumeInput()
        awaitingManualInput = seedLive && (seedReply == .takingOver || seedReply == .interrupted)
    }

    public func resumeInput() {
        if stopped { permissionFrames.reset(at: clock.now()) }
        let resuming = stopped
        stopped = false
        generationLock.withLock {
            _emergencyStopPending = false
            _pendingTakeoverTokens.removeAll()
        }
        if resuming, let group = linkedCapture {
            group.reset()
            group.paused = false
        }
        if resuming, config.isPrivate, lastTable == nil, let latest, let frame = history.latest {
            refreshElements(seq: frame.seq, mapping: latest)
        }
        tap?.resetKillSwitch()
    }

    // The headless client's --text is one request sent after a short warm-up window.
    private var initialRequest: (() -> Void)?

    package func afterInitialContext(live: Bool, submit: @escaping () -> Void) {
        _ = live
        guard !stopped, !takeoverPending else { return }
        initialRequest = submit
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in self?.submitInitialRequest() }
    }

    func submitInitialRequest() {
        guard let submit = initialRequest else { return }
        initialRequest = nil
        guard !stopped, !takeoverPending else { return }
        submit()
    }

    /// `replay: true` (History's replay) asks the brain to start it as a
    /// model task: the title may be model text, so it is never remembered.
    @discardableResult
    public func sendText(_ text: String, replay: Bool = false,
                         liveProvider: String? = nil) -> Bool {
        let request = InputTextAppend(text: text, replay: replay ? true : nil, liveProvider: replay ? nil : liveProvider)
        resumeManualInput()
        send(EventType.inputTextAppend, request)
        if skydiveSamplingActive { capturer?.noteSkydiveBoundary() }
        return true
    }

    public func sendAudio(_ chunk: Data, seq: UInt32) {
        guard mayTalk else { return }
        talk.keep(chunk)
        connection.send(media: MediaFrame(kind: .pcm16, ts: clock.now(), seq: seq, payload: chunk))
    }

    /// Only the acknowledged live microphone takes this path. Use the capture
    /// clock, not the time a queued main-thread callback happens to run.
    @MainActor public func sendLiveMicrophone(_ chunk: Data, seq: UInt32, capturedAt: Double) {
        let audio = seedLive ? playbackEcho.subtract(from: chunk, capturedAt: capturedAt) : chunk
        if let card = overlay?.model.confirm, card.voice, canHearDecision,
           capturedAt >= card.start + BuddyModel.approveSettle,
           capturedAt < card.start + 60, !chunk.isEmpty, chunk.count.isMultiple(of: 2),
           audio.withUnsafeBytes({ AudioLevel.level(Array($0.bindMemory(to: Int16.self))) }) > 0 {
            decisionAudio.insert(seq)
        }
        sendAudio(audio, seq: seq)
    }

    /// This push to talk's audio, kept on this Mac only for the on-device
    /// fallback; replaced by the next push to talk. The microphone's thread
    /// appends while the main thread starts, ends and takes it: one lock.
    final class TalkAudio: @unchecked Sendable {
        private let lock = NSLock()
        private var pcm = Data()
        private var keeping = false
        private var endID: String?

        func begin(keeping on: Bool) {
            lock.withLock {
                pcm = Data()
                keeping = on
                endID = nil
            }
        }

        func end(id: String) {
            lock.withLock {
                if keeping { endID = id }
                keeping = false
            }
        }
        func keep(_ chunk: Data) {
            lock.withLock {
                if keeping, pcm.count + chunk.count <= SpeechFallback.maxBytes { pcm.append(chunk) }
            }
        }
        /// Only the matching release can consume this recording. Older brains omit the ID.
        func take(id: String?, required: Bool) -> Data? {
            lock.withLock {
                guard let endID, id == endID || (!required && id == nil) else { return nil }
                self.endID = nil
                defer { pcm = Data() }
                return pcm
            }
        }
        var copy: Data { lock.withLock { pcm } }
    }

    let talk = TalkAudio()
    /// The kept recording (tests).
    var talkPCM: Data { talk.copy }
    var saidOnDeviceNotice = false

    /// The brain could not transcribe this recording (`speech_fallback`):
    /// Apple's on-device speech tries the copy kept on this Mac. The text goes
    /// to the brain like a typed request; when nothing on this Mac can
    /// transcribe it, the brain's message (which says what to set up) shows.
    func transcribeOnDevice(_ pcm: Data, after e: ErrorEvent, token: UUID? = nil) async {
        let token = token ?? speechGeneration
        guard speechGeneration == token else { return }
        let recognizer = config.onDeviceSpeech
        let locale = config.speechLocale
        let choice = await SpeechFallback.choose(brainAsked: e.speech_fallback == true, recognizer: recognizer,
                                                 locale: locale, hasAudio: !pcm.isEmpty)
        guard speechGeneration == token else { return }
        var text: String?
        if choice == .appleOnDevice, let recognizer {
            text = try? await recognizer.transcribe(pcm, locale: locale)
        }
        let heard = text?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        await MainActor.run { self.finishOnDevice(heard, after: e, token: token) }
    }

    func finishOnDevice(_ text: String, after e: ErrorEvent, token: UUID) {
        guard speechGeneration == token, !closed, !stopped else { return }
        guard !text.isEmpty else {
            overlay?.model.showError(CompanionNotice.error(code: e.code, message: e.message).short)
            events.error(e)
            return
        }
        events.log("push to talk: transcribed with Apple's on-device speech (\(e.message))")
        if !saidOnDeviceNotice {
            saidOnDeviceNotice = true
            overlay?.model.say(SpeechFallback.notice)
        }
        resumeInput()
        send(EventType.inputTextAppend, InputTextAppend(text: text, spoken: true))
    }

    /// Push to talk pressed (not Live, which streams continuously).
    public func beginTalk() {
        speechGeneration = UUID()
        talk.begin(keeping: config.onDeviceSpeech != nil)
    }

    private func invalidateTalk() {
        speechGeneration = UUID()
        talk.begin(keeping: false)
    }

    /// Cancel just this recording if an approval intervenes. Older brains
    /// cannot discard an utterance separately, so use their safe stop path.
    public func discardAudio() {
        invalidateTalk()
        if canDiscardAudio {
            send(EventType.inputAudioEnd, ["discard": true])
        } else {
            userStop()
        }
    }

    /// Discard in-flight live microphone audio (e.g. before sleep, double-Esc,
    /// or idle silence pause) without cancelling any running task.
    public func discardLiveAudio() {
        invalidateTalk()
        flushVoice()
        if canDiscardAudio {
            send(EventType.inputAudioEnd, ["discard": true])
        }
    }

    /// Push to talk released. Carries the pointer at that moment, so a spoken
    /// "click" (an instant command) lands where the user points. Typed text
    /// carries none: the pointer is then on the popover, not on the app.
    @discardableResult
    public func endAudio() -> Bool {
        let id = Envelope.newID()
        talk.end(id: id)
        struct End: Encodable {
            let pointer: ClientState.Point?
        }
        let p = Displays.pointer
        let pointer = ClientState.Point(x: p.x.rounded(), y: p.y.rounded())
        send(EventType.inputAudioEnd, End(pointer: pointer), id: id)
        if skydiveSamplingActive { capturer?.noteSkydiveBoundary() }
        return true
    }

    public func taskAction(_ type: String, id: String) { send(type, ["task_id": id]) }

    /// Planner context from the local memory ("" clears it unless `enabled == true`).
    /// Pass `clear: true` to explicitly wipe session and managed fast-brain memory.
    public func setMemory(_ text: String, enabled: Bool? = nil, clear: Bool? = nil) {
        var payload: [String: JSONValue] = ["text": .string(text.prefixScalars(WireLimits.memoryChars))]
        if let enabled { payload["enabled"] = .bool(enabled) }
        if let clear { payload["clear"] = .bool(clear) }
        send(EventType.memorySet, payload)  // the brain refuses longer
    }

    /// Ask the brain to type `text` into the focused field. It runs as a
    /// `type` command through the safety gate in the session's mode, and
    /// comes back down as a normal command. False when there is nothing to type.
    @discardableResult
    public func insertAnswer(_ text: String) -> Bool {
        guard let t = AnswerText.forInsert(text) else { return false }
        resumeManualInput()
        insertPending = true
        send(EventType.answerInsert, ["text": t])
        return true
    }

    /// Forward a structured user action or timer callback from a declarative micro-surface.
    public func sendUIAction(_ action: UIAction) {
        resumeManualInput()
        send(EventType.uiAction, action)
    }

    /// Set while an Insert waits for its `type` line (the brain refuses an
    /// Insert while anything else runs, so the next `type` is the Insert's).
    var insertPending = false

    /// Tests replace this; the app asks macOS which app is frontmost.
    var targetFrontmostCheck: (() -> Bool)?

    func targetFrontmost() -> Bool {
        if let check = targetFrontmostCheck { return check() }
        guard let t = config.targetApp, let pid = Apps.find(t)?.processIdentifier, pid > 0 else { return false }
        return Apps.frontmost?.processIdentifier == pid
    }

    /// Private mode: Insert types only into the shared app. Background mode
    /// already types into that app's process alone; Drive types into the
    /// frontmost app, so there the shared app must be frontmost. Nil = allowed.
    static func insertRefusal(mode: InputMode, targetApp: String?, targetFrontmost: Bool) -> String? {
        guard let app = targetApp, !app.isEmpty, mode == .drive, !targetFrontmost else { return nil }
        return "off_target_app: Private mode inserts only into \(app); switch to it and try again"
    }

    public var canRecordSkydive: Bool {
        !closed && brainVerified && expectedBrainProof != nil && config.ownerToken?.isEmpty == false
            && BrainLaunch.localEndpoint(config.brainURL.absoluteString) != nil
    }

    /// Start Live. Send audio to the brain with `sendAudio`; no `endAudio` needed.
    public func startLive(provider: String? = nil, recordReplay: Bool = false) {
        if recordReplay {
            guard provider == LiveProviders.qwenDirect, canRecordSkydive else { return }
        }
        // Switching to continuous audio retires a delayed push-to-talk retry.
        // Keep drainingLiveProvider intact until live.state(on: true) lands so
        // in-flight commands never lose LocalAXGuard / after_click / sampling
        // semantics during the resume RTT window.
        invalidateTalk()
        resumeInput()
        lastAudioPausedProvider = nil
        if mayTalk, LiveProviders.isDoubao(provider) || LiveProviders.isSeedStream(provider) || LiveProviders.isSkydive(provider) {
            requestedLiveProvider = provider
        }
        let speak = !LiveProviders.isSkydive(provider) && (LiveProviders.isDoubao(provider) ? speaksDoubaoReplies : speakLive)
        send(EventType.liveStart, LiveStart(provider: provider, speak: speak, record_replay: recordReplay ? true : nil))
    }

    private func endSeedReply() {
        guard seedLive else { return }
        if !hostedVoice { halt(nack: nil) }
        awaitingManualInput = false
        seedReply = .idle
    }

    public func stopLive(keepTask: Bool = false) {
        if keepTask {
            decisionAudio.removeAll()
            let provider = requestedLiveProvider ?? live?.provider
            let taskActive = hasActiveLiveWork
            let wasSpokenLive = LiveProviders.isDoubao(live?.provider) || seedLive || skydive
            if let provider {
                setDraining(provider: taskActive ? provider : nil, explicit: false)
                lastAudioPausedProvider = provider
                pendingAudioPauses.append(provider)
                requestedLiveProvider = nil
            }
            if wasSpokenLive { stopSpeaking() }
            // Clear live for every provider (including generic Gemini/OpenAI)
            // because pendingAudioPauses consumes the incoming live.state(on: false).
            live = nil
            if !taskActive, LiveProviders.isSeedStream(provider) {
                awaitingManualInput = false
                seedReply = .idle
            }
            send(EventType.liveStop, LiveStop(keepTask: true))
            flushVoice()
            syncSkydiveSampling()
            return
        }
        let wasSkydive = skydive || LiveProviders.isSkydive(requestedLiveProvider)
        let stopProvider = requestedLiveProvider ?? live?.provider ?? drainingLiveProvider
        let wasSpokenLive = LiveProviders.isDoubao(effectiveLiveProvider) || seedLive || skydive
        if !pendingAudioPauses.isEmpty {
            // Migrate unacknowledged audio-pause acks so late `on: false` frames
            // cannot kill a subsequent `startLive`.
            pendingLiveStops.append(contentsOf: pendingAudioPauses)
            pendingAudioPauses.removeAll()
        }
        if wasSkydive { halt(nack: nil) }
        endSeedReply()
        decisionAudio.removeAll()
        // An in-flight command can still arrive after halt() cleared the queue.
        // Keep it blocked until this run's off acknowledgement.
        if let provider = stopProvider {
            pendingLiveStops.append(provider)
            requestedLiveProvider = nil
        }
        if wasSpokenLive { stopSpeaking() }
        live = nil
        setDraining(provider: nil, explicit: false)
        lastAudioPausedProvider = nil
        send(EventType.liveStop, LiveStop())
        flushVoice()
        syncSkydiveSampling()
    }

    private var userDirectoryTask = false
    var directoryHint: String?
    private var screenDirectory: ScreenDirectory? {
        // Invalidate a queued gesture or focus wait as soon as its proof is retired.
        didSet { if oldValue !== screenDirectory { oldValue?.backend.cancel() } }
    }
    private var supportsScreenDirectory: Bool {
        guard config.captureEnabled, config.linkedDisplays == nil else { return false }
        switch config.captureMode {
        case .screen:
            return config.targetApp == nil && config.capture.targetApp == nil
        case .app:
            return config.targetApp?.isEmpty == false &&
                (config.capture.targetApp == nil || config.capture.targetApp == config.targetApp)
        }
    }

    private var directoryOptions = [DirectoryOption]()

    private func directoryAnswer(_ q: AXQuery) {
        let ticket = generation, surface = surfaceEpoch
        func reply(_ status: String, _ match: ScreenDirectory? = nil) {
            var result = AXResult(queryID: q.query_id, app: nil,
                                  elements: status == "ready" ? match.map { [$0.wireRow] } ?? [] : [],
                                  frame: latest.map { [$0.shotW, $0.shotH] })
            if ["missing", "ambiguous"].contains(status), !directoryOptions.isEmpty {
                result.directory_options = directoryOptions.map(\.id)
            }
            result.directory_status = status
            result.directory_token = match?.token
            send(EventType.axResult, result)
        }
        guard supportsScreenDirectory, q.app == nil, !stopped, !seedActions,
              let task = activeTaskID, let seq = q.directory_frame, let mapping = frames[seq],
              mapping == latest, framesHeld == nil, invalidThrough.map({seq > $0}) ?? true else {
            reply("stale")
            return
        }
        let bound = config.isPrivate ? boundSnapshot : nil
        guard !config.isPrivate || bound != nil else { reply("stale"); return }
        let valid: () -> Bool = { [weak self] in
            guard let self else { return false }
            return self.generation == ticket && self.surfaceEpoch == surface &&
                (bound == nil || self.boundSnapshot == bound)
        }
        let selected = directoryOptions.first {
            $0.id == q.directory_choice && $0.task == task && ProcessInfo.processInfo.systemUptime - $0.created <= 45
        }
        directoryOptions.removeAll()
        if q.directory_choice != nil && (selected == nil || q.directory_token != nil) { reply("stale"); return }
        let search = q.directory_names.map { DirectorySearch($0, task: task, selected: selected) }
        let prior = screenDirectory
        let backend = executor
        let readback = q.directory_token != nil
        let allowLocal = userDirectoryTask
        axWork.async { [weak self] in
            var hint: String?
            let found: (ScreenDirectory?, String)
            if let token = q.directory_token, let prior, token == prior.token, prior.mapping == mapping,
               q.directory_names == nil, q.directory_gesture == nil, q.directory_side == nil, q.directory_app == nil {
                found = (prior, prior.readback())
            } else if !readback, let names = search, let gesture = q.directory_gesture {
                found = ScreenDirectory.find(names, gesture: gesture, mapping: mapping, backend: backend,
                                             bound: bound, allowLocal: allowLocal, hint: { hint = $0 },
                                             side: q.directory_side, appName: q.directory_app, valid: valid)
            } else { found = (nil, "stale") }
            let localHint = hint
            DispatchQueue.main.async {
                guard let self, valid(), !self.stopped, self.activeTaskID == task,
                      self.framesHeld == nil, self.latest == mapping else { reply("stale"); return }
                if !readback {
                    self.screenDirectory = found.0
                    self.directoryOptions = search?.offered ?? []
                    self.directoryHint = localHint
                }
                reply(found.1, found.0)
            }
        }
    }

    private var visibleControls: VisibleControls?
    private var controlToken: String?

    private func queryControls(_ q: AXQuery, seq: UInt32) {
        func reply(_ rows: VisibleControls? = nil) {
            var answer = AXResult(queryID: q.query_id, app: nil, elements: rows?.entries.map(\.info) ?? [],
                                  frame: latest.map { [$0.shotW, $0.shotH] })
            answer.controls_table = rows?.token
            send(EventType.axResult, answer)
        }
        controlToken = nil
        let bound = config.isPrivate ? boundSnapshot : nil
        guard supportsScreenDirectory, !config.isPrivate || bound != nil,
              userDirectoryTask, !stopped, !seedActions, !takeoverPending,
              q.app == nil, q.directory_frame == nil, let task = activeTaskID,
              let mapping = frames[seq], mapping == latest, framesHeld == nil,
              invalidThrough.map({ seq > $0 }) ?? true else { reply(); return }
        let ticket = generation, surface = surfaceEpoch, target = config.targetApp
        let previous = visibleControls
        axWork.async { [weak self] in
            let app = AXSearch.app(target: target, bound: bound)
            let result = VisibleControls.read(app, mapping: mapping, previous: previous)
            DispatchQueue.main.async {
                guard let self, self.activeTaskID == task, self.generation == ticket, self.surfaceEpoch == surface,
                      self.latest == mapping, !self.stopped, self.framesHeld == nil,
                      bound == nil || self.capturer?.bound == bound else { reply(); return }
                self.visibleControls = result
                self.controlToken = result?.token
                reply(result)
            }
        }
    }

    func answerAX(_ q: AXQuery) {
        if q.directory_side != nil || q.directory_app != nil || q.directory_frame != nil || q.directory_names != nil || q.directory_token != nil || q.directory_gesture != nil {
            directoryAnswer(q)
            return
        }
        if let seq = q.controls_frame { queryControls(q, seq: seq); return }
        // A session with a target app answers about that target only (in
        // Private mode, the process the capture is bound to); the query's own
        // `app` is ignored.
        let target = config.targetApp ?? q.app
        let bound = config.isPrivate ? capturer?.bound : nil
        let mapping = latest
        let ticket = surfaceEpoch
        if linkedSelection != nil && (mapping == nil || framesHeld != nil || stopped) {
            send(EventType.axResult, AXResult(queryID: q.query_id, app: nil, elements: [], windows: [], frame: nil))
            return
        }
        let t0 = Date()
        axWork.async { [weak self] in
            let app = AXSearch.app(target: target, bound: bound)
            let (name, els) = AXSearch.elements(of: app, mapping: mapping)
            let wins = AXSearch.windowRects(of: app, mapping: mapping)
            DispatchQueue.main.async {
                guard let self else { return }
                if self.linkedSelection != nil && (self.surfaceEpoch != ticket || self.stopped || self.framesHeld != nil) {
                    self.send(EventType.axResult, AXResult(queryID: q.query_id, app: nil, elements: [], windows: [], frame: nil))
                    return
                }
                self.send(EventType.axResult, AXResult(queryID: q.query_id, app: name, elements: els, windows: wins,
                                                          frame: mapping.map { [$0.shotW, $0.shotH] }))
                self.events.axQuery(q, els.count, Date().timeIntervalSince(t0) * 1000)
            }
        }
    }

    var blankTimer: Timer?

    /// Gray frames shaped like the main display (no pixels from the screen).
    /// With no active display (screen locked and asleep, or a headless
    /// machine) they take a fixed 1440 x 900 point shape instead.
    func startBlankFrames() {
        let display = Displays.all().first
            ?? DisplayGeometry(id: CGMainDisplayID(), x: 0, y: 0, widthPt: 1440, heightPt: 900, scale: 2)
        let map = Displays.mapping(for: display)
        guard let jpeg = Self.grayJPEG(width: map.shotW, height: map.shotH) else { return }
        var seq: UInt32 = 0
        let tick = { [weak self] in
            guard let self, !self.stopped else { return }
            seq &+= 1
            self.sendFrame(CapturedFrame(jpeg: jpeg, seq: seq, ts: self.clock.now(), width: map.shotW, height: map.shotH,
                                         display: display))
        }
        tick()
        blankTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { _ in tick() }
    }

    static func grayJPEG(width: Int, height: Int) -> Data? {
        guard width > 0, height > 0,
              let ctx = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
                                  space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { return nil }
        ctx.setFillColor(CGColor(gray: 0.85, alpha: 1))
        ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
        guard let img = ctx.makeImage() else { return nil }
        return NSBitmapImageRep(cgImage: img).representation(using: .jpeg, properties: [.compressionFactor: 0.7])
    }

    func sendFrame(_ f: CapturedFrame) {
        guard connection.isOpen, mayTalk, config.linkedDisplays == nil else { return }
        // A frame goes out: whatever held frames before (even a capture that
        // was restarted while holding) is over.
        if framesHeld != nil { heldFrames(nil, since: 0) }
        guard connection.send(media: MediaFrame(kind: .jpeg, ts: f.ts, seq: f.seq, payload: f.jpeg)) else { return }
        send(EventType.mediaFrameMeta, f.meta)
        recordFrame(f)
    }

    func recordFrame(_ f: CapturedFrame) {
        captureRecovered()
        lastFrameSeq = max(lastFrameSeq, f.seq)
        // Only invalidate when the shared display or crop geometry actually changes;
        // a high-res inspect snapshot and a cruise frame share the same display surface.
        if let current = latest, current.display != f.mapping.display {
            invalidateSharedSurface()
        }
        history.record(seq: f.seq, ts: f.ts, changedRect: f.changedRect, grid: f.lumaGrid,
                       captured: f.captured, display: f.display)
        frames[f.seq] = f.mapping
        if frames.count > 64, let oldest = frames.keys.min() { frames[oldest] = nil }
        latest = f.mapping
        events.frame(f)
        refreshElements(seq: f.seq, mapping: f.mapping)
    }

    // MARK: element tables (ax.elements)

    // Direct Seed commands use pixels. A delegated planner still needs numbered
    // controls, and the safety gate can check pixel hits in both acting modes.
    private var activeTaskID: String? {
        didSet {
            guard activeTaskID != oldValue else { return }
            controlToken = nil
            // Queue this with opens. A completed or stopped task cannot choose
            // a browser for a later direct command or for a resumed task.
            let opens = activeTaskID == nil ? nil : Executor.TaskOpens()
            work.async { [executor] in executor.taskOpens = opens }
        }
    }
    private var skipsElementTables: Bool { false }

    var tables = ElementTableStore<AXNode>()
    var lastTable: (id: String, entries: [ElementEntry<AXNode>], size: [Int], truncated: Bool)?
    var readingElements = false
    // Retain recent frame bindings only to distinguish a newer frame from
    // a changed destination. A superseded frame can never authorize a key.
    var windowProofs: [UInt32: SingleWindow] = [:]
    var windowPermission: () -> Bool = { AXPermission.trusted && CGEventPoster.canPost }
    var pendingElements: (seq: UInt32, mapping: Mapping)?
    public private(set) var elementReads: [Double] = []  // ms per table read, for logs and benches

    /// After each frame, read the target app's element table for it and send
    /// it when it changed (else a short `unchanged` note, so the brain knows
    /// the table it has still holds for this frame). Only with a target app:
    /// the table holds that app's elements and nothing else (in Private mode,
    /// of the process instance the capture is bound to). One read at a time;
    /// the newest frame waiting goes next.
    func refreshElements(seq: UInt32, mapping: Mapping) {
        guard config.targetApp != nil, !stopped, !skipsElementTables else { return }
        let bound = capturer?.bound
        if config.isPrivate && bound == nil { return }
        if readingElements {
            pendingElements = (seq, mapping)
            return
        }
        readingElements = true
        let epoch = tableEpoch
        let inputEpoch = generation
        let surface = surfaceEpoch
        let target = config.targetApp
        let single = supportsSingleWindow
        axWork.async { [weak self] in
            let t0 = Date()
            let app = AXSearch.app(target: target, bound: bound)
            let (entries, truncated) = ElementReader.table(of: app, mapping: mapping)
            let window = single && !truncated && !entries.isEmpty
                ? bound.flatMap { SingleWindow.read($0, display: mapping.display) } : nil
            let ms = Date().timeIntervalSince(t0) * 1000
            DispatchQueue.main.async {
                guard let self else { return }
                self.readingElements = false
                self.elementReads.append(ms)
                if self.elementReads.count > 200 { self.elementReads.removeFirst(100) }
                if epoch == self.tableEpoch && !self.stopped {
                    if single, self.generation == inputEpoch, self.surfaceEpoch == surface {
                        if let window {
                            self.windowProofs[seq] = window
                            if self.windowProofs.count > 4, let first = self.windowProofs.keys.min() {
                                self.windowProofs[first] = nil
                            }
                        } else { self.windowProofs.removeAll() }
                    }
                    self.publishTable(seq: seq, mapping: mapping, entries: entries, truncated: truncated)
                }
                if let next = self.pendingElements {
                    self.pendingElements = nil
                    self.refreshElements(seq: next.seq, mapping: next.mapping)
                }
            }
        }
    }

    func publishTable(seq: UInt32, mapping: Mapping, entries: [ElementEntry<AXNode>], truncated: Bool) {
        guard connection.isOpen else { return }
        let size = [mapping.shotW, mapping.shotH]
        // Adding or removing a row beyond the limit can change only the truncation flag.
        if let last = lastTable, last.size == size, last.truncated == truncated,
           ElementOrdering.sameTable(last.entries, entries) {
            send(EventType.axElements, AXElements(table: last.id, frameSeq: seq, frame: size, elements: nil, unchanged: true))
            return
        }
        let id = tables.add(entries)
        lastTable = (id, entries, size, truncated)
        guard mayTalk else { return }
        let table = AXElements(table: id, frameSeq: seq, frame: size, elements: entries.map(\.info),
                               truncated: truncated ? true : nil)
        connection.send(elements: table, session: sessionID, ts: clock.now())
    }

    /// The label the overlay shows for the brain's `label`. "Listening" is
    /// the brain's resting label: it sends it between tasks whether or not
    /// anything is heard. It shows only while this client's microphone is
    /// capturing, and as idle otherwise (public #1242). A client that
    /// streams no microphone never shows it (public #1182).
    static func shownLabel(_ label: String, microphoneOpen: Bool) -> String {
        !microphoneOpen && label == AgentLabel.listening.rawValue ? AgentLabel.idle.rawValue : label
    }

    /// This client's microphone is capturing now: the app's answer
    /// (`microphoneOpen`) when it gives one, else whether Live is on.
    var microphoneCapturing: Bool {
        config.sendsMicrophone && (microphoneOpen?() ?? (live != nil))
    }

    /// The frontmost app name the brain may see (it goes into the planner's
    /// context): in Private mode only the target's own name, never another
    /// app's; on the whole screen, whichever app is in front.
    static func reportedFrontmost(name: String?, pid: pid_t?, hasTarget: Bool, targetPID: pid_t?) -> String? {
        guard hasTarget else { return name }
        guard let pid, pid > 0, let targetPID, pid == targetPID else { return nil }
        return name
    }

    /// The front app's bundle id for client.state, only while a key line
    /// would go to that same app (`keysPID`: `Executor.targetPID(at: nil)`).
    /// In Background mode keys go to the app last acted on, which need not be
    /// in front: a Return for a chat window behind must not borrow the
    /// exemption of the editor in front. Unknown or over 255 characters: nil.
    static func reportedBundle(_ bundle: String?, frontPID: pid_t?, keysPID: pid_t?) -> String? {
        guard let bundle, bundle.count <= 255, let frontPID, frontPID > 0, let keysPID, frontPID == keysPID else { return nil }
        return bundle
    }

    /// Frames held for a while (SecureFieldMask): the brain pauses until they
    /// flow again, and the user sees why.
    var framesHeld: (why: SecureFieldMask.Hold, since: Double)? {
        didSet { if framesHeld != nil { invalidateSharedSurface() } }
    }
    /// The last frame seq sent this session, across capture restarts.
    var lastFrameSeq: UInt32 = 0

    /// When ScreenCaptureKit last delivered a real frame (never the gray
    /// self-test frames). Proof that Screen Recording works even when
    /// `CGPreflightScreenCaptureAccess()` says it does not.
    public private(set) var lastScreenFrameAt: Date?

    private var permissionFrames = PermissionFrameEvidence()

    private func noteScreenFrame(_ frame: CapturedFrame) {
        let received = Date()
        noteScreenFrame(at: received)
        permissionFrames.record(seq: frame.seq, captured: frame.captured ?? frame.ts, received: received)
    }

    /// Only for the permission UI. Task readiness keeps its existing checks.
    public var screenFrameForPermissionUI: Date? {
        permissionFrames.recent(now: clock.now(), date: Date(), connected: connection.isOpen && brainVerified,
                                capturing: config.captureEnabled && capturing && capturer?.stopped == false,
                                stopped: stopped, held: framesHeld != nil, bound: !config.isPrivate || capturer?.bound != nil,
                                frame: history.latest, seq: lastFrameSeq, display: latest?.display.id,
                                foreground: config.linkedDisplays?.foreground,
                                linkedReady: linkedCapture.map { !$0.paused && !$0.stream.stopped } ?? false)
    }

    /// Called on the main queue for every captured screen frame.
    public func noteScreenFrame(at date: Date = Date()) {
        lastScreenFrameAt = date
    }

    func heldFrames(_ why: SecureFieldMask.Hold?, since: Double) {
        if why != nil { permissionFrames.reset(at: clock.now()) }
        framesHeld = why.map { ($0, since) }
        if let why {
            events.log("frames held for \(Int(clock.now() - since)) s: \(why.rawValue)")
            overlay?.model.showError(CompanionNotice.screenHold(why.rawValue).short)
        } else {
            events.log("frames flow again")
        }
        reports.last = nil  // report the change now
        publishState(force: true)
    }

    func publishState(force: Bool = false) {
        guard mayTalk else { return }
        if let capture = linkedCapture, !capture.checkLayout() { return }
        let front = Apps.frontmost
        let p = Displays.pointer
        guard !busy || force else { return }
        let targetPID = config.targetApp.flatMap { t in capturer?.bound?.pid ?? ScreenCapturer.targetProcess(t)?.processIdentifier }
        let frontName = Self.reportedFrontmost(name: front?.localizedName, pid: front?.processIdentifier,
                                               hasTarget: config.isPrivate, targetPID: targetPID)
        // What Space or Return would press, for the brain's safety gate: read
        // only from the app AX may read (the target, else the frontmost app),
        // off the main thread so an app that hangs cannot stall the client;
        // the next report carries it.
        // Each read carries the last command that had run when it started
        // (`after_cmd`): the brain discards a read that a later focus-moving
        // command may have made stale, however late the read arrives.
        let trusted = AXPermission.trusted
        let mayRefresh = trusted && !stopped && framesHeld == nil
        if trusted, !readingFocus, linkedSelection == nil || mayRefresh {
            readingFocus = true
            let app = AXSearch.app(target: config.targetApp, bound: capturer?.bound)
            let after = reports.command
            let began = clock.now()
            let identity = reports.needsIdentity(at: began) && mayRefresh
                ? app.flatMap { ProcessIdentity.of($0.processIdentifier) } : nil
            let ticket = generation
            let surface = surfaceEpoch
            let session = sessionID
            DispatchQueue.global(qos: .utility).async { [weak self] in
                let scoped = self?.executor.acceptsLinkedKey(app?.processIdentifier) == true
                let f = scoped ? AXSearch.focus(of: app) : nil
                DispatchQueue.main.async {
                    guard let self else { return }
                    self.readingFocus = false
                    guard self.generation == ticket, self.sessionID == session,
                          self.surfaceEpoch == surface else { return }
                    self.lastFocus = f
                    self.lastFocusReadAt = f == nil ? nil : began
                    self.linkedFocusPID = scoped ? app?.processIdentifier : nil
                    self.lastFocusAfter = after
                    self.reports.read(started: began, app: identity)
                }
            }
        }
        let allowedFront = linkedSelection == nil || (mayRefresh && linkedFocusPID != nil && linkedFocusPID == front?.processIdentifier)
        let focus = allowedFront ? lastFocus : nil
        var s = ClientState(held: executor.held.names, frontmostApp: allowedFront ? frontName : nil, pointerX: p.x.rounded(), pointerY: p.y.rounded(),
                            axFocus: focus.map { ($0.role, $0.title) }, focusContext: focus?.context,
                            focusAfterCmd: lastFocusAfter)
        // Its bundle id under the same rule, and only while keys go to it:
        // the safety gate lets Return in a text area run only in a short list
        // of editor apps it names.
        s.frontmost_bundle = allowedFront ? Self.reportedBundle(
            Self.reportedFrontmost(name: front?.bundleIdentifier, pid: front?.processIdentifier,
                                   hasTarget: config.isPrivate, targetPID: targetPID),
            frontPID: front?.processIdentifier, keysPID: executor.targetPID(at: nil, waitForLaunch: false)) : nil
        s.frames_held = framesHeld?.why.rawValue
        s.frames_held_since = framesHeld?.since
        let focusPID = config.targetApp == nil ? front?.processIdentifier : targetPID
        sendState(s, pointer: p, at: clock.now(), focusApp: mayRefresh ? focusPID.flatMap(ProcessIdentity.of) : nil)
    }

    func sendState(_ state: ClientState, pointer p: CGPoint, at now: Double, focusApp: @autoclosure () -> ProcessIdentity?) {
        // A 50 pt bucket can straddle two displays. While a spoken reference
        // can use the pointer, keep its exact position fresh even at rest.
        var s = state
        var comparison = state
        if skydive, !liveBlocked, !stopped, config.captureMode == .screen, framesHeld == nil {
            s.pointer = .init(x: p.x, y: p.y)
            comparison.pointer = s.pointer
            if now - reports.lastSentAt >= 1 { reports.last = nil }
        } else {
            comparison.pointer = .init(x: (p.x / 50).rounded() * 50, y: (p.y / 50).rounded() * 50)
        }
        guard reports.shouldSend(comparison, focusApp: focusApp()) else { return }
        reports.lastSentAt = now
        let data = (try? JSONValue.from(s)) ?? [:]
        connection.send(Envelope(type: EventType.clientState, session: sessionID, ts: clock.now(), data: data))
    }

    // MARK: - Incoming

    func handle(_ env: Envelope) {
        // Before the brain is verified only session.created counts: no
        // command, AX query or confirmation from it runs.
        guard mayTalk || env.type == EventType.sessionCreated else { return }
        switch env.type {
        case EventType.sessionCreated:
            guard !brainVerified else { return }  // one per session
            if let c = try? env.payload(SessionCreated.self), created(c) {
                sessionID = c.session
                seenCmds.reset()  // a new session numbers its commands from 1 again
                reports = ClientStateReports()
                lastFocus = nil
                lastFocusAfter = nil
                events.connected(c)
            }
        case EventType.labelUpdated:
            if let l = try? env.payload(LabelUpdated.self) {
                // The first response can take seconds. A confirmation
                // is waiting for the user to click or type.
                planning = l.label == "Thinking" || l.label == "Working"
                if planning, live == nil, drainingLiveProvider == nil, let paused = lastAudioPausedProvider {
                    setDraining(provider: paused, explicit: false)
                }
                if l.label == "Paused" || l.label == "Listening" {
                    if l.label == "Paused" {
                        // A local stop already discarded its recording. Its acknowledgement
                        // may arrive after a fresh press. Other pauses still revoke the copy.
                        let acknowledged = pendingEscapeID != nil && l.nack_id?.string == pendingEscapeID
                        pendingEscapeID = nil
                        if !acknowledged || stopped || env.session != sessionID || sessionID == nil {
                            invalidateTalk()
                        } else {
                            speechGeneration = UUID()
                        }
                    }
                    if live == nil, (l.label == "Paused" || !drainingExplicit) {
                        let finishedDraining = drainingLiveProvider
                        setDraining(provider: nil, explicit: false)
                        lastAudioPausedProvider = nil
                        if finishedDraining == LiveProviders.qwenDirect
                            && !pendingLiveStops.contains(LiveProviders.qwenDirect)
                            && !pendingAudioPauses.contains(LiveProviders.qwenDirect)
                            && requestedLiveProvider != LiveProviders.qwenDirect {
                            events.skydiveStopped()
                        }
                    }
                    ordinaryTakeover = false
                    // Resting Listening keeps an active one-shot confirm_token alive so the user
                    // can approve by voice or click; Paused, stops, surface changes, or new commands revoke it.
                    halt(nack: nil, preservePendingConfirm: l.label == "Listening")
                }
                // A Paused acknowledgement restores the local hint without changing the label event.
                if stopped && l.label == AgentLabel.paused.rawValue {
                    showStoppedHint()
                } else if !(live == nil && drainingExplicit && l.label == "Listening") {
                    overlay?.model.setLabel(Self.shownLabel(l.label, microphoneOpen: microphoneCapturing), detail: l.detail)
                }
                events.label(l)
            }
        case EventType.commands:
            guard !ordinaryTakeover else { return }
            if let c = try? env.payload(CommandsEvent.self) {
                // A command delivered again never runs twice; the brain
                // already has (or will get) the first run's result.
                let fresh = c.cmds.filter { cmd in
                    if seenCmds.take(cmd.cmd_id) { return true }
                    events.log("cmd \(cmd.cmd_id): delivered again, not run")
                    return false
                }
                if liveBlocked {
                    let refused = ExecOutcome(ok: false, error: "stale_target", via: "none")
                    if !fresh.isEmpty {
                        send(EventType.commandResults, CommandResults(results: fresh.map { commandResult($0, refused) }))
                    }
                    return
                }
                queue += fresh.map { cmd in
                    var w = cmd
                    let guarded = w.single_window != nil || w.private_click_seq != nil || w.after_click != nil
                    if w.frame_seq == nil && w.single_window == nil { w.frame_seq = c.frame_seq }
                    if !guarded {
                        if w.frame_ts == nil { w.frame_ts = c.frame_ts }
                        if w.epoch == nil { w.epoch = c.epoch }
                    }
                    // A command can tighten a batch policy, never relax it.
                    if c.readonly_mode == true { w.readonly_mode = true }
                    if c.sensitive_intent == true { w.sensitive_intent = true }
                    return w
                }
                pump()
            }
        case EventType.safetyStarted, EventType.safetyFinished:
            if let s = try? env.payload(SafetyEvent.self) {
                if env.type == EventType.safetyStarted { preview(s) }
                events.safety(s, env.type == EventType.safetyFinished)
                // Blocked, or allowed and then not sent after all (stale target,
                // repeat guard): no click comes, so the Drop goes back now.
                if s.outcome == "block" || s.withdrawn == true { overlay?.model.cancelPreview(commandID: s.cmd_id) }
                if s.outcome == "block" { overlay?.model.showError(s.reason ?? "Blocked for safety") }  // showError fits it in 40
            }
        case EventType.confirmRequest:
            readingAnswerID = nil
            guard !takeoverPending || canAskManuallyAfterInterrupt else { return }
            if let r = try? env.payload(ConfirmRequest.self) { confirm(r) }
        case EventType.inkDraw:
            guard !liveBlocked else { return }
            if let i = try? env.payload(InkDraw.self) { ink(i) }
        case EventType.say:
            readingAnswerID = nil
            guard !liveBlocked else { return }
            if let s = try? env.payload(SayEvent.self) {
                say(s.text, question: s.kind == "question", options: s.options ?? [])
            }
        case EventType.uiSurface:
            readingAnswerID = nil
            guard !liveBlocked else { return }
            if let surface = try? env.payload(UISurface.self) {
                DispatchQueue.main.async { [weak self] in self?.events.uiSurface(surface) }
            }
        case EventType.uiSurfaceClose:
            if let close = try? env.payload(UISurfaceClose.self) {
                DispatchQueue.main.async { [weak self] in self?.events.uiSurfaceClose(close) }
            }
        case EventType.taskUpdated:
            readingAnswerID = nil
            if let t = try? env.payload(TaskUpdated.self) {
                if t.state == "active" {
                    if t.task_id != activeTaskID {
                        screenDirectory = nil
                        directoryHint = nil
                        if t.startedByUser { linkedCapture?.beginQuestion(t.title) }
                        else { linkedCapture?.endQuestion() }
                    }
                    userDirectoryTask = t.startedByUser
                    activeTaskID = t.task_id
                } else if activeTaskID == t.task_id {
                    linkedCapture?.endQuestion()
                    activeTaskID = nil
                    userDirectoryTask = false
                    screenDirectory = nil
                    directoryHint = nil
                    if skipsElementTables { retireElementTables() }
                }
                if t.state == "done", overlay?.model.state != .error { overlay?.model.set(state: .done) }
                events.task(t)
            }
        case EventType.axQuery:
            if let q = try? env.payload(AXQuery.self) { answerAX(q) }
        case EventType.frameRequest:
            if !stopped, !closed, framesHeld == nil, let req = try? env.payload(FrameRequest.self) {
                capturer?.requestInspectSnapshot(maxEdge: req.max_edge)
            }
        case EventType.liveState:
            if let l = try? env.payload(LiveState.self) {
                // A stopped run may still deliver its on/off pair after a restart.
                if let provider = l.provider, let index = pendingLiveStops.firstIndex(of: provider) {
                    if !l.on {
                        pendingLiveStops.remove(at: index)
                        if l.task_active != true
                            && provider == LiveProviders.qwenDirect
                            && !pendingLiveStops.contains(provider)
                            && !pendingAudioPauses.contains(provider)
                            && requestedLiveProvider != provider {
                            events.skydiveStopped()
                        }
                    }
                    return
                }
                if let provider = l.provider, let index = pendingAudioPauses.firstIndex(of: provider) {
                    if !l.on {
                        pendingAudioPauses.remove(at: index)
                        if l.task_active == true {
                            setDraining(provider: provider, explicit: true)
                        } else if l.task_active == false || !hasActiveLiveWork {
                            setDraining(provider: nil, explicit: false)
                            lastAudioPausedProvider = nil
                            if provider == LiveProviders.qwenDirect
                                && !pendingLiveStops.contains(provider)
                                && !pendingAudioPauses.contains(provider)
                                && requestedLiveProvider != provider {
                                events.skydiveStopped()
                            }
                        }
                    }
                    return
                }
                if !l.on, l.provider == nil, (!pendingLiveStops.isEmpty || !pendingAudioPauses.isEmpty) { return }
                if !l.on, l.task_active == true {
                    if requestedLiveProvider == nil {
                        let provider = l.provider ?? drainingLiveProvider ?? lastAudioPausedProvider ?? live?.provider
                        live = nil
                        setDraining(provider: provider, explicit: provider != nil)
                        flushVoice()
                    }
                    return
                }
                if !l.on, l.task_active == false, l.error == nil, live == nil {
                    if let draining = drainingLiveProvider, l.provider == nil || l.provider == draining {
                        let wasSkydive = LiveProviders.isSkydive(draining)
                        let wasSeed = LiveProviders.isSeedStream(draining)
                        if wasSeed {
                            if !hostedVoice { halt(nack: nil) }
                            awaitingManualInput = false
                            seedReply = .idle
                        } else if wasSkydive {
                            halt(nack: nil)
                        }
                        planning = false
                        setDraining(provider: nil, explicit: false)
                        lastAudioPausedProvider = nil
                        flushVoice()
                        if !hasActiveLiveWork {
                            overlay?.model.set(state: .idle)
                        }
                        if requestedLiveProvider == nil,
                           draining == LiveProviders.qwenDirect,
                           !pendingLiveStops.contains(draining),
                           !pendingAudioPauses.contains(draining) {
                            events.skydiveStopped()
                        }
                    }
                    return
                }
                if let requestedLiveProvider {
                    guard l.provider == requestedLiveProvider || (!l.on && l.provider == nil) else { return }
                    if !l.on { self.requestedLiveProvider = nil }
                } else if !l.on, let draining = drainingLiveProvider, l.provider == draining || l.provider == nil {
                    // Unexpected disconnect while draining an audio-paused task: let it fall through to halt & notify.
                } else if l.provider == LiveProviders.raixisSkydive || (l.on && LiveProviders.isSeedStream(l.provider)) {
                    return
                }
                let wasSkydive = skydive
                let wasDoubao = LiveProviders.isDoubao(effectiveLiveProvider)
                let stoppedDraining = !l.on ? drainingLiveProvider : nil
                if !l.on && wasDoubao { stopSpeaking() }
                if !l.on {
                    endSeedReply()
                    if wasSkydive { halt(nack: nil) }
                    setDraining(provider: nil, explicit: false)
                    lastAudioPausedProvider = nil
                } else if wasSkydive && l.provider != live?.provider && l.provider != drainingLiveProvider {
                    halt(nack: nil)
                }
                // A keep_task pause clears live but the server can resume
                // the exact same agent. Its old epoch floor must survive.
                let resumedTask = drainingLiveProvider != nil && l.provider == drainingLiveProvider
                    && l.audio_on == true && l.task_active != nil
                if l.on && !resumedTask && (live == nil || live?.provider != l.provider) {
                    finalReviewGate.resetEpochForNewLiveRun()
                }
                live = l.on ? l : nil
                if l.on {
                    setDraining(provider: nil, explicit: false)
                    lastAudioPausedProvider = nil
                }
                if !l.on { flushVoice() }
                syncSkydiveSampling()
                if !l.on, stoppedDraining == LiveProviders.qwenDirect,
                   !pendingLiveStops.contains(LiveProviders.qwenDirect),
                   !pendingAudioPauses.contains(LiveProviders.qwenDirect),
                   requestedLiveProvider != LiveProviders.qwenDirect {
                    events.skydiveStopped()
                }
                if !hasActiveLiveWork {
                    overlay?.model.set(state: l.on && config.sendsMicrophone ? .listening : .idle)
                }
                if let e = l.error { overlay?.model.showError(e) }
                events.liveState(l)
            }
        case EventType.liveTranscript:
            if let t = try? env.payload(LiveTranscript.self) {
                guard (!liveBlocked && seedReply != .manual) || t.role == "user" else { return }
                if t.confirm_id != nil || t.audio_seq != nil {
                    receiveSpokenDecision(t)
                    return
                }
                if t.role == "user" {
                    if t.final == true, t.after_reply != true {
                        linkedCapture?.prioritize(t.text)
                        if skydiveSamplingActive { capturer?.noteSkydiveBoundary() }
                    }
                } else {
                    overlay?.model.say(t.text)
                }
                events.liveTranscript(t)
            }
        case EventType.liveActivity:
            if let a = try? env.payload(LiveActivity.self) {
                if skydiveSamplingActive, a.who == "user", !a.active {
                    capturer?.noteSkydiveBoundary()
                }
                if a.manual_input == true {
                    // Stay muted until the next real voice reply. A manual
                    // command still goes through the normal confirmation gate.
                    if seedLive, a.who == "user", !a.active, awaitingManualInput,
                       seedReply == .interrupted, !stopped {
                        seedReply = .manual
                    }
                    awaitingManualInput = false
                    return
                }
                // ADR 0001: playback-only interruption (interrupted=true, cancel_actions=false)
                // must only clear audio playback without fencing pending desktop actions.
                if a.cancel_actions == true || (a.interrupted == true && a.cancel_actions != false) {
                    // Activity does not carry an epoch. Invalidate old
                    // captures now and learn the new floor from the wire.
                    finalReviewGate.recordInterrupt(at: clock.now(), advanceEpoch: false)
                }
                if seedLive, a.who == "agent" {
                    if a.interrupted == true && a.cancel_actions == false && (config.seedDirect || hostedVoice) {
                        // The provider ended playback. Keep takeover and pending command state intact.
                        if seedReply == .active || seedReply == .idle { seedReply = .playbackCanceled }
                    } else if a.interrupted == true {
                        seedReply = .interrupted
                        halt(nack: nil)
                    } else if a.cancel_actions == true {
                        // A correction fences desktop work only. The provider's
                        // response lifecycle still owns streamed voice playback.
                        halt(nack: nil)
                        overlay?.model.answerConfirm(false)
                        return
                    } else if seedReply == .takingOver {
                        return
                    } else if a.active && !stopped {
                        awaitingManualInput = false
                        seedReply = .active
                        ordinaryTakeover = false
                    } else if seedReply != .interrupted && seedReply != .manual {
                        seedReply = .idle
                    }
                }
                // Doubao uses the on-device speaker for replies, separate from streamed PCM.
                if a.interrupted == true, LiveProviders.isDoubao(live?.provider) { stopSpeaking() }
                if a.interrupted == true { flushVoice() }
                if a.who == "user", a.active, !busy, microphoneCapturing { overlay?.model.set(state: .listening) }
                events.liveActivity(a)
            }
        case EventType.clockReport:
            if let c = try? env.payload(ClockReport.self) { events.clock(c) }
        case EventType.error:
            if let e = try? env.payload(ErrorEvent.self) {
                if e.code == "audio", e.speech_fallback == true, config.onDeviceSpeech != nil {
                    guard !closed, !stopped,
                          env.session == nil ? !requiresAudioEndID : env.session == sessionID,
                          let pcm = talk.take(id: e.audio_end_id, required: requiresAudioEndID) else { return }
                    if !pcm.isEmpty {
                        let token = UUID()
                        speechGeneration = token
                        Task { [weak self] in await self?.transcribeOnDevice(pcm, after: e, token: token) }
                        return
                    }
                }
                if e.code == "insert" || e.code == "bad_event" { insertPending = false }  // that Insert will not come down
                // A plain line that fits; the app puts the whole reason in the answer card.
                if overlay?.model.confirm == nil {
                    overlay?.model.showError(CompanionNotice.error(code: e.code, message: e.message).short)
                }
                events.error(e)
            }
        default:
            events.log("unhandled event \(env.type)")
        }
    }

    /// Feedback only. Dispatch or cancellation dismisses the marker.
    func preview(_ s: SafetyEvent) {
        guard !takeoverPending, !stopped, config.previewTargets, let o = overlay,
              let p = Self.previewPoint(s, mapping: s.frame_seq.flatMap { frames[$0] } ?? latest) else { return }
        o.model.preview(to: p, commandID: s.cmd_id)
    }

    /// The global point a `computer.safety.started` target names, or nil.
    static func previewPoint(_ s: SafetyEvent, mapping: Mapping?) -> CGPoint? {
        guard let t = s.target, let m = mapping, t.x.isFinite, t.y.isFinite else { return nil }
        let g = m.toGlobal(t.x, t.y)
        return CGPoint(x: g.x, y: g.y)
    }

    /// The pill waits the shorter of the brain's countdown and Settings.
    /// A missing or nonsense value falls back to the 10 s cap.
    static func confirmWait(requested: Double, limit: Double) -> Double {
        let cap = limit.isFinite && limit > 0 ? limit : 10
        let asked = requested.isFinite && requested > 0 ? requested : cap
        return min(asked, cap)
    }

    private var canHearDecision: Bool {
        let matchingStream = hostedVoice && requestedLiveProvider == LiveProviders.raixisRealtime
        let dictation = LiveProviders.isDoubao(requestedLiveProvider) && LiveProviders.isDoubao(live?.provider)
        return mayTalk && !stopped && !takeoverPending && (matchingStream || dictation) && pendingLiveStops.isEmpty
            && microphoneCapturing && overlay?.islandMode == true
    }

    private func receiveSpokenDecision(_ t: LiveTranscript) {
        guard canHearDecision, let model = overlay?.model, let card = model.confirm, card.voice,
              t.confirm_id == card.id, t.role == "user", t.final == true,
              t.text == "允许本次" || t.text == "allow once",
              let seq = t.audio_seq, decisionAudio.remove(seq) != nil else { return }
        let now = model.clock()
        guard card.remaining(at: now) > 0, now < card.start + 60 else { return }
        model.answerConfirm(true, source: .voice)
    }

    func confirm(_ r: ConfirmRequest) {
        if localReview != nil { overlay?.model.answerConfirm(false) }
        decisionAudio.removeAll()
        if let o = overlay {
            let spoken = r.voice == true && canHearDecision
            if spoken {
                stopSpeaking()
                flushVoice()
            }
            events.confirmationShown(r)
            o.model.requestConfirm(id: r.confirm_id, summary: r.summary,
                                   countdown: Self.confirmWait(requested: r.countdown_s, limit: confirmCountdown), voice: spoken,
                                   requestWindow: r.countdown_s)
        } else {
            let ok = config.autoConfirm ?? false
            events.log("confirmation \(ok ? "approved" : "denied") by --confirm policy")
            send(EventType.confirmReply, ConfirmReply(confirmID: r.confirm_id, approved: ok))
        }
    }

    func ink(_ i: InkDraw) {
        guard let o = overlay else { return }
        if i.shape == "clear" {
            o.model.clearInk()
            return
        }
        guard !stopped, framesHeld == nil, let latest else { return }
        let capturedTs = i.frame_seq.flatMap { history.effectiveTs(for: $0) }
        guard finalReviewGate.evaluateAnnotation(frameTs: i.frame_ts, capturedTs: capturedTs, epoch: i.epoch).isAllowed else {
            return
        }
        var m = latest
        if let seq = i.frame_seq {
            guard let sourceMap = frames[seq], sourceMap.display == m.display,
                  invalidThrough.map({ seq > $0 }) ?? true else { return }
            m = sourceMap
        }
        let normalized = i.coord_space == "norm_1000"
        func mapPoint(_ x: Double, _ y: Double) -> (x: Double, y: Double) {
            normalized ? m.normToGlobal(x, y) : m.toGlobal(x, y)
        }
        let rect: CGRect
        var end: CGPoint?
        if i.shape == "line" || i.shape == "arrow" {
            guard let x1 = i.params["x1"]?.double, let y1 = i.params["y1"]?.double,
                  let x2 = i.params["x2"]?.double, let y2 = i.params["y2"]?.double else { return }
            let a = mapPoint(x1, y1), b = mapPoint(x2, y2)
            rect = CGRect(x: a.x, y: a.y, width: 0, height: 0)
            end = CGPoint(x: b.x, y: b.y)
        } else {
            let x = i.params["x"]?.double ?? 0, y = i.params["y"]?.double ?? 0
            let a = mapPoint(x, y)
            if skydive, i.shape == "circle", let radius = i.params["r"]?.double, radius > 0 {
                // Clip the ink, not its center.
                let (rx, ry): (Double, Double)
                if normalized {
                    let rPt = radius * min(m.display.widthPt, m.display.heightPt) / 1000.0
                    (rx, ry) = (rPt, rPt)
                } else {
                    (rx, ry) = m.scaleDelta(radius, radius)
                }
                rect = CGRect(x: a.x - rx, y: a.y - ry, width: 2 * rx, height: 2 * ry)
            } else if skydive, i.shape == "text" {
                rect = CGRect(x: a.x, y: a.y, width: 0, height: 0)
            } else if normalized {
                let w = i.params["w"]?.double ?? i.params["r"].map { ($0.double ?? 10) * 2 } ?? 40
                let h = i.params["h"]?.double ?? w
                let (dw, dh) = m.normDelta(w, h)
                rect = CGRect(x: a.x, y: a.y, width: dw, height: dh)
            } else {
                let w = i.params["w"]?.double ?? i.params["r"].map { ($0.double ?? 10) * 2 } ?? 40
                let h = i.params["h"]?.double ?? w
                let b = m.toGlobal(x + w, y + h)
                rect = CGRect(x: a.x, y: a.y, width: b.x - a.x, height: b.y - a.y)
            }
        }
        let text = i.params["text"]?.string ?? i.params["label"]?.string
        let tone: BuddyModel.Ink.CalloutTone? = (skydive && i.shape == "text") ? .init(wireColor: i.color) : nil
        o.model.draw(.init(shape: i.shape, rect: rect, color: tone?.color ?? Theme.Palette.brand,
                           until: BuddyModel.now + Double(i.ttl_ms ?? 1200) / 1000, text: text,
                           end: end, clip: inkClip(m), calloutTone: tone),
                     streaming: skydive)
    }

    /// A `say` line: the bubble, and the voice unless Live is talking itself.
    func say(_ text: String, question: Bool = false, options: [String] = []) {
        let clarification = text.hasPrefix("找到多个匹配项") || text.hasPrefix("没有找到匹配的可见文件夹")
        let controlHint = visibleControls.flatMap { VisibleControls.question(text, $0.entries.map(\.info)) }
        let hint = clarification ? directoryHint : controlHint
        directoryHint = nil
        overlay?.model.say(hint ?? text)
        // Doubao Live returns text. Use only the opted-in local voice here.
        // Keep a late line out of the new voice until the old run acknowledges Stop.
        let ordinary = live == nil && requestedLiveProvider == nil && pendingLiveStops.isEmpty
        let localReply = (LiveProviders.isDoubao(live?.provider) || hostedVoice) && speaksDoubaoReplies
        if !stopped && overlay?.model.confirm?.voice != true && (ordinary || localReply) { speaker?.speak(controlHint == nil ? text : "请确认小岛上的目标。") }
        if let hint, let show = events.directoryClarification {
            show(hint)
        } else if question, let show = events.sayQuestion {
            show(text, options)
        } else {
            events.say(text)
        }
    }

    /// Where ink may land: the target app's windows (the process the capture
    /// is bound to), else the frame's area. Global points.
    func inkClip(_ m: Mapping?) -> [CGRect]? {
        if config.targetApp != nil {
            guard let pid = capturer?.bound?.pid else { return m.map { [Self.area($0)] } ?? [] }
            return ScreenCapturer.windowBounds(pid: pid).map { CGRect(x: $0.x, y: $0.y, width: $0.w, height: $0.h) }
        }
        return m.map { [Self.area($0)] }
    }

    static func area(_ m: Mapping) -> CGRect {
        CGRect(x: m.display.x, y: m.display.y, width: m.display.widthPt, height: m.display.heightPt)
    }

    /// Point and draw lines: what they show, in global points (pure, testable).
    /// `area`: the element's frame for `#N` lines; `bounds`: its display.
    static func mark(for c: Command, mapping m: Mapping?, area: CGRect? = nil, at center: CGPoint? = nil,
                     bounds: CGRect? = nil) -> OverlayMark? {
        func g(_ x: Int, _ y: Int) -> CGPoint? { m.map { let p = $0.toGlobal(Double(x), Double(y)); return CGPoint(x: p.x, y: p.y) } }
        switch c {
        case .pointAt(let x, let y, let label):
            guard let p = g(x, y) else { return nil }
            return OverlayMark(kind: "point", point: p, rect: CGRect(origin: p, size: .zero), label: label)
        case .pointElement(_, let label):
            guard let p = center else { return nil }
            return OverlayMark(kind: "point", point: p, rect: area ?? CGRect(origin: p, size: .zero), label: label)
        case .draw(let d):
            guard let place = DrawGeometry.place(d, mapping: m, element: d.element != nil ? area : nil, bounds: bounds) else {
                return d.shape == .answer || d.shape == .erase ? OverlayMark(kind: d.shape.rawValue, label: d.text ?? d.id) : nil
            }
            let point = d.shape == .arrow || d.shape == .line ? place.points.last : place.anchor
            return OverlayMark(kind: d.shape.rawValue, point: point, rect: place.rect, label: d.text)
        case .copyRegion(let x, let y, let w, let h):
            guard let m else { return nil }
            let a = m.toGlobal(Double(x), Double(y))
            let (dw, dh) = m.scaleDelta(Double(w), Double(h))
            let r = CGRect(x: a.x, y: a.y, width: dw, height: dh)
            return OverlayMark(kind: "copy", point: CGPoint(x: r.midX, y: r.midY), rect: r,
                               label: tr("已复制截图", "Copied screenshot"))
        case .clearInk:
            return OverlayMark(kind: "clear")
        default:
            return nil
        }
    }

    /// Show brief visual highlight and status feedback when `copy` puts a region PNG on the clipboard.
    func showCopy(_ c: Command, mapping: Mapping?) {
        guard let mark = Self.mark(for: c, mapping: mapping) else { return }
        events.overlayMark(mark)
        guard let o = overlay else { return }
        if let r = mark.rect, r.width > 2, r.height > 2 {
            o.model.draw(.init(shape: "rect", rect: r, color: BuddyModel.Ink.CalloutTone.ok.color,
                               until: BuddyModel.now + 1.4, text: mark.label,
                               end: nil, clip: inkClip(mapping), calloutTone: .ok),
                         streaming: skydive)
        }
        o.model.say(tr("已复制区域截图到剪贴板", "Copied region screenshot to clipboard"))
    }

    /// Show a point or `clear`. The real pointer never moves.
    /// Draw lines go through `runDraw`, which can refuse them.
    func show(_ c: Command, mapping: Mapping?, outcome out: ExecOutcome) {
        guard let mark = Self.mark(for: c, mapping: mapping, area: out.area, at: out.cursor) else { return }
        events.overlayMark(mark)
        guard let o = overlay else { return }
        let store = o.drawing.store
        let now = BuddyModel.now
        switch mark.kind {
        case "clear":
            o.model.clearInk()
            store.clear(byUser: false)
        case "point":
            guard let p = mark.point else { return }
            o.model.point(to: p)
            var below = p.y + 34  // under the guide marker
            if let r = mark.rect, r.width > 2, r.height > 2 {  // an element: outline it too
                try? store.add(DrawItem(spec: DrawSpec(shape: .box), place: DrawPlacement(rect: r.insetBy(dx: -4, dy: -4)), start: now))
                below = max(below, r.maxY + 8)
            }
            if let label = mark.label, !label.isEmpty {
                try? store.add(DrawItem(spec: DrawSpec(shape: .label, text: label),
                                        place: DrawPlacement(rect: CGRect(origin: p, size: .zero), anchor: CGPoint(x: p.x, y: below)),
                                        start: now))
            }
        default:
            break
        }
    }

    /// Bind a free answer to the screen it describes, even if the pointer
    /// moves to another display while the user is reading.
    private func answerAnchor(_ mapping: Mapping?) -> CGPoint {
        guard let mapping else { return Displays.pointer }
        let area = Self.area(mapping)
        return CGPoint(x: area.midX, y: area.midY)
    }

    public func presentSpokenAnswer(_ text: String) -> Bool {
        guard let overlay, overlay.islandMode,
              let checked = try? DrawParser.validatedText(text, for: .answer) else { return false }
        let spec = DrawSpec(shape: .answer, text: checked)
        let point = answerAnchor(latest)
        let place = DrawPlacement(rect: CGRect(origin: point, size: .zero), anchor: point)
        do {
            try overlay.drawing.store.add(DrawItem(spec: spec, place: place, start: BuddyModel.now))
            return true
        } catch {
            return false
        }
    }

    private var readingAnswerID: String?

    /// A draw line: place it, check it (drawing paused, password fields,
    /// limits), show it, then acknowledge. A refusal is an ordinary error
    /// (draw_secure_field, draw_limit, draw_paused); the brain only tells the
    /// model, the run goes on.
    func runDraw(_ cmd: WireCommand, _ spec: DrawSpec, mapping: Mapping?, element: (node: AXNode, frame: CGRect)?, ticket: UUID) {
        func done(_ out: ExecOutcome) { if generation == ticket { finish(cmd, out) } }
        let capturedTs = cmd.frame_seq.flatMap { history.effectiveTs(for: $0) }
        if spec.shape != .erase,
           case .veto(_, let err, _) = finalReviewGate.evaluateAnnotation(
               frameTs: cmd.frame_ts, capturedTs: capturedTs, epoch: cmd.epoch) {
            done(ExecOutcome(ok: false, error: err, via: "none"))
            return
        }
        guard let o = overlay else {
            done(ExecOutcome(ok: true, via: "overlay", postedAt: clock.now()))
            return
        }
        let store = o.drawing.store
        if spec.shape == .erase {
            if let name = spec.id {
                store.erase(name: name)
            } else if let place = DrawGeometry.place(spec, mapping: mapping) {
                store.erase(touching: place.rect)
            }
            events.overlayMark(OverlayMark(kind: "erase", label: spec.id))
            done(ExecOutcome(ok: true, via: "overlay", postedAt: clock.now()))
            return
        }
        let pointer = spec.shape == .answer ? answerAnchor(mapping ?? latest) : Displays.pointer
        let displays = Displays.all()
        var guess = pointer
        if let e = element {
            guess = CGPoint(x: e.frame.midX, y: e.frame.midY)
        } else if let m = mapping, spec.nums.count >= 2 {
            let g = m.toGlobal(Double(spec.nums[0]), Double(spec.nums[1]))
            guess = CGPoint(x: g.x, y: g.y)
        }
        let bounds = OverlayGeometry.display(for: guess, in: displays).map(OverlayGeometry.frame(of:))
        let placed = DrawGeometry.place(spec, mapping: mapping, element: element?.frame, bounds: bounds)
            ?? (spec.shape == .answer ? DrawPlacement(rect: CGRect(origin: pointer, size: .zero), anchor: pointer) : nil)
        guard let place = placed else {
            done(ExecOutcome(ok: false, error: "no_frame_mapping", via: "none"))
            return
        }
        if store.paused {
            done(ExecOutcome(ok: false, error: "draw_paused: the user turned drawing off", via: "none"))
            return
        }
        let target = config.targetApp
        let free = spec.shape == .answer && spec.nums.isEmpty && element == nil
        let task = activeTaskID
        let center = CGPoint(x: place.rect.midX, y: place.rect.midY)
        let prepare = { [weak self] (target: String?, onMain: Bool) in
            // The window it sits on (it follows that window), and that app's
            // password fields: frames only, never values, never sent.
            guard let self else { return }
            let pid = target.flatMap { Apps.find($0)?.processIdentifier } ?? element?.node.pid
            let found = free ? (window: nil, fields: []) : self.drawLookup(center, pid, element == nil)
            let win = found.window
            let covers = SecureFields.covers(place, shape: spec.shape, fields: found.fields)
            let display = {
                guard self.generation == ticket else { return }
                if spec.shape != .erase,
                   let err = self.finalReviewGate.checkTemporalAndEpoch(
                       frameTs: cmd.frame_ts, capturedTs: capturedTs, epoch: cmd.epoch, recordEpoch: false).errorCode {
                    done(ExecOutcome(ok: false, error: err, via: "none"))
                    return
                }
                if covers {
                    done(ExecOutcome(ok: false, error: "draw_secure_field: never drawn over a password field", via: "none"))
                    return
                }
                let start = BuddyModel.now
                var drawTime = 0.45
                if spec.shape.isInk || spec.shape == .stroke {
                    let speed = Double(spec.speed ?? (spec.shape == .marker ? 900 : spec.shape == .stroke ? 1400 : 700))
                    drawTime = Polyline.duration(place.points, speed: speed)
                }
                let item = DrawItem(spec: spec, place: place, start: start, drawTime: drawTime, window: win?.id,
                                    onElement: element != nil)
                do {
                    if free, spec.id == nil, let task, task == self.activeTaskID {
                        self.readingAnswerID = try store.showAnswer(item, previous: self.readingAnswerID) { rect in
                            o.drawing.panels.contains { $0.isVisible && OverlayGeometry.frame(of: $0.display).intersects(rect) }
                        }
                    } else {
                        self.readingAnswerID = nil
                        try store.add(item, element: element?.node)
                    }
                } catch DrawError.limit(let why) {
                    done(ExecOutcome(ok: false, error: why, via: "none"))
                    return
                } catch {
                    done(ExecOutcome(ok: false, error: "draw_limit", via: "none"))
                    return
                }
                if let w = win { o.drawing.anchor(window: w.id, origin: w.origin) }
                self.events.overlayMark(OverlayMark(kind: spec.shape.rawValue,
                                                    point: spec.shape == .arrow || spec.shape == .line ? place.points.last : place.anchor,
                                                    rect: place.rect, label: spec.text))
                done(ExecOutcome(ok: true, via: "overlay", postedAt: self.clock.now(), cursor: place.anchor))
            }
            if onMain { display() } else { DispatchQueue.main.async { display() } }
        }
        // An unanchored answer needs nothing from a pending table read.
        // Keep it in flight and defer display so a stop still invalidates its ticket.
        if free, readingElements, framesHeld == nil {
            DispatchQueue.main.async { [weak self] in
                guard let self, self.generation == ticket else { return }
                if self.framesHeld == nil {
                    prepare(nil, true)
                } else {
                    self.axWork.async { prepare(target, false) }
                }
            }
        } else {
            axWork.async { prepare(target, false) }
        }
    }

    // MARK: - Commands

    private func displayStillShared(_ area: DisplayGeometry) -> Bool {
        guard let screen = inventory()?.geometries.first(where: { $0.id == area.id }) else { return false }
        return screen == area || (config.isPrivate && screen.scale == area.scale &&
            screen.contains(area.x, area.y) && area.x + area.widthPt <= screen.x + screen.widthPt &&
            area.y + area.heightPt <= screen.y + screen.heightPt)
    }

    /// A slow planner may still be looking at exactly the same screen.
    /// Only byte-identical, continuously observed linked frames can refresh it.
    func verifiedTime(_ seq: UInt32) -> Double? {
        let entries = history.entries
        guard let index = entries.firstIndex(where: { $0.seq == seq }) else { return nil }
        // A native live action retains the original VIEW deadline. Only
        // ordinary planning can use an uninterrupted identical heartbeat.
        if !seedActions && linkedSelection != nil && entries.dropFirst(index + 1).allSatisfy({ $0.changedRect == [] }) {
            return entries.last?.effectiveTs
        }
        return entries[index].effectiveTs
    }

    private static func liveTargetsUnchanged(_ command: Command, since seq: UInt32,
                                             mapping: Mapping, history: FrameHistory, afterMove: Bool) -> Bool {
        guard let point = command.point else { return false }
        var targets = [point]
        if case .drag(_, _, let x, let y) = command { targets.append((x, y)) }
        let entries = history.entries
        guard let first = entries.firstIndex(where: { $0.seq == seq }),
              mapping.shotW > 0, mapping.shotH > 0 else { return false }
        let radius = FinalReviewGate.defaultROIPatchRadius
        for index in entries.indices.dropFirst(first + 1) {
            let entry = entries[index]
            guard entry.display == nil || entry.display == mapping.display,
                  let r = entry.changedRect else { return false }
            if r.isEmpty { continue }
            guard r.count == 4 else { return false }
            let changed = CGRect(x: r[0], y: r[1], width: r[2], height: r[3])
            let sameSurface = entry.display == mapping.display
            let sx = Double(entry.grid?.width ?? mapping.shotW) / Double(mapping.shotW)
            let sy = Double(entry.grid?.height ?? mapping.shotH) / Double(mapping.shotH)
            if !sameSurface && (sx != 1 || sy != 1) { return false }
            // Filter by the entire patch in the incoming frame's coordinate
            // space. Never use the drag source as evidence for the drop site.
            let area = changed.insetBy(dx: -ceil(Double(radius) * sx), dy: -ceil(Double(radius) * sy))
            for target in targets {
                guard area.contains(CGPoint(x: Double(target.x) * sx, y: Double(target.y) * sy)) else { continue }
                guard let current = entry.grid, let base = entries[first].grid,
                      base.width == mapping.shotW, base.height == mapping.shotH,
                      (0..<base.width).contains(target.x), (0..<base.height).contains(target.y) else { return false }
                // Check both accumulated drift and single-frame changes. The
                // first transition has just one reference.
                for ref in index == first + 1 ? [first] : [first, index - 1] {
                    guard let grid = entries[ref].grid else { return false }
                    let location = (target.x * grid.width / base.width, target.y * grid.height / base.height)
                    let scaledRadius = max(1, (radius * grid.width + base.width - 1) / base.width,
                                           (radius * grid.height + base.height - 1) / base.height)
                    let scaled = grid.width != current.width || grid.height != current.height
                    let hovered = afterMove && target == point
                    if FinalReviewGate.isROIMutated(
                        source: grid, latest: current, around: location, patchRadius: scaledRadius,
                        lumaThreshold: scaled || hovered ? 16 : FrameGate().threshold, allowCaretBlink: true,
                        allowScaledSameSurface: sameSurface && entries[ref].display == mapping.display
                    ) { return false }
                }
            }
        }
        return true
    }

    static func requiresDisplayTarget(_ command: Command) -> Bool {
        if case .draw(let spec) = command, spec.shape == .answer, spec.nums.isEmpty, spec.element == nil {
            // The overlay places a plain written answer on the chosen input
            // display. No model-supplied position or input is involved.
            return false
        }
        return command.isMutating || command.point != nil || command.isShow
    }

    /// Run queued commands one at a time; acknowledge each.
    func pump() {
        guard inFlight == nil, !queue.isEmpty, !muteModifierHoldActive, !stopped, !hasPendingTakeoverStop else { return }
        // Let speech and read-only answers flow. A fast planner's first
        // desktop input must not beat an outstanding screen disambiguation.
        var refuseTarget = false
        if let group = linkedCapture, let next = queue.first,
           let action = CommandParser.parse(next.line)?.command,
           Self.requiresDisplayTarget(action) {
            if let waitingForDisplay, waitingForDisplay != group.requestID {
                refuseTarget = true
            } else if group.awaitingTarget {
                waitingForDisplay = group.requestID
                busy = true
                return
            } else {
                refuseTarget = group.needsScreenChoice
            }
        }
        waitingForDisplay = nil
        let cmd = queue.removeFirst()
        inFlight = cmd
        // Spend a matching one-shot approval before any veto, fast return
        // or alternative dispatch path. A wrong token cannot steal it.
        let preApproved: PendingConfirmApproval? = generationLock.withLock {
            if let token = cmd.confirm_token {
                guard let pending = _pendingConfirmApproval, pending.token == token else { return nil }
                _pendingConfirmApproval = nil
                return pending
            }
            _pendingConfirmApproval = nil
            return nil
        }
        overlay?.model.cancelPreview(commandID: cmd.cmd_id)
        busy = true
        events.commandBegan(cmd)
        if cmd.private_click_seq != nil {
            finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
            finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
            return
        }
        if refuseTarget {
            finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
            var out = ExecOutcome(ok: false, error: "read_only_display", via: "none")
            out.localNote = tr("请指定操作屏。参考屏只能读取。", "Choose the input display. Reference screens are read-only.")
            finish(cmd, out)
            return
        }
        // An Insert's `type` line, checked before any backend is picked.
        if insertPending, case .type? = CommandParser.parse(cmd.line)?.command {
            insertPending = false
            let mode = cmd.mode.flatMap(InputMode.init(rawValue:)) ?? config.mode
            if let refusal = Self.insertRefusal(mode: mode, targetApp: config.targetApp, targetFrontmost: targetFrontmost()) {
                finish(cmd, ExecOutcome(ok: false, error: refusal, via: "none"))
                return
            }
        }
        guard let backend = backend(for: cmd) else {
            finish(cmd, ExecOutcome(ok: false, error: "mode_unavailable", via: "none"))
            return
        }
        let ticket = generation
        let original = cmd.frame_seq.flatMap { frames[$0] }
        let explicitFrameEvicted = cmd.frame_seq != nil && original == nil
        let mapping = cmd.frame_seq != nil ? original : (seedActions ? nil : latest)
        let parsed = CommandParser.parse(cmd.line, width: mapping?.shotW, height: mapping?.shotH)
        guard let p = parsed, let command = p.command else {
            var reason = "unparsed"
            if case .rejected(let r)? = parsed?.result { reason = r }
            finish(cmd, ExecOutcome(ok: false, error: "bad_command: \(reason)", via: "none"))
            return
        }
        if cmd.confirm_token != nil {
            guard let claimed = preApproved,
                  cmd.confirm_handoff != true, command.element == nil, cmd.element == nil,
                  cmd.open_folder == claimed.folder, mapping?.display.id == claimed.displayID,
                  claimed.heldKeys == Set(backend.held.keys),
                  claimed.isCurrent(at: clock.now(), mode: backend.mode, surface: surfaceEpoch),
                  claimed.isClick ? claimed.matchesGesture(command) :
                    (command == claimed.command && cmd.line == claimed.line) else {
                finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
                finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
                return
            }
        }
        // Fail-closed: never silently fall back to `latest` mapping when a command
        // carries an explicit `frame_seq` that has been evicted from `frames`.
        let allowsEvictedFrame: Bool = {
            switch command {
            case .say, .done, .note, .taskAdd, .taskActivate, .taskDone, .clearInk, .copyRegion, .inspect:
                return true
            case .draw(let spec) where spec.shape == .erase || (spec.shape == .answer && spec.nums.isEmpty && spec.element == nil):
                return true
            default:
                return false
            }
        }()
        if explicitFrameEvicted && !allowsEvictedFrame {
            finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
            finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
            return
        }
        if command.verb != "answer" && command.verb != "done" { readingAnswerID = nil }
        let frameCapturedTs = cmd.frame_seq.flatMap { history.effectiveTs(for: $0) }
        let waitRequestedMs: Int? = {
            if case .wait(let ms) = command { return ms }
            return nil
        }()
        let gateVerdict = finalReviewGate.evaluateAction(ActionReviewContext(
            frameTs: cmd.frame_ts,
            capturedTs: frameCapturedTs,
            epoch: cmd.epoch,
            readonlyMode: cmd.readonly_mode == true,
            // Match READONLY_BLOCKED_VERBS. Local emergency release does
            // not use the wire command queue and remains unconditional.
            isMutating: command.isMutating || command.verb == "move" || command.verb == "release",
            targetValid: true,
            surfaceMutated: false,
            waitMs: waitRequestedMs,
            elapsedCreditMs: cmd.elapsed_credit_ms
        ))
        if case .veto(_, let error, _) = gateVerdict {
            finish(cmd, ExecOutcome(ok: false, error: error, via: "none"))
            return
        }
        let frameDeadline: Double?
        let surface = surfaceEpoch
        let windowCheck: ((ProcessIdentity) -> Executor.WindowCheck)?
        if let required = cmd.single_window {
            guard required, supportsSingleWindow, backend.mode == .background, cmd.mode == "background",
                  cmd.target == nil, cmd.element == nil, cmd.ax_only == nil, cmd.open_folder == nil,
                  cmd.after_click == nil, cmd.image == nil,
                  cmd.frame_ts == nil, cmd.epoch == nil, cmd.elapsed_credit_ms == nil, cmd.readonly_mode == nil,
                  cmd.sensitive_intent == nil, cmd.confirm_handoff == nil, cmd.confirm_token == nil,
                  ["press left", "press right", "press up", "press down"].contains(cmd.line),
                  let seq = cmd.frame_seq, let original, original == latest, framesHeld == nil,
                  let frame = history.entries.first(where: { $0.seq == seq }), invalidThrough.map({ seq > $0 }) ?? true,
                  let proof = windowProofs.removeValue(forKey: seq) else {
                finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
                return
            }
            let deadline = frame.effectiveTs + history.staleMs / 1000
            windowCheck = { [weak self] target in
                guard let self, target == proof.target,
                      SingleWindow.waitForPlainKey(allowed: {
                          self.generation == ticket && self.surfaceEpoch == surface && self.clock.now() <= deadline
                      }), proof.stillFocused(), self.windowPermission(),
                      self.displayStillShared(original.display) else { return .denied }
                return self.generationLock.withLock {
                    guard self._generation == ticket, self._surfaceEpoch == surface,
                          let latest = self._history.latest, latest.seq >= seq,
                          self.clock.now() <= deadline else { return .denied }
                    return latest.seq == seq ? .ready : .advanced
                }
            }
        } else { windowCheck = nil }
        let needsView = command.isMutating || command.point != nil || command.isShow
        if let selected = config.linkedDisplays, needsView {
            guard let original, let seq = cmd.frame_seq, original == latest, framesHeld == nil,
                  original.display.id == selected.foreground, (cmd.target?.display).map({ $0 == selected.foreground }) ?? true,
                  inventory() == selected.layout, linkedCapture != nil, invalidThrough.map({ seq > $0 }) ?? true,
                  let verified = verifiedTime(seq), clock.ms(since: verified) <= history.staleMs else {
                finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
                return
            }
        }
        // Only full-screen Background can bind a live open. Private folder
        // gestures must retain their normal directory and selection checks.
        let liveBackground = backend.mode == .background && backend.targetApp == nil
        let directReview = needsDirectReview(cmd)
        let liveID = seedActions || (directReview && (liveBackground || command.verb == "click" || command.verb == "open"))
            ? cmd.cmd_id : nil
        let directPixels = (seedActions || linkedSelection != nil) && command.point != nil && !command.isShow && command.verb != "inspect"
        // A bound directory gesture requires both a table entry and a
        // point. Never degrade a missing reference to a pixel double-click.
        let folder: ElementEntry<AXNode>?
        let scoped: ScreenDirectory?
        if let ref = cmd.open_folder, ref.table.hasPrefix("dir_") {
            guard let proof = screenDirectory, proof.token == ref.table, ref.n == 1,
                  supportsScreenDirectory, !seedActions, activeTaskID != nil, cmd.mode == backend.mode.rawValue,
                  proof.backend.mode == backend.mode, backend.held.isEmpty, framesHeld == nil,
                  let original, original == latest, original == proof.mapping,
                  let seq = cmd.frame_seq, invalidThrough.map({seq > $0}) ?? true,
                  cmd.image == nil, cmd.element == nil, cmd.ax_only == nil, cmd.after_click == nil else {
                finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
                return
            }
            scoped = proof
            folder = nil
        } else if let ref = cmd.open_folder {
            scoped = nil
            guard backend.mode == .background || (backend.mode == .drive && config.isPrivate),
                  !seedActions, !directPixels, linkedSelection == nil,
                  cmd.mode == backend.mode.rawValue, cmd.element == nil, cmd.after_click == nil,
                  cmd.ax_only != true, framesHeld == nil, let original, original == latest,
                  Executor.isFolderGesture(command), ref.n > 0,
                  let entry = tables.lookup(table: ref.table, n: ref.n) else {
                finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
                return
            }
            folder = entry
        } else { folder = nil; scoped = nil }
        if let prior = cmd.after_click {
            guard case .type = command, seedActions || directReview, backend.mode == .background,
                  prior == reports.command, framesHeld == nil, let original, original.display == latest?.display,
                  let seq = cmd.frame_seq, invalidThrough.map({ seq > $0 }) ?? true,
                  let base = history.entries.first(where: { $0.seq == seq }),
                  clock.ms(since: base.effectiveTs) <= history.staleMs else {
                finish(cmd, ExecOutcome(ok: false, error: "focus_unverified", via: "none"))
                return
            }
            frameDeadline = base.effectiveTs + history.staleMs / 1000
        } else if directPixels, let point = command.point {
            guard let seq = cmd.frame_seq, let original, original == latest,
                  framesHeld == nil, invalidThrough.map({ seq > $0 }) ?? true,
                  cmd.target.map({ $0.x == Double(point.x) && $0.y == Double(point.y) &&
                      ($0.display == nil || $0.display == original.display.id) }) ?? true,
                  let verified = verifiedTime(seq), clock.ms(since: verified) <= history.staleMs else {
                finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
                return
            }
            frameDeadline = verified + history.staleMs / 1000
        } else {
            frameDeadline = nil
        }
        if command.element != nil {
            runElement(cmd, command, backend: backend, ticket: ticket)
            return
        }
        if case .copyRegion = command {
            // No screen point to act on, so no stale check: the picture is the
            // frame region the model chose, cut by the brain.
            let out = backend.copyPicture(cmd.image.flatMap { Data(base64Encoded: $0.png) })
            if out.ok { showCopy(command, mapping: mapping) }
            finish(cmd, out)
            return
        }
        // inspect posts no input, and the brain cuts its zoom from the turn's
        // own frame: a screen that changed since is not a reason to fail it
        // (public #938).
        let readsItsFrame: Bool = { if case .inspect = command { return true } else { return false } }()
        if !readsItsFrame, let pt = command.point, history.isStale(seq: cmd.frame_seq, now: clock.now(), point: pt) {
            finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
            return
        }
        // Never block the serial input queue (and therefore Stop) on a wait.
        if case .wait(let ms) = command {
            let remainingMs: Int
            if case .allow(let rem) = gateVerdict, let rem {
                remainingMs = rem
            } else {
                remainingMs = FinalReviewGate.deductWaitCredit(waitMs: ms, elapsedCreditMs: cmd.elapsed_credit_ms)
            }
            if remainingMs == 0 {
                finish(cmd, ExecOutcome(ok: true, via: "noop", postedAt: clock.now()))
                return
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(remainingMs)) { [weak self] in
                guard let self, self.generation == ticket else { return }
                self.finish(cmd, ExecOutcome(ok: true, via: "noop", postedAt: self.clock.now()))
            }
            return
        }
        if command.isShow && scoped == nil {
            // The executor checks the mode and posts nothing.
            let out = backend.execute(command, mapping: mapping)
            if out.ok, case .draw(let d) = command {
                runDraw(cmd, d, mapping: mapping, element: nil, ticket: ticket)
                return
            }
            if out.ok { show(command, mapping: mapping, outcome: out) }
            finish(cmd, out)
            return
        }
        let acting = directReview && (backend.mode == .drive || backend.mode == .background)
        let reviewAct = acting && config.confirmations
        let checkPatch = acting && ["click", "double", "drag", "scroll", "move"].contains(command.verb)
        let isPointerReviewAction = LocalAXGuard.needsPointerReview(command)
        let isHoldMouse: Bool = { if case .holdMouse = command { return true } else { return false } }()
        let clickTargetCommand = acting && isPointerReviewAction
        let movesBeforePress = acting && ["click", "double", "drag"].contains(command.verb)
        let reviewClick = reviewAct && isPointerReviewAction
        let keyChordRisk: String? = {
            guard reviewAct else { return nil }
            let held = Set(backend.held.keys)
            switch command {
            case .press(let keys): return LocalAXGuard.matchRiskKeyChord(keys: keys, held: held)
            case .hold(let key): return LocalAXGuard.matchRiskKeyChord(keys: [key], held: held)
            default: return nil
            }
        }()
        let sendChordRisk: String? = {
            guard reviewAct, keyChordRisk == nil else { return nil }
            let held = Set(backend.held.keys)
            switch command {
            case .press(let keys): return LocalAXGuard.matchSendKeyChord(keys: keys, held: held)
            case .hold(let key): return LocalAXGuard.matchSendKeyChord(keys: [key], held: held)
            default: return nil
            }
        }()
        let reviewFocusKey = reviewAct && keyChordRisk == nil && sendChordRisk == nil
            && LocalAXGuard.needsFocusReview(command, held: Set(backend.held.keys))
        let isReturnSubmit = (reviewFocusKey || sendChordRisk != nil)
            && LocalAXGuard.isReturnSubmit(command, held: Set(backend.held.keys))
        let point: CGPoint? = {
            guard clickTargetCommand else { return nil }
            if isHoldMouse {
                if backend.mode == .drive {
                    let cur = backend.pointerLocation()
                    return CGPoint(x: cur.x, y: cur.y)
                }
                return backend.lastPoint
            }
            return command.point.flatMap { p in
                mapping.map { m in
                    let g = m.toGlobal(Double(p.x), Double(p.y))
                    return CGPoint(x: g.x, y: g.y)
                }
            }
        }()
        let dragDropPoint: CGPoint? = {
            guard clickTargetCommand, case .drag(_, _, let x2, let y2) = command, let m = mapping else { return nil }
            let g = m.toGlobal(Double(x2), Double(y2))
            return CGPoint(x: g.x, y: g.y)
        }()
        let focusPID = linkedFocusPID
        let focusReadAt = lastFocusReadAt
        let knownHighRiskDialog: Bool = {
            guard (reviewClick || reviewFocusKey), let f = lastFocus,
                  lastFocusAfter == reports.command, let focusReadAt,
                  clock.now() - focusReadAt <= Self.focusHintLifetime else { return false }
            let snap = AXTargetSnapshot(role: f.role, title: f.title, dialog: f.context)
            return LocalAXGuard.matchRiskKeyword(in: snap, forReturnSubmit: isReturnSubmit) != nil
        }()
        if let preApproved, preApproved.isClick, !preApproved.matchesPoints(point, drop: dragDropPoint) {
            finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
            finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
            return
        }
        if checkPatch {
            guard let seq = cmd.frame_seq, let original, original.display == latest?.display, framesHeld == nil,
                  invalidThrough.map({ seq > $0 }) ?? true, command.point != nil else {
                finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
                return
            }
        } else if reviewFocusKey || keyChordRisk != nil || sendChordRisk != nil || (reviewClick && isHoldMouse) {
            if let seq = cmd.frame_seq {
                guard let original, original.display == latest?.display, framesHeld == nil,
                      invalidThrough.map({ seq > $0 }) ?? true else {
                    finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
                    return
                }
            } else if framesHeld != nil {
                finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
                return
            }
        }
        // Keep the process lifetime even if AX timed out and there is no
        // element to compare. A reused PID cannot inherit a prior approval.
        @Sendable func reviewRecipient() -> ProcessIdentity? {
            if let point { return backend.clickProcess(at: point) }
            if let bound = backend.boundTarget() { return bound }
            let pid = backend.mode == .background
                ? backend.targetPID(at: nil, waitForLaunch: false) : backend.frontmostPID()
            return pid.flatMap(backend.processIdentity)
        }
        enum LocalReviewState {
            case unchecked
            case approved(AXTargetSnapshot?, DragReview?)
            case tokenApproved(AXTargetSnapshot?, DragReview?)
        }
        // Keep the original ticket and frame across the prompt. No command
        // has entered Executor yet, and neither queue waits for the user.
        @Sendable func dispatch(_ reviewState: LocalReviewState, process: ProcessIdentity? = nil) {
            guard self.generation == ticket else { return }
            let approvedSnapshot: AXTargetSnapshot?
            let approvedDrag: DragReview?
            let wasApproved: Bool
            let isTokenApproval: Bool
            switch reviewState {
            case .unchecked:
                wasApproved = false
                approvedSnapshot = nil
                approvedDrag = nil
                isTokenApproval = false
            case .approved(let snap, let drag):
                wasApproved = true
                approvedSnapshot = snap
                approvedDrag = drag
                isTokenApproval = false
            case .tokenApproved(let snap, let drag):
                wasApproved = true
                approvedSnapshot = snap
                approvedDrag = drag
                isTokenApproval = true
            }
            let scopedClick = backend.mode == .background || self.config.isPrivate
            let recipient = reviewClick || reviewFocusKey || keyChordRisk != nil || sendChordRisk != nil ? reviewRecipient() : nil
            let owner = scopedClick && clickTargetCommand && command.point != nil ? (recipient ?? reviewRecipient()) : nil
            func inspectPointer(_ targetPt: CGPoint) -> AXReadOutcome {
                if scopedClick {
                    guard let targetOwner = owner ?? recipient, process == nil || targetOwner == process else {
                        return .empty
                    }
                    return self.readAppClickOutcome(targetOwner.pid, targetPt)
                }
                return self.readClickOutcome(targetPt)
            }
            let axOutcome: AXReadOutcome
            let dragReview: DragReview?
            if reviewClick, let point, let dropPoint = dragDropPoint {
                let receiver = backend.clickProcess(at: dropPoint)
                let source = inspectPointer(point)
                let destination: AXReadOutcome
                if scopedClick {
                    destination = receiver.map { self.readAppClickOutcome($0.pid, dropPoint) } ?? .empty
                } else {
                    destination = self.readClickOutcome(dropPoint)
                }
                dragReview = DragReview(source: source, destination: destination, receiver: receiver)
            } else {
                dragReview = nil
            }
            if let dragReview {
                axOutcome = dragReview.reviewOutcome
            } else if wasApproved && !isTokenApproval && approvedSnapshot == nil {
                // A legacy modal approval with no AX evidence need not repeat the timeout.
                axOutcome = .empty
            } else if reviewClick, let point {
                axOutcome = inspectPointer(point)
            } else if reviewFocusKey || sendChordRisk != nil || keyChordRisk != nil {
                if self.config.isPrivate, let bound = backend.boundTarget() {
                    axOutcome = self.readAppFocusedOutcome(bound.pid)
                } else if backend.mode == .background, let pid = backend.targetPID(at: nil, waitForLaunch: false) {
                    axOutcome = self.readAppFocusedOutcome(pid)
                } else {
                    axOutcome = self.readFocusedOutcome()
                }
            } else {
                axOutcome = .empty
            }
            let target = axOutcome.snapshot
            guard self.generation == ticket else { return }
            let failClosedOnAXFailure = LocalAXGuard.shouldFailClosedOnAXFailure(
                sensitiveIntent: cmd.sensitive_intent == true,
                hasHighRiskDialog: knownHighRiskDialog && (focusPID == nil || recipient?.pid == focusPID)
                    && focusReadAt.map { self.clock.now() - $0 <= Self.focusHintLifetime } == true
            )
            // Keep patch freshness enabled for tokenApproved too: cmd.frame_seq is the fresh post-approval
            // frame, so pre-pause caret blinks are unaffected while mouseMove->mouseDown hover hijacks are caught.
            let validatePatch = checkPatch || (frameDeadline != nil && directPixels)
            var checkedSeq: UInt32?
            func patchIsCurrent(afterMove: Bool = false) -> Bool {
                guard validatePatch else { return true }
                guard let seq = cmd.frame_seq, let mapping else { return false }
                let snapshot = self.history
                guard let last = snapshot.latest?.seq else { return false }
                if checkedSeq == last { return true }
                guard Self.liveTargetsUnchanged(command, since: seq, mapping: mapping,
                                                history: snapshot, afterMove: afterMove) else {
                    return false
                }
                checkedSeq = last
                return true
            }
            func requireConfirm(summary: String, refusalError: String = "local_ax_guard_cancelled",
                                snapshot: AXTargetSnapshot?) {
                let summary = dragReview?.riskSummary ?? summary
                if cmd.confirm_handoff == true {
                    let token = "cfm_" + UUID().uuidString.replacingOccurrences(of: "-", with: "")
                    self.pendingConfirmApproval = PendingConfirmApproval(
                        token: token,
                        command: command,
                        mode: backend.mode,
                        heldKeys: Set(backend.held.keys),
                        line: cmd.line,
                        displayID: mapping?.display.id,
                        folder: cmd.open_folder,
                        globalPoint: point,
                        dropPoint: dragDropPoint,
                        surface: surface,
                        recipient: recipient,
                        snapshot: snapshot,
                        drag: dragReview,
                        isClick: reviewClick,
                        createdAt: self.clock.now()
                    )
                    let handoff = ExecOutcome(
                        ok: false,
                        error: "local_ax_guard_confirm",
                        via: "none",
                        observed: [
                            "posted": "0",
                            "confirm_token": token,
                            "confirm_summary": summary,
                        ]
                    )
                    self.onMainIfCurrent(ticket) { session in
                        session.finish(cmd, handoff)
                    }
                    return
                }
                self.onMainIfCurrent(ticket) { session in
                    session.askForLocalReview(cmd, summary: summary, surface: surface, ticket: ticket,
                                              refusalError: refusalError) {
                        session.work.async { dispatch(.approved(snapshot, dragReview), process: recipient) }
                    }
                }
            }
            // If an earlier AX timeout (nil snapshot) has now resolved to a newly revealed high-risk target
            // (e.g. "永久删除") that the user never saw in the timeout prompt, refuse to execute under the old token.
            let resolvedToUnseenHighRisk: Bool = {
                guard isTokenApproval, approvedSnapshot == nil, (reviewClick || reviewFocusKey),
                      let target else { return false }
                return LocalAXGuard.matchRiskKeyword(in: target, forReturnSubmit: isReturnSubmit) != nil
            }()
            let out: ExecOutcome
            if wasApproved && (process == nil || process != recipient || approvedDrag != dragReview ||
                (dragReview != nil && dragReview?.receiver == nil)) {
                self.finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
                out = ExecOutcome(ok: false, error: "stale_target", via: "none")
            } else if resolvedToUnseenHighRisk {
                self.finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
                out = ExecOutcome(ok: false, error: "stale_target", via: "none")
            } else if reviewClick && ((scopedClick && command.point != nil && owner == nil) || self.surfaceEpoch != surface ||
                (wasApproved && approvedSnapshot != nil && target != approvedSnapshot)) {
                self.finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
                out = ExecOutcome(ok: false, error: "stale_target", via: "none")
            } else if !patchIsCurrent() {
                self.finalReviewGate.recordVeto(.gate3SurfaceMutation)
                out = ExecOutcome(ok: false, error: "stale_target", via: "none")
            } else if (reviewFocusKey || keyChordRisk != nil || sendChordRisk != nil) && (self.surfaceEpoch != surface ||
                (wasApproved && target != approvedSnapshot)) {
                self.finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
                out = ExecOutcome(ok: false, error: "stale_target", via: "none")
            } else if let selected = self.config.linkedDisplays, command.verb != "release",
               self.inventory() != selected.layout || self.surfaceEpoch != surface {
                self.finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
                out = ExecOutcome(ok: false, error: "stale_target", via: "none")
            } else if let frameDeadline, let mapping, cmd.frame_seq != nil,
               !self.displayStillShared(mapping.display) ||
                self.surfaceEpoch != surface || (!wasApproved && self.clock.now() > frameDeadline) {
                self.finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
                out = ExecOutcome(ok: false, error: "stale_target", via: "none")
            } else if !wasApproved, (reviewClick || reviewFocusKey), axOutcome.isFailure, failClosedOnAXFailure {
                // Fail-closed on 50 ms AX IPC timeout or unavailable AX only when
                // the intent is sensitive or a high-risk confirmation dialog is active.
                let isTimeout = axOutcome == .timedOut
                let summary: String
                if isTimeout {
                    summary = reviewClick
                        ? tr("敏感操作下辅助功能检测超时（50ms），无法确认点击目标，仍要点击吗？",
                             "Accessibility check timed out (50 ms) during a sensitive or high-risk action. Click anyway?")
                        : tr("敏感操作下辅助功能检测超时（50ms），无法确认当前焦点，仍要执行按键吗？",
                             "Accessibility check timed out (50 ms) during a sensitive or high-risk action. Continue?")
                } else {
                    summary = reviewClick
                        ? tr("敏感操作下辅助功能暂不可用，无法确认点击目标，仍要点击吗？",
                             "Accessibility is unavailable during a sensitive or high-risk action and could not verify the click target. Click anyway?")
                        : tr("敏感操作下辅助功能暂不可用，无法确认当前焦点，仍要执行按键吗？",
                             "Accessibility is unavailable during a sensitive or high-risk action and could not verify the focused control. Continue?")
                }
                let failureCode = isTimeout ? "local_ax_guard_timeout" : "local_ax_guard_cancelled"
                requireConfirm(summary: summary, refusalError: failureCode, snapshot: nil)
                return
            } else if !wasApproved, let chord = keyChordRisk {
                let summary = tr("要执行删除快捷键（\(chord)）吗？", "Run delete shortcut (\(chord))?")
                requireConfirm(summary: summary, snapshot: target)
                return
            } else if !wasApproved, let chord = sendChordRisk {
                let summary = tr("要执行发送快捷键（\(chord)）吗？", "Run send shortcut (\(chord))?")
                requireConfirm(summary: summary, snapshot: target)
                return
            } else if !wasApproved, (reviewClick || reviewFocusKey),
                      let target, let keyword = LocalAXGuard.matchRiskKeyword(in: target, forReturnSubmit: isReturnSubmit) {
                let summary = reviewClick
                    ? tr("要点击含「\(keyword)」的控件吗？", "Click the control containing “\(keyword)”?")
                    : (keyword == "发送"
                        ? tr("即将按回车发送消息，确认发送吗？", "Press Return to send this message?")
                        : tr("当前焦点含「\(keyword)」，确认执行按键操作吗？",
                             "The focused control involves “\(keyword)”. Continue with this key press?"))
                requireConfirm(summary: summary, snapshot: target)
                return
            } else if !wasApproved, (reviewClick || reviewFocusKey),
                      failClosedOnAXFailure, LocalAXGuard.isGenericOrEmpty(target, forReturnSubmit: isReturnSubmit) {
                let defaultName = isReturnSubmit ? target?.defaultButton ?? "" : ""
                let label = (defaultName.isEmpty ? target?.nameText ?? "" : defaultName)
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                let summary: String
                if !label.isEmpty {
                    summary = reviewClick
                        ? tr("当前指令涉及敏感操作，确认点击「\(label)」吗？",
                             "This request is sensitive. Confirm clicking “\(label)”?")
                        : tr("当前指令涉及敏感操作，确认对「\(label)」执行按键操作吗？",
                             "This request is sensitive. Confirm key press on “\(label)”?")
                } else {
                    summary = reviewClick
                        ? tr("当前指令涉及敏感操作且目标缺少明确文字，确认点击吗？",
                             "This request is sensitive and the target has no clear label. Click anyway?")
                        : tr("当前指令涉及敏感操作且无法识别当前焦点，确认执行按键操作吗？",
                             "This request is sensitive and the focused control has no clear label. Continue?")
                }
                requireConfirm(summary: summary, snapshot: target)
                return
            } else if let staleErr = self.finalReviewGate.checkTemporalAndEpoch(
                frameTs: cmd.frame_ts, capturedTs: frameCapturedTs, epoch: cmd.epoch, recordEpoch: false
            ).errorCode {
                out = ExecOutcome(ok: false, error: staleErr, via: "none")
            } else {
                guard self.generation == ticket, !self.hasPendingTakeoverStop else { return }
                let postedBefore = backend.postedCount
                var buttonPressedOnce = false
                let preDispatchCheck: () -> String? = { [weak self] in
                    guard let self else { return "stale_context" }
                    if self.generation != ticket || self.hasPendingTakeoverStop { return "stale_context" }
                    if self.surfaceEpoch != surface && needsView { return "stale_target" }
                    if backend.held.button != nil { buttonPressedOnce = true }
                    // A hover can open a popup between move and down. Check again until the
                    // first button press lands. Once click 1 of a double-click has pressed
                    // and highlighted the target, never veto click 2 against the pre-click frame.
                    if backend.postedCount == postedBefore || (validatePatch && !buttonPressedOnce && backend.held.button == nil) {
                        // Recheck after AX and any queued work, up to the
                        // first actual press. Never interrupt a needed release.
                        if let preApproved, !preApproved.isCurrent(
                            at: self.clock.now(), mode: backend.mode, surface: self.surfaceEpoch
                        ) { return "stale_target" }
                        // Discovery itself can outlive the original receiver.
                        if recipient != nil && reviewRecipient() != recipient { return "stale_target" }
                        if let approvedDrag, let dropPoint = dragDropPoint,
                           backend.clickProcess(at: dropPoint) != approvedDrag.receiver { return "stale_target" }
                        let afterMove = movesBeforePress && backend.postedCount == postedBefore + 1
                        if !patchIsCurrent(afterMove: afterMove) {
                            self.finalReviewGate.recordVeto(.gate3SurfaceMutation)
                            return "stale_target"
                        }
                    }
                    return self.finalReviewGate.checkTemporalAndEpoch(
                        frameTs: cmd.frame_ts, capturedTs: frameCapturedTs, epoch: cmd.epoch, recordEpoch: false
                    ).errorCode
                }
                if let scoped {
                    if self.surfaceEpoch == surface, self.displayStillShared(scoped.mapping.display),
                       preDispatchCheck() == nil {
                        out = scoped.perform(command, preDispatchCheck: preDispatchCheck)
                    } else {
                        out = ExecOutcome(ok: false, error: preDispatchCheck() ?? "stale_target", via: "none")
                    }
                } else {
                    out = backend.execute(command, mapping: mapping, directPixels: directPixels,
                                      commandID: liveID, afterClick: cmd.after_click,
                                      folder: folder, reviewedProcess: owner, singleWindow: windowCheck,
                                      preDispatchCheck: preDispatchCheck)
                }
            }
            let show = scoped != nil && command.isShow
            self.onMainIfCurrent(ticket) { session in
                if out.ok, show { session.show(command, mapping: mapping, outcome: out) }
                session.finish(cmd, out)
            }
        }
        if let preApproved {
            work.async { dispatch(.tokenApproved(preApproved.snapshot, preApproved.drag), process: preApproved.recipient) }
        } else {
            work.async { dispatch(.unchecked) }
        }
    }

    // A stop can retire the command between the worker's check and the UI callback.
    private func onMainIfCurrent(_ ticket: UUID, _ apply: @escaping @MainActor (ClientSession) -> Void) {
        DispatchQueue.main.async {
            guard self.generation == ticket else { return }
            apply(self)
        }
    }

    private func askForLocalReview(_ cmd: WireCommand, summary: String, surface: UUID, ticket: UUID,
                                   refusalError: String = "local_ax_guard_cancelled",
                                   proceed: @escaping () -> Void) {
        let refusal = ExecOutcome(ok: false, error: refusalError, via: "none")
        guard let model = overlay?.model, model.confirm == nil, needsDirectReview(cmd) else {
            finalReviewGate.recordVeto(.gate4HighRiskSemantic)
            finish(cmd, refusal)
            return
        }
        let id = UUID().uuidString
        let seconds = max(1, Self.confirmWait(requested: LocalAXGuard.defaultCountdown, limit: confirmCountdown))
        localReview = (id, { [weak self] ok in
            guard let self, self.generation == ticket else { return }
            let frameMatches: Bool
            if let seq = cmd.frame_seq {
                frameMatches = self.frames[seq].map { $0.display == self.latest?.display } ?? false
            } else {
                frameMatches = self.surfaceEpoch == surface
            }
            if ok, self.needsDirectReview(cmd), frameMatches {
                proceed()
            } else {
                self.finalReviewGate.recordVeto(.gate4HighRiskSemantic)
                self.finish(cmd, refusal)
            }
        })
        model.requestConfirm(id: id, summary: summary, countdown: seconds, manualOnly: true)
        events.confirmationShown(ConfirmRequest(confirmID: id, cmdID: cmd.cmd_id, summary: summary, countdown: seconds))
        DispatchQueue.main.asyncAfter(deadline: .now() + seconds) { [weak self] in
            guard let self, self.localReview?.id == id else { return }
            if self.overlay?.model.confirm?.id == id {
                self.overlay?.model.answerConfirm(false)
            } else {
                self.localReview = nil
                self.finish(cmd, refusal)
            }
        }
    }

    /// What the brain gets for one command: `error` and `observed` only,
    /// never `localNote`.
    /// `press #N` and friends: resolve N in the table the brain named, then
    /// re-read and act on the executor's queue (never on the main thread).
    func runElement(_ cmd: WireCommand, _ command: Command, backend: Executor, ticket: UUID) {
        let frameCapturedTs = cmd.frame_seq.flatMap { history.effectiveTs(for: $0) }
        let checkElementGate: () -> String? = { [weak self] in
            guard let self else { return "stale_context" }
            return self.finalReviewGate.checkTemporalAndEpoch(
                frameTs: cmd.frame_ts, capturedTs: frameCapturedTs, epoch: cmd.epoch, recordEpoch: false
            ).errorCode
        }
        if let ref = cmd.element, ref.table.hasPrefix("ui_") {
            defer { controlToken = nil }
            guard ref.n == command.element, controlToken == ref.table, userDirectoryTask, activeTaskID != nil,
                  let rows = visibleControls, rows.token == ref.table, !takeoverPending, !seedActions,
                  let row = rows.entries.first(where: { $0.info.n == ref.n }),
                  let mapping = latest, framesHeld == nil, !stopped,
                  !config.isPrivate || capturer?.bound?.pid == row.snapshot.pid else {
                finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
                return
            }
            let surface = surfaceEpoch
            work.async { [weak self] in
                guard let self, self.generation == ticket, !self.hasPendingTakeoverStop else { return }
                let outcome: ExecOutcome
                if let err = checkElementGate() {
                    outcome = ExecOutcome(ok: false, error: err, via: "none")
                } else {
                    outcome = backend.executeElement(command, node: row.ref, expected: row.snapshot, mapping: mapping,
                        axOnly: true, visibleOnly: true, isCurrent: { self.generation == ticket && !self.hasPendingTakeoverStop && self.surfaceEpoch == surface && checkElementGate() == nil })
                }
                DispatchQueue.main.async {
                    guard self.generation == ticket, !self.hasPendingTakeoverStop else { return }
                    if outcome.ok, command.isShow { self.show(command, mapping: mapping, outcome: outcome) }
                    self.finish(cmd, outcome)
                }
            }
            return
        }
        guard let ref = cmd.element, ref.n == command.element, let entry = tables.lookup(table: ref.table, n: ref.n) else {
            // An unknown or dropped table: the brain replans on a newer one.
            finish(cmd, ExecOutcome(ok: false, error: "stale_target", via: "none"))
            return
        }
        let mapping = latest
        work.async { [weak self] in
            // Stopped while this waited on the queue: post nothing.
            guard let self, self.generation == ticket, !self.hasPendingTakeoverStop else { return }
            let out: ExecOutcome
            if let err = checkElementGate() {
                out = ExecOutcome(ok: false, error: err, via: "none")
            } else {
                out = backend.executeElement(command, node: entry.ref, expected: entry.snapshot, mapping: mapping,
                                             axOnly: cmd.ax_only == true, isCurrent: { self.generation == ticket && !self.hasPendingTakeoverStop && checkElementGate() == nil })
            }
            DispatchQueue.main.async {
                guard self.generation == ticket, !self.hasPendingTakeoverStop else { return }
                if out.ok, case .draw(let d) = command, let area = out.area {
                    self.runDraw(cmd, d, mapping: mapping, element: (entry.ref, area), ticket: ticket)
                    return
                }
                if out.ok, command.isShow { self.show(command, mapping: mapping, outcome: out) }
                self.finish(cmd, out)
            }
        }
    }

    func commandResult(_ cmd: WireCommand, _ out: ExecOutcome) -> CommandResult {
        CommandResult(cmdID: cmd.cmd_id, ok: out.ok, at: out.postedAt ?? clock.now(), error: out.error, observed: out.observedJSON)
    }

    func finish(_ cmd: WireCommand, _ out: ExecOutcome) {
        guard inFlight?.cmd_id == cmd.cmd_id else { return }  // NACKed meanwhile
        inFlight = nil
        // A queued keystroke may depend on focus from this click.
        if needsDirectReview(cmd), !out.ok, !queue.isEmpty {
            let skipped = queue
            queue.removeAll()
            let stale = ExecOutcome(ok: false, error: "stale_target", via: "none")
            send(EventType.commandResults, CommandResults(results: skipped.map { commandResult($0, stale) }))
        }
        busy = !queue.isEmpty
        reports.finished(cmd.cmd_id, at: clock.now())
        send(EventType.commandResults, CommandResults(results: [commandResult(cmd, out)]))
        if out.ok, out.observed["open"] == "app" {
            publishState(force: true)
        }
        if skydiveSamplingActive {
            let realAction = out.ok && out.via != "noop" && out.via != "overlay" && out.via != "none"
            capturer?.noteSkydiveBoundary(after: realAction ? (out.postedAt ?? clock.now()) : nil,
                                          allowUnchanged: realAction)
        }
        // The local note may name another app: log and show it, never send it.
        // While the model may see StarDive the pill can land in a frame, so
        // it then shows the error without the name.
        if let note = out.localNote {
            events.log("cmd \(cmd.cmd_id): \(note)")
            let sharedNote = out.error == "read_only_display"
                ? tr("请指定操作屏。参考屏只能读取。", "Choose the input display.")
                : "Blocked by another app"
            overlay?.model.showError(config.capture.includeOwnWindows ? sharedNote : note)
        }
        events.commandDone(cmd, out)
        if !queue.isEmpty {
            DispatchQueue.main.async { [weak self] in self?.pump() }
        }
    }

    // MARK: - Stop paths

    private func showStoppedHint() {
        // The pill can change during one stop, or stay the same across two stops.
        guard let model = overlay?.model else { return }
        let announce = !announcedStopHint
        announcedStopHint = true
        model.showStoppedHint(announce: announce)
    }

    /// Global shortcuts exempted from drive-mode takeover interruption so
    /// toggling mic mute or invoking task controls never causes an accidental NACK.
    public var exemptShortcuts: [Shortcut] = []
    /// Grace window while holding modifiers that are a prefix of an exempt shortcut.
    var muteModifierGrace: TimeInterval = 0.35
    /// Upper bound on holding `pump()` while waiting for an exempt shortcut's modifier key-up.
    var exemptReleaseCap: TimeInterval = 0.8
    /// Tests replace this to simulate whether a screen coordinate hits StarDive's own island window.
    var ownWindowCheck: ((Double, Double) -> Bool)?
    /// Window number of StarDive's floating Agent Island panel (kept for compatibility).
    public var islandWindowNumber: (() -> Int?)?
    /// Pure-memory cached Quartz-global rect of StarDive's floating Agent Island panel
    /// (updated on main thread by `IslandPanel` on show/hide/move/resize) so `CGEventTap`
    /// never performs synchronous WindowServer IPC (`NSWindow.windowNumber(at:...)`).
    public var cachedIslandRect: () -> CGRect? = { OwnWindows.islandFrameSnapshot }
    private let emergencyReleaseQueue = DispatchQueue(
        label: "com.starixs.StarDive.emergency-release",
        qos: .userInteractive
    )
    private var pendingMuteModifierWork: DispatchWorkItem?
    private var exemptReleaseCapWork: DispatchWorkItem?
    private var exemptShortcutAwaitingModifierRelease = false
    private var muteModifierSuppressedUntil: Double = 0
    private var muteModifierHoldActive = false

    var isExemptModifierHoldActive: Bool { muteModifierHoldActive }

    private func isOwnIslandWindowPoint(x: Double, y: Double) -> Bool {
        let pt = CGPoint(x: x, y: y)
        if overlay?.model.pillRect?.contains(pt) == true { return true }
        if let ownWindowCheck { return ownWindowCheck(x, y) }
        if let islandRect = cachedIslandRect(), islandRect.contains(pt) { return true }
        if OwnWindows.snapshot().takingClicks.contains(where: { $0.contains(pt) }) { return true }
        return false
    }

    // The listen-only tap runs before AppKit delivers the approval click.
    // While waiting, allow pointing at the card and clicking our own UI.
    // Outside clicks, drags, scrolling, typing and Escape still interrupt.
    func isReviewInteraction(_ decision: InputArbiter.Decision, _ input: ObservedInput) -> Bool {
        guard decision == .interrupt, let review = localReview,
              overlay?.model.confirm?.id == review.id else { return false }
        if input.kind == .mouseMove { return true }
        guard input.kind == .mouseDown, let x = input.x, let y = input.y else { return false }
        return isOwnIslandWindowPoint(x: x, y: y)
    }

    /// Clicking (or nudging the pointer inside) StarDive's own island controls
    /// such as Mute/Unmute must not count as taking over the target app.
    /// Moving or clicking outside the island (including Settings/History) still interrupts immediately.
    func isOwnIslandInteraction(_ decision: InputArbiter.Decision, _ input: ObservedInput) -> Bool {
        guard decision == .interrupt,
              (input.kind == .mouseDown || input.kind == .mouseMove),
              let x = input.x, let y = input.y else { return false }
        return isOwnIslandWindowPoint(x: x, y: y)
    }

    private func releaseExemptModifierHold() {
        exemptReleaseCapWork?.cancel()
        exemptReleaseCapWork = nil
        if muteModifierHoldActive {
            muteModifierHoldActive = false
            DispatchQueue.main.async { [weak self] in self?.pump() }
        }
    }

    private func armExemptModifierGrace() {
        muteModifierHoldActive = true
        pendingMuteModifierWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.pendingMuteModifierWork != nil else { return }
            self.pendingMuteModifierWork = nil
            self.muteModifierHoldActive = false
            guard !self.closed else { return }
            guard self.acceptsTakeover else {
                self.pump()
                return
            }
            let now = self.clock.now()
            self.finalReviewGate.recordInterrupt(at: now, advanceEpoch: false)
            self.executor.cancel()
            self.userInput(.interrupt, at: now, alreadyRecorded: true)
        }
        pendingMuteModifierWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + muteModifierGrace, execute: work)
    }

    /// Called synchronously by `GlobalShortcutTap` when Left Shift enters lazy
    /// deferral during Drive mode so `muteModifierGrace` (0.35s) arms and holds
    /// `pump()` even when `GlobalShortcutTap` sits ahead of `UserInputTap`.
    /// No-op in non-takeover modes (e.g. Background) or when idle.
    public func noteExemptModifierPrefixDown() {
        guard !closed, acceptsTakeover, !exemptShortcuts.isEmpty else { return }
        guard !exemptShortcutAwaitingModifierRelease, pendingMuteModifierWork == nil else { return }
        armExemptModifierGrace()
    }

    /// Called synchronously when `GlobalShortcutTap` swallows a shortcut chord's
    /// modifier key-up (or resets) so `pump()` resumes immediately even if the
    /// listen-only `UserInputTap` sits downstream and never sees that key-up.
    public func noteExemptModifierReleased() {
        pendingMuteModifierWork?.cancel()
        pendingMuteModifierWork = nil
        exemptShortcutAwaitingModifierRelease = false
        muteModifierSuppressedUntil = 0
        releaseExemptModifierHold()
    }

    /// Called synchronously by global shortcut handlers right as an exempted
    /// shortcut fires so the preceding modifier prefix never interrupts a
    /// running foreground task, and `pump()` stays held until the modifier key
    /// releases (preventing Shift+Click) with a bounded safety cap.
    public func noteExemptShortcutTriggered(modifiersStillHeld: Bool = true) {
        pendingMuteModifierWork?.cancel()
        pendingMuteModifierWork = nil
        muteModifierSuppressedUntil = clock.now() + 2.0
        if modifiersStillHeld {
            exemptShortcutAwaitingModifierRelease = true
            muteModifierHoldActive = true
            exemptReleaseCapWork?.cancel()
            let cap = DispatchWorkItem { [weak self] in
                guard let self, self.exemptReleaseCapWork != nil else { return }
                self.exemptReleaseCapWork = nil
                self.exemptShortcutAwaitingModifierRelease = false
                self.releaseExemptModifierHold()
            }
            exemptReleaseCapWork = cap
            DispatchQueue.main.asyncAfter(deadline: .now() + exemptReleaseCap, execute: cap)
        } else {
            exemptShortcutAwaitingModifierRelease = false
            releaseExemptModifierHold()
        }
    }

    func handleTakeoverDecision(_ decision: InputArbiter.Decision, _ input: ObservedInput, dispatchAsync: Bool = false) {
        if isReviewInteraction(decision, input) || isOwnIslandInteraction(decision, input) {
            return
        }
        if decision == .interrupt, !exemptShortcuts.isEmpty {
            if input.kind == .keyDown, let code = input.keyCode {
                let matched = exemptShortcuts.first { s in
                    if let raw = input.rawFlags {
                        return s.matchesEventTap(keyCode: code, rawFlags: raw)
                    }
                    let mask = s.cgModifierFlags
                    let effective = (input.flags ?? 0) & Shortcut.significantModifierMask
                    return code == s.keyCode && (mask == 0 || pendingMuteModifierWork != nil || effective == mask)
                }
                if let matched {
                    noteExemptShortcutTriggered(modifiersStillHeld: matched.cgModifierFlags != 0)
                    return
                }
            }
            if input.kind == .flagsChanged, let flags = input.flags {
                let effective = flags & Shortcut.significantModifierMask
                let now = clock.now()
                let inReleaseWindow = exemptShortcutAwaitingModifierRelease || now <= muteModifierSuppressedUntil
                if inReleaseWindow {
                    if effective == 0 {
                        exemptShortcutAwaitingModifierRelease = false
                        muteModifierSuppressedUntil = 0
                        releaseExemptModifierHold()
                        return
                    }
                    if exemptShortcuts.contains(where: { $0.matchesModifierPrefix(flags: effective, rawFlags: input.rawFlags) }) {
                        return
                    }
                }
                if exemptShortcuts.contains(where: { $0.matchesModifierPrefix(flags: effective, rawFlags: input.rawFlags) }) {
                    armExemptModifierGrace()
                    return
                }
            }
        }
        pendingMuteModifierWork?.cancel()
        pendingMuteModifierWork = nil
        exemptReleaseCapWork?.cancel()
        exemptReleaseCapWork = nil
        exemptShortcutAwaitingModifierRelease = false
        muteModifierHoldActive = false
        muteModifierSuppressedUntil = 0
        // Synchronous pure-memory fence, generation invalidation, and executor
        // cancellation before hopping off the `CGEventTap` callback thread so
        // neither `pump()` nor an in-flight worker can dispatch or clear
        // `executor.cancelled` during the async takeover/release window.
        let recorded = decision == .interrupt || decision == .killAll
        let takeoverToken: UUID?
        if recorded {
            finalReviewGate.recordInterrupt(at: input.time, advanceEpoch: false)
            takeoverToken = generationLock.withLock {
                let next = UUID()
                _generation = next
                _pendingTakeoverTokens.insert(next)
                if decision == .killAll {
                    _emergencyStopPending = true
                }
                return next
            }
            executor.cancel()
        } else {
            takeoverToken = nil
        }
        if dispatchAsync {
            if decision == .killAll {
                // Atomically take & clear held state in pure memory (<2us), post OS
                // keyUp/mouseUp events off the tap thread, and IMMEDIATELY schedule
                // main-thread stop/queue-clear without waiting for slow CGEventPost.
                let releasePlan = executor.takeHeldForRelease()
                let handle = EmergencyReleaseHandle(initialNames: releasePlan.names)
                let exec = executor
                emergencyReleaseQueue.async {
                    exec.postRelease(releasePlan)
                    let extra = exec.releaseAll()
                    handle.complete(extra: extra)
                }
                DispatchQueue.main.async { [weak self] in
                    self?.completeTakeoverOnMain(
                        decision,
                        at: input.time,
                        alreadyRecorded: recorded,
                        takeoverToken: takeoverToken,
                        releaseHandle: handle
                    )
                }
            } else {
                DispatchQueue.main.async { [weak self] in
                    self?.completeTakeoverOnMain(
                        decision,
                        at: input.time,
                        alreadyRecorded: recorded,
                        takeoverToken: takeoverToken,
                        releaseHandle: nil
                    )
                }
            }
        } else {
            let preReleased = decision == .killAll ? executor.releaseAll() : []
            completeTakeoverOnMain(
                decision,
                at: input.time,
                alreadyRecorded: recorded,
                takeoverToken: takeoverToken,
                preReleased: preReleased,
                releaseHandle: nil
            )
        }
    }

    private func completeTakeoverOnMain(
        _ decision: InputArbiter.Decision,
        at eventTime: Double?,
        alreadyRecorded: Bool,
        takeoverToken: UUID?,
        preReleased: [String] = [],
        releaseHandle: EmergencyReleaseHandle?
    ) {
        defer {
            if let takeoverToken {
                generationLock.withLock { _ = _pendingTakeoverTokens.remove(takeoverToken) }
            }
        }
        if decision == .killAll {
            stopped = true
        }
        userInput(
            decision,
            at: eventTime,
            alreadyRecorded: alreadyRecorded,
            preReleased: preReleased,
            releaseHandle: releaseHandle
        )
    }

    /// Direct handler wired to `UserInputTap.onDecision` in `start()`.
    /// Delegates through `handleTakeoverDecision` so own-island and exempt
    /// shortcut filtering runs before recording a hardware takeover interrupt.
    func handleTapDecision(_ d: InputArbiter.Decision, _ input: ObservedInput) {
        handleTakeoverDecision(d, input, dispatchAsync: true)
    }

    func userInput(_ d: InputArbiter.Decision, at eventTime: Double? = nil,
                   alreadyRecorded: Bool = false, preReleased: [String] = [],
                   releaseHandle: EmergencyReleaseHandle? = nil) {
        switch d {
        case .ignore: return
        case .interrupt:
            halt(nack: .userInput, at: eventTime, alreadyRecorded: alreadyRecorded,
                 preReleased: preReleased, releaseHandle: releaseHandle)
        case .killAll:
            stopped = true
            halt(nack: .escape, at: eventTime, alreadyRecorded: alreadyRecorded,
                 preReleased: preReleased, releaseHandle: releaseHandle)
            showStoppedHint()
        }
    }

    /// Cancel even during recognition, before any command has arrived.
    /// Escape remains the emergency stop for both task and microphone.
    public func stopLiveTask() {
        stopSpeaking()
        flushVoice()
        halt(nack: .userInput, forceNack: true)
    }

    public func userStop() {
        stopped = true
        halt(nack: .escape)
    }

    /// Cancel pending work, release held input, tell the brain.
    /// Never blocks the main thread indefinitely if `work` is stuck in a slow AX IPC call:
    /// waits briefly for in-flight execution to drain, then falls back to thread-safe direct release.
    func halt(nack scope: NackScope?, forceNack: Bool = false, at interruptTs: Double? = nil,
              alreadyRecorded: Bool = false, preReleased: [String] = [],
              preservePendingConfirm: Bool = false,
              releaseHandle: EmergencyReleaseHandle? = nil) {
        let fenceTs = interruptTs ?? clock.now()
        pendingMuteModifierWork?.cancel()
        pendingMuteModifierWork = nil
        exemptReleaseCapWork?.cancel()
        exemptReleaseCapWork = nil
        exemptShortcutAwaitingModifierRelease = false
        muteModifierHoldActive = false
        muteModifierSuppressedUntil = 0
        if scope != nil {
            // Preserve exact hardware event timestamp once without speculatively advancing epoch
            // until we confirm an input.nack is actually emitted to the server.
            if !alreadyRecorded {
                finalReviewGate.recordInterrupt(at: fenceTs, advanceEpoch: false)
            }
            initialRequest = nil
        }
        decisionAudio.removeAll()
        let interruptPlan = scope == .userInput && config.interruptsOnInput && (planning || seedResponding) && !takeoverPending
        planning = false
        if scope == nil { overlay?.drawing.store.endDrawingRun() }
        overlay?.model.cancelPreview()  // nothing previewed runs after a stop
        let ids = ([inFlight] + queue.map { Optional($0) }).compactMap { $0?.cmd_id }
        queue.removeAll()
        waitingForDisplay = nil
        insertPending = false
        if scope == .escape {
            if let group = linkedCapture {
                group.paused = true
                group.reset()
                clearLinkedHistory()
            }
            events.stoppedInput()
            invalidateTalk()
            flushVoice()
            escapePressed()
        }
        inFlight = nil
        busy = false
        generation = UUID()
        if let review = localReview, overlay?.model.confirm?.id == review.id {
            overlay?.model.answerConfirm(false)
        } else if scope != nil, overlay?.model.confirm != nil {
            overlay?.model.answerConfirm(false)
        }
        localReview = nil
        if !preservePendingConfirm || scope != nil {
            pendingConfirmApproval = nil
        }
        windowProofs.removeAll()
        readingAnswerID = nil
        reports.discardRead()
        screenDirectory = nil
        directoryHint = nil
        executor.cancel()
        let released: [String]
        if let releaseHandle {
            // `.killAll` already transferred held state to `emergencyReleaseQueue`,
            // which posts OS release events and calls `executor.releaseAll()` off main.
            // Wait only briefly so fast posters finish before `input.nack` without
            // ever blocking the main thread on a slow `CGEventPost` / `postLock`.
            released = preReleased + releaseHandle.waitBounded(timeoutMs: 50)
        } else {
            let sem = DispatchSemaphore(value: 0)
            let releaseBox = ReleaseResultBox()
            let exec = executor
            work.async {
                releaseBox.set(exec.releaseAll())
                sem.signal()
            }
            let laterReleased: [String]
            if sem.wait(timeout: .now() + .milliseconds(150)) == .success {
                laterReleased = releaseBox.get()
            } else {
                // `work` is blocked on a slow external IPC: release held state immediately
                // without freezing the main UI thread. `Executor.releaseAll()` clears held
                // atomically so the queued release later becomes a safe no-op.
                laterReleased = exec.releaseAll()
            }
            released = preReleased + laterReleased
        }
        guard let scope else { return }
        if skydiveSamplingActive, !stopped {
            // Force a fresh post-interrupt frame even on a static screen so subsequent
            // actions after takeover carry a capture timestamp after `fenceTs`.
            capturer?.noteSkydiveBoundary(after: fenceTs, allowUnchanged: true)
        }
        if forceNack || interruptPlan || !ids.isEmpty || scope == .escape || !released.isEmpty {
            if mayTalk && connection.isOpen && (skydive || finalReviewGate.hasObservedEpoch) {
                finalReviewGate.advanceEpochFloor()
            }
            if scope == .userInput {
                if seedLive {
                    awaitingManualInput = false
                    seedReply = .takingOver
                    flushVoice()
                } else {
                    ordinaryTakeover = true
                }
            }
            let id = Envelope.newID()
            if scope == .escape && requiresAudioEndID { pendingEscapeID = id }
            send(EventType.inputNack, InputNack(scope: scope, cmdIDs: ids, released: released), id: id)
            events.log("nack \(scope.rawValue) cmds=\(ids) released=\(released)")
        }
    }

    private final class ReleaseResultBox: @unchecked Sendable {
        private let lock = NSLock()
        private var value: [String] = []
        func set(_ v: [String]) { lock.withLock { value = v } }
        func get() -> [String] { lock.withLock { value } }
    }

    final class EmergencyReleaseHandle: @unchecked Sendable {
        private let lock = NSLock()
        private let done = DispatchSemaphore(value: 0)
        private let initialNames: [String]
        private var extraNames: [String] = []

        init(initialNames: [String]) {
            self.initialNames = initialNames
        }

        func complete(extra: [String]) {
            lock.withLock { extraNames = extra }
            done.signal()
        }

        func waitBounded(timeoutMs: Int) -> [String] {
            _ = done.wait(timeout: .now() + .milliseconds(max(0, timeoutMs)))
            return lock.withLock { initialNames + extraNames }
        }
    }

    /// Release held keys and buttons if the process exits or receives a termination signal.
    /// Uses `DispatchSource.makeSignalSource` instead of calling non-async-signal-safe Swift/CG
    /// APIs inside a raw POSIX `signal()` handler.
    func installCrashRelease() {
        Self.currentLock.withLock { Self._current = self }
        Self.installTerminationHandlersOnce()
    }

    private static let currentLock = NSLock()
    private nonisolated(unsafe) static weak var _current: ClientSession?
    private nonisolated(unsafe) static var handlersInstalled = false
    private nonisolated(unsafe) static var signalSources: [DispatchSourceSignal] = []
    private static let signalQueue = DispatchQueue(label: "com.starixs.StarDive.signals", qos: .userInitiated)

    static var current: ClientSession? {
        currentLock.withLock { _current }
    }

    private static func clearCurrentIf(_ session: ClientSession) {
        currentLock.withLock {
            if _current === session { _current = nil }
        }
    }

    private static func installTerminationHandlersOnce() {
        let shouldInstall: Bool = currentLock.withLock {
            guard !handlersInstalled else { return false }
            handlersInstalled = true
            return true
        }
        guard shouldInstall else { return }
        atexit { ClientSession.current?.executor.releaseAll() }
        var sources: [DispatchSourceSignal] = []
        for sig in [SIGINT, SIGTERM, SIGHUP] {
            signal(sig, SIG_IGN)
            let src = DispatchSource.makeSignalSource(signal: sig, queue: signalQueue)
            src.setEventHandler {
                ClientSession.current?.executor.releaseAll()
                src.cancel()
                signal(sig, SIG_DFL)
                raise(sig)
            }
            src.resume()
            sources.append(src)
        }
        currentLock.withLock { signalSources = sources }
    }
}

/// Records the same coarse state used by the existing half-second publisher.
struct ClientStateReports {
    var last: ClientState?
    var lastSentAt = 0.0
    private(set) var command: String?
    private var refreshAfter: Double?
    private var observation: ProcessIdentity?

    mutating func finished(_ id: String, at now: Double) {
        command = id
        refreshAfter = now + 1.2  // FOCUS_REPORT_LAG_S in server/dispatch.py
        observation = nil
    }

    func needsIdentity(at now: Double) -> Bool {
        guard let refreshAfter else { return false }
        return now >= refreshAfter
    }

    mutating func read(started: Double, app: ProcessIdentity?) {
        observation = needsIdentity(at: started) ? app : nil
    }

    mutating func discardRead() { observation = nil }

    mutating func shouldSend(_ state: ClientState, focusApp: @autoclosure () -> ProcessIdentity?) -> Bool {
        defer { last = state; observation = nil }
        // The brain can discard a report received too soon after a command.
        // Repeat only a new, settled read of the current app and command.
        if let observation, state.ax_focus == nil || state.ax_focus?.after_cmd == command, observation == focusApp() {
            // Retire the check even for a non-text result. Idle sessions
            // should not keep looking up the process on every timer tick.
            refreshAfter = nil
            if let role = state.ax_focus?.role, AXNode.textRoles.contains(role) {
                return true
            }
        }
        return state != last
    }
}

/// Keeps a recent capture separate from the system's permission result.
/// A retry, a hold or a resumed session must supply its own frame.
struct PermissionFrameEvidence {
    private var started = Double.infinity
    private var sample: (seq: UInt32, captured: Double, received: Date)?

    mutating func reset(at time: Double) {
        started = time
        sample = nil
    }

    mutating func record(seq: UInt32, captured: Double, received: Date) {
        sample = (seq, captured, received)
    }

    func recent(now: Double, date: Date, connected: Bool, capturing: Bool, stopped: Bool, held: Bool,
                bound: Bool, frame: FrameHistory.Entry?, seq: UInt32, display: UInt32?,
                foreground: UInt32?, linkedReady: Bool) -> Date? {
        guard connected, capturing, !stopped, !held, bound, display != nil,
              let sample, let frame, frame.seq == seq, sample.seq == seq,
              sample.captured > started, sample.captured <= frame.ts, frame.ts <= now,
              now - sample.captured <= InputReadiness.framesSeenWindow,
              InputReadiness.framesSeen(lastFrame: sample.received, now: date) else { return nil }
        if let foreground, !linkedReady || display != foreground { return nil }
        return sample.received
    }
}
