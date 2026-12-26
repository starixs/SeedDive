import Foundation

/// Client <-> brain wire contract (protocol v1).
public enum EventType {
    // client -> brain
    public static let sessionCreate = "session.create"
    public static let inputTextAppend = "input.text.append"
    public static let inputAudioEnd = "input.audio.end"
    public static let commandResults = "computer.command.results"
    public static let inputNack = "computer.input.nack"
    public static let taskActivate = "task.activate"
    public static let taskDismiss = "task.dismiss"
    public static let taskFinish = "task.finish"
    public static let confirmReply = "confirm.reply"
    public static let clientState = "client.state"
    public static let mediaFrameMeta = "media.frame.meta"
    public static let liveStart = "live.start"
    public static let liveStop = "live.stop"
    public static let axResult = "ax.result"
    public static let axElements = "ax.elements"
    /// The user's local memory as short planner context ("" = none).
    public static let memorySet = "memory.set"
    public static let routinesSet = "routines.set"
    /// Type an answer into the focused field (safety gate and mode apply).
    public static let answerInsert = "answer.insert"
    /// The user cleared, dismissed or paused drawings, or one moved (docs/draw.md).
    public static let drawEvent = "draw.event"
    /// User interaction or timer callback emitted from an active micro-surface.
    public static let uiAction = "ui.action"
    // brain -> client
    public static let liveState = "live.state"
    public static let liveTranscript = "live.transcript"
    public static let liveActivity = "live.activity"
    public static let axQuery = "ax.query"
    public static let frameRequest = "frame.request"
    public static let sessionCreated = "session.created"
    public static let labelUpdated = "computer.label.updated"
    public static let commands = "computer.commands"
    public static let safetyStarted = "computer.safety.started"
    public static let safetyFinished = "computer.safety.finished"
    public static let confirmRequest = "confirm.request"
    public static let inkDraw = "ink.draw"
    public static let say = "say"
    public static let taskUpdated = "task.updated"
    public static let clockReport = "clock.report"
    public static let error = "error"
    public static let uiSurface = "ui.surface"
    public static let uiSurfaceClose = "ui.surface.close"
}

/// `{"type", "id", "session", "ts", "data"}`.
public struct Envelope: Codable, Equatable, Sendable {
    public var type: String
    public var id: String
    public var session: String?
    public var ts: Double
    public var data: JSONValue

    public init(type: String, id: String = Envelope.newID(), session: String? = nil, ts: Double, data: JSONValue = [:]) {
        self.type = type
        self.id = id
        self.session = session
        self.ts = ts
        self.data = data
    }

    public static func newID() -> String {
        "evt_" + UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(20).lowercased()
    }

    private static func encoder() -> JSONEncoder {
        let enc = JSONEncoder()
        enc.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return enc
    }

    public func encoded() throws -> String {
        String(decoding: try Self.encoder().encode(self), as: UTF8.self)
    }

    // Full tables can contain 150 controls. Encode them directly in the v1
    // envelope without decoding each row into JSONValue on the main queue.
    package static func encodedElements(_ elements: AXElements, session: String?, ts: Double) throws -> String {
        struct TableEvent: Encodable {
            let type = EventType.axElements
            let id = Envelope.newID()
            let session: String?
            let ts: Double
            let data: AXElements
        }
        let event = TableEvent(session: session, ts: ts, data: elements)
        return String(decoding: try encoder().encode(event), as: UTF8.self)
    }

    public static func decode(_ text: String) throws -> Envelope {
        try JSONDecoder().decode(Envelope.self, from: Data(text.utf8))
    }

    /// Decode `data` into a typed payload.
    public func payload<T: Decodable>(_ type: T.Type) throws -> T { try data.decode(type) }
}

// MARK: - Typed payloads (client -> brain)

public struct DisplayInfo: Codable, Equatable, Sendable {
    public var id: UInt32
    public var width_pt: Double
    public var height_pt: Double
    public var scale: Double
    public var origin: [Double]  // [x, y] in Quartz global points (top-left origin)

    public init(id: UInt32, widthPt: Double, heightPt: Double, scale: Double, originX: Double, originY: Double) {
        self.id = id
        self.width_pt = widthPt
        self.height_pt = heightPt
        self.scale = scale
        self.origin = [originX, originY]
    }
}

public enum InputMode: String, Codable, CaseIterable, Sendable {
    /// Foreground control (default): uses real mouse and keyboard with physical takeover.
    case drive
    /// Background control: acts inside the shared/bound app without moving the user's pointer.
    case background

    public static let defaultMode: InputMode = .drive

    /// Parse a persisted UserDefaults value, normalizing any removed legacy mode to `.drive`.
    public static func fromPersisted(_ raw: String?) -> InputMode {
        raw.flatMap(InputMode.init(rawValue:)) ?? .defaultMode
    }
}

