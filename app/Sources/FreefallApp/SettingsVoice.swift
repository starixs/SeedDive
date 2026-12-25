import FreefallClient
import FreefallCore
import SwiftUI

extension SettingsView {
    @ViewBuilder private var jevGateway: some View {
        PreferenceRow(RaixisAccount.testGateway ? tr("JEV · 锐识测试网关", "JEV · Raixis test gateway")
                      : tr("JEV 判断与定位", "JEV decisions and targeting")) {
            if state.raixisStatus == .signingIn {
                Button(tr("取消登录", "Cancel sign-in")) { state.cancelRaixisSignIn() }
            } else if state.usesHostedJev {
                StatusTag(text: tr("锐识网关", "Raixis gateway"), color: P.accent, pillFill: P.tint)
                Button(tr("退出账号", "Sign out")) { state.signOutRaixis() }
            } else if state.raixisStatus.isSignedIn {
                StatusTag(text: tr("网关尚未启用", "Gateway unavailable"), color: P.hold, pillFill: P.warning)
                Button(tr("刷新", "Refresh")) { state.refreshRaixisAccount(showError: true) }
            } else {
                Button(tr("登录锐识网关", "Sign in to Raixis")) { state.signInRaixis(forJev: true) }
            }
        }
        .disabled(state.live || state.listening || state.current != nil || state.raixisSigningOut)
        if case .failed(let error) = state.raixisStatus { PreferenceHint(error, color: P.hold) }
    }

    var liveStreamNote: String {
        let stream = state.selectedLiveProvider
        let recipient = AppState.recipientLabel(Disclosure.recipient(spec: stream) ?? stream)
        return tr("开启后，\(recipient)会收到实时语音和共享画面。点「暂停聆听」或连按两次 Esc 关麦。",
                  "Streams your voice and sends shared screen images to \(recipient). Choose Pause listening or press Esc twice to mute.")
    }

    /// Show the model from the actual voice selection, without the engine prefix.
    var qwenVoiceModel: String? {
        let route = state.selectedLiveProvider
        guard route == Bailian.live || route == LiveProviders.qwenDirect else { return nil }
        return route.split(separator: ":", maxSplits: 1).last.map(String.init)
    }

    var liveEnginePicker: SetupSegments<String> {
        SetupSegments(
            label: tr("连续语音模式", "Voice mode"),
            options: [(LiveProviders.appDefault, tr("标准", "Standard")), (LiveProviders.qwenDirect, tr("多步任务", "Multi-step tasks"))],
            selection: Binding(
                get: { state.usesSkydive ? LiveProviders.qwenDirect : LiveProviders.appDefault },
                set: { next in
                    let skydive = next == LiveProviders.qwenDirect
                    guard state.canChooseSkydive, state.usesSkydive != skydive else { return }
                    if state.usesArk {
                        state.skydiveForArk = skydive
                    } else {
                        let wakeEnabled = state.realtimeOnWake == state.selectedLiveProvider
                        state.liveProvider = next
                        if wakeEnabled { state.realtimeOnWake = state.selectedLiveProvider }
                    }
                    state.applyBrainSettings()
                }
            )
        )
    }

    var voiceBusy: Bool {
        state.live || state.wantsLive || state.awaitingLiveStart || state.listening || state.current != nil
            || state.waitingForDecision || state.status == .connecting
    }

    var accountVoiceTitle: String {
        if state.hostedSkydive { return tr("千问实时语音", "Qwen Live") }
        return state.hostedVoice ? tr("实时音视频", "Live A/V") : tr("按句发送", "Send on pause")
    }

