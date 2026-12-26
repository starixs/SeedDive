import Foundation

/// What the companion says when something goes wrong, in two sizes: a plain
/// line that fits the 40-character overlay label, and the full reason for the
/// answer card. Pure, so every message is testable without a window.
public struct CompanionNotice: Equatable, Sendable {
    /// The overlay label's limit, in characters.
    public static let limit = 40

    /// At most `limit` characters, plain words, never cut mid-word.
    public let short: String
    /// Everything we know, for the answer card.
    public let full: String

    public init(short: String, full: String) {
        self.short = Self.fit(short)
        self.full = full
    }

    /// `text` on one line within `limit` characters: whole words, then "…".
    public static func fit(_ text: String, limit: Int = limit) -> String {
        let one = text.split(whereSeparator: \.isNewline).joined(separator: " ")
            .split(separator: " ", omittingEmptySubsequences: true).joined(separator: " ")
        guard one.count > limit else { return one }
        var out = ""
        for word in one.split(separator: " ") {
            let next = out.isEmpty ? String(word) : out + " " + word
            if next.count > limit - 1 { break }
            out = next
        }
        if out.isEmpty { out = String(one.prefix(limit - 1)) }  // one long word
        while let last = out.last, ",;:-".contains(last) { out.removeLast() }
        return out + "…"
    }

    // MARK: - Errors from the brain (`error` events)

    /// Task feedback expires with the overlay. It does not require a settings
    /// change, and must not replace a pending permission or approval card.
    public static func taskFeedback(code: String, message: String) -> String? {
        if code == "stopped", message.contains("command failed or denied") {
            return "操作未能执行或被拒绝，任务已停止。请核对当前窗口。"
        }
        if code == "voice_task" {
            return message.range(of: "[一-鿿]", options: .regularExpression) != nil
                ? fit(message) : "本次语音请求未提交，请核对当前任务。"
        }
        guard code == "unverified" else { return nil }
        if message.contains("No new screen frame after the input")
            || message.contains("No visible navigation after the input")
            || message.contains("No new evidence of navigation while waiting") {
            return "暂时无法从新画面确认操作结果，请核对当前窗口。"
        }
        if message.contains("folder transition after the gesture") || message.contains("已发出双击") {
            return "已发出双击，暂时无法确认文件夹是否打开。"
        }
        if message.contains("已执行打开操作") { return "已执行打开操作，暂时无法确认文件夹是否打开。" }
        if message.contains("folder demonstration") { return "暂时无法确认文件夹操作演示是否完成。" }
        if message.contains("folder") || message.contains("directory") {
            return "暂时无法确认文件夹是否打开，请核对当前窗口。"
        }
        return nil
    }