public struct SessionCreate: Codable, Equatable, Sendable {
    public var client: String
    /// The keyboard belongs to this Mac, even when the brain runs on a different OS.
    public var platform: String?
    public var displays: [DisplayInfo]
    public var modes: [String]
    public var mode: String
    public var input_backend: String
    public var target_app: String?
    /// "screen" (whole display) or "app" (Private mode: only target_app's windows).
    public var capture: String?
    /// false: the user turned confirmations off; the brain asks only before
    /// quitting an app or closing a window or tab.
    public var confirmations: Bool?
    /// Optional features this client implements: "ax.query", "live", "voice.out",
    /// "draw" (shapes, ink and the answer card), "draw.visible" (drawings are in the frames).
    public var capabilities: [String]?

    public init(client: String = StarDive.clientName, displays: [DisplayInfo], mode: InputMode = .defaultMode, inputBackend: String, targetApp: String? = nil,
                capture: CaptureMode = .defaultMode, confirmations: Bool = true,
                capabilities: [String]? = StarDive.capabilities) {
        self.client = client
        self.platform = "macos"
        self.displays = displays
        self.modes = [mode.rawValue]
        self.mode = mode.rawValue
        self.input_backend = inputBackend
        self.target_app = targetApp
        self.capture = capture.rawValue
        self.confirmations = confirmations ? nil : false
        self.capabilities = capabilities
    }
}

// MARK: - Live mode (README: Live mode)

/// Live backends the app may start. Untested ones (the Qwen Omni stub) and
/// the offline fake stay reachable from `stardive-client` for development only.
public enum LiveProviders {
    public static let appDefault = "gemini-live:gemini-live-1"
    static let skydiveModel = "qwen3.8-omni-flash-realtime"
    public static let qwenDirect = "qwen-direct:\(skydiveModel)"
    public static let raixisSkydive = "raixis-realtime:\(skydiveModel)"

    public static func isSkydive(_ spec: String?) -> Bool {
        guard let spec else { return false }
        return spec == qwenDirect || spec == raixisSkydive || spec.hasPrefix("qwen-direct:")
    }

    public static let appVendors: Set<String> = ["gemini-live", "gemini", "gemini-duplex", "openai-realtime", "realtime", "openai", "qwen-direct"]
    public static let raixisRealtime = "raixis-realtime:1.3.0.0"
    public static func isSeedStream(_ spec: String?) -> Bool {
        spec == seedRealtime || spec == raixisRealtime
    }
    public static let seedRealtime = "seed-realtime:1.3.0.0"
    /// Selected separately, only when a matching Doubao Seed model or Ark endpoint is in use.
    public static let doubao = BrainLaunch.spec(provider: "Doubao", model: "")

    public static func isDoubao(_ spec: String?) -> Bool {
        guard let s = spec?.trimmingCharacters(in: .whitespacesAndNewlines),
              let colon = s.firstIndex(of: ":") else { return false }
        let vendor = s[..<colon].lowercased()
        guard vendor == "ark" || vendor == "raixis" else { return false }
        let model = String(s[s.index(after: colon)...])
        guard !model.isEmpty else { return false }
        return s == doubao || model.hasPrefix("coze-") || model.hasPrefix("doubao-seed-") || model.hasPrefix("ep-")
    }

    /// `spec` when the app may use it, else the default.
    public static func forApp(_ spec: String?, edition: AppEdition = .openSource) -> String {
        if RaixisAccount.isRaixisOnly(edition: edition) {
            if let s = spec, isDoubao(s), s.lowercased().hasPrefix("raixis:") { return s }
            return BrainLaunch.spec(provider: RaixisAccount.providerName, model: RaixisAccount.defaultModel, edition: edition)
        }
        guard let s = spec, let vendor = s.split(separator: ":").first.map(String.init) else { return appDefault }
        let lower = vendor.lowercased()
        let allowed: Set<String> = edition.supportsOpenAI
            ? appVendors
            : ["gemini-live", "gemini", "gemini-duplex"]
        guard allowed.contains(lower) else { return appDefault }
        return s
    }
}

/// A speech model the brain can run on this Mac (src/freefall/audio/local_speech.py).
public struct LocalSpeechModel: Equatable, Sendable, Identifiable {
    public let id: String  // the brain's --stt spec
    public let name: String
    public let size: String
    public let note: String

    public static let all: [LocalSpeechModel] = [
        .init(id: "sensevoice:small", name: "SenseVoice Small", size: "228 MB",
              note: "Built-in default. Very fast on CPU; supports Chinese, English, Japanese, Korean, and Cantonese."),
        .init(id: "qwen3-asr:1.7b", name: "Qwen3-ASR 1.7B", size: "2.5 GB",
              note: "High accuracy on Apple Silicon (MLX), 30 languages including Chinese-English code-switching."),
    ]

    /// The saved choice, or nil (cloud) when it names no model here.
    public static func named(_ id: String?) -> LocalSpeechModel? { all.first { $0.id == id } }