    @ViewBuilder private var voiceMode: some View {
        PreferenceGroup(tr("连续语音模式", "Voice mode"), icon: "waveform.and.mic") {
            if state.canChooseSkydive {
                liveEnginePicker.disabled(voiceBusy)
                if let id = qwenVoiceModel {
                    PreferenceRow(tr("实时语音模型", "Realtime voice model")) {
                        Text(verbatim: id).font(T.mono)
                    }
                }
                if state.usesSkydive {
                    PreferenceHint(tr("千问会接收语音和共享画面。助手会按你选择的操作模式逐步检查结果，你可以随时打断或改口。",
                                      "Qwen receives your voice and shared screen. StarDive follows your control mode and checks each step. You can interrupt or change your request."))
                    SkydiveControls(state: state, busy: voiceBusy)
                } else {
                    PreferenceHint(state.provider == Bailian.name
                        ? tr("两种模式共用这个语音模型。标准模式调用桌面工具。「多步任务」会逐步检查操作结果，支持中途改口。",
                             "Both modes use this voice model. Standard uses desktop tools. For multi-step tasks, StarDive checks each result and lets you change your request.")
                        : tr("标准模式沿用当前的语音设置。选择「多步任务」后，可以用千问连续操作、检查结果，也能中途改口。桌面模型保持不变。",
                             "Standard keeps your voice settings. Choose Multi-step tasks to use Qwen and check each step. You can interrupt at any time. Your desktop model stays the same."))
                }
            } else {
                PreferenceHint(tr("当前服务不支持「多步任务」。切换到千问后，可以用语音连续操作，随时打断或改口。",
                                  "Your current service does not support multi-step voice tasks. Switch to Qwen to use this mode."))
                Button(tr("切换到千问并选择「多步任务」", "Use Qwen for multi-step tasks")) {
                    state.chooseModel(Bailian.name)
                    liveEnginePicker.selection = LiveProviders.qwenDirect
                }.disabled(voiceBusy)
            }
        }
    }