    /// Display only fixed descriptions of the capture state. The wire reason is free text.
    public static func screenHold(_ reason: String) -> CompanionNotice {
        let short: String
        let detail: String
        switch reason {
        case "frame held: the focused element may be a password field and could not be checked":
            short = tr("焦点无法核实，已暂停共享", "Sharing paused. Can't verify focus.")
            detail = tr("暂时无法判断焦点是否在密码框内。请将焦点移到目标应用的非敏感区域，再重试。",
                        "StarDive couldn't check whether focus was in a password field. Move focus to a non-sensitive area of the app and try again.")
        case "frame held: focused password field has no bounds":
            short = tr("无法遮挡密码框，已暂停共享", "Cannot mask the password field.")
            detail = tr("无法确定当前密码框的位置。请先将焦点移出密码框，再重试。",
                        "StarDive couldn't locate the focused password field to mask it. Move focus out of the field and try again.")
        case "frame held: Accessibility is off, so password fields cannot be hidden":
            short = tr("辅助功能不可用，已暂停共享", "Sharing needs Accessibility access.")
            detail = tr("无法使用辅助功能检查密码框。请在系统设置中核对 StarDive 的辅助功能权限。",
                        "StarDive couldn't use Accessibility to check password fields. Check its Accessibility permission in System Settings.")
        case "frame held: the focused field in a web page could not be checked":
            short = tr("网页焦点无法核实，已暂停共享", "Can't verify focus on this page.")
            detail = tr("暂时无法检查网页中获得焦点的输入框。请将焦点移到页面的非敏感区域，再重试。",
                        "StarDive couldn't check the focused field on this page. Move focus to a non-sensitive area of the page and try again.")
        case "frame held: the web page is too large to check for password fields":
            short = tr("网页过大，无法完成安全检查", "Page too large to check safely.")
            detail = tr("网页内容过多，无法完成密码框检查。请在页面中选定一个非敏感区域，再重试。",
                        "The page was too large to check for password fields. Focus a non-sensitive area of the page and try again.")
        case "frame held: the web page shows no content to Accessibility":
            short = tr("辅助功能无法读取网页内容", "Page unavailable to Accessibility.")
            detail = tr("网页未向辅助功能提供内容，无法完成密码框检查。请等页面载入后再试。",
                        "The page exposed no content to Accessibility, so StarDive couldn't check for password fields. Wait for the page to load and try again.")
        case "waiting for a fresh frame after capture resumed":
            short = tr("暂停已解除，尚未收到新画面", "No fresh frame after sharing resumed.")
            detail = tr("暂停已解除，但尚未收到可用的新画面。请在画面更新后重试。",
                        "The pause ended, but no usable new frame arrived. Try again after the screen updates.")
        case "screen capture failed":
            short = tr("屏幕采集失败", "Screen capture failed.")
            detail = tr("屏幕采集失败。请检查屏幕共享状态后重试。",
                        "Screen capture failed. Check screen sharing and try again.")
        default:
            short = tr("屏幕共享已暂停", "Screen sharing paused.")
            detail = tr("未能获取可用画面。请检查屏幕共享状态后重试。",
                        "No usable screen frame was available. Check screen sharing and try again.")
        }
        return CompanionNotice(short: short, full: detail)
    }

    /// Match complete server error envelopes, never provider or quoted text.
    public static func screenFailure(code: String, message: String) -> CompanionNotice? {
        let prefix: String
        let suffix: String
        let outcome: String
        switch code {
        case "error", "stopped":
            prefix = code == "error" ? "Task failed: the app stopped sending the screen: "
                                     : "Task stopped: the app stopped sending the screen: "
            suffix = ""
            outcome = tr("任务已停止。", "The task stopped. ")
        case "instant":
            prefix = "Nothing was done: the app stopped sending the screen ("
            suffix = ")."
            outcome = tr("这条指令没有执行。", "This command did not run. ")
        case "unverified":
            prefix = "Task ended without verification: model said done but the app held the screen until the deadline ("
            suffix = "), so it was not checked"
            outcome = tr("没有核实操作结果。", "The outcome was not verified. ")
        default:
            return nil
        }
        let text = message.trimmingCharacters(in: .whitespacesAndNewlines)
        guard text.hasPrefix(prefix) else { return nil }
        let reason = text.hasSuffix(suffix) ? String(text.dropFirst(prefix.count).dropLast(suffix.count)) : ""
        let notice = screenHold(reason)
        return CompanionNotice(short: notice.short, full: outcome + notice.full)
    }

    /// Extracts a standard 3-digit HTTP status code (e.g. 401, 429, 502) from a raw error message.
    public static func extractHTTPStatus(from message: String) -> String? {
        guard let range = message.range(of: #"\b(?:HTTP\s+)?([45]\d{2})\b"#, options: [.regularExpression, .caseInsensitive]) else {
            return nil
        }
        let matched = message[range]
        return matched.split(whereSeparator: { !$0.isNumber }).last.map(String.init)
    }