    /// `speech-model status` lines: "<spec> bundled|ready|missing|unsupported".
    public static func status(line: String) -> (id: String, state: SpeechModelState)? {
        let parts = line.split(separator: " ").map(String.init)
        guard parts.count == 2, named(parts[0]) != nil, let s = SpeechModelState(line: parts[1]) else { return nil }
        return (parts[0], s)
    }
}

/// One line of `stardive speech-model install` output.
public enum SpeechModelState: Equatable, Sendable {
    case checking, unavailable, unsupported, missing, bundled, ready
    case downloading(Double)
    case failed(String)

    /// Ready to transcribe on this Mac (either shipped in the app bundle or downloaded).
    public var isReady: Bool { self == .ready || self == .bundled }

    public init?(line: String) {
        let parts = line.split(separator: " ", maxSplits: 1).map(String.init)
        switch parts.first {
        case "unavailable": self = .unavailable
        case "unsupported": self = .unsupported
        case "missing": self = .missing
        case "bundled": self = .bundled
        case "ready": self = .ready
        case "progress":
            guard parts.count == 2, let p = Double(parts[1]) else { return nil }
            self = .downloading(min(1, max(0, p)))
        case "error": self = .failed(parts.count == 2 ? parts[1] : tr("语音模型安装失败，请重试。", "The speech model could not be installed."))
        default: return nil
        }
    }

    /// Why `stardive speech-model remove` failed, or nil when it removed the
    /// model (exit status 0). The tool prints `error <reason>` and exits 1
    /// when files stay behind; without such a line the reason is a general one.
    public static func removalError(succeeded: Bool, output: [String]) -> String? {
        if succeeded { return nil }
        for line in output.reversed() where line.hasPrefix("error ") {
            if case .failed(let why)? = SpeechModelState(line: line), !why.isEmpty { return why }
        }
        return tr("未能移除该语音模型，请重试。", "The speech model could not be removed.")
    }
}

public struct LiveStart: Codable, Equatable, Sendable {
    public var provider: String?
    /// Play the live model's voice. Spoken replies are opt-in: the brain sends
    /// no voice unless this is true.
    public var speak: Bool?
    public var record_replay: Bool?
    public init(provider: String? = nil, speak: Bool? = nil, record_replay: Bool? = nil) {
        self.provider = provider
        self.speak = speak
        self.record_replay = record_replay
    }
}

public struct LiveStop: Codable, Equatable, Sendable {
    /// True stops only microphone listening/audio upload and keeps any running task alive.
    public var keep_task: Bool?
    public init(keepTask: Bool? = nil) {
        self.keep_task = keepTask
    }
}

public struct LiveState: Codable, Equatable, Sendable {
    public var on: Bool
    public var audio_on: Bool?
    public var task_active: Bool?
    public var provider: String?
    public var fps: Double?
    public var replay_id: String?
    public var error: String?
    public init(on: Bool, audio_on: Bool? = nil, task_active: Bool? = nil, provider: String? = nil,
                fps: Double? = nil, replay_id: String? = nil, error: String? = nil) {
        self.on = on
        self.audio_on = audio_on
        self.task_active = task_active
        self.provider = provider
        self.fps = fps
        self.replay_id = replay_id
        self.error = error
    }
}

public struct LiveTranscript: Codable, Equatable, Sendable {
    public var role: String  // user | agent
    public var text: String
    public var final: Bool?
    public var confirm_id: String?
    public var audio_seq: UInt32?
    public var kind: String?
    public var options: [String]?
    public var after_reply: Bool?
    public var acting: Bool?
    public init(role: String, text: String, final: Bool? = nil, confirm_id: String? = nil,
                audio_seq: UInt32? = nil, kind: String? = nil, options: [String]? = nil,
                after_reply: Bool? = nil, acting: Bool? = nil) {
        self.role = role
        self.text = text
        self.final = final
        self.confirm_id = confirm_id
        self.audio_seq = audio_seq
        self.kind = kind
        self.options = options
        self.after_reply = after_reply
        self.acting = acting
    }
}

public struct LiveActivity: Codable, Equatable, Sendable {
    public var who: String  // user | agent
    public var active: Bool
    public var interrupted: Bool?
    public var cancel_actions: Bool?
    public var manual_input: Bool?
}

public struct FrameRequest: Codable, Equatable, Sendable {
    public var max_edge: Int
    public init(max_edge: Int) { self.max_edge = max_edge }
}

public struct AXQuery: Codable, Equatable, Sendable {
    public var directory_side: String?
    public var directory_app: String?
    public var directory_names: [String]?
    public var directory_frame: UInt32?
    public var controls_frame: UInt32?
    public var directory_choice: String?
    public var directory_gesture: String?
    public var directory_token: String?
    public var query_id: String
    public var app: String?
}