    @ViewBuilder var voice: some View {
        if state.edition == .openSource && !state.usesRaixis { voiceMode }
        PreferenceGroup(tr("声音输入", "Audio input"), icon: "mic") {
            PreferenceRow(tr("麦克风", "Microphone")) {
                let micOptions: [SeedSelectOption<String>] = {
                    var list = [SeedSelectOption("", title: tr("系统默认", "System default"))]
                    list += microphoneList.map { SeedSelectOption($0.uid, title: $0.name) }
                    if let uid = state.companion.microphoneUID, MicrophoneChoice.resolve(uid: uid, in: microphoneList) == nil {
                        list.append(SeedSelectOption(uid, title: tr("已断开，使用系统默认", "Disconnected (system default)")))
                    }
                    return list
                }()
                SeedSelect(
                    tr("麦克风", "Microphone"),
                    selection: Binding(get: { state.companion.microphoneUID ?? "" },
                                       set: { state.companion.microphoneUID = $0.isEmpty ? nil : $0 }),
                    options: micOptions,
                    onOpen: {
                        if !preview {
                            microphoneList = state.microphones.inputDevices()
                            microphonesLoaded = true
                        }
                    }
                )
                .frame(width: 244)
            }
            if !preview && microphonesLoaded && microphoneList.isEmpty {
                PreferenceHint(tr("未检测到可用麦克风，仍可直接打字使用 StarDive。",
                                  "No microphone detected. You can still type commands in StarDive."))
            }
            PreferenceRow(tr("静默自动暂停", "Auto-pause on silence")) {
                SeedSelect(
                    tr("静默自动暂停", "Auto-pause on silence"),
                    selection: $state.idlePauseMinutes,
                    options: AppState.idlePauseOptions.map { SeedSelectOption($0.minutes, title: $0.title) }
                )
                .frame(width: 244)
            }
            PreferenceHint(tr("持续聆听且无任务时，连续静默达到该时长后自动暂停并关麦。",
                              "While listening with no active task, automatically pauses and mutes after this quiet period."))
        }.onAppear {
            if !preview {
                microphoneList = state.microphones.inputDevices()
                microphonesLoaded = true
            }
        }
        MicCalibrationSection(controller: state.micCalibration, speaker: state.speakerProfile,
                              updateSpeaker: $updateSpeaker, busy: voiceBusy,
                              device: preview ? nil : state.resolvedMicrophone)
            .onAppear {
                guard !preview else { return }
                state.micCalibration.changed = { [weak state] in
                    if state?.micCalibration.flow.status?.speakerUpdated == true { state?.speakerProfile.refresh() }
                }
                state.selectMicrophoneProfile()
            }
        SpeakerProfileSection(controller: state.speakerProfile, calibration: state.micCalibration, expanded: $showSpeakerProfile,
                              busy: voiceBusy, device: { state.chosenMicrophone })
            .onAppear {
                guard !preview else { return }
                state.speakerProfile.changed = { [weak state] in state?.brainSettingsChanged() }
                state.speakerProfile.refresh()
            }
        let isOfficial = RaixisAccount.isRaixisOnly(edition: state.edition)
        PreferenceGroup(isOfficial ? tr("语音识别", "Speech recognition") : tr("语音转文字", "Speech to text"), icon: "waveform") {
            PreferenceRow(tr("口语语言", "Spoken language")) {
                let languageOptions = BrainLaunch.Voice.languages.map { option in
                    let zhName = option.code == "" ? "自动检测"
                        : Locale(identifier: "zh-Hans").localizedString(forLanguageCode: option.code) ?? option.name
                    return SeedSelectOption(option.code, title: tr(zhName, option.name))
                }
                SeedSelect(
                    tr("口语语言", "Spoken language"),
                    selection: Binding(get: { state.voiceLanguage }, set: { code in
                        state.voiceLanguage = code
                        state.brainSettingsChanged()
                    }),
                    options: languageOptions,
                    fallbackTitle: state.voiceLanguage
                )
                .frame(width: 244)
            }
            if !isOfficial {
                PreferenceSwitch(tr("使用本机 Whisper 服务", "Use a local Whisper server"),
                                 tr("音频仅留本机，同时关闭连续语音。",
                                    "Audio stays local and Live stays off."),
                                 Binding(get: { state.voiceLocal }, set: { state.setVoiceLocal($0) }))
                if let m = LocalSpeechModel.named(state.speechModel) {
                    PreferenceHint(tr("下方已选择 \(m.name)，会优先使用该模型，连续语音仍然关闭。",
                                      "\(m.name) below takes precedence and keeps Live off even if you turn this switch off."))
                }
            }
        }
        if state.hostedSkydive || !state.usesSkydive && (LiveProviders.isDoubao(state.providerSpec) || (!state.usesSeedModel && state.provider != "Demo")) {
            let clips = state.usesSeedModel
            let ark = state.usesArk
            let stream = state.selectedLiveProvider
            PreferenceGroup(state.usesRaixis ? tr("连续语音", "Hands-free voice") : clips ? tr("豆包连续语音", "Doubao Live") : tr("连续语音", "Live voice"), icon: "waveform.and.mic") {
                if state.usesRaixis {
                    PreferenceRow(tr("唤起小岛自动开启", "Start when summoned")) {
                        StatusTag(text: accountVoiceTitle, color: P.accent, symbol: "waveform", pillFill: P.tint)
                    }
                    PreferenceHint(state.hostedSkydive ? state.liveAudioNote
                                   : state.hostedVoice
                                   ? ListeningGuidance.settingsHint
                                   : tr("停顿后自动发送，连按两次 Esc 关麦。",
                                        "Sends on pause. Press Esc twice to mute."))
                } else {
                    if ark {
                        PreferenceRow(tr("传输方式", "Delivery")) {
                            SetupSegments(label: tr("传输方式", "Delivery"),
                                          options: [(false, tr("方舟按句", "Ark clips")), (true, tr("豆包实时音视频", "Doubao Live A/V"))],
                                          selection: Binding(get: { state.seedRealtime }, set: { enabled in
                                              state.seedRealtime = enabled
                                              state.brainSettingsChanged()
                                          })).frame(width: 278)
                        }
                        .disabled(state.listening || state.current != nil || state.status == .connecting)
                        if state.seedRealtime {
                            jevGateway
                            let hasVoiceKey = state.keyIsSaved(Doubao.realtimeKey)
                            PreferenceRow(tr("豆包语音密钥", "Doubao voice key")) {
                                StatusTag(
                                    text: hasVoiceKey ? tr("已配置", "Saved") : tr("未配置", "Missing"),
                                    color: hasVoiceKey ? P.success : P.hold,
                                    symbol: hasVoiceKey ? "checkmark" : nil,
                                    pillFill: hasVoiceKey ? P.positive : P.warning
                                )
                                Button(hasVoiceKey ? tr("管理", "Manage") : tr("去配置", "Set up")) {
                                    keyDraft = KeychainDraft()
                                    keyCheckPhase = .idle
                                    keyAccount = Doubao.realtimeKey
                                    state.settingsPane = .models
                                }
                            }
                        }
                    }
                    PreferenceSwitch(tr("唤起小岛时自动开启连续语音", "Start hands-free voice when summoned"),
                                     ark && state.seedRealtime ? tr("持续传输画面与声音，连按两次 Esc 停止。", "Streams screen and audio. Press Esc twice to stop.")
                                      : clips ? tr("停顿后自动发送，连按两次 Esc 关麦。", "Sends on pause. Press Esc twice to mute.")
                                      : liveStreamNote,
                                     Binding(get: { clips ? state.doubaoLive : state.realtimeOnWake == stream }, set: {
                                         if clips {
                                             state.doubaoLive = $0
                                             state.brainSettingsChanged()
                                         } else {
                                             state.realtimeOnWake = $0 ? stream : nil
                                             if state.provider == "Local" { state.brainSettingsChanged() }
                                         }
                                     }))
                    .disabled(state.live || state.wantsLive || state.listening || state.current != nil
                              || state.voiceKeptLocal || state.voiceStaysLocal || state.status == .connecting)
                }
                if state.voiceKeptLocal || state.voiceStaysLocal {
                    PreferenceHint(tr("当前使用本机转写，连续语音已关闭。",
                                      "Live is unavailable while transcription stays on this Mac."))
                } else if !state.usesRaixis && state.status == .connecting {
                    PreferenceHint(tr("连接完成后可更改此项。", "Wait for the connection to finish before changing this setting."))
                } else if !state.usesRaixis && (state.live || state.wantsLive || state.listening || state.current != nil) {
                    PreferenceHint(tr("停止收音并结束当前任务后可更改此项。", "Stop listening and finish the current task to change this setting."))
                }
            }
        }
        if isOfficial && state.speechModel.isEmpty {
            SeedCard(padding: 16) {
                DisclosureGroup(tr("本机离线转写（可选）", "On-device transcription (optional)"), isExpanded: $showLocalSpeech) {
                    SpeechRecognitionSection(state: state, embedded: true).padding(.top, 12)
                }
                .font(T.headline)
                .foregroundStyle(P.ink)
            }
        } else {
            SpeechRecognitionSection(state: state)
        }
        spokenReplies
    }

