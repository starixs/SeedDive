import Foundation

/// "Copy a report": what a person can paste into an issue so a "does not
/// work" report arrives with evidence. It never holds a key, the text of a
/// request, or anything seen on screen:
///
/// - facts are settings and states the app already shows (versions, mode,
///   provider and model name, which grants are on, whether a key is saved);
/// - the last task is its state, mode, step count and duration, never its
///   title (the title is the request);
/// - from the brain logs only an allowlist of line shapes is kept (startup,
///   task status, provider and push-to-talk errors, Python tracebacks), each
///   with keys redacted, quoted text blanked and the home folder shortened.
///   A finished task's summary (model text about the screen) is dropped.
///   Every other line is counted, not copied.
public enum DiagnosticReport {
    public struct MediaStats: Equatable, Sendable {
        public var sentFrames: Int
        public var droppedFrames: Int
        public var sentEvents: Int

        public init(sentFrames: Int, droppedFrames: Int, sentEvents: Int = 0) {
            self.sentFrames = sentFrames
            self.droppedFrames = droppedFrames
            self.sentEvents = sentEvents
        }
    }

    public struct Facts: Equatable, Sendable {
        public var appVersion: String
        public var macOS: String
        public var macModel: String
        public var mode: String
        public var captureMode: String
        public var provider: String
        public var model: String
        /// "saved", "missing" or "not-needed".
        public var modelKey: String
        public var brain: String
        public var permissions: InputReadiness.Permissions
        public var lastTask: LastTask?
        /// The problem the app showed last (its own words), if any.
        public var lastProblem: String?
        /// Transport frame/drop counters for the current session, if any.
        public var mediaStats: MediaStats?
        /// Pure-memory FinalReviewGate veto statistics for the current session, if any.
        public var finalReviewStats: FinalReviewStats?

        public init(appVersion: String, macOS: String, macModel: String, mode: String, captureMode: String,
                    provider: String, model: String, modelKey: String, brain: String,
                    permissions: InputReadiness.Permissions, lastTask: LastTask? = nil, lastProblem: String? = nil,
                    mediaStats: MediaStats? = nil, finalReviewStats: FinalReviewStats? = nil) {
            self.appVersion = appVersion
            self.macOS = macOS
            self.macModel = macModel
            self.mode = mode
            self.captureMode = captureMode
            self.provider = provider
            self.model = model
            self.modelKey = modelKey
            self.brain = brain
            self.permissions = permissions
            self.lastTask = lastTask
            self.lastProblem = lastProblem
            self.mediaStats = mediaStats
            self.finalReviewStats = finalReviewStats
        }
    }

    public struct LastTask: Equatable, Sendable {
        public var state: String
        public var mode: String
        public var steps: Int
        public var seconds: Double?

        public init(state: String, mode: String, steps: Int, seconds: Double?) {
            self.state = state
            self.mode = mode
            self.steps = steps
            self.seconds = seconds
        }
    }

    /// What the user is told before copying.
    public static let contents = "Copies the app and macOS versions, mode, model name, which permissions are on, "
        + "whether a key is saved, the last task's state, redacted per-step agent call traces, and error lines from the brain logs, for a GitHub issue. "
        + "No keys, no request text and nothing seen on screen."

    /// Lines kept from each log, newest last.
    public static let logLines = 300
    static let lineLimit = 400

    /// The report as plain text. `logs` are (file name, contents), current
    /// first. `secrets` are the saved keys, removed wherever they appear.
    public static func text(_ f: Facts, logs: [(name: String, text: String)], secrets: [String],
                            home: String = NSHomeDirectory()) -> String {
        func clean(_ s: String) -> String { scrub(s, secrets: secrets, home: home) }
        var out = ["StarDive report (no keys, no request text, no screen content)", ""]
        out.append("App: \(f.appVersion)")
        out.append("macOS: \(f.macOS)")
        out.append("Mac: \(f.macModel)")
        out.append("Mode: \(f.mode), capture: \(f.captureMode)")
        out.append("Model: \(clean(f.provider)) / \(clean(f.model)), key: \(f.modelKey)")
        out.append("Brain: \(clean(f.brain))")
        let p = f.permissions
        out.append("Screen Recording: preflight \(onOff(p.screenRecording)), frames seen \(yesNo(p.screenFramesSeen))")
        out.append("Accessibility: \(onOff(p.accessibility))")
        out.append("Microphone: \(p.microphone.rawValue)")
        if let t = f.lastTask {
            let elapsed = t.seconds.map { String(format: "%.1f s", $0) } ?? "duration unavailable"
            out.append("Last task: \(t.state), \(t.mode) mode, \(t.steps) steps, \(elapsed)")
        }
        if let media = f.mediaStats {
            out.append("Media: sentFrames=\(media.sentFrames), droppedFrames=\(media.droppedFrames), sentEvents=\(media.sentEvents)")
        }
        if let review = f.finalReviewStats {
            out.append("FinalReview: evaluated=\(review.totalActionsEvaluated), allowed=\(review.actionsAllowed), g1=\(review.vetoedGate1TemporalEpoch), g2=\(review.vetoedGate2ReadOnlyOrTarget), g3=\(review.vetoedGate3SurfaceMutation), g4=\(review.vetoedGate4HighRisk), ann=\(review.annotationsEvaluated)/\(review.annotationsVetoed), waitCredits=\(review.waitCreditsApplied), interrupts=\(review.interruptsRecorded)")
        }
        if let problem = f.lastProblem { out.append("Last problem: \(clean(problem))") }
        for log in logs {
            let kept = safeLines(log.text, secrets: secrets, home: home)
            out.append("")
            out.append("--- \(log.name): \(kept.lines.count) lines kept, \(kept.left) left out ---")
            out.append(contentsOf: kept.lines)
        }
        return out.joined(separator: "\n") + "\n"
    }

