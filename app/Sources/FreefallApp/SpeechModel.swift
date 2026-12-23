import Foundation
import FreefallClient
import FreefallCore
import SwiftUI

/// The on-device speech models: asks the brain's `speech-model` command to
/// check, download or remove them, one at a time, and follows its output.
/// The states live in `SpeechInstall` (FreefallCore), which is tested.
/// Used by Settings > Voice and by the Voice step of onboarding.
final class SpeechModels: ObservableObject {
    @Published private(set) var flow = SpeechInstall()
    @Published var available = true
    @Published var needsRuntime = false  // this brain has no local-stt extra: nothing to download into
    @Published private(set) var removing: String?  // the model being removed
    @Published private(set) var removalErrors: [String: String] = [:]  // why the last remove failed, by model
    private var process: Process?
    /// The brain's command line for `speech-model ...`; a fake tool in tests.
    var tool: ([String]) throws -> (executable: String, arguments: [String]) = {
        let c = try BrainProcess.tool($0)
        return (c.executable, c.arguments)
    }

    init(preview: SpeechInstall? = nil) {
        if let preview { flow = preview }
    }

    func state(_ id: String) -> SpeechModelState { flow.state(id) }
    /// The model being downloaded or removed.
    var working: String? { flow.working ?? removing }

    func refresh() {
        guard process == nil else { return }
        needsRuntime = false
        run(["status"]) { [weak self] line in
            if line == "unavailable" { self?.available = false }
            if line == "needs-runtime" { self?.needsRuntime = true }
            if LocalSpeechModel.status(line: line) != nil { self?.available = true; self?.flow.status(line: line) }
        } end: { _ in }
    }

    /// Downloads one model (only when the user picked it); `done` gets it once ready.
    func install(_ id: String, then done: @escaping () -> Void) {
        guard process == nil, flow.begin(id) else { return }
        removalErrors[id] = nil
        run(["install", id]) { [weak self] line in
            self?.flow.install(line: line)
        } end: { [weak self] _ in
            if self?.flow.ended() == id { done() }
        }
    }

    func remove(_ id: String) {
        guard process == nil, working == nil else { return }
        removing = id
        removalErrors[id] = nil
        var output: [String] = []
        run(["remove", id]) { output.append($0) } end: { [weak self] ok in
            self?.removing = nil
            if let why = SpeechModelState.removalError(succeeded: ok, output: output) {
                // Files may remain: show why, and re-read what is really on disk.
                self?.removalErrors[id] = why
                self?.refresh()
            } else {
                self?.flow.removed(id, bundled: output.last == "bundled")
            }
        }
    }

    func cancel() {
        process?.terminate()
        process = nil
        removing = nil
        flow.cancel()
    }

    /// Runs the tool off the main thread; `line` and `end` come on it, and
    /// not at all once cancelled.
    private func run(_ action: [String], line: @escaping (String) -> Void, end: @escaping (Bool) -> Void) {
        guard process == nil else { return }
        guard let cmd = try? tool(["speech-model"] + action) else {
            available = false
            return end(false)
        }
        let p = Process(), out = Pipe()
        p.executableURL = URL(fileURLWithPath: cmd.executable)
        p.arguments = cmd.arguments
        p.standardOutput = out
        p.standardError = FileHandle.nullDevice
        p.standardInput = FileHandle.nullDevice
        process = p
        func onMain(_ f: @escaping () -> Void) {
            DispatchQueue.main.async { [weak self] in if self?.process === p { f() } }
        }
        DispatchQueue.global().async {
            var ok = false
            if (try? p.run()) != nil {
                var buffer = Data()
                while case let d = out.fileHandleForReading.availableData, !d.isEmpty {
                    buffer.append(d)
                    while let nl = buffer.firstIndex(of: 10) {
                        let text = String(decoding: buffer[..<nl], as: UTF8.self)
                        buffer.removeSubrange(...nl)
                        onMain { line(text) }
                    }
                }
                p.waitUntilExit()
                ok = p.terminationStatus == 0
            }
            onMain { [weak self] in
                self?.process = nil
                end(ok)
            }
        }
    }
}

/// The service owns all downloads. Opening the panel only checks local status.
struct SpeechRecognitionSection: View {
    @ObservedObject var state: AppState
    @ObservedObject var models: SpeechModels
    var embedded = false
    @Environment(\.onboardingStatic) var preview

    init(state: AppState, embedded: Bool = false) {
        self.state = state
        self.models = state.speechModels
        self.embedded = embedded
    }