    var cloudSpeechNote: String {
        if state.hostedSkydive {
            return tr("千问实时语音的回复在小岛显示。下方朗读设置仅适用于其他回复。",
                      "Qwen Live shows replies in the island. Read-aloud settings apply only to other replies.")
        }
        if state.usesSeedRealtime {
            return tr("实时会话播放豆包语音原声。下方设置仅用于其他回复。",
                      "Live sessions play audio from Doubao Voice. The settings below apply to other replies.")
        }
        if state.usesDoubaoLive {
            if state.usesRaixis {
                return tr("连续语音由本机系统语音朗读回复。",
                          "Hands-free voice uses On this Mac for spoken replies.")
            }
            return tr("豆包连续语音由本机朗读，不会把回复发给 OpenAI。",
                      "Doubao Live uses On this Mac for spoken replies and never sends them to OpenAI.")
        }
        return tr("每段回复文字会使用你的密钥发送到 OpenAI。按说话快捷键或 Esc 停止。",
                  "Each reply goes to OpenAI with your key. The talk keys or Esc stop it at once.")
    }

    var spokenReplies: some View {
        PreferenceGroup(tr("朗读回复", "Spoken replies"), icon: "speaker.wave.2") {
            Toggle(tr("朗读回复", "Speak replies"), isOn: $state.voiceOn)
            if state.usesDoubaoLive && (state.live || state.awaitingLiveStart || state.wantsLive) {
                PreferenceHint(tr("切换朗读会关闭连续语音。需要继续时请重新开启麦克风。",
                                  "Changing spoken replies stops Live. Turn the microphone back on to continue."))
            }
            if state.usesSeedRealtime || state.hostedSkydive { PreferenceHint(cloudSpeechNote) }
            let local = state.speechSettings.engine == .system
            if !RaixisAccount.isRaixisOnly(edition: state.edition) {
                PreferenceRow(tr("朗读方式", "Voice engine")) {
                    if state.singlePlatform || !state.edition.supportsOpenAI {
                        StatusTag(text: tr("本机系统语音", "On this Mac"), color: P.accent, symbol: "desktopcomputer", pillFill: P.tint)
                    } else {
                        SetupSegments(label: tr("朗读方式", "Voice engine"), options: [(SpeechSettings.Engine.system, tr("本机系统语音", "On this Mac")), (.openai, "OpenAI")],
                                      selection: $state.voiceEngine).frame(width: 264)
                            .disabled(!state.voiceOn)
                            .onChange(of: state.voiceEngine) { _, _ in state.voiceName = "" }
                    }
                }
            }
            PreferenceRow(tr("声音", "Voice")) {
                let voices = local && !preview ? SystemSpeech.voices : []
                let voice = Binding(get: {
                    if local { return voices.contains { $0.id == state.voiceName } ? state.voiceName : "" }
                    return SpeechSettings.cloudVoices.contains(state.voiceName) ? state.voiceName : ""
                }, set: { state.voiceName = $0 })
                let voiceOptions: [SeedSelectOption<String>] = [
                    SeedSelectOption("", title: tr("默认", "Default"))
                ] + (local
                     ? voices.map { SeedSelectOption($0.id, title: $0.name) }
                     : SpeechSettings.cloudVoices.map { SeedSelectOption($0, title: $0.capitalized) })
                SeedSelect(tr("声音", "Voice"), selection: voice, options: voiceOptions)
                    .frame(width: 212)
                Button(tr("试听", "Play sample")) { state.playTestReply() }
                    .accessibilityHint(tr("用所选声音朗读示例，无需麦克风。", "Speak a sample in the chosen voice, without the mic."))
            }.disabled(!state.voiceOn)
            PreferenceRow(tr("语速", "Speech rate")) {
                Text(tr("慢", "Slow")).font(T.caption).foregroundStyle(P.ink3)
                SeedRange(value: $state.voiceRate).frame(width: 180, height: 28).accessibilityLabel(tr("语速", "Speech rate"))
                Text(tr("快", "Fast")).font(T.caption).foregroundStyle(P.ink3)
            }.disabled(!state.voiceOn)
            if !local && !state.startingLocalService && !state.keyIsSaved("OPENAI_API_KEY") {
                PreferenceHint(tr("添加 OpenAI 密钥前由本机朗读", "Add an OpenAI key in Models; using local speech until then"))
            }
        }
    }
}