    /// Parses actual turn counts (and any automatic extension turns) from a
    /// brain `max_turns` message like `"Stopped after 16 turns (extended 6) without finishing"`.
    public static func maxTurnsCounts(from message: String) -> (turns: Int, extended: Int?)? {
        guard let regex = try? NSRegularExpression(
            pattern: #"\bStopped after (\d+) turns?\b(?:\s*\(extended (\d+)\))?"#,
            options: [.caseInsensitive]
        ) else { return nil }
        let ns = message as NSString
        guard let match = regex.firstMatch(in: message, range: NSRange(location: 0, length: ns.length)),
              match.range(at: 1).location != NSNotFound,
              let turns = Int(ns.substring(with: match.range(at: 1))) else {
            return nil
        }
        let extRange = match.range(at: 2)
        let extended = extRange.location != NSNotFound ? Int(ns.substring(with: extRange)) : nil
        return (turns, extended)
    }

    /// A plain line for an `error` event. Short messages pass as they are;
    /// long ones get a plain summary by code, and the card keeps the message.
    public static func error(code: String, message: String) -> CompanionNotice {
        if let pause = screenFailure(code: code, message: message) { return pause }
        if let text = taskFeedback(code: code, message: message) {
            return CompanionNotice(short: text, full: text)
        }
        let msg = message.trimmingCharacters(in: .whitespacesAndNewlines)
        if code == "max_turns", let counts = maxTurnsCounts(from: msg) {
            if let ext = counts.extended, ext > 0 {
                return CompanionNotice(
                    short: tr("已执行 \(counts.turns) 步（延长 \(ext) 步）未完成",
                              "Stopped after \(counts.turns) steps (+\(ext) ext)"),
                    full: tr("已执行 \(counts.turns) 步（已自动延长 \(ext) 步），任务仍未完成。请先核对当前画面，再决定是否继续。",
                             "Stopped after \(counts.turns) steps (extended \(ext)) before finishing. Check the current screen before continuing.")
                )
            }
            return CompanionNotice(
                short: tr("已执行 \(counts.turns) 步，达到步数上限",
                          "Stopped after \(counts.turns) steps (limit)"),
                full: tr("已执行 \(counts.turns) 步，已达当前步数上限。请先核对当前画面，再决定是否继续。",
                         "Stopped after \(counts.turns) steps without finishing. Check the current screen before continuing.")
            )
        }
        let lower = msg.lowercased()
        let model = modelProblem(lower)
        let named = ["timeout", "stuck", "max_turns", "unverified", "instant", "insert", "agent_acting", "acting_lock",
                     "audio", "audio_busy", "audio_empty", "capture_start"]

        if !SeedLanguage.chinese && msg.count <= limit && !msg.isEmpty {
            return CompanionNotice(short: msg, full: withNextStep(msg, code: code))
        }
        if SeedLanguage.chinese && !msg.isEmpty && msg.range(of: "[一-鿿]", options: .regularExpression) != nil && msg.count <= limit {
            return CompanionNotice(short: msg, full: withNextStep(msg, code: code))
        }

        let short: String
        switch code {
        case "timeout":
            short = tr("耗时过长，已停止", "Took too long, so I stopped")
        case "stuck":
            short = tr("连续卡在同一操作，已停止", "Stuck on the same step, so I stopped")
        case "max_turns":
            short = tr("已达最大步数，任务停止", "Ran out of steps before finishing")
        case "unverified":
            short = tr("已执行，但暂无法确认结果", "Done, but I could not confirm it")
        case "instant":
            short = tr("指令未能执行", "That command did not run")
        case "insert":
            short = tr("插入未执行", "Insert did not run")
        case "agent_acting":
            short = tr("已有任务正在执行", "Another agent is acting")
        case "acting_lock":
            short = tr("无法获取操作锁", "Cannot create the acting lock")
        case "audio", "audio_busy", "audio_empty":
            short = tr("未能识别语音", "I could not hear that")
        case "capture_start":
            short = tr("屏幕采集已停止", "Screen capture stopped")
        default:
            short = model?.short ?? tr("执行未成功", "That did not work")
        }

        if SeedLanguage.chinese {
            if !named.contains(code), let model {
                let statusSuffix = extractHTTPStatus(from: msg).map { "（HTTP \($0)）" } ?? ""
                let full = model.short == model.step
                    ? "\(model.short)\(statusSuffix)。"
                    : "\(model.short)\(statusSuffix)。\(model.step)"
                return CompanionNotice(short: short, full: full)
            }
            if msg.isEmpty || msg.range(of: "[一-鿿]", options: .regularExpression) == nil {
                if let status = extractHTTPStatus(from: msg) {
                    return CompanionNotice(short: short, full: "\(short)（HTTP \(status)）。")
                }
                if named.contains(code) {
                    return CompanionNotice(short: short, full: short)
                }
                if msg.count <= limit && !msg.isEmpty {
                    return CompanionNotice(short: msg, full: msg)
                }
                return CompanionNotice(short: short, full: short)
            }
        }
        return CompanionNotice(short: short, full: withNextStep(msg.isEmpty ? short : msg, code: code))
    }

