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

    @ViewBuilder var voice: some View {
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
        }.onAppear {
            if !preview {
                microphoneList = state.microphones.inputDevices()
                microphonesLoaded = true
            }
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
        if LiveProviders.isDoubao(state.providerSpec) || (!state.usesSeedModel && state.provider != "Demo") {
            let clips = state.usesSeedModel
            let ark = state.usesArk
            let stream = state.selectedLiveProvider
            PreferenceGroup(state.usesRaixis ? tr("连续语音", "Hands-free voice") : clips ? tr("豆包连续语音", "Doubao Live") : tr("连续语音", "Live voice"), icon: "waveform.and.mic") {
                if state.usesRaixis {
                    PreferenceRow(tr("唤起小岛自动开启", "Start when summoned")) {
                        StatusTag(text: state.hostedVoice ? tr("实时音视频", "Live A/V") : tr("按句发送", "Send on pause"),
                                  color: P.accent, symbol: "waveform", pillFill: P.tint)
                    }
                    PreferenceHint(state.hostedVoice
                                   ? tr("持续传输画面与声音，连按两次 Esc 停止。",
                                        "Streams screen and audio. Press Esc twice to stop.")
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
                                      : tr("实时传输声音，连按两次 Esc 关麦。", "Streams audio live. Press Esc twice to mute."),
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
            if state.usesSeedRealtime { PreferenceHint(cloudSpeechNote) }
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