// The key draft belongs only to this editor, never to the desktop provider.
private struct SkydiveControls: View {
    @ObservedObject var state: AppState
    let busy: Bool
    @ViewState private var draft = KeychainDraft()

    var body: some View {
        let local = state.localSkydive
        let localVoice = state.voiceKeptLocal || state.voiceStaysLocal
        let saved = !local || (!state.startingLocalService && state.keyIsSaved(Bailian.key))
        if state.live {
            PreferenceRow(state.liveReady ? tr("正在聆听", "Listening")
                                            : tr("正在连接实时语音…", "Connecting to live voice…")) {
                Button(tr("暂停聆听", "Pause listening")) { state.pauseListening() }
            }
        } else if state.startingLocalService || state.status == .connecting {
            PreferenceHint(tr("正在连接桌面服务…", "Connecting to the desktop service…"))
        } else if local && (!saved || draft.replacing) {
            PreferenceRow(tr("千问 API 密钥", "Qwen API key")) {
                SecureField(tr("粘贴千问密钥", "Paste a Qwen key"), text: $draft.value)
                    .modifier(SeedField()).frame(width: 236)
                if draft.replacing {
                    Button(tr("取消", "Cancel")) { draft = KeychainDraft() }
                }
                Button(tr("保存", "Save")) {
                    if draft.save(using: { KeychainStore.save($0, account: Bailian.key) }) {
                        state.keySaved(account: Bailian.key)
                    }
                }.buttonStyle(SeedPrimaryButton()).disabled(!draft.canSave)
            }.disabled(busy)
            if draft.saveFailed {
                PreferenceHint(tr("未能保存千问密钥，请重试。", "Could not save the Qwen key. Try again."), color: P.danger)
            }
        } else {
            PreferenceRow(local ? tr("千问密钥已保存", "Qwen key saved")
                                : tr("使用外接服务的千问密钥", "Uses the external service’s Qwen key")) {
                if local {
                    Button(tr("更换密钥", "Replace key")) { draft.beginReplacement() }
                        .buttonStyle(SeedActionLink()).disabled(busy)
                }
                Button(tr("开始监听", "Start listening")) {
                    if state.onboarded { state.setLive(true) } else { state.runOnboarding() }
                }.buttonStyle(SeedPrimaryButton()).disabled(busy || localVoice)
            }
        }
        if !state.live && !draft.replacing {
            HStack {
                Text(state.effectiveMode.title).font(T.label).foregroundStyle(P.accent)
                PreferenceHint(state.effectiveMode.note)
                Spacer()
                Button(tr("更改操作模式", "Change mode")) { state.settingsPane = .general }
                    .buttonStyle(SeedActionLink()).fixedSize()
            }
        }
        if localVoice {
            PreferenceHint(tr("当前仅允许本机转写。关闭下方的本机转写后，才能开启连续语音。",
                              "Local transcription is on. Turn it off below before starting live voice."), color: P.hold)
        } else if saved {
            PreferenceSwitch(tr("唤起小岛时自动开启聆听", "Start listening when summoned"),
                             tr("连按两次 Esc 或点「暂停聆听」关麦。", "Press Esc twice or choose Pause listening to mute."),
                             Binding(get: { state.realtimeOnWake == LiveProviders.qwenDirect },
                                     set: { state.realtimeOnWake = $0 ? LiveProviders.qwenDirect : nil }))
                .disabled(busy)
        }
    }
}