/// One actionable element, frame in screenshot pixels of the latest frame.
public struct AXElementInfo: Codable, Equatable, Sendable {
    public var role: String
    public var title: String?
    public var label: String?
    public var placeholder: String?
    public var id: String?
    public var value: String?
    public var x: Int
    public var y: Int
    public var w: Int
    public var h: Int
    /// Element-table id (`ax.elements` only).
    public var n: Int?
    /// false when the element is disabled (`ax.elements` only; omitted when enabled).
    public var enabled: Bool?
    /// False when the client cannot insert text with `type #N`.
    public var can_type: Bool?
    /// AX help text (tooltip): the name of many icon buttons.
    public var help: String?
    /// For an element with no name: its nearest named ancestor (not a window).
    public var ancestor: String?
    /// The title and text of the sheet, dialog or alert it sits in.
    public var dialog: String?
    /// The open menu, popover, sheet or dialog it sits in (`ElementContext.layer`), on top of the app.
    public var layer: String?
    public init(role: String, title: String? = nil, label: String? = nil, placeholder: String? = nil, id: String? = nil, value: String? = nil,
                x: Int, y: Int, w: Int, h: Int, n: Int? = nil, enabled: Bool? = nil,
                help: String? = nil, ancestor: String? = nil, dialog: String? = nil, layer: String? = nil) {
        self.n = n
        self.layer = layer
        self.enabled = enabled
        self.help = help
        self.ancestor = ancestor
        self.dialog = dialog
        self.role = role
        self.title = title
        self.label = label
        self.placeholder = placeholder
        self.id = id
        self.value = value
        self.x = x
        self.y = y
        self.w = w
        self.h = h
    }
}

public struct AXResult: Codable, Equatable, Sendable {
    public var controls_table: String?
    public var directory_options: [String]?
    public var directory_status: String?
    public var directory_token: String?
    public var query_id: String
    public var app: String?
    public var elements: [AXElementInfo]
    /// The app's window rectangles [x, y, w, h] in frame pixels.
    public var windows: [[Int]]?
    /// [width, height] of the frame these pixel coordinates belong to.
    public var frame: [Int]?
    public init(queryID: String, app: String?, elements: [AXElementInfo], windows: [[Int]]? = nil, frame: [Int]? = nil) {
        query_id = queryID
        self.app = app
        self.elements = elements
        self.windows = windows
        self.frame = frame
    }
}

/// `ax.elements`: the target app's numbered element table, pushed after the
/// frame it was read for. `unchanged: true` (no `elements`) says table
/// `table` still holds for frame `frame_seq`.
public struct AXElements: Codable, Equatable, Sendable {
    public var table: String
    public var frame_seq: UInt32
    public var frame: [Int]  // [w, h] of the frame the rects are in
    public var elements: [AXElementInfo]?
    public var truncated: Bool?
    public var unchanged: Bool?
    public init(table: String, frameSeq: UInt32, frame: [Int], elements: [AXElementInfo]?, truncated: Bool? = nil, unchanged: Bool? = nil) {
        self.table = table
        frame_seq = frameSeq
        self.frame = frame
        self.elements = elements
        self.truncated = truncated
        self.unchanged = unchanged
    }
}

public struct CommandResult: Codable, Equatable, Sendable {
    public var cmd_id: String
    public var ok: Bool
    public var at: Double
    public var error: String?
    public var observed: JSONValue?

    public init(cmdID: String, ok: Bool, at: Double, error: String? = nil, observed: JSONValue? = nil) {
        self.cmd_id = cmdID
        self.ok = ok
        self.at = at
        self.error = error
        self.observed = observed
    }
}

public struct CommandResults: Codable, Equatable, Sendable {
    public var results: [CommandResult]
    public init(results: [CommandResult]) { self.results = results }
}

public enum NackScope: String, Codable, Sendable {
    case userInput = "user-input"
    case escape
    case permission
}

public struct InputNack: Codable, Equatable, Sendable {
    public var scope: NackScope
    public var cmd_ids: [String]
    public var released: [String]
    public init(scope: NackScope, cmdIDs: [String], released: [String]) {
        self.scope = scope
        self.cmd_ids = cmdIDs
        self.released = released
    }
}

/// A typed request. `replay: true` starts it as a model task (origin "model"):
/// a replayed title may be model text, so it never becomes a remembered task
/// or preference. Absent = typed by the user.
public struct InputTextAppend: Codable, Equatable, Sendable {
    public var text: String
    public var replay: Bool?
    public var routine_only: Bool? = nil
    /// The app's on-device transcript of a push to talk the brain could not
    /// transcribe: handled as speech (docs/PROTOCOL.md).
    public var spoken: Bool? = nil
    /// Optional realtime engine spec for typed commands routed through Qwen Live.
    public var live_provider: String? = nil
    public init(text: String, replay: Bool? = nil, spoken: Bool? = nil, liveProvider: String? = nil) {
        self.text = text
        self.replay = replay
        self.spoken = spoken
        self.live_provider = replay == true ? nil : liveProvider
    }
}