    /// The next step for each model failure, in the words the brain uses
    /// (providers/base.py `next_step`).
    static let keyStep = tr("请在「设置 → 模型与语音」重新检查密钥。", "Re-enter the key in Settings > Models.")
    static let quotaStep = tr("请稍等片刻或切换其他模型。", "Wait a minute or pick another model.")
    static let slowStep = tr("请重试，或切换更快的模型。", "Try again, or pick a faster model.")
    static let networkStep = tr("请检查网络或代理设置后重试。", "Check your connection or proxy, then try again.")

    static func modelProblem(_ lower: String) -> (short: String, step: String)? {
        // Only the reason describes the error. Model tags can contain dates
        // like 20240401, which would otherwise look like an HTTP 401.
        var lower = lower[...]
        if lower.hasPrefix("model call failed (") {
            guard let end = lower.range(of: "): ") else { return nil }
            lower = lower[end.upperBound...]
            let start = "Start your local model server"
            if lower.hasPrefix(start.lowercased() + " ") {
                let text = tr("请先启动本地模型服务", start)
                return (text, text)
            }
        }
        if lower.contains("401") || lower.contains("403") || lower.contains("api key") || lower.contains("unauthorized") {
            return (tr("模型拒绝了当前密钥", "The model refused the key"), keyStep)
        } else if lower.contains("429") || lower.contains("quota") || lower.contains("rate limit") {
            return (tr("模型繁忙或额度不足", "The model is busy or out of quota"), quotaStep)
        } else if lower.contains("timed out") || lower.contains("took longer") || lower.contains("timeout") {
            return (tr("模型响应超时", "The model took too long"), slowStep)
        } else if lower.contains("connect") || lower.contains("network") || lower.contains("offline") {
            return (tr("无法连接到模型服务", "Could not reach the model"), networkStep)
        }
        return nil
    }

    /// The card says what to do next for a model failure, unless the brain
    /// already did (it leads its message with the step).
    static func withNextStep(_ full: String, code: String) -> String {
        let named = ["timeout", "stuck", "max_turns", "unverified", "instant", "insert", "agent_acting", "acting_lock",
                     "audio", "audio_busy", "audio_empty", "capture_start"]
        guard !named.contains(code), let step = modelProblem(full.lowercased())?.step else { return full }
        let known = [step, keyStep, quotaStep, slowStep, networkStep, "Re-enter the key", "Wait a minute",
                     "Try again in a minute", "Check your connection", "重新检查密钥", "切换其他模型", "检查网络"]
        if known.contains(where: { full.contains($0) }) { return full }
        let sep = SeedLanguage.chinese ? (full.hasSuffix("。") ? "" : "。") : (full.hasSuffix(".") ? " " : ". ")
        return full + sep + step
    }

    // MARK: - The connection to the brain

    /// Lost the connection; StarDive is trying again by itself.
    public static func reconnecting(reason: String, attempt: Int, of total: Int) -> CompanionNotice {
        let why = reason.trimmingCharacters(in: .whitespacesAndNewlines)
        return CompanionNotice(
            short: tr("连接已断开，正在重连", "Lost the brain. Reconnecting"),
            full: tr("与桌面服务连接中断，正在自动重连（第 \(attempt)/\(total) 次）。恢复前不会执行任务。",
                     "StarDive lost its connection to the brain" + (why.isEmpty ? "" : " (\(why))")
                        + ". It is reconnecting by itself (try \(attempt) of \(total)). Nothing runs until it is back."))
    }