private struct SpeakerProfileSection: View {
    @ObservedObject var controller: SpeakerProfileController
    @ObservedObject var calibration: MicCalibrationController
    @Binding var expanded: Bool
    let busy: Bool
    let device: () -> UInt32?
    private var flow: SpeakerProfileFlow { controller.flow }

    private var label: String {
        if flow.phase == .preparing { return tr("准备中", "Preparing") }
        if flow.phase == .recording { return tr("录制中", "Recording") }
        if flow.phase == .enrolling { return tr("保存中", "Saving") }
        guard let status = flow.status else { return tr("未知", "Unknown") }
        if status.broken || (status.enabled && !status.available) { return tr("需修复", "Needs repair") }
        if status.enabled { return tr("已开启", "On") }
        return status.enrolled ? tr("已录入 · 未开启", "Enrolled · Off") : tr("未启用", "Off")
    }

    private var tagStyle: (Color, Color) {
        guard let status = flow.status else { return (P.ink2, P.quiet) }
        if status.broken || (status.enabled && !status.available) { return (P.hold, P.warning) }
        if status.enabled { return (P.success, P.positive) }
        return (P.ink2, P.quiet)
    }

    var body: some View {
        SeedCard(padding: 16) {
            DisclosureGroup(isExpanded: $expanded) {
                VStack(alignment: .leading, spacing: 12) {
                    PreferenceHint(tr("默认关闭。开启后，连续语音仅响应你的声音，减少旁人交谈和电视外放的干扰。声纹模板仅存本机钥匙串，录入音频不上传。",
                                      "Off by default. Hands-free voice responds only to you, reducing interference from conversations and TV. The template stays in this Mac’s Keychain. Enrollment audio stays on this Mac."))
                    if busy {
                        PreferenceHint(tr("暂停聆听并结束当前任务后可调整声纹设置。",
                                          "Pause listening and finish the current task to change your voiceprint."))
                    }
                    if let error = flow.error {
                        PreferenceHint(error, color: P.danger)
                        Button(tr("刷新状态", "Refresh status")) { controller.refresh() }
                    }
                    if flow.phase == .recording || flow.phase == .preparing {
                        progress
                    } else if flow.phase == .enrolling {
                        HStack(spacing: 8) {
                            ProgressView().controlSize(.small)
                            PreferenceHint(tr("正在提取并保存声纹到本机钥匙串…", "Extracting and saving your voiceprint to Keychain…"))
                        }
                    } else if let status = flow.status {
                        controls(status).disabled(busy || flow.phase != .idle || calibration.flow.phase != .idle)
                    } else if flow.phase == .checking {
                        ProgressView().controlSize(.small)
                    }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(.top, 12)
            } label: {
                let (fg, bg) = tagStyle
                HStack {
                    Text(tr("个人声纹（可选）", "Personal voiceprint (optional)"))
                    Spacer()
                    StatusTag(text: label, color: fg, pillFill: bg)
                }
            }
        }
        .onChange(of: busy) { _, active in if active { stopRecording() } }
        .onChange(of: expanded) { _, open in if !open { stopRecording() } }
        .onDisappear { stopRecording() }
    }

    private func stopRecording() {
        if flow.phase == .recording { controller.cancel() }
    }

    @ViewBuilder private var progress: some View {
        let recording = flow.phase == .recording
        if recording {
            PreferenceHint(tr("请自然朗读「今天的天气很好，我准备沿着河边散步，看看远处的山和水，再找一家安静的咖啡馆读书。」",
                              "Read aloud at a natural pace. “Today I plan to walk along the river, watch the boats pass under the bridge, and find a quiet café to read a book.”"))
        }
        HStack {
            ProgressView(value: flow.progress)
            Text(recording ? "\(Int(ceil(10 * (1 - flow.progress)))) s" : "\(Int(flow.progress * 100))%")
                .monospacedDigit()
            Button(tr("取消", "Cancel")) { controller.cancel() }
        }
    }

    @ViewBuilder private func controls(_ status: SpeakerProfileFlow.Status) -> some View {
        if !status.runtime {
            StatusTag(text: tr("需要本机声纹组件", "Voiceprint component required"), color: P.hold, pillFill: P.warning)
            PreferenceHint(tr("请安装含 sherpa-onnx 的本机服务。", "Install the local service with sherpa-onnx."))
        } else if !status.modelsReady {
            Button(tr("准备声纹模型", "Prepare voiceprint models")) { controller.prepare() }
        }
        if status.broken {
            PreferenceHint(status.error, color: P.danger)
            Button(tr("删除并重录", "Delete and re-enroll"), role: .destructive) { controller.delete() }
        } else {
            if status.enrolled {
                PreferenceSwitch(tr("仅响应我的声音", "Respond only to my voice"),
                                 tr("仅在连续语音开启时生效，可随时关闭。", "Applies to hands-free voice only. Turn off anytime."),
                                 Binding(get: { status.enabled }, set: controller.toggle))
                    .disabled(!status.enabled && !status.available)
            }
            HStack {
                if status.available {
                    Button(status.enrolled ? tr("重新录制", "Record again") : tr("录制 10 秒声纹", "Record 10 seconds")) {
                        controller.record(device: device())
                    }
                }
                if status.enrolled {
                    Button(tr("删除声纹", "Delete voiceprint"), role: .destructive) { controller.delete() }
                }
            }
        }
    }
}

struct MicCalibrationSection: View {
    @ObservedObject var controller: MicCalibrationController
    @ObservedObject var speaker: SpeakerProfileController
    @Binding var updateSpeaker: Bool
    let busy: Bool
    let device: AudioInputDevice?
    private var flow: MicCalibrationFlow { controller.flow }
    private var available: Bool { speaker.flow.status?.available == true }
    private var locked: Bool { busy || speaker.flow.phase != .idle || flow.phase != .idle }