/// The user (or the client) changed the model's drawings: cleared, dismissed,
/// moved with a window, paused or resumed. One feedback line for the planner.
public struct DrawEvent: Codable, Equatable, Sendable {
    public enum Kind: String, Codable, Sendable { case cleared, dismissed, moved, paused, resumed }
    public var kind: String
    public var ids: [String]?
    public var by: String?
    public init(kind: Kind, ids: [String] = [], byUser: Bool = true) {
        self.kind = kind.rawValue
        self.ids = ids.isEmpty ? nil : Array(ids.prefix(32))
        self.by = byUser ? "user" : "client"
    }
}

public struct ConfirmReply: Codable, Equatable, Sendable {
    public var confirm_id: String
    public var approved: Bool
    public init(confirmID: String, approved: Bool) {
        self.confirm_id = confirmID
        self.approved = approved
    }
}

public struct ClientState: Codable, Equatable, Sendable {
    public struct Point: Codable, Equatable, Sendable {
        public var x: Double
        public var y: Double
        public init(x: Double, y: Double) { self.x = x; self.y = y }
    }
    /// The element with keyboard focus in the target app (the frontmost app
    /// without a target): what Space or Return would press. `context` is the
    /// title and text of the dialog around it. Never a field's value.
    public struct Focus: Codable, Equatable, Sendable {
        public var role: String
        public var title: String
        public var context: String?
        /// cmd_id of the last command the client had run when it read this focus.
        public var after_cmd: String?
    }
    public var held: [String]
    public var frontmost_app: String?
    /// The bundle id of the app `frontmost_app` names, under the same rule.
    public var frontmost_bundle: String? = nil
    public var pointer: Point
    public var ax_focus: Focus?
    /// While the app holds every frame (a password field it cannot hide,
    /// or no Accessibility access): the reason, and since when (session clock).
    public var frames_held: String? = nil
    public var frames_held_since: Double? = nil
    public init(held: [String], frontmostApp: String?, pointerX: Double, pointerY: Double, axFocus: (role: String, title: String)? = nil,
                focusContext: String? = nil, focusAfterCmd: String? = nil) {
        self.held = held
        self.frontmost_app = frontmostApp
        self.pointer = Point(x: pointerX, y: pointerY)
        let context = focusContext.flatMap { $0.trimmingCharacters(in: .whitespaces).isEmpty ? nil : $0 }
        self.ax_focus = axFocus.map { Focus(role: $0.role, title: $0.title, context: context, after_cmd: focusAfterCmd) }
    }
}

public struct FrameMeta: Codable, Equatable, Sendable {
    public var seq: UInt32
    public var width: Int
    public var height: Int
    public var display: UInt32
    public var scale: Double
    public var changed_rect: [Int]?  // [x, y, w, h] in frame pixels; [] = unchanged (heartbeat)
    /// Screen area the frame shows, `[x, y, w, h]` in global points, when it is
    /// a crop (the target app's windows) rather than the whole display.
    public var region: [Double]?
    /// Target-app capture: the number of the app's windows in the frame. A
    /// change (a dialog or sheet opened) always matters, however small.
    public var windows: Int?
    /// When the pixels were captured (session clock, never after the frame's
    /// ts). The brain counts a frame captured after a command's `at` as
    /// showing it, even when the frame arrives before the acknowledgement.
    public var captured: Double?
    public var mapping_floor: UInt32? = nil
    /// Base64-encoded 32x32 RGB tile grid (3072 raw bytes) computed from the
    /// privacy-masked frame on the client (Swift Metal).
    public var tile_grid: String? = nil
    /// Fraction of 32x32 luma tiles differing by >= 12 from the previous emitted frame.
    public var tile_diff_ratio: Double? = nil
    /// Fraction of 32x32 RGB tiles whose max channel delta is >= 12 from the previous emitted frame.
    public var tile_rgb_diff_ratio: Double? = nil
    /// Sparse lossless 32x32 changed tile summaries: `[tile_idx, changed_px, max_delta, span_w, span_h]`.
    public var diff_tiles: [[Int]]? = nil
    /// True when more than 32 tiles changed in this frame (or on initial/resized frame).
    public var diff_tile_overflow: Bool? = nil
    public init(seq: UInt32, width: Int, height: Int, display: UInt32, scale: Double, changedRect: [Int]?, region: [Double]? = nil,
                windows: Int? = nil, captured: Double? = nil, tileGrid: String? = nil,
                tileDiffRatio: Double? = nil, tileRGBDiffRatio: Double? = nil,
                diffTiles: [[Int]]? = nil, diffTileOverflow: Bool? = nil) {
        self.seq = seq
        self.width = width
        self.height = height
        self.display = display
        self.scale = scale
        self.changed_rect = changedRect
        self.region = region
        self.windows = windows
        self.captured = captured
        self.tile_grid = tileGrid
        self.tile_diff_ratio = tileDiffRatio
        self.tile_rgb_diff_ratio = tileRGBDiffRatio
        self.diff_tiles = diffTiles
        self.diff_tile_overflow = diffTileOverflow
    }
}