    /// Back after a lost connection.
    public static let reconnected = CompanionNotice(
        short: tr("已重新连接", "Back online"),
        full: tr("已重新连接到桌面服务。断连前运行中的任务已停止，如需继续请重新发起。",
                 "StarDive is connected to the brain again. A task that was running when the connection dropped was stopped; ask again to run it."))

    /// Every try failed: the user decides what next.
    public static func gaveUp(reason: String, tries: Int) -> CompanionNotice {
        let why = reason.trimmingCharacters(in: .whitespacesAndNewlines)
        let zhDetail = (why.range(of: "[一-鿿]", options: .regularExpression) != nil) ? "（\(why)）" : ""
        return CompanionNotice(
            short: tr("无法连接运行服务", "Can't reach the desktop service"),
            full: tr("StarDive 尝试 \(tries) 次后仍无法连接运行服务\(zhDetail)。请检查「\(BrainLaunch.serviceSettingsPath)」中的设置，或重新发起请求。",
                     "StarDive could not reach the desktop service after \(tries) tries" + (why.isEmpty ? "" : " (\(why))")
                         + ". Check \(BrainLaunch.serviceSettingsPath), or ask again to try once more."))
    }

    // MARK: - Live

    /// Live was refused because the voice stays on this Mac. Names what keeps
    /// Live off: the speech `model` picked, the "Voice stays on this Mac"
    /// switch (`whisperServer`), or, with neither set in the app, the
    /// connected brain's own choice. Both settings are named when both are
    /// on: changing only one would leave Live refused. What to do comes
    /// first, because the bubble cuts long text. For a setting it never says
    /// the voice stays here: a brain someone else started can ignore it.
    public static func liveRefused(model: LocalSpeechModel?, whisperServer: Bool) -> CompanionNotice {
        let why = tr("连续语音需要向云端传输音频。", " Live streams your voice to its model.")
        if let model {
            return CompanionNotice(
                short: tr("已选择 \(model.name)，连续语音关闭", "\(model.name) is picked: Live is off"),
                full: (whisperServer
                    ? tr("如需开启连续语音，请在「设置 → 语音」中将转写模型改为云端并关闭本机 Whisper 服务。",
                         "To use Live, in Settings > Voice choose Cloud for Speech recognition and turn off Voice stays on this Mac.")
                    : tr("如需开启连续语音，请在「设置 → 语音」中将转写模型从 \(model.name) 改为云端。",
                         "To use Live, choose Cloud instead of \(model.name) in Settings > Voice > Speech recognition.")) + why)
        }
        if whisperServer {
            return CompanionNotice(
                short: tr("本机 Whisper 已开启，连续语音关闭", "Voice stays on this Mac: Live is off"),
                full: tr("如需开启连续语音，请在「设置 → 语音」中关闭本机 Whisper 服务。",
                         "To use Live, turn off Voice stays on this Mac in Settings > Voice.") + why)
        }
        return CompanionNotice(
            short: tr("当前服务仅限本机转写，连续语音关闭", "The brain keeps voice local: Live is off"),
            full: tr("如需开启连续语音，请启用云端转写设置；若刚改完语音设置，请稍后重试。",
                     "To use Live, start the brain with a cloud --stt, or set stt in ~/.config/stardive/config.toml. "
                        + "If you just changed Settings > Voice, try again in a moment."))
    }
}

/// When to try the brain again after the connection drops: a few quick tries
/// that back off, then stop and say so. Pure, so the schedule is testable.
public struct ReconnectPolicy: Equatable, Sendable {
    public let delays: [Double]

    public init(delays: [Double] = [0.5, 1, 2, 4, 8]) { self.delays = delays }

