import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// The same view is hosted by the one panel and by the offscreen renderer.
struct AgentIsland: View {
    @ObservedObject var session: IslandSession
    @ObservedObject var state: AppState
    @Environment(\.colorScheme) private var scheme
    @FocusState private var typing: Bool
    @FocusState private var declineFocused: Bool
    @ViewState private var copiedReply = false
    @Environment(\.accessibilityReduceMotion) private var reduced
    @Environment(\.onboardingStatic) private var still
    @ViewState private var raised = false

    init(session: IslandSession) {
        self.session = session
        self.state = session.state
    }

    init(state: AppState, preview: IslandPhase = .ready) {
        self.init(session: IslandSession(state: state, preview: preview))
    }

    var statusText: (String, Color) {
        switch state.status {
        case .off: return ("Not connected", P.ink3)
        case .connecting: return ("Connecting", P.hold)
        case .unreachable: return ("Not reachable", P.danger)
        case .connected:
            if let warning = state.menuBarMicWarning { return (warning, P.danger) }
            if state.usesSeedModel && !state.arkFrameReady { return ("Waiting for screen", P.hold) }
            let s = state.menuBarActivity.displayLabel
            return s == .idle ? ("Ready", P.success) : (s.word, s.dot)
        }
    }

    private var statusLabel: String {
        switch state.status {
        case .off: return tr("未连接", statusText.0)
        case .connecting: return tr("正在连接", statusText.0)
        case .unreachable: return tr("连接中断", statusText.0)
        case .connected:
            if state.menuBarMicWarning != nil { return tr("未收到声音", statusText.0) }
            if state.usesSeedModel && !state.arkFrameReady { return tr("等待画面", "Waiting for screen") }
            return state.menuBarActivity.displayLabel.localizedWord
        }
    }