// MARK: - Typed payloads (brain -> client)

public struct SessionCreated: Codable, Equatable, Sendable {
    public var display_segments: Bool? = nil
    public var discard_audio: Bool? = nil
    public var speech_fallback_id: Bool? = nil
    public var routines: Bool? = nil
    public var session: String
    public var brain: String?
    public var provider: String?
    public var decider: String?
    /// The brain's speech-to-text spec. Absent from older brains.
    public var stt: String? = nil
    /// The brain's speech-to-text runs on this Mac (whisper-local). Absent from older brains.
    public var voice_local: Bool?
    /// The brain's half of the owner proof (BrainLaunch.ownerProof), only
    /// to the app that started it. Absent from any other brain.
    public var owner_proof: String? = nil
}

public enum AgentLabel: String, Codable, CaseIterable, Sendable {
    case listening = "Listening"
    case thinking = "Thinking"
    case working = "Working"
    case paused = "Paused"
    case waiting = "Waiting for you"
    case idle = "Idle"
}

public struct LabelUpdated: Codable, Equatable, Sendable {
    public var label: String
    public var detail: String?
    /// A malformed optional acknowledgement must not prevent handling a pause.
    public var nack_id: JSONValue?
    public init(label: String, detail: String? = nil) {
        self.label = label
        self.detail = detail
    }
    public var known: AgentLabel { AgentLabel(rawValue: label) ?? .working }
}

public struct WireCommand: Codable, Equatable, Sendable {
    public struct Target: Codable, Equatable, Sendable {
        public var x: Double
        public var y: Double
        public var display: UInt32?
    }
    /// Element commands: the table the id was taken from.
    public struct ElementRef: Codable, Equatable, Sendable {
        public var table: String
        public var n: Int
        public init(table: String, n: Int) {
            self.table = table
            self.n = n
        }
    }
    /// `copy X Y W H`: the picture the brain cut from the frame, as a base64 PNG.
    public struct Picture: Codable, Equatable, Sendable {
        public var png: String
        public var width: Int?
        public var height: Int?
        public init(png: String, width: Int? = nil, height: Int? = nil) {
            self.png = png
            self.width = width
            self.height = height
        }
    }
    public var cmd_id: String
    public var line: String
    public var target: Target?
    public var mode: String?
    public var image: Picture?
    /// Newest frame seq the model had seen when it wrote this line.
    public var frame_seq: UInt32?
    /// Source frame timestamp on the session/client clock for local temporal fencing.
    public var frame_ts: Double?
    /// Monotonic turn/arbitration epoch for dropping commands from superseded turns.
    public var epoch: Int?
    /// Elapsed milliseconds since frame capture already credited toward a wait line.
    public var elapsed_credit_ms: Double?
    /// True when the turn is read-only and must refuse mutating desktop input.
    public var readonly_mode: Bool?
    /// True when the active user instruction involves spending/payment or deletion.
    public var sensitive_intent: Bool?
    /// True when the live orchestrator supports interactive pause-and-ask confirmation (voice or click).
    public var confirm_handoff: Bool?
    /// Single-use client-issued token proving the user approved this exact high-risk command.
    public var confirm_token: String?
    public var element: ElementRef?
    /// The line took the brain's fast safety path: act through AX only, and
    /// refuse with `ax_focus_failed` rather than click or type at the
    /// element's centre when AX focus fails.
    public var ax_only: Bool?
    /// Require this specific click's text element, never the current keyboard destination alone.
    public var after_click: String?
    /// A verified folder row. Drive always double-clicks. Background binds only result-only requests.
    public var open_folder: ElementRef?
    /// Only after input.single_window negotiation. Never send an unguarded replacement.
    public var single_window: Bool?
    /// Windows-only proof. A Mac must refuse the command if this is present.
    public var private_click_seq: UInt32?
    public init(cmdID: String, line: String, frameSeq: UInt32? = nil, mode: String? = nil, element: ElementRef? = nil,
                axOnly: Bool? = nil, frameTs: Double? = nil, epoch: Int? = nil, elapsedCreditMs: Double? = nil,
                readonlyMode: Bool? = nil, sensitiveIntent: Bool? = nil,
                confirmHandoff: Bool? = nil, confirmToken: String? = nil) {
        self.cmd_id = cmdID
        self.line = line
        self.frame_seq = frameSeq
        self.frame_ts = frameTs
        self.epoch = epoch
        self.elapsed_credit_ms = elapsedCreditMs
        self.readonly_mode = readonlyMode
        self.sensitive_intent = sensitiveIntent
        self.confirm_handoff = confirmHandoff
        self.confirm_token = confirmToken
        self.mode = mode
        self.element = element
        self.ax_only = axOnly
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        cmd_id = try c.decode(String.self, forKey: .cmd_id)
        line = try c.decode(String.self, forKey: .line)
        target = try c.decodeIfPresent(Target.self, forKey: .target)
        mode = try c.decodeIfPresent(String.self, forKey: .mode)
        image = try c.decodeIfPresent(Picture.self, forKey: .image)
        frame_seq = try c.decodeIfPresent(UInt32.self, forKey: .frame_seq)
        frame_ts = try c.decodeIfPresent(Double.self, forKey: .frame_ts)
        epoch = try c.decodeIfPresent(Int.self, forKey: .epoch)
        elapsed_credit_ms = try c.decodeIfPresent(Double.self, forKey: .elapsed_credit_ms)
        readonly_mode = try c.decodeIfPresent(Bool.self, forKey: .readonly_mode)
        sensitive_intent = try c.decodeIfPresent(Bool.self, forKey: .sensitive_intent)
        confirm_handoff = try c.decodeIfPresent(Bool.self, forKey: .confirm_handoff)
        confirm_token = try c.decodeIfPresent(String.self, forKey: .confirm_token)
        element = try c.decodeIfPresent(ElementRef.self, forKey: .element)
        ax_only = try c.decodeIfPresent(Bool.self, forKey: .ax_only)
        after_click = try c.decodeIfPresent(String.self, forKey: .after_click)
        open_folder = try c.decodeIfPresent(ElementRef.self, forKey: .open_folder)
        // A null guard must never become an ordinary click or key press.
        if c.contains(.private_click_seq) {
            private_click_seq = try c.decode(UInt32.self, forKey: .private_click_seq)
        }
        if c.contains(.single_window) {
            single_window = try c.decode(Bool.self, forKey: .single_window)
        }
    }
}