    public var tries: Int { delays.count }

    /// Seconds before try `attempt` (1-based), or nil when every try is used.
    public func delay(before attempt: Int) -> Double? {
        attempt >= 1 && attempt <= delays.count ? delays[attempt - 1] : nil
    }
}

/// Shared copy for pausing and resuming continuous listening without repetitive
/// credit/token nagging in everyday use.
public enum ListeningGuidance {
    public static var pauseAccessibility: String {
        tr("暂停聆听", "Pause listening")
    }

    public static var resumeAccessibility: String {
        tr("继续聆听", "Resume listening")
    }

    public static var pauseHelp: String {
        tr("暂停聆听并关麦（连按两次 Esc 也可暂停，点麦克风恢复）",
           "Pause listening and mute (press Esc twice to pause, click the mic to resume)")
    }

    public static var resumeHelp: String {
        tr("继续聆听，开启麦克风",
           "Resume listening and unmute microphone")
    }

    public static var listeningCaption: String {
        tr("直接说出指令即可",
           "Just speak your request")
    }

    public static var pausedHeadline: String {
        tr("暂停聆听",
           "Listening paused")
    }

    public static var pausedCaption: String {
        tr("点麦克风恢复聆听",
           "Click mic to resume")
    }

    public static var settingsHint: String {
        tr("点击小岛右侧麦克风按钮、按收音快捷键（默认 左⇧Z）或连按两次 Esc 即可暂停聆听并关麦，片刻后小岛自动收起；随时可再次按下恢复。",
           "Click the mic button on the island, press the voice shortcut (default L⇧Z), or press Esc twice to pause listening and mute; the island hides automatically after a moment.")
    }

    public static var menuBarLiveHint: String {
        tr("实时聆听已开启。点小岛麦克风按钮（默认 左⇧Z）可只关麦，连按两次 Esc 结束本轮。",
           "Live listening is on. Click the island mic button (default L⇧Z) to mute without stopping tasks, or press Esc twice to end the turn.")
    }

    public static var menuBarPausedHint: String {
        tr("已暂停聆听。按唤起快捷键或点小岛麦克风可随时恢复。",
           "Listening is paused. Press the summon shortcut or click the island mic to resume.")
    }
}

/// Pure normalized bar-height calculator for the 5-bar island voiceprint.
/// Active listening ripples gently even in silence and scales with mic level;
/// paused listening stays completely still and uniform.
public enum VoiceprintWaveMath {
    public static let barCount = 5
    /// Static frozen voiceprint silhouette shown dimmed when listening is paused.
    public static let pausedHeights: [Double] = [0.30, 0.56, 0.72, 0.50, 0.28]
    private static let envelope: [Double] = [0.58, 0.86, 1.0, 0.86, 0.58]
    private static let phaseOffsets: [Double] = [0.0, 1.15, 2.35, 3.55, 4.75]
    private static let stillActiveHeights: [Double] = [0.42, 0.78, 0.96, 0.72, 0.40]

    public static func freeze(lastHeights: [Double]) -> [Double] {
        guard lastHeights.count == barCount else { return pausedHeights }
        return lastHeights.map { min(1.0, max(0.18, $0)) }
    }

    public static func barHeights(active: Bool, level: Int?, time: Double, still: Bool = false) -> [Double] {
        guard active else {
            return pausedHeights
        }
        if still { return stillActiveHeights }
        let clamped = Double(min(5, max(0, level ?? 0))) / 5.0
        let floor = 0.28 + clamped * 0.20
        let swing = 0.24 + clamped * 0.48
        return (0..<barCount).map { i in
            let primary = 0.5 + 0.5 * sin(time * 4.6 + phaseOffsets[i])
            let harmonic = 0.5 + 0.5 * sin(time * 7.3 - phaseOffsets[i] * 0.7)
            let wave = primary * 0.72 + harmonic * 0.28
            let raw = floor + swing * wave * envelope[i]
            return min(1.0, max(0.18, raw))
        }
    }
}