    private var phase: IslandPhase { session.phase }
    private var recording: Bool { state.live || state.listening }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: isCompactPill ? 28 : 22, style: .continuous)
        ZStack {
            if phase == .approval, case .approval(let decision) = session.content {
                decisionView(decision)
                    .offset(y: raised || reduced || still ? 0 : 16)
                    .opacity(raised || reduced || still ? 1 : 0)
                    .onAppear {
                        if reduced { raised = true }
                        else { withAnimation(.easeOut(duration: 0.32)) { raised = true } }
                    }
                    .onDisappear { raised = false }
            } else if phase == .invitation || phase == .finished {
                HStack(spacing: 10) {
                    markSlot
                    if phase == .invitation {
                        if state.usesUnifiedIsland {
                            wakeHint
                        } else if state.shortcutNote == nil {
                            shortcut
                        } else {
                            Button(tr("检查说话快捷键", "Check talk shortcut")) { state.showSettings(.shortcuts) }
                                .buttonStyle(SeedActionLink())
                        }
                    } else { Text(message).font(T.headline).lineLimit(1) }
                    Spacer(minLength: 0)
                    if phase == .invitation { typeButton }
                    dismiss
                }
            } else if phase != .hidden {
                VStack(alignment: .leading, spacing: 8) {
                    headline
                    if phase == .reply || phase == .problem { reading }
                    if phase == .reply && !state.questionOptions.isEmpty {
                        questionOptionRow
                    }
                    if phase == .problem {
                        Spacer(minLength: 0)
                        problemActions
                    }
                }
            }
        }
        .padding(.horizontal, 16).padding(.vertical, isCompactPill ? 10 : 12)
        .frame(width: session.size.width, height: session.size.height)
        .background(isCompactPill ? P.midnight : P.surface, in: shape)
        .overlay(shape.strokeBorder(phase == .approval ? P.hold.opacity(0.75) : phase == .invitation ? P.signal.opacity(0.66) : isCompactPill ? Color.white.opacity(0.19) : P.hairlineStrong,
                                    lineWidth: phase == .approval ? 1.15 : phase == .invitation ? 1.1 : 0.75)
            .allowsHitTesting(false))
        .overlay(alignment: .topLeading) {
            if phase != .hidden && !inPlaceTyping && !(session.signal == .idle && session.canPoint && (phase == .typing || phase == .ready)) {
                IslandMark(signal: session.signal, level: state.micBars,
                           background: isCompactPill ? P.midnight : P.surface,
                           ink: isCompactPill ? .white : P.ink,
                           still: still)
                    .offset(x: 16, y: isCompactPill ? session.size.height / 2 - 13 : phase == .approval ? 12 : 15)
                    .allowsHitTesting(false)
            }
        }
        .clipShape(shape)
        .foregroundStyle(isCompactPill ? Color.white : P.ink).tint(isCompactPill ? P.signal : P.accent)
        .environment(\.colorScheme, isCompactPill ? .dark : scheme)
        .onHover { inside in
            session.hover(inside)
            if case .approval(let decision) = session.content, state.overlay.model.confirm?.start == decision.start {
                state.overlay.model.hoverConfirm(inside)
            }
        }
        .onMoveCommand { direction in
            guard phase == .approval else { return }
            if direction == .left { session.send(.biasLeft) }
            else if direction == .right { session.send(.biasRight) }
        }
        .onExitCommand {
            if case .approval(let c) = session.content { state.decline(c) }
            else if inPlaceTyping { session.toggleEditing() }
            else { session.send(state.canStop ? .stop : .dismiss) }
        }
        .onChange(of: phase, initial: true) { _, new in
            if new == .typing { DispatchQueue.main.async { typing = true } }
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("StarDive Agent Island")
        .accessibilityValue(signalDescription)
        .onChange(of: session.signal) { _, _ in
            guard !still, phase != .approval, !signalDescription.isEmpty else { return }
            Announcer.shared.announce(signalDescription)
        }
    }

    private var signalDescription: String {
        switch session.signal {
        case .idle:
            return (phase == .listening && isPausedListening && !state.listening && !state.awaitingLiveStart)
                ? ListeningGuidance.pausedHeadline : ""
        case .listening, .waking: return listeningPrompt
        case .thinking: return tr("正在理解", "Thinking")
        case .working: return tr("正在执行", "Working")
        case .waiting:
            if state.waitingForDecision { return tr("等待确认", "Waiting for approval") }
            if state.turnProgress == .question { return tr("等你回答", "Waiting for your answer") }
            return phase == .listening ? listeningPrompt : tr("等待就绪", "Waiting")
        case .done: return tr("已完成", "Done")
        case .error: return state.turnProgress == .failedStep
            ? tr("这一步未成功", "Step failed") : tr("需要你处理", "Needs attention")
        }
    }

    private var isCompactPill: Bool {
        switch phase {
        case .invitation, .finished, .ready, .typing, .listening, .processing, .working:
            return true
        default:
            return false
        }
    }

    private var markSlot: some View {
        Color.clear.frame(width: 28, height: 28).accessibilityHidden(true)
    }

    private var isPausedListening: Bool {
        !state.live && state.usesUnifiedIsland
    }

    private var isListeningBarContext: Bool {
        state.live || (isPausedListening && !state.listening && !state.awaitingLiveStart)
    }

    private var inPlaceTyping: Bool {
        phase == .typing && session.pointCount == 0 && isListeningBarContext
    }

    @MainActor static func showsTaskStop(phase: IslandPhase, state: AppState) -> Bool {
        phase == .processing || phase == .working
            || state.current != nil
            || state.pendingDecision != nil
            || state.listening
            || state.awaitingLiveStart
            || !state.pendingText.isEmpty
    }

    @ViewBuilder private var wakeHint: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 8) {
                Text(ListeningGuidance.pausedHeadline)
                    .font(phase == .invitation ? T.headline : T.title)
                    .lineLimit(1).minimumScaleFactor(0.82)
                VoiceprintWave(active: false, level: nil, onDark: isCompactPill, still: still)
            }
            if phase != .invitation {
                Text(pausedCaption)
                    .font(T.caption).foregroundStyle(P.ink2)
                    .lineLimit(1).minimumScaleFactor(0.85)
            }
        }
    }

    private func pointKey(_ index: Int) -> some View {
        Text(index == 0 ? "A" : "B").font(.system(size: 12, weight: .bold, design: .rounded))
            .foregroundStyle(P.midnight).frame(width: 20, height: 20)
            .background(index == 0 ? P.signal : Color.white, in: Circle())
    }

    private var placeholder: String {
        if session.outside { return tr("请拖到共享范围内", "Drop inside the shared view") }
        switch session.pointCount {
        case 1: return tr("想问什么？再拖一次可加 B", "Ask here, or drag again for B")
        case 2: return tr("想比较什么？", "What would you like to compare?")
        default: return session.canPoint ? tr("输入问题，或拖出左侧的翼来指位置", "Ask, or drag the wing to point")
                : tr("输入指令", "Type a command")
        }
    }

    private var listeningPrompt: String {
        if state.awaitingLiveStart { return tr("正在连接，麦克风未开", "Connecting · Mic off") }
        if state.menuBarMicWarning != nil { return tr("未收到声音", "No microphone audio") }
        if state.live {
            if state.reconnectingVoice { return tr("语音重连中，请稍候", "Reconnecting voice") }
            if !state.liveReady { return tr("正在连接语音", "Starting voice") }
            if state.micBars == nil { return tr("等待收音", "Waiting for audio") }
            return tr("正在聆听", "Listening")
        }
        if session.outside { return tr("移回共享范围再松开", "Return to the shared view") }
        if session.pointCount == 2 { return tr("已指两处，松开提问", "Release to ask") }
        if session.pointCount == 1 { return tr("松开提问，或移向第二处", "Release or move to B") }
        if session.heldToTalk && state.listening {
            return state.effectiveMode == .guide ? tr("未指位置，松开发送语音", "Voice only · Release to ask") : tr("松开发送", "Release to send")
        }
        return tr("正在听", "Listening")
    }

    @ViewBuilder private var wing: some View {
        if session.signal == .idle && session.canPoint && (phase == .typing || phase == .ready) {
            SeedWing(size: 25, onInk: true)
                .frame(width: 28, height: 32).contentShape(Rectangle())
                .gesture(DragGesture(minimumDistance: 5, coordinateSpace: .global)
                    .onChanged { _ in session.dragWing(to: session.pointer(), ended: false) }
                    .onEnded { _ in session.dragWing(to: session.pointer(), ended: true) })
                .help(tr("把翼尖拖到画面上，指一处。再拖一次，比较两处。", "Drag to point. Drag again to compare two places."))
        } else {
            markSlot
        }
    }

    private var message: String {
        switch session.content {
        case .text(let line): return line
        case .annotations(let ids): return tr("已标出 \(ids.count) 处", "\(ids.count) places marked")
        default: return state.current?.title ?? state.barDetail
        }
    }

    private var shortcut: some View {
        HStack(spacing: 6) {
            if phase == .invitation || !SeedLanguage.chinese {
                Text(phase == .ready && session.canPoint ? tr("按住", "Point + hold") : tr("按住", "Hold")).fixedSize()
            }
            SeedKeycap(text: state.companion.talk.display, lit: phase == .invitation)
            if phase == .invitation {
                Text(tr("说话", "to talk")).fixedSize()
            } else if SeedLanguage.chinese {
                Text(session.canPoint ? "指着问" : "按住说话").fixedSize()
            }
        }.font(.system(size: 14, weight: .medium))
         .fixedSize().layoutPriority(1)
         .help(session.canPoint ? tr("按住说话键，移向第二处，松开提问。", "Hold the talk key and move to a second spot. Release to ask.") : state.effectiveMode.note)
         .accessibilityElement(children: .ignore)
         .accessibilityLabel(tr("按住 \(state.companion.talk.words) 说话", "Hold \(state.companion.talk.words) to talk"))
    }

    private var headline: some View {
        HStack(spacing: 9) {
            if !inPlaceTyping { wing }
            switch phase {
            case .typing:
                if inPlaceTyping {
                    let empty = state.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                    HStack(spacing: 6) {
                        TextField(placeholder, text: $state.draft)
                            .textFieldStyle(.plain)
                            .font(.system(size: 14))
                            .focused($typing)
                            .onSubmit { session.submit() }
                        Button { session.submit() } label: {
                            Image(systemName: "arrow.up.circle.fill")
                                .font(.system(size: 20))
                                .foregroundStyle(empty ? P.ink3 : P.signal)
                        }
                        .buttonStyle(.plain)
                        .disabled(empty)
                        .accessibilityLabel(tr("发送指令", "Send command"))
                    }
                    .padding(.leading, 12).padding(.trailing, 7)
                    .frame(maxWidth: .infinity, minHeight: 36, maxHeight: 36)
                    .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                    .overlay(
                        RoundedRectangle(cornerRadius: 12, style: .continuous)
                            .strokeBorder(Color.white.opacity(0.16), lineWidth: 0.75)
                    )
                    typeButton
                    more
                } else {
                    if session.pointCount > 0 {
                        Button { session.removePoint() } label: {
                            HStack(spacing: 4) {
                                pointKey(0)
                                if session.pointCount == 2 { pointKey(1) }
                                Image(systemName: "xmark").font(.system(size: 10, weight: .bold))
                            }
                        }.buttonStyle(.plain).accessibilityLabel(tr("移除最后一个位置", "Remove last point"))
                            .help(tr("移除最后一个位置", "Remove last point"))
                    }
                    TextField(placeholder, text: $state.draft, axis: .vertical)
                        .textFieldStyle(.plain).lineLimit(1...2).font(.system(size: 15))
                        .focused($typing).onSubmit { session.submit() }
                    Button { session.submit() } label: {
                        Image(systemName: "arrow.up.circle.fill").font(.system(size: 24))
                            .foregroundStyle(state.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? P.ink3 : P.accent)
                    }.buttonStyle(.plain).disabled(state.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        .accessibilityLabel(tr("发送指令", "Send command"))
                    more
                }
            case .ready:
                if state.usesUnifiedIsland {
                    wakeHint
                    Spacer(minLength: 0)
                } else {
                    if state.startingLocalService {
                        Text(tr("正在连接", "Connecting")).font(T.headline)
                    } else if state.shortcutNote == nil { shortcut }
                    else { Button(tr("更改快捷键", "Change shortcut")) { state.showSettings(.shortcuts) }.buttonStyle(SeedActionLink()) }
                    Spacer(minLength: 0)
                    icon("mic", tr("说一句话", "Talk")) { session.send(.tapSpeech) }
                }
                typeButton
                more
            case .listening:
                let paused = isPausedListening && !state.listening && !state.awaitingLiveStart
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 8) {
                        Text(paused ? ListeningGuidance.pausedHeadline : listeningPrompt)
                            .font(T.title).lineLimit(1).minimumScaleFactor(0.82)
                        if state.live || paused {
                            VoiceprintWave(active: state.live && state.liveReady && state.menuBarMicWarning == nil,
                                           level: state.micBars, onDark: isCompactPill, still: still)
                        }
                    }
                    if paused {
                        Text(pausedCaption)
                            .font(T.caption).foregroundStyle(P.ink2).lineLimit(1).minimumScaleFactor(0.85)
                    } else if state.live && state.liveReady && (state.micBars != nil || state.hostedVoice) && state.menuBarMicWarning == nil {
                        Text(state.turnProgress == .done || state.turnProgress == .question
                             ? signalDescription
                             : state.liveConfirmationNote ?? ListeningGuidance.listeningCaption)
                            .font(T.caption).foregroundStyle(P.ink2).lineLimit(1).minimumScaleFactor(0.85)
                    } else if !state.live && !session.transcript.isEmpty {
                        Text(session.transcript).font(T.caption).lineLimit(1)
                    }
                }
                Spacer(minLength: 0)
                if session.pointCount > 0 {
                    HStack(spacing: 4) {
                        pointKey(0)
                        if session.pointCount == 2 { pointKey(1) }
                    }
                } else if state.live || paused {
                    typeButton
                    more
                } else if state.listening && !session.heldToTalk {
                    icon("stop.circle.fill", tr("说完直接执行", "Finish speaking and run")) { session.send(.endSpeech) }
                }
            case .reply, .problem:
                let problemTitle: String = {
                    guard state.needsRaixisSignIn else { return tr("需要你处理", "Needs attention") }
                    return state.raixisStatus == .signingIn
                        ? tr("正在登录锐识账号", "Signing in to Raixis")
                        : tr("登录锐识账号", "Sign in to Raixis")
                }()
                let problemColor: Color = {
                    guard state.needsRaixisSignIn else { return P.danger }
                    if case .failed = state.raixisStatus { return P.danger }
                    return P.ink
                }()
                HStack(spacing: 8) {
                    Text(phase == .problem ? problemTitle
                         : state.turnProgress == .question
                            ? (!state.questionOptions.isEmpty
                               ? (state.live ? tr("直接说或点选", "Speak or choose") : tr("请选择", "Choose an option"))
                               : tr("等你回答", "Waiting for your answer"))
                         : state.live && state.liveReady && state.micBars != nil && state.menuBarMicWarning == nil ? tr("可以接着说", "Keep talking") : tr("回复", "Reply"))
                        .font(T.title).foregroundStyle(phase == .problem ? problemColor : P.ink)
                    if phase == .reply {
                        if state.live && state.liveReady && state.menuBarMicWarning == nil {
                            VoiceprintWave(active: true, level: state.micBars, onDark: isCompactPill, still: still)
                        } else if isPausedListening {
                            VoiceprintWave(active: false, level: nil, onDark: isCompactPill, still: still)
                        }
                    }
                }
                Spacer(minLength: 0)
                if phase == .reply, state.answerNote == nil, let note = state.liveConfirmationNote {
                    Text(note).font(T.caption).foregroundStyle(P.ink2).lineLimit(1)
                }
                if phase == .reply {
                    if let note = state.answerNote { Text(note).font(T.caption).foregroundStyle(P.ink2).lineLimit(1) }
                    if state.turnProgress == .question && state.questionOptions.isEmpty {
                        Button(tr("回答", "Answer")) { session.send(.edit) }
                            .buttonStyle(SeedActionLink())
                    }
                    Button {
                        copiedReply = state.copyAnswer()
                        DispatchQueue.main.asyncAfter(deadline: .now() + 1.8) { copiedReply = false }
                    } label: {
                        Image(systemName: copiedReply ? "checkmark" : "doc.on.doc")
                            .font(.system(size: 14, weight: .medium))
                            .foregroundStyle(copiedReply ? P.success : P.ink2)
                    }
                    .buttonStyle(SeedIconButton(size: 28))
                    .accessibilityLabel(copiedReply ? tr("已复制", "Copied") : tr("复制", "Copy"))
                    .help(copiedReply ? tr("已复制", "Copied") : tr("复制", "Copy"))
                    typeButton
                    more
                } else {
                    if !state.needsRaixisSignIn { typeButton }
                    more
                }
            default:
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 8) {
                        Text(state.waitingForDecision ? tr("等待确认", "Waiting for confirmation")
                            : session.signal == .error || session.signal == .done ? signalDescription
                            : session.signal == .waiting ? tr("等待就绪", "Waiting")
                            : session.signal == .thinking ? tr("正在理解", "Processing") : state.effectiveMode == .guide
                            ? tr("正在指给你看", "Guiding") : state.effectiveMode == .dryRun
                            ? tr("正在预演", "Previewing") : tr("正在执行", "Working")).font(T.title)
                        if state.live && state.liveReady && state.menuBarMicWarning == nil {
                            VoiceprintWave(active: true, level: state.micBars, onDark: isCompactPill, still: still)
                        } else if isPausedListening {
                            VoiceprintWave(active: false, level: nil, onDark: isCompactPill, still: still)
                        }
                    }
                    if !message.isEmpty || !session.transcript.isEmpty {
                        Text(message.isEmpty ? session.transcript : message)
                            .font(T.callout).foregroundStyle(P.ink2).lineLimit(1).truncationMode(.middle)
                    }
                }
                Spacer(minLength: 0)
            }
            let taskStop = Self.showsTaskStop(phase: phase, state: state)
            let pausedInPlace = (phase == .listening || inPlaceTyping) && isPausedListening && !state.listening && !state.awaitingLiveStart
            let showResume = !state.live && state.usesUnifiedIsland && !state.listening && !state.awaitingLiveStart
                && !state.needsRaixisSignIn && (phase == .listening || inPlaceTyping || phase == .ready || phase == .reply)
            if taskStop {
                if state.live {
                    pauseListeningButton
                } else if state.usesUnifiedIsland && !state.listening && !state.awaitingLiveStart && !state.needsRaixisSignIn {
                    resumeListeningButton
                }
                stopTaskButton
            } else if state.live {
                pauseListeningButton
            } else if pausedInPlace {
                resumeListeningButton
            } else {
                dismiss
                if showResume { resumeListeningButton }
            }
        }.frame(maxWidth: .infinity, minHeight: 32, alignment: .leading)
    }

    private var pauseListeningButton: some View {
        let savingReplay = state.testRun != nil
        let runningTask = state.hasActiveTask
        let keyHint = state.workingVoiceToggleShortcut.map { "（\($0.display)）" } ?? ""
        let keyHintEn = state.workingVoiceToggleShortcut.map { " (\($0.display))" } ?? ""
        let taskKeyHint = state.workingTaskToggleShortcut.map { "（\($0.display)）" } ?? ""
        let taskKeyHintEn = state.workingTaskToggleShortcut.map { " (\($0.display))" } ?? ""
        let help = savingReplay
            ? tr("仅静音麦克风。本机继续录制，点菜单栏红色计时器停止录制。", "Mute microphone only. To stop local recording, click the red menu bar timer.")
            : runningTask
            ? tr("暂停收音\(keyHint)，不影响正在执行的任务（点右侧停止按钮\(taskKeyHint)可终止任务）",
                 "Mute microphone\(keyHintEn); the running task keeps going (click Stop\(taskKeyHintEn) to end the task)")
            : tr("暂停收音\(keyHint)；说到一半关麦仅保留草稿不提交，不说话时静音可省 Token",
                 "Mute microphone\(keyHintEn); mid-sentence speech stays as an unsubmitted draft")
        return Button {
            if state.live { session.toggleLive() }
        } label: {
            Image(systemName: "mic.fill")
                .font(.system(size: 12.5, weight: .semibold))
                .foregroundStyle(isCompactPill ? P.signal : P.accent)
                .frame(width: 28, height: 28)
                .background(isCompactPill ? P.signal.opacity(0.16) : P.tint, in: Circle())
                .overlay(
                    Circle().strokeBorder(
                        isCompactPill ? P.signal.opacity(0.42) : P.accent.opacity(0.30),
                        lineWidth: 0.75
                    )
                )
                .overlay(alignment: .topTrailing) {
                    if savingReplay {
                        Circle().fill(P.danger).frame(width: 7, height: 7).offset(x: 1, y: -1)
                    }
                }
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(savingReplay ? tr("静音麦克风，本机继续录制", "Mute microphone and keep recording locally")
                            : tr("静音麦克风", "Mute microphone"))
        .accessibilityHint(help)
        .help(help)
    }

    private var pausedCaption: String {
        let muteHint = state.workingVoiceToggleShortcut.map(\.display)
        if state.testRun != nil {
            return tr("本机仍在录制 · 点麦克风取消静音", "Recording locally · Click mic to unmute")
        }
        if state.pausedByIdleSilence {
            if let key = muteHint ?? (state.automaticIslandVoice ? state.workingPrimaryVoiceShortcut?.display : nil) {
                return tr("静默超时已静音 · \(key) 或点麦恢复", "Muted after silence · \(key) or click mic")
            }
            return tr("静默超时已静音 · 点麦克风恢复", "Muted after silence · Click mic to unmute")
        }
        if let key = muteHint ?? (state.automaticIslandVoice ? state.workingPrimaryVoiceShortcut?.display : nil) {
            return tr("已静音省 Token · \(key) 或点麦恢复", "Muted · \(key) or click mic")
        }
        return ListeningGuidance.pausedCaption
    }

    private var resumeHelp: String {
        let keyHint = state.workingVoiceToggleShortcut.map { "（也可按 \($0.display)）" } ?? ""
        let keyHintEn = state.workingVoiceToggleShortcut.map { " (or press \($0.display))" } ?? ""
        if state.testRun != nil {
            return tr("取消静音并恢复传输。本机仍在录制。", "Unmute microphone and resume streaming. Local recording is still on.")
        }
        if state.hasActiveTask {
            return tr("恢复收音\(keyHint)，不影响正在执行的任务",
                      "Unmute microphone to resume voice input\(keyHintEn); the running task keeps going")
        }
        if state.automaticIslandVoice, let key = state.workingVoiceToggleShortcut ?? state.workingPrimaryVoiceShortcut {
            return tr("恢复收音，开启麦克风（也可按 \(key.display) 恢复）", "Unmute microphone (or press \(key.display))")
        }
        return ListeningGuidance.resumeHelp
    }

    private var resumeListeningButton: some View {
        Button {
            session.toggleLive()
        } label: {
            Image(systemName: "mic.slash.fill")
                .font(.system(size: 12.5, weight: .semibold))
                .foregroundStyle(isCompactPill ? P.danger.opacity(0.92) : P.danger)
                .frame(width: 28, height: 28)
                .background(isCompactPill ? P.danger.opacity(0.16) : P.danger.opacity(0.10), in: Circle())
                .overlay(
                    Circle().strokeBorder(
                        isCompactPill ? P.danger.opacity(0.42) : P.danger.opacity(0.30),
                        lineWidth: 0.75
                    )
                )
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(tr("取消静音", "Unmute microphone"))
        .accessibilityHint(resumeHelp)
        .help(resumeHelp)
    }

    private var stopTaskButton: some View {
        let taskKeyHint = state.workingTaskToggleShortcut.map { "（\($0.display)）" } ?? ""
        let taskKeyHintEn = state.workingTaskToggleShortcut.map { " (\($0.display))" } ?? ""
        return Button {
            session.send(.stop)
        } label: {
            RoundedRectangle(cornerRadius: 2.5, style: .continuous)
                .fill(P.danger.opacity(0.92))
                .frame(width: 10, height: 10)
                .frame(width: 28, height: 28)
                .background(isCompactPill ? P.danger.opacity(0.14) : P.danger.opacity(0.10), in: Circle())
                .overlay(
                    Circle().strokeBorder(
                        isCompactPill ? P.danger.opacity(0.38) : P.danger.opacity(0.28),
                        lineWidth: 0.75
                    )
                )
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(tr("停止任务", "Stop task"))
        .help(tr("仅停止当前任务\(taskKeyHint)，不影响静音状态（连按两次 Esc 可结束本轮）",
                 "Stop current task only\(taskKeyHintEn) without changing mic mute (press Esc twice to end turn)"))
    }

    private var reading: some View {
        ScrollView {
            Group {
                if case .outline(let title, let items, _) = session.content {
                    VStack(alignment: .leading, spacing: 6) {
                        if !title.isEmpty {
                            Text(title).font(T.headline).foregroundStyle(P.ink)
                        }
                        ForEach(Array(items.enumerated()), id: \.offset) { idx, line in
                            HStack(alignment: .firstTextBaseline, spacing: 8) {
                                Circle().fill(P.accent).frame(width: 5, height: 5)
                                Text(line).font(.system(size: 13.5)).lineSpacing(3).foregroundStyle(P.ink)
                            }
                            .transition(Theme.Motion.reduce ? .identity : .opacity.combined(with: .move(edge: .bottom)))
                            .id("\(idx)-\(line)")
                        }
                    }
                    .animation(Theme.Motion.reduce ? nil : .spring(response: 0.30, dampingFraction: 0.82), value: items.count)
                } else if phase == .reply {
                    AnswerBody(message)
                } else {
                    Text(message).font(.system(size: 14)).lineSpacing(4)
                }
            }
            .textSelection(.enabled)
            .fixedSize(horizontal: false, vertical: true).frame(maxWidth: .infinity, alignment: .leading)
            .padding(.top, 2)
            .padding(.bottom, phase == .reply && state.questionOptions.isEmpty ? 16 : 2)
        }
        .scrollBounceBehavior(.basedOnSize)
        .overlay(alignment: .bottom) {
            if phase == .reply && state.questionOptions.isEmpty && session.size.height >= IslandPhase.reply.size.height - 2 {
                LinearGradient(colors: [P.surface.opacity(0), P.surface], startPoint: .top, endPoint: .bottom)
                    .frame(height: 18)
                    .allowsHitTesting(false)
            }
        }
    }

    private var questionOptionRow: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(state.questionOptions, id: \.self) { option in
                    Button {
                        state.chooseQuestionOption(option)
                    } label: {
                        Text(option)
                            .font(T.headline)
                            .lineLimit(1)
                            .foregroundStyle(P.ink)
                            .padding(.horizontal, 12)
                            .frame(height: 30)
                            .background(P.surfaceSunken, in: Capsule())
                            .overlay(Capsule().strokeBorder(P.accent.opacity(0.45), lineWidth: 1))
                            .contentShape(Capsule())
                    }
                    .buttonStyle(.plain)
                    .help(option)
                }
            }
        }
        .frame(height: 32)
        .accessibilityElement(children: .contain)
    }

    private var problemActions: some View {
        HStack(spacing: 10) {
            if state.needsRaixisSignIn {
                switch state.raixisStatus {
                case .signingIn:
                    if !still { ProgressView().controlSize(.small) }
                    Button(tr("取消", "Cancel")) { state.cancelRaixisSignIn() }
                        .buttonStyle(SeedActionLink())
                    Button(tr("账号设置", "Account settings")) { state.showSettings(.models) }
                        .buttonStyle(SeedActionLink())
                case .failed:
                    Button(tr("重试登录锐识账号", "Retry Raixis sign-in")) { state.signInRaixis() }
                        .buttonStyle(SeedPrimaryButton())
                    Button(tr("刷新", "Refresh")) { state.refreshRaixisAccount(showError: true) }
                        .buttonStyle(SeedActionLink())
                    Button(tr("账号设置", "Account settings")) { state.showSettings(.models) }
                        .buttonStyle(SeedActionLink())
                case .signedOut, .unchecked, .signedIn:
                    Button(tr("登录锐识账号", "Sign in with Raixis")) { state.signInRaixis() }
                        .buttonStyle(SeedPrimaryButton())
                    Button(tr("账号设置", "Account settings")) { state.showSettings(.models) }
                        .buttonStyle(SeedActionLink())
                }
                Spacer(minLength: 0)
            } else if state.needsScreenPermissionHelp {
                Button(tr("检查录屏权限", "Check Screen Recording")) { state.showSettings(.privacy) }
                    .buttonStyle(SeedPrimaryButton())
                Spacer(minLength: 0)
            } else {
                if state.needsTarget {
                    Button(tr("选择应用…", "Choose app…")) { state.showSettings(.privacy) }
                        .buttonStyle(SeedPrimaryButton())
                } else if state.status == .off || retry {
                    Button(tr("重新连接", "Reconnect")) { state.retryArkAccess() }
                        .buttonStyle(SeedPrimaryButton())
                } else if state.canRetryLastRequest {
                    Button(tr("重试上次指令", "Retry request")) { state.retryLastFailedRequest() }
                        .buttonStyle(SeedPrimaryButton())
                }
                Button(tr("查看设置", "Settings")) {
                    state.showSettings(state.problemSettingsPane)
                }
                .buttonStyle(SeedActionLink())
                Spacer(minLength: 0)
                if state.status == .connecting {
                    Text(statusLabel).font(T.caption).foregroundStyle(P.hold).fixedSize()
                } else {
                    Button(tr("反馈此问题", "Report issue")) {
                        state.showFeedback(UserFeedback.Context(
                            source: .problem,
                            prefilledTitle: tr("桌面任务遇到问题", "Desktop task issue"),
                            prefilledProblem: state.answerIsProblem ? state.answer : nil,
                            prefilledMode: state.effectiveMode.rawValue
                        ))
                    }
                    .buttonStyle(SeedActionLink())
                }
            }
        }
    }

    private var retry: Bool {
        if case .unreachable = state.status { return true }
        return state.arkCaptureIssue != nil
    }

    private var more: some View {
        SeedMenu(alignment: .trailing, minWidth: 236, maxWidth: 312,
                 verticalGap: isCompactPill ? 21 : 6, sections: { moreMenuSections }) {
            if phase == .ready || (phase == .typing && !inPlaceTyping) {
                HStack(spacing: 3) {
                    Text(state.effectiveMode.title).font(.system(size: 12, weight: .medium))
                    Image(systemName: "chevron.down").font(.system(size: 8, weight: .bold))
                }.foregroundStyle(state.effectiveMode == .drive ? P.hold : P.ink2)
                    .frame(minHeight: 28)
            } else {
                Image(systemName: "ellipsis").font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(P.ink2).frame(width: 28, height: 28)
            }
        }
        .fixedSize()
        .accessibilityLabel(tr("\(state.effectiveMode.title) · 更多操作", "\(state.effectiveMode.title) · More actions"))
        .help(state.effectiveMode.note)
    }

    private var moreMenuSections: [SeedMenuSection] {
        let modeItems = InputMode.allCases.map { item -> SeedMenuItem in
            let locked = item == .drive && !state.driveConsent
            let note = item == .guide ? tr("指着问，只解释和标注", "Point and ask · No actions") : item.note
            return SeedMenuItem(
                id: "mode-\(item.rawValue)",
                title: item.title,
                detail: locked ? InputMode.lockedDriveAction : note,
                symbol: locked ? "lock" : item.icon,
                isSelected: !locked && item == state.effectiveMode
            ) {
                if locked { state.showSettings(.safety) }
                else if state.mode != item { state.mode = item }
            }
        }
        let target = state.captureMode == .app ? (state.sharedApp ?? tr("选择应用", "Choose app")) : tr("整个屏幕", "Entire screen")
        let scopeSection = SeedMenuSection([
            SeedMenuItem(
                id: "scope",
                title: tr("共享范围：\(target)", "Scope: \(target)"),
                symbol: state.captureMode == .app ? "macwindow" : "display"
            ) {
                state.showSettings(.privacy)
            }
        ])

        var actionItems: [SeedMenuItem] = []
        if state.live {
            actionItems.append(SeedMenuItem(id: "stop-live", title: tr("暂停聆听", "Pause listening"), symbol: "mic.slash") {
                if state.live { session.toggleLive() }
            })
        }
        if phase == .reply && !state.answerIsProblem {
            actionItems.append(SeedMenuItem(id: "draft", title: tr("放入草稿", "Edit as a draft"), symbol: "square.and.pencil",
                                            isDisabled: !state.draft.isEmpty) {
                state.useReplyAsDraft()
                session.send(.edit)
            })
            actionItems.append(SeedMenuItem(id: "insert", title: tr("插入到先前的输入框", "Insert into previous field"),
                                            symbol: "text.insert", isDisabled: state.canStop) {
                session.finishEditing()
                state.insertAnswer()
            })
        }
        if phase == .problem && state.answerIsProblem {
            actionItems.append(SeedMenuItem(id: "feedback", title: tr("反馈此问题", "Report issue"), symbol: "exclamationmark.bubble") {
                state.showFeedback(UserFeedback.Context(
                    source: .problem,
                    prefilledTitle: tr("桌面任务遇到问题", "Desktop task issue"),
                    prefilledProblem: state.answer,
                    prefilledMode: state.effectiveMode.rawValue
                ))
            })
            actionItems.append(SeedMenuItem(id: "report", title: tr("复制诊断报告", "Copy diagnostic report"), symbol: "doc.on.doc") {
                state.copyReport()
            })
        }
        let official = RaixisAccount.isRaixisOnly(edition: state.edition)
        actionItems.append(SeedMenuItem(
            id: "models",
            title: official ? tr("账号与语音…", "Account & voice…") : tr("模型与语音…", "Model & voice…"),
            symbol: official ? "person.crop.circle" : "waveform"
        ) {
            state.showSettings(.models)
        })
        if state.updateNote != nil {
            actionItems.append(SeedMenuItem(id: "update", title: tr("查看更新", "View update"), symbol: "arrow.down.circle") {
                state.openUpdate()
            })
        }

        var navItems = [
            SeedMenuItem(id: "history", title: tr("任务记录", "History"), symbol: "clock", action: state.showHistory),
            SeedMenuItem(id: "settings", title: tr("设置…", "Settings…"), symbol: "slider.horizontal.3") {
                state.showSettings(.general)
            },
        ]
        if !state.live && !state.canStop && phase != .hidden {
            navItems.append(SeedMenuItem(id: "dismiss", title: tr("收起小岛", "Dismiss island"), symbol: "xmark") {
                session.send(.dismiss)
            })
        }
        let navSection = SeedMenuSection(navItems)
        let quitSection = SeedMenuSection([
            SeedMenuItem(id: "quit", title: tr("退出 StarDive", "Quit StarDive"), symbol: "power",
                         isDestructive: true, action: state.quitApp),
        ])
        return [SeedMenuSection(modeItems), scopeSection, SeedMenuSection(actionItems), navSection, quitSection]
    }

    @ViewBuilder private var typeButton: some View {
        if inPlaceTyping {
            Button { session.toggleEditing() } label: {
                Image(systemName: "keyboard")
                    .font(.system(size: 14, weight: .medium))
                    .foregroundStyle(P.signal)
                    .frame(width: 28, height: 28)
                    .background(P.signal.opacity(0.16), in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(tr("返回聆听状态", "Back to listening"))
            .help(tr("返回聆听状态（Esc）", "Return to listening (Esc)"))
        } else {
            icon("keyboard", tr("打字", "Type instead")) { session.toggleEditing() }
        }
    }

    private var dismiss: some View {
        icon("xmark", tr("收起", "Dismiss")) { session.send(.dismiss) }
    }

    private func icon(_ symbol: String, _ name: String, action: @escaping () -> Void) -> some View {
        Button(action: action) { Image(systemName: symbol).font(.system(size: 15, weight: .medium)) }
            .buttonStyle(SeedIconButton(size: 28)).accessibilityLabel(name).help(name)
    }

    private func decisionView(_ decision: BuddyModel.Confirm) -> some View {
        let reduce = Theme.Motion.reduce
        let spoken = state.live && decision.voice
        let declineLean = session.decisionBias == .decline
        let allowLean = session.decisionBias == .allow
        let jelly: Animation? = reduce ? nil : .spring(response: 0.28, dampingFraction: 0.62)
        return VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                markSlot
                Text(tr("请你决定", "Your decision")).font(T.headline)
                    .foregroundStyle(P.hold)
                    .padding(.horizontal, 8).padding(.vertical, 3)
                    .background(P.warning, in: Capsule())
                if state.live { pauseListeningButton }
                else if recording && !decision.voice { Image(systemName: "mic.fill").foregroundStyle(P.success).accessibilityLabel(tr("麦克风开", "Microphone on")) }
                Spacer()
                TimelineView(.periodic(from: .now, by: 0.25)) { _ in
                    let (remaining, paused) = decision.countdown(at: BuddyModel.now)
                    let seconds = Int(remaining.rounded(.up))
                    Text(!paused
                         ? tr("\(seconds) 秒后自动拒绝", "Auto-decline in \(seconds) s")
                         : tr("已暂停，剩余 \(seconds) 秒", "Paused, \(seconds) s left"))
                        .monospacedDigit().font(T.callout).foregroundStyle(P.hold)
                        .accessibilityLabel(BuddyModel.Confirm.spokenCountdown(remaining: remaining, paused: paused))
                }
                Button { session.send(.stop) } label: {
                    Text(tr("停止", "Stop")).font(T.caption).foregroundStyle(P.danger)
                        .padding(.horizontal, 8).frame(height: 24)
                        .background(P.negative, in: Capsule())
                }
                .buttonStyle(.plain)
                .help(tr("停止当前任务。连按两次 Esc 可同时暂停聆听", "Stop this task. Press Esc twice to also pause listening."))
                .accessibilityLabel(tr("停止任务", "Stop task"))
            }
            ScrollView {
                Text(decision.summary).font(.system(size: 16.5, weight: .semibold)).lineSpacing(4.5)
                    .frame(maxWidth: .infinity, alignment: .leading).fixedSize(horizontal: false, vertical: true)
                    .padding(.bottom, 14)
            }
            .scrollBounceBehavior(.basedOnSize)
            .overlay(alignment: .bottom) {
                if session.size.height >= IslandPhase.approval.size.height - 2 {
                    LinearGradient(colors: [P.surface.opacity(0), P.surface], startPoint: .top, endPoint: .bottom)
                        .frame(height: 16)
                        .allowsHitTesting(false)
                }
            }
            if state.live && !decision.voice {
                Text(tr("这次操作不支持语音确认", "Voice confirmation is unavailable for this action"))
                    .font(T.callout).foregroundStyle(P.ink2)
            }
            HStack(spacing: 10) {
                if spoken {
                    if state.menuBarMicWarning != nil {
                        Label(tr("未收到声音", "No microphone audio"), systemImage: "mic.slash.fill")
                            .font(T.headline).foregroundStyle(P.danger)
                    } else {
                        HStack(spacing: 8) {
                            Image(systemName: "mic.fill").foregroundStyle(P.success)
                            Text(tr("说「允许本次」或「拒绝」", "Say “allow once” or “reject”"))
                                .font(.system(size: 15, weight: .medium)).foregroundStyle(P.ink)
                        }
                        .accessibilityElement(children: .combine)
                    }
                    Spacer(minLength: 0)
                }
                Button { state.decline(decision) } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "xmark").font(.system(size: 12, weight: .semibold))
                        if !spoken { Text(tr("拒绝", "Decline")).font(T.headline) }
                    }
                    .frame(maxWidth: .infinity).frame(width: spoken ? 36 : nil, height: 36)
                    .foregroundStyle(declineLean ? P.danger : P.ink)
                    .background(declineLean ? P.negative : P.surfaceSunken, in: RoundedRectangle(cornerRadius: 11, style: .continuous))
                    .overlay(RoundedRectangle(cornerRadius: 11, style: .continuous)
                        .strokeBorder(declineLean ? P.danger : P.hairlineStrong, lineWidth: declineLean ? 1.5 : 0.75))
                }
                .buttonStyle(.plain)
                .accessibilityLabel(tr("拒绝", "Decline")).help(tr("拒绝", "Decline"))
                .scaleEffect(reduce ? 1 : (declineLean ? 1.03 : allowLean ? 0.97 : 1))
                .offset(x: reduce ? 0 : (declineLean ? -2 : 0))
                .onHover { inside in session.send(inside ? .biasLeft : .clearBias) }
                .focusable().focused($declineFocused)
                .onChange(of: session.decisionFocusRequest) { _, _ in declineFocused = true }

                Button {
                    let kind = NSApp.currentEvent?.type
                    state.approve(decision, source: kind == .keyDown || kind == .keyUp ? .key : .click)
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "checkmark").font(.system(size: 12, weight: .bold))
                        if !spoken { Text(tr("允许本次", "Allow once")).font(T.headline) }
                    }
                    .frame(maxWidth: .infinity).frame(width: spoken ? 36 : nil, height: 36)
                    .foregroundStyle(.white)
                    .background(P.brand, in: RoundedRectangle(cornerRadius: 11, style: .continuous))
                    .overlay(RoundedRectangle(cornerRadius: 11, style: .continuous)
                        .strokeBorder(allowLean ? Color.white.opacity(0.65) : .clear, lineWidth: 1.5))
                }
                .buttonStyle(.plain)
                .accessibilityLabel(tr("允许本次", "Allow once")).help(tr("允许本次", "Allow once"))
                .scaleEffect(reduce ? 1 : (allowLean ? 1.035 : declineLean ? 0.97 : 1))
                .offset(x: reduce ? 0 : (allowLean ? 2 : 0))
                .onHover { inside in session.send(inside ? .biasRight : .clearBias) }
            }
            .animation(jelly, value: session.decisionBias)
        }
        .id(decision.start)
        .accessibilityElement(children: .contain)
        .accessibilityAction(named: tr("允许本次", "Allow once")) { state.approve(decision, source: .accessibility) }
        .accessibilityAction(named: tr("拒绝", "Decline")) { state.decline(decision) }
    }
}