    /// The allowlisted lines of one log (the last `logLines`), and how many
    /// other lines were left out.
    public static func safeLines(_ text: String, secrets: [String], home: String = NSHomeDirectory(),
                                 limit: Int = logLines) -> (lines: [String], left: Int) {
        var kept: [String] = []
        var left = 0
        var inTraceback = false
        // CRLF is one Character. Separate warnings from any preceding allowed line.
        for raw in text.split(whereSeparator: { $0 == "\n" || $0 == "\r\n" }) {
            let line = raw.trimmingCharacters(in: CharacterSet(charactersIn: "\r"))
            // Discard the path and OS error before traceback handling can copy them.
            if isRunLogWarning(line, inTraceback: inTraceback) {
                inTraceback = false
                kept.append("Run log may be incomplete. Check free disk space and write permissions for the log folder.")
                continue
            }
            if line.hasPrefix("Traceback (most recent call last)") {
                inTraceback = true
                kept.append(line)
                continue
            }
            if inTraceback {
                if line.hasPrefix(" ") || line.hasPrefix("\t") {
                    kept.append(scrub(line, secrets: secrets, home: home))  // frames and source lines
                    continue
                }
                inTraceback = false
                kept.append(scrub(line, secrets: secrets, home: home))  // the exception itself
                continue
            }
            if let safe = allowed(line) {
                kept.append(scrub(safe, secrets: secrets, home: home))
            } else {
                left += 1
            }
        }
        if kept.count > limit {
            left += kept.count - limit
            kept = Array(kept.suffix(limit))
        }
        return (kept, left)
    }

    private static func isRunLogWarning(_ line: String, inTraceback: Bool) -> Bool {
        // A progress update can leave a carriage return before the warning.
        // Check each part without treating arbitrary fragments as new log lines.
        line.split(separator: "\r").contains { part in
            let canIndent = inTraceback || part.startIndex != line.startIndex
            let message = canIndent ? part.drop(while: { $0 == " " || $0 == "\t" }) : part
            return message.hasPrefix("run log stopped: cannot write ")
                || message.hasPrefix("run log may be incomplete: cannot close ")
        }
    }