    var body: some View {
        PreferenceGroup(tr("收音灵敏度与校准", "Sensitivity and calibration"), icon: "waveform") {
            let status = flow.status
            PreferenceRow(device?.name ?? tr("系统默认", "System default")) {
                if let status, status.calibrated {
                    StatusTag(text: tr("已校准", "Calibrated") + " · SNR \(status.snrDb.formatted(.number.precision(.fractionLength(1)))) dB",
                              color: P.accent, pillFill: P.tint)
                } else {
                    StatusTag(text: status == nil ? tr("状态未知", "Unknown") : tr("未校准", "Uncalibrated"),
                              color: P.hold, pillFill: P.warning)
                }
            }
            if let status, !status.diagnosis.isEmpty { PreferenceHint(status.diagnosis) }
            if let status, !status.speakerNote.isEmpty { PreferenceHint(status.speakerNote) }
            if let error = flow.error {
                PreferenceHint(error, color: P.hold)
                Button(tr("刷新状态", "Refresh status")) { controller.refresh() }.disabled(locked)
            }
            if let status {
                SetupSegments(label: tr("灵敏度", "Sensitivity"),
                              options: [(MicCalibrationFlow.SensitivityMode.quiet, tr("安静独处", "Quiet")),
                                        (.auto, tr("自动", "Auto")), (.nearfield, tr("近场抗扰", "Near field"))],
                              selection: Binding(get: { status.sensitivityMode }, set: controller.setMode),
                              enabled: !locked).disabled(locked)
            }
            if flow.phase == .recordingAmbient || flow.phase == .recordingSpeech {
                recording
            } else if flow.phase == .analyzing {
                HStack {
                    Text(tr("正在分析录音…", "Analyzing…"))
                    Button(tr("取消", "Cancel")) { controller.cancel() }
                }
            } else if let device, let status, device.uid == status.micUid {
                if available {
                    PreferenceSwitch(tr("校准时同步更新个人声纹（不自动开启）", "Update voiceprint without enabling it"),
                                     tr("使用同一段朗读。", "Uses the same recording."), $updateSpeaker).disabled(locked)
                }
                HStack {
                    Button(status.calibrated ? tr("重新校准", "Recalibrate") : tr("校准当前麦克风", "Calibrate microphone")) {
                        controller.calibrate(device: device.id, micUid: device.uid, deviceName: device.name,
                                             alsoEnrollSpeaker: available && updateSpeaker)
                    }
                    if status.calibrated {
                        Button(tr("清除校准", "Clear calibration"), role: .destructive) { controller.delete() }
                    }
                }.disabled(locked)
                PreferenceHint(tr("先保持环境原样 3 秒，再自然朗读 10 秒。", "Wait 3 seconds, then read aloud for 10 seconds."))
            }
        }
        .onChange(of: busy) { _, active in if active { stopRecording() } }
        .onDisappear { stopRecording() }
    }

    private func stopRecording() {
        if [.recordingAmbient, .recordingSpeech, .analyzing].contains(flow.phase) { controller.cancel() }
    }

    @ViewBuilder private var recording: some View {
        let ambient = flow.phase == .recordingAmbient
        PreferenceHint(ambient ? tr("1/2 保持自然环境，暂时不要说话。", "1/2 Stay silent for room noise.")
                       : tr("2/2 自然朗读「今天的天气很好，我准备沿着河边散步，看看远处的山和水，再找一家安静的咖啡馆读书。」",
                            "2/2 Read naturally. “Today I plan to walk along the river, watch the boats pass under the bridge and find a quiet café to read a book.”"))
        HStack {
            ProgressView(value: flow.progress)
            Text("\(Int(ceil((ambient ? 3.0 : 10.0) * (1 - flow.progress)))) s").monospacedDigit()
            Button(tr("取消", "Cancel")) { controller.cancel() }
        }
    }
}