private final class VoiceprintLiveState {
    var lastHeights: [Double] = VoiceprintWaveMath.pausedHeights
}

/// 5-bar voiceprint next to the island status title: ripples smoothly with mic
/// level while listening, and freezes at its exact pause-moment heights while
/// fading cleanly to gray when paused.
private struct VoiceprintWave: View {
    let active: Bool
    let level: Int?
    let onDark: Bool
    var still = false
    @Environment(\.accessibilityReduceMotion) private var reduced
    @ViewState private var liveState = VoiceprintLiveState()
    @ViewState private var frozenHeights: [Double]? = nil

    private var barColor: Color {
        if active {
            return onDark ? P.signal : P.accent
        }
        return onDark ? Color.white.opacity(0.34) : P.ink3.opacity(0.55)
    }

    var body: some View {
        let quiet = still || reduced || Theme.Motion.reduce
        Group {
            if active && !quiet {
                TimelineView(.animation(minimumInterval: 1 / 30)) { tick in
                    let heights = VoiceprintWaveMath.barHeights(
                        active: true, level: level, time: tick.date.timeIntervalSinceReferenceDate, still: false
                    )
                    renderBars(heights, record: true)
                }
            } else if active {
                renderBars(VoiceprintWaveMath.barHeights(active: true, level: level, time: 0, still: true), record: true)
            } else {
                renderBars(frozenHeights ?? VoiceprintWaveMath.pausedHeights, record: false)
            }
        }
        .frame(height: 16)
        .fixedSize()
        .animation(quiet ? nil : .easeOut(duration: 0.24), value: active)
        .onChange(of: active) { _, nowActive in
            if nowActive {
                frozenHeights = nil
            } else {
                frozenHeights = VoiceprintWaveMath.freeze(lastHeights: liveState.lastHeights)
            }
        }
        .accessibilityHidden(true)
    }

    private func renderBars(_ heights: [Double], record: Bool) -> some View {
        if record { liveState.lastHeights = heights }
        return HStack(spacing: 2.5) {
            ForEach(0..<heights.count, id: \.self) { index in
                Capsule()
                    .fill(barColor)
                    .frame(width: 2.5, height: max(3, CGFloat(heights[index]) * 14))
            }
        }
    }
}