    /// The line to keep (maybe shortened), or nil to leave it out.
    static func allowed(_ line: String) -> String? {
        if let trace = allowedAgentTrace(line) { return trace }
        // "task 3 done: <summary>": the summary is the model's words about
        // the screen. Keep the status only. Other statuses keep their message
        // up to its first ": " ("task 3 stopped: Task stopped"): what follows
        // ("Task stopped: <summary>", an error's echoed body) can carry model
        // or instruction text. A colon inside a word (a model spec such as
        // openai:gpt-6-luna) is not a separator.
        if let m = line.firstMatch(of: #/^task (\S+) (\w+)(?:: (.*))?$/#) {
            let head = "task \(m.1) \(m.2)"
            guard m.2 != "done", let message = m.3.map(String.init) else { return head }
            let first = message.range(of: ": ").map { String(message[..<$0.lowerBound]) } ?? message
            let kept = first.trimmingCharacters(in: .whitespaces)
            return kept.isEmpty ? head : "\(head): \(kept)"
        }
        let prefixes = ["brain listening", "stardive ", "stardive.client ", "freefall ", "provider ", "push to talk:", "refused ", "Could not ",
                        "WARNING", "ERROR", "error:", "warning:"]
        if prefixes.contains(where: { line.hasPrefix($0) }) { return line }
        if line.firstMatch(of: #/^[A-Za-z_][\w.]*(Error|Exception|Warning|Exit|Interrupt)\b/#) != nil { return line }
        return nil
    }

    private static let agentTraceEnumValues: [String: Set<String>] = [
        "agent": ["skydive", "planner", "seed"],
        "ev": ["session_start", "step", "tool", "turn_end", "session_end", "speaker_rejected"],
        "in": ["voice", "text", "wake", "routine", "other"],
        "mode": ["drive", "background", "other"],
        "capture": ["screen", "app", "other"],
        "tier": ["cruise", "inspect", "recalled", "other"],
        "inspect_src": ["none", "model", "wait_loop", "scroll_loop", "click_loop", "prev_turn", "other"],
        "hires": ["none", "ok", "same_res", "timeout", "no_cap", "blocked", "cancelled", "other"],
        "ctrl": ["continue", "observe", "inspect", "recall", "done", "asked", "failed", "blocked", "cancelled", "other"],
        "effect": ["observed", "unknown", "not_checked"],
        "outcome": ["done", "asked", "failed", "cancelled", "blocked", "max_steps", "max_turns",
                    "error", "incomplete", "stopped", "stuck", "timeout", "unverified", "ok", "other"],
        "tool": ["cua_run_code", "act", "draw", "task", "inspect", "find", "say", "check", "submit_task", "other"],
        "speaker_reason": [
            "too_short", "mismatch", "insufficient_speech", "model_error", "profile_revoked",
            "invalid_embedding", "borderline_deferred", "local_stop", "cancelled",
            "buffer_limit", "invalid_pcm", "other",
        ],
    ]

    private static let agentTraceIntKeys: Set<String> = [
        "turn", "step", "idx", "tiles", "roi", "downgraded", "wire_b", "zooms", "steps", "turns",
        "cruise", "inspect", "model_inspect", "auto_inspect", "hires_ok", "hires_miss",
        "cmds", "roi_blk", "barge", "ws_roll", "compactions",
        "ttft_ms", "dur_ms", "in_tok", "out_tok", "img_tok", "cache_tok", "jpeg_q", "jpeg_sub",
        "code", "voiced_ms",
    ]

    private static let agentTraceVerbs: Set<String> = [
        "click", "double", "double_click", "right_click", "move", "drag", "scroll",
        "type", "key", "press", "open", "wait", "inspect", "ask", "note", "task",
        "say", "load_history", "draw_box", "draw_circle", "draw_arrow", "draw_line",
        "draw_label", "draw_ink", "highlight", "copy", "clear", "done", "none", "other",
    ]

    private static let agentTraceReceipts: Set<String> = [
        "ok", "dispatched", "dispatched_no_visual_change", "verified", "waited", "scheduled_inspect", "recalled",
        "history_unavailable", "note_saved", "done", "asked", "answer", "no_command",
        "no_command_retry", "loop_blocked_same_zone", "skipped_roi_mutated",
        "skipped_stale_context", "stale_target", "stale_view", "not_dispatched", "no_ack", "effect_unknown",
        "local_ax_guard_confirm", "local_ax_guard_cancelled", "local_ax_guard_timeout", "confirm_target_changed",
        "rejected", "blocked_readonly", "open_not_found",
        "open_unavailable", "open_needs_location", "draw_failed", "frame_held",
        "no_frame", "cancelled", "authority_blocked", "denied", "error", "none", "other",
    ]

    private static let agentTraceCaps: Set<String> = [
        "frame_inspect", "tile_grid", "ax", "direct", "jev", "none",
    ]

    private static let agentTraceErrors: Set<String> = [
        "realtime_timeout", "response_cancelled", "response_incomplete", "response_failed",
        "provider_error", "frame_held", "no_frame", "cancelled", "stale_target", "stale_view",
        "not_dispatched", "no_ack", "effect_unknown", "local_ax_guard_confirm",
        "local_ax_guard_cancelled", "local_ax_guard_timeout", "confirm_target_changed", "loop_blocked_same_zone", "skipped_roi_mutated",
        "open_not_found", "open_unavailable", "open_needs_location", "draw_failed",
        "authority_blocked", "start_failed", "scope_changed", "sharing_disabled",
        "window_lost", "app_not_in_front", "off_target_app", "off_target_window",
        "post_permission_denied", "timeout", "stuck", "stopped", "unverified", "other",
    ]

    private static let agentTraceAllKeys: Set<String> = Set(agentTraceEnumValues.keys)
        .union(agentTraceIntKeys)
        .union(["ts", "sid", "task", "model", "src", "sent", "verbs", "rcpt", "caps", "err", "speaker_similarity"])

    /// Strictly validates a content-free `agent.trace key=value ...` line so tampered
    /// or malformed log lines can never smuggle user text, paths, URLs, or secrets.
    static func allowedAgentTrace(_ line: String) -> String? {
        guard line.hasPrefix("agent.trace ") else { return nil }
        let parts = line.split(separator: " ", omittingEmptySubsequences: false)
        guard parts.count >= 3, parts[0] == "agent.trace" else { return nil }
        var seen: Set<String> = []
        for rawToken in parts.dropFirst() {
            let token = String(rawToken)
            guard let eq = token.firstIndex(of: "=") else { return nil }
            let key = String(token[..<eq])
            let val = String(token[token.index(after: eq)...])
            guard agentTraceAllKeys.contains(key), !seen.contains(key), !val.isEmpty else { return nil }
            guard val.firstMatch(of: #/^[A-Za-z0-9_.:/+,-]{1,80}$/#) != nil else { return nil }
            if val.contains("://") || val.contains("..") || val.contains("@") || val.contains("\\")
                || val.hasPrefix("/") || val.hasPrefix("~") {
                return nil
            }
            if val.firstMatch(of: #/(?i)(?:^sk-[a-z0-9_-]{8,}|bearer|api[_-]?key|token|secret|password)/#) != nil {
                return nil
            }
            if let allowedEnums = agentTraceEnumValues[key] {
                guard allowedEnums.contains(val) else { return nil }
            } else if agentTraceIntKeys.contains(key) {
                guard val.allSatisfy(\.isASCII) && val.allSatisfy(\.isNumber) else { return nil }
            } else if key == "src" || key == "sent" {
                guard val.firstMatch(of: #/^[1-9][0-9]{0,4}x[1-9][0-9]{0,4}$/#) != nil else { return nil }
            } else if key == "ts" {
                guard val.firstMatch(of: #/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/#) != nil else { return nil }
            } else if key == "sid" {
                guard val.firstMatch(of: #/^[0-9a-f]{4,16}$/#) != nil else { return nil }
            } else if key == "task" {
                guard val.firstMatch(of: #/^[A-Za-z0-9_-]{1,24}$/#) != nil else { return nil }
            } else if key == "model" {
                guard val.firstMatch(of: #/^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,63}$/#) != nil else { return nil }
            } else if key == "verbs" {
                guard val.split(separator: ",", omittingEmptySubsequences: false).allSatisfy({ agentTraceVerbs.contains(String($0)) }) else { return nil }
            } else if key == "rcpt" {
                guard val.split(separator: ",", omittingEmptySubsequences: false).allSatisfy({ agentTraceReceipts.contains(String($0)) }) else { return nil }
            } else if key == "caps" {
                guard val.split(separator: ",", omittingEmptySubsequences: false).allSatisfy({ agentTraceCaps.contains(String($0)) }) else { return nil }
            } else if key == "err" {
                guard agentTraceErrors.contains(val)
                    || val.firstMatch(of: #/^[A-Z][A-Za-z0-9]{1,39}(?:Error|Exception|Warning|Timeout|Cancelled)$/#) != nil
                else { return nil }
            } else if key == "speaker_similarity" {
                guard val.firstMatch(of: #/^-?(?:0(?:\.\d{1,3})?|1(?:\.0{1,3})?)$/#) != nil else { return nil }
            }
            seen.insert(key)
        }
        guard seen.contains("agent"), seen.contains("ev") else { return nil }
        return line
    }

    /// Keys out, quoted text blanked (a typed line or a title in quotes),
    /// the home folder shortened, one line at most `lineLimit` characters.
    /// Traceback `File "..."` paths keep their path.
    public static func scrub(_ line: String, secrets: [String], home: String = NSHomeDirectory()) -> String {
        var t = BrainLaunch.redact(line, secrets: secrets)
        if !home.isEmpty, home != "/" { t = t.replacingOccurrences(of: home, with: "~") }
        let isFrame = t.trimmingCharacters(in: .whitespaces).hasPrefix("File \"")
        if !isFrame { t = blankQuotes(t) }
        return t.count > lineLimit ? String(t.prefix(lineLimit - 1)) + "…" : t
    }

    /// Quoted text blanked, escaped quotes included (`"a \"b\" c"` is one
    /// string), and an unclosed quote blanks to the end of the line, so a
    /// cut-off typed line never leaks its tail.
    static func blankQuotes(_ line: String) -> String {
        var t = line
        t = t.replacingOccurrences(of: #""(?:[^"\\]|\\.?)*(?:"|$)"#, with: "\"…\"", options: .regularExpression)
        t = t.replacingOccurrences(of: #"“[^”]*(?:”|$)"#, with: "“…”", options: .regularExpression)
        t = t.replacingOccurrences(of: #"(^|[\s(\[=:])'(?:[^'\\]|\\.?)*(?:'|$)"#, with: "$1'…'",
                                   options: .regularExpression)
        return t
    }

    static func onOff(_ b: Bool) -> String { b ? "on" : "off" }
    static func yesNo(_ b: Bool) -> String { b ? "yes" : "no" }
}