public struct CommandsEvent: Codable, Equatable, Sendable {
    public var cmds: [WireCommand]
    public var turn: String?
    public var frame_seq: UInt32?
    public var frame_ts: Double?
    public var epoch: Int?
    public var readonly_mode: Bool?
    public var sensitive_intent: Bool?
    public init(cmds: [WireCommand], turn: String? = nil, frameSeq: UInt32? = nil,
                frameTs: Double? = nil, epoch: Int? = nil, readonlyMode: Bool? = nil,
                sensitiveIntent: Bool? = nil) {
        self.cmds = cmds
        self.turn = turn
        self.frame_seq = frameSeq
        self.frame_ts = frameTs
        self.epoch = epoch
        self.readonly_mode = readonlyMode
        self.sensitive_intent = sensitiveIntent
    }
}

public struct SafetyEvent: Codable, Equatable, Sendable {
    public var cmd_id: String
    public var risk: Double?
    public var outcome: String?
    public var reason: String?
    /// `computer.safety.started` for a line that acts at a point: where, in
    /// pixels of frame `frame_seq`. Feedback only (static overlay marker).
    public var target: WireCommand.Target?
    public var frame_seq: UInt32?
    /// A second `computer.safety.finished` for a line that showed a target
    /// but was not sent after all (stale target, repeat guard, declined).
    public var withdrawn: Bool?
}

public struct ConfirmRequest: Codable, Equatable, Sendable {
    public var confirm_id: String
    public var cmd_id: String?
    public var summary: String
    public var countdown_s: Double
    public var voice: Bool?
    public init(confirmID: String, cmdID: String?, summary: String, countdown: Double) {
        self.confirm_id = confirmID
        self.cmd_id = cmdID
        self.summary = summary
        self.countdown_s = countdown
    }
}

public struct InkDraw: Codable, Equatable, Sendable {
    public var shape: String  // circle | rect | arrow | line | text | clear
    public var params: JSONValue
    public var frame_seq: UInt32?
    public var coord_space: String?  // pixels | norm_1000
    public var frame_ts: Double?
    public var epoch: Int?
    public var color: String?
    public var ttl_ms: Int?
    public init(shape: String, params: JSONValue, frameSeq: UInt32? = nil, coordSpace: String? = nil,
                frameTs: Double? = nil, epoch: Int? = nil, color: String? = nil, ttlMs: Int? = nil) {
        self.shape = shape
        self.params = params
        frame_seq = frameSeq
        coord_space = coordSpace
        frame_ts = frameTs
        self.epoch = epoch
        self.color = color
        self.ttl_ms = ttlMs
    }
}

public struct SayEvent: Codable, Equatable, Sendable {
    public var text: String
    public var kind: String?
    public var options: [String]?
    public init(text: String, kind: String? = nil, options: [String]? = nil) {
        self.text = text
        self.kind = kind
        self.options = options
    }
}

public struct RoutineStep: Codable, Equatable, Sendable {
    public var action: String
    public var role: String?
    public var label: String?
    public var word: Int?
}

public struct RoutinePlan: Codable, Equatable, Sendable {
    public var request: String
    public var target: String
    public var steps: [RoutineStep]
}