    @ViewBuilder private var content: some View {
        PreferenceRow(tr("识别方式", "Transcription")) {
            let defaultName = state.voiceLocal ? tr("本机 Whisper 服务", "Local Whisper server") : tr("云端", "Cloud")
            let speechOptions = [SeedSelectOption("", title: defaultName)]
                + LocalSpeechModel.all
                    .filter { models.state($0.id).isReady || $0.id == state.speechModel }
                    .map { SeedSelectOption($0.id, title: $0.name, detail: tr("本机转写", "On this Mac")) }
            SeedSelect(
                tr("识别方式", "Transcription"),
                selection: $state.speechModel,
                options: speechOptions,
                fallbackTitle: LocalSpeechModel.named(state.speechModel)?.name ?? defaultName
            )
            .frame(width: 245)
        }
        PreferenceHint(note)
        if !models.available || models.needsRuntime {
            PreferenceHint(tr("需先安装本机转写组件", "Local speech runtime required"), color: P.hold)
        }
        ForEach(LocalSpeechModel.all) { m in
            SeedInsetDivider()
            row(m)
        }
    }

    var body: some View {
        Group {
            if embedded {
                VStack(alignment: .leading, spacing: 14) {
                    content
                }
            } else {
                PreferenceGroup(tr("转写模型", "Speech recognition"), icon: "character.bubble") {
                    content
                }
            }
        }.onAppear {
            if !preview { models.refresh() }
        }
    }

    func row(_ m: LocalSpeechModel) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 8) {
                        Text(m.name).font(T.headline)
                        Text(m.size).font(T.mono).foregroundStyle(P.ink2)
                    }
                    PreferenceHint(m.displayNote)
                }
                Spacer()
                if !models.available || models.needsRuntime {
                    StatusTag(text: tr("需要本机转写组件", "Requires local speech"), color: P.hold, pillFill: P.warning)
                } else {
                    switch preview ? OnboardingRender.speech(bundled: ["sensevoice:small"]).state(m.id) : models.state(m.id) {
                    case .checking, .unavailable: ProgressView().controlSize(.small)
                    case .unsupported:
                        StatusTag(text: tr("需 Apple 芯片", "Apple Silicon only"), color: P.ink2, pillFill: P.quiet)
                    case .missing, .failed:
                        Button { state.installSpeechModel(m.id) } label: {
                            Label(tr("下载", "Download"), systemImage: "arrow.down")
                        }.disabled(models.working != nil)
                        .accessibilityLabel(tr("下载", "Download ") + m.name)
                    case .downloading(let progress):
                        ProgressView(value: progress).frame(width: 90)
                        Text("\(Int(progress * 100))%").font(T.mono.monospacedDigit())
                        Button(tr("取消", "Cancel")) { models.cancel() }
                    case .bundled:
                        if state.speechModel == m.id {
                            StatusTag(text: tr("使用中", "Selected"), color: P.success, symbol: "checkmark", pillFill: P.positive)
                        } else {
                            StatusTag(text: tr("已内置", "Built-in"), color: P.accent, pillFill: P.tint)
                            Button(tr("使用", "Use")) { state.speechModel = m.id }
                                .accessibilityLabel(tr("使用", "Use ") + m.name)
                        }
                    case .ready:
                        if state.speechModel == m.id {
                            StatusTag(text: tr("使用中", "Selected"), color: P.success, symbol: "checkmark", pillFill: P.positive)
                        } else {
                            Button(tr("使用", "Use")) { state.speechModel = m.id }
                                .disabled(models.working != nil)
                                .accessibilityLabel(tr("使用", "Use ") + m.name)
                        }
                        Button(tr("移除", "Remove")) {
                            if state.speechModel == m.id { state.speechModel = "" }
                            models.remove(m.id)
                        }.disabled(models.working != nil).accessibilityLabel(tr("移除", "Remove ") + m.name)
                    }
                }
            }
            if case .failed(let why) = models.state(m.id) { PreferenceHint(why, color: P.danger) }
            if let why = models.removalErrors[m.id] { PreferenceHint(why, color: P.danger) }
        }
    }

    var note: String {
        if let refusal = state.doubaoLiveRefusal { return refusal.full }
        if !state.speechModel.isEmpty || state.voiceLocal || state.voiceStaysLocal {
            return tr("当前录音留在本机，连续语音已关闭。", "Recordings stay on this Mac. Live is off. ") + state.liveAudioNote
        }
        if state.status == .connected,
           state.session != nil, state.brainReportsTranscriptionOff {
            return tr("当前连接已关闭“按住说话”的云端转写。你可以选择下方的本机模型，或直接打字。",
                      "Cloud transcription for push to talk is off for this connection. You can choose an on-device model below or type your request.")
        }
        return tr("音频发往云端；下载下方模型可改在本机转写",
                  "Audio goes to the cloud; download a model below to transcribe locally.")
    }
}
