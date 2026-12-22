import FreefallClient
import FreefallCore
import SwiftUI

extension SettingsView {
    private var microphoneName: String {
        guard let uid = state.companion.microphoneUID else { return tr("系统默认", "System default") }
        return microphoneList.first { $0.uid == uid }?.name ?? tr("已断开，使用系统默认", "Disconnected (system default)")
    }

    private var spokenLanguage: String {
        if state.voiceLanguage.isEmpty { return tr("自动检测", "Detect automatically") }
        let name = BrainLaunch.Voice.languages.first { $0.code == state.voiceLanguage }?.name ?? state.voiceLanguage
        return tr(Locale(identifier: "zh-Hans").localizedString(forLanguageCode: state.voiceLanguage) ?? name, name)
    }

    @ViewBuilder private var jevGateway: some View {
        PreferenceRow(RaixisAccount.testGateway ? tr("JEV · 锐识测试网关", "JEV · Raixis test gateway")
                      : tr("JEV 判断与定位", "JEV decisions and targeting")) {
            if state.raixisStatus == .signingIn {
                Button(tr("取消登录", "Cancel sign-in")) { state.cancelRaixisSignIn() }
            } else if state.usesHostedJev {
                Text(tr("锐识网关", "Raixis gateway")).foregroundStyle(P.accent)
                Button(tr("退出账号", "Sign out")) { state.signOutRaixis() }
            } else if state.raixisStatus.isSignedIn {
                Text(tr("网关尚未启用", "Gateway unavailable")).foregroundStyle(P.hold)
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
                Picker(tr("麦克风", "Microphone"), selection: Binding(get: { state.companion.microphoneUID ?? "" },
                                                                set: { state.companion.microphoneUID = $0.isEmpty ? nil : $0 })) {
                    Text(tr("系统默认", "System default")).tag("")
                    ForEach(microphoneList) { Text($0.name).tag($0.uid) }
                    if let uid = state.companion.microphoneUID, MicrophoneChoice.resolve(uid: uid, in: microphoneList) == nil {
                        Text(tr("已断开，使用系统默认", "Disconnected (system default)")).tag(uid)
                    }
                }.seedPicker(tr("麦克风", "Microphone"), value: microphoneName).frame(width: 244)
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
        PreferenceGroup(tr("语音转文字", "Speech to text"), icon: "waveform") {
            PreferenceRow(tr("口语语言", "Spoken language")) {
                Picker(tr("口语语言", "Spoken language"), selection: Binding(get: { state.voiceLanguage }, set: { code in
                    state.voiceLanguage = code
                    state.brainSettingsChanged()
                })) {
                    ForEach(BrainLaunch.Voice.languages, id: \.code) { option in
                        let name = option.code == "" ? "自动检测" : Locale(identifier: "zh-Hans").localizedString(forLanguageCode: option.code) ?? option.name
                        Text(tr(name, option.name)).tag(option.code)
                    }
                }.seedPicker(tr("口语语言", "Spoken language"), value: spokenLanguage).frame(width: 244)
            }
            PreferenceSwitch(tr("使用本机 Whisper 服务", "Use a local Whisper server"),
                             tr("连接 \(BrainLaunch.Voice.localURL)，音频仅留本机并关闭连续语音",
                                "Connects to \(BrainLaunch.Voice.localURL); audio stays local and Live stays off."),
                             Binding(get: { state.voiceLocal }, set: { state.setVoiceLocal($0) }))
            if let m = LocalSpeechModel.named(state.speechModel) {
                PreferenceHint(tr("下方已选择 \(m.name)，会优先使用该模型，连续语音仍然关闭。",
                                  "\(m.name) below takes precedence and keeps Live off even if you turn this switch off."))
            }
        }
        if LiveProviders.isDoubao(state.providerSpec) || (!state.usesSeedModel && state.provider != "Demo") {
            let clips = state.usesSeedModel
            let ark = state.usesArk
            let stream = state.selectedLiveProvider
            PreferenceGroup(state.usesRaixis ? tr("连续语音", "Hands-free voice") : clips ? tr("豆包连续语音", "Doubao Live") : tr("连续语音", "Live voice"), icon: "waveform.and.mic") {
                if state.usesRaixis {
                    PreferenceRow(tr("连续语音引擎", "Hands-free voice")) {
                        StatusTag(text: tr("星图锐识", "Raixis"), color: P.accent, symbol: "waveform")
                    }
                    PreferenceHint(tr("唤起小岛时自动开启连续语音，停顿后按句发给星图锐识。点停止或连按两次 Esc 关麦，回复由本机朗读。",
                                      "Summoning the island starts hands-free voice and sends clips to Raixis on pause. Stop or press Esc twice to mute. Replies use the system voice."))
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
                            PreferenceHint(tr("在「模型与服务 → API 密钥 → 密钥归属」选择「豆包语音（Seed-Realtime）」，单独保存语音密钥。",
                                              "In Models → API keys → Key for, select Doubao Voice (Seed-Realtime) and save its separate key."))
                        }
                    } else if !clips {
                        PreferenceRow(tr("实时直控引擎", "Live engine")) {
                            SetupSegments(
                                label: tr("实时直控引擎", "Live engine"),
                                options: [
                                    (LiveProviders.appDefault, "Gemini Live"),
                                    (LiveProviders.qwenDirect, tr("Qwen-Direct 直控", "Qwen-Direct")),
                                ],
                                selection: Binding(
                                    get: { state.liveProvider == LiveProviders.qwenDirect ? LiveProviders.qwenDirect : LiveProviders.appDefault },
                                    set: { next in
                                        state.liveProvider = next
                                        if state.realtimeOnWake != nil { state.realtimeOnWake = next }
                                        state.brainSettingsChanged()
                                    }
                                )
                            ).frame(width: 278)
                        }
                        .disabled(state.live || state.wantsLive || state.listening || state.current != nil || state.status == .connecting)
                    }
                    PreferenceSwitch(tr("唤起小岛时自动开启连续语音", "Start hands-free voice when summoned"),
                                     ark && state.seedRealtime ? state.seedRealtimeNote
                                      : clips ? tr("停顿后按句发给火山方舟。点停止或连按两次 Esc 关麦。", "Sends clips to Ark on pause. Stop or press Esc twice to mute.")
                                      : tr("向 \(stream) 实时传输声音。点停止或连按两次 Esc 关麦。", "Streams audio to \(stream). Stop or press Esc twice to mute."),
                                     Binding(get: { clips ? state.doubaoLive : state.realtimeOnWake == stream }, set: {
                                         if clips {
                                             state.doubaoLive = $0
                                             state.brainSettingsChanged()
                                         } else {
                                             state.realtimeOnWake = $0 ? stream : nil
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
        SpeechRecognitionSection(state: state)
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
            PreferenceRow(tr("朗读方式", "Voice engine")) {
                if state.singlePlatform || !state.edition.supportsOpenAI {
                    StatusTag(text: tr("本机系统语音", "On this Mac"), color: P.accent, symbol: "desktopcomputer")
                } else {
                    SetupSegments(label: tr("朗读方式", "Voice engine"), options: [(SpeechSettings.Engine.system, tr("本机系统语音", "On this Mac")), (.openai, "OpenAI")],
                                  selection: $state.voiceEngine).frame(width: 264)
                        .disabled(!state.voiceOn)
                        .onChange(of: state.voiceEngine) { _, _ in state.voiceName = "" }
                }
            }
            PreferenceRow(tr("声音", "Voice")) {
                let voices = local && !preview ? SystemSpeech.voices : []
                let voice = Binding(get: {
                    if local { return voices.contains { $0.id == state.voiceName } ? state.voiceName : "" }
                    return SpeechSettings.cloudVoices.contains(state.voiceName) ? state.voiceName : ""
                }, set: { state.voiceName = $0 })
                Picker(tr("声音", "Voice"), selection: voice) {
                    Text(tr("默认", "Default")).tag("")
                    if local {
                        ForEach(voices, id: \.id) { v in Text(v.name).tag(v.id) }
                    } else {
                        ForEach(SpeechSettings.cloudVoices, id: \.self) { Text($0.capitalized).tag($0) }
                    }
                }.seedPicker(tr("声音", "Voice"), value: voice.wrappedValue.isEmpty ? tr("默认", "Default")
                                  : voices.first { $0.id == state.voiceName }?.name ?? voice.wrappedValue.capitalized).frame(width: 212)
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
            } else if state.voiceOn {
                PreferenceHint(tr("按 Esc 停止朗读", "Press Esc to stop speaking"))
            }
        }
    }
}