public struct NamedRoutine: Codable, Equatable, Sendable {
    public var name: String
    public var plan: RoutinePlan

    public init(name: String, plan: RoutinePlan) {
        self.name = name
        self.plan = plan
    }
}

public struct TaskUpdated: Codable, Equatable, Sendable {
    public var routine: RoutinePlan? = nil
    public var needs_input: Bool? = nil
    public var task_id: String
    public var state: String
    public var title: String
    public var notes: [String]?
    /// "user" when the user started it (typed, spoken, re-activated); "model"
    /// for a task the model added. Memory keeps only "user" tasks.
    public var origin: String?
    public init(taskID: String, state: String, title: String, notes: [String]? = nil, origin: String? = nil, needsInput: Bool? = nil) {
        self.task_id = taskID
        self.state = state
        self.title = title
        self.notes = notes
        self.origin = origin
        self.needs_input = needsInput
    }

    public var startedByUser: Bool { origin == "user" }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        // Task ids may arrive as numbers (the Python task store uses ints).
        if let s = try? c.decode(String.self, forKey: .task_id) {
            task_id = s
        } else {
            task_id = String(try c.decode(Int.self, forKey: .task_id))
        }
        state = try c.decode(String.self, forKey: .state)
        title = (try? c.decode(String.self, forKey: .title)) ?? ""
        if let list = try? c.decode([String].self, forKey: .notes) {
            notes = list
        } else if let one = try? c.decode(String.self, forKey: .notes) {
            notes = [one]
        } else {
            notes = nil
        }
        origin = try? c.decode(String.self, forKey: .origin)
        needs_input = try c.decodeIfPresent(Bool.self, forKey: .needs_input)
        routine = try? c.decode(RoutinePlan.self, forKey: .routine)
    }
}

public struct ClockReport: Codable, Equatable, Sendable {
    public var cmd_id: String
    public var obs: Double?
    public var net: Double?
    public var inf: Double?
    public var line: Double?
    public var disp: Double?
    public var app: Double?
    public var fb: Double?
}

public struct ErrorEvent: Codable, Equatable, Sendable {
    public var code: String
    public var message: String
    /// Push to talk only: the brain could not transcribe the recording, so the
    /// app may transcribe its own copy on device (docs/PROTOCOL.md).
    public var speech_fallback: Bool?
    public var audio_end_id: String?

    public init(code: String, message: String, speech_fallback: Bool? = nil, audio_end_id: String? = nil) {
        self.code = code
        self.message = message
        self.speech_fallback = speech_fallback
        self.audio_end_id = audio_end_id
    }
}

public struct UIAction: Codable, Equatable, Sendable {
    public var surface_id: String
    public var action: String
    public var epoch: Int?
    public var context: JSONValue?

    public init(surfaceID: String, action: String, epoch: Int? = nil, context: JSONValue? = nil) {
        self.surface_id = surfaceID
        self.action = action
        self.epoch = epoch
        self.context = context
    }
}

public struct UISurface: Codable, Equatable, Sendable {
    public var surface_id: String
    public var op: String          // upsert | patch_data
    public var placement: String   // island | corner_pill
    public var lifecycle: String   // ephemeral | pinned
    public var epoch: Int?
    public var ttl_ms: Int?
    public var fallback_text: String
    public var components: [JSONValue]?
    public var data: JSONValue?

    public init(surfaceID: String, op: String = "upsert", placement: String, lifecycle: String,
                epoch: Int? = nil, ttlMs: Int? = nil, fallbackText: String,
                components: [JSONValue]? = nil, data: JSONValue? = nil) {
        self.surface_id = surfaceID
        self.op = op
        self.placement = placement
        self.lifecycle = lifecycle
        self.epoch = epoch
        self.ttl_ms = ttlMs
        self.fallback_text = fallbackText
        self.components = components
        self.data = data
    }
}

public struct UISurfaceClose: Codable, Equatable, Sendable {
    public var surface_id: String
    public var include_pinned: Bool?
    public var reason: String?

    public init(surfaceID: String, includePinned: Bool? = nil, reason: String? = nil) {
        self.surface_id = surfaceID
        self.include_pinned = includePinned
        self.reason = reason
    }
}

public enum StarDive {
    public static let version = "0.0.26"
    public static let clientName = "StarDive.app/0.0"
    /// Value put in kCGEventSourceUserData on every event StarDive posts, so the
    /// listen-only tap can tell agent input from user input. Same as the Python core.
    public static let eventTag: Int64 = 0x05C7_D1FE
    public static let defaultBrainURL = "ws://127.0.0.1:8765/v1/session"
    public static let capabilities = ["ax.query", "ax.elements", "live", "voice.out"]
    /// Instant commands that need no model or key (src/freefall/instant.py).
    public static let instantExamples = ["scroll down", "next tab", "zoom in", "open Safari", "again"]
}
