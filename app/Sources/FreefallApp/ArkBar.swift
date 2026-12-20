import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// SeedDive displays Doubao voice and action status in this Chinese panel.
/// Displaying status must leave keyboard focus in the shared application.
final class ArkPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    init(state: AppState, hide: @escaping () -> Void, settings: @escaping () -> Void) {
        let host = NSHostingView(rootView: ArkBar(state: state, hide: hide, settings: settings))
        super.init(contentRect: NSRect(origin: .zero, size: host.fittingSize),
                   styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        title = "SeedDive"
        level = .floating
        isOpaque = false
        backgroundColor = .clear
        contentView = host
        hasShadow = true
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        isMovableByWindowBackground = true
        sharingType = .none
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
    }

    /// An editable, nonactivating panel can still be the key window.
    /// Explicitly return keyboard input to the app after submission.
    func finishEditing() {
        endEditing(for: nil)
        makeFirstResponder(nil)
        if isKeyWindow { resignKey() }
    }

    func present() {
        if !isVisible, let screen = NSScreen.screens.first(where: { $0.frame.contains(NSEvent.mouseLocation) }) ?? NSScreen.main {
            let bounds = screen.visibleFrame
            setFrameTopLeftPoint(NSPoint(x: (bounds.midX - frame.width / 2).rounded(), y: bounds.maxY - 12))
        }
        orderFrontRegardless()
    }
}

extension InputMode {
    var arkTitle: String {
        switch self {
        case .guide: return tr("指导", "Guide")
        case .dryRun: return tr("预演", "Dry run")
        case .drive: return tr("前台", "Drive")
        case .background: return tr("后台", "Background")
        }
    }

    var arkHint: String {
        switch self {
        case .guide: return tr("指给你看，由你操作。", "Shows where to go. You do the clicking.")
        case .dryRun: return tr("模拟操作，不实际点击。移动鼠标可接管。", "Previews steps without clicking. Move the pointer to take over.")
        case .drive: return tr("实际操作你的键鼠，移动鼠标可接管。", "Uses real input. Move the pointer to take over.")
        case .background: return tr("实际操作目标应用，鼠标保持原位。", "Acts inside the shared app while your pointer stays put.")
        }
    }
}

/// The actual input level, never a simulated "listening" animation.
struct MicWave: View {
    let bars: Int?
    var body: some View {
        HStack(spacing: 2.3) {
            ForEach(0..<5, id: \.self) { i in
                let level = max(0, min(5, bars ?? 0))
                let amplitude = [3.0, 7.0, 11.0, 6.0, 3.0][i]
                Capsule().fill(level > 0 ? P.success : P.ink3)
                    .frame(width: 2.45, height: 3 + amplitude * Double(level) / 5)
            }
        }
        .frame(width: 25, height: 18)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(tr("本机麦克风电平", "Microphone level"))
        .accessibilityValue(bars.map { tr("\($0) 格，共 5 格", "\($0) of 5") } ?? tr("等待收音", "Waiting for audio"))
    }
}

struct CommandComposer: View {
    @ObservedObject var state: AppState
    var continuous = false
    @FocusState private var focused: Bool

    private var recording: Bool { state.live || state.listening }
    private var ready: Bool { !state.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
    private var voiceHint: String {
        if state.listening { return tr("结束录音并发送", "Finish recording and send") }
        if state.live { return tr("关闭连续语音", "End hands-free voice") }
        if continuous { return tr("开启连续语音", "Start hands-free voice") }
        return tr("说一句话", "Talk")
    }
    private var prompt: String {
        if state.listening { return tr("正在录音，松开快捷键发送", "Recording, release to send") }
        if state.live { return state.liveReady ? tr("我在听，也可以打字", "Listening. You can also type") : tr("正在连接语音…", "Starting voice…") }
        return tr("输入指令，或问我该点哪里", "Ask SeedDive to help")
    }

    private func send() {
        guard ready else { return }
        focused = false
        state.ask(state.draft)
    }
    private func speak() {
        focused = false
        if state.listening { state.stopListening() }
        else if state.live || continuous { state.setLive(!state.live) }
        else { state.startListening() }
    }

    var body: some View {
        HStack(spacing: 7) {
            Button(action: speak) {
                Group {
                    if recording && state.usesArk { MicWave(bars: state.micBars) }
                    else { Image(systemName: recording ? "waveform" : "mic").font(.system(size: 16, weight: .semibold)) }
                }
                .frame(width: 34, height: 34).foregroundStyle(recording ? P.success : P.accent)
                .background(recording ? P.positive : P.tint, in: RoundedRectangle(cornerRadius: 10))
            }.buttonStyle(.plain).accessibilityLabel(voiceHint).help(voiceHint)
            .keyboardShortcut(continuous ? KeyboardShortcut("d", modifiers: .command) : nil)
            TextField(prompt, text: $state.draft).textFieldStyle(.plain)
                .font(.system(size: 14)).foregroundStyle(P.ink)
                .frame(maxWidth: .infinity, minHeight: 34).contentShape(Rectangle())
                .focused($focused).onSubmit(send)
                .accessibilityLabel(tr("输入指令", "Command"))
            Button(action: send) {
                Image(systemName: "arrow.up").font(.system(size: 15, weight: .bold))
                    .foregroundStyle(ready ? Color.white : P.ink3)
                    .frame(width: 31, height: 31)
                    .background(ready ? P.brand : P.quiet, in: Circle())
            }.buttonStyle(.plain).disabled(!ready)
                .accessibilityLabel(tr("发送指令", "Send command"))
                .help(tr("发送指令", "Send command"))
        }
        .padding(.leading, 6).padding(.trailing, 8).frame(height: 48)
        .background(P.surface, in: RoundedRectangle(cornerRadius: 15, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 15, style: .continuous)
            .stroke(recording ? P.success : focused ? P.accent : P.hairlineStrong, lineWidth: focused || recording ? 1.4 : 0.8)
            .allowsHitTesting(false))
        .shadow(color: P.shadow.opacity(focused ? 0.5 : 0.18), radius: 6, y: 2)
    }
}

struct StopControl: View {
    var action: () -> Void
    var body: some View {
        Button(action: action) {
            HStack(spacing: 5) {
                RoundedRectangle(cornerRadius: 2).frame(width: 8, height: 8)
                Text(tr("停止", "Stop")).font(T.label)
            }
            .padding(.horizontal, 10).frame(height: 28).foregroundStyle(P.danger)
            .background(P.negative, in: RoundedRectangle(cornerRadius: 9))
        }
        .buttonStyle(.plain).help(tr("停止任务并关麦，也可以连按两次 Esc", "Stop the task and microphone. Esc twice also stops."))
        .accessibilityLabel(tr("停止任务并关麦", "Stop the task and microphone"))
    }
}

struct ArkBar: View {
    @ObservedObject var state: AppState
    var hide: () -> Void
    var settings: () -> Void

    private var connection: (String, Color) {
        if state.needsTarget { return (tr("待选择", "Choose app"), P.hold) }
        if case .unreachable = state.status { return (tr("连接中断", "Offline"), P.danger) }
        if state.arkPermissionNote != nil { return (tr("待授权", "Permission"), P.hold) }
        if state.arkCaptureIssue != nil { return (tr("无画面", "No frame"), P.danger) }
        if state.status == .off { return (tr("未连接", "Offline"), P.ink3) }
        if state.status == .connecting { return (tr("连接中", "Connecting"), P.accent) }
        if !state.arkFrameReady { return (tr("等待画面", "Waiting"), P.hold) }
        if state.menuBarMicWarning != nil { return (tr("无录音", "No audio"), P.danger) }
        if state.live && !state.liveReady { return (tr("语音连接中", "Voice setup"), P.accent) }
        let label = state.menuBarActivity.displayLabel
        if label == .waiting { return (tr("等待确认", "Approval"), label.dot) }
        if label == .working || label == .thinking { return (label.localizedWord, label.dot) }
        if (state.live || state.listening) && state.micBars == nil { return (tr("等待收音", "Waiting"), P.hold) }
        if state.listening { return (tr("录音中", "Recording"), P.success) }
        if state.live { return (tr("正在听", "Listening"), P.success) }
        return (label.localizedWord, label == .idle ? P.success : label.dot)
    }

    private var retry: Bool {
        if state.needsTarget { return false }
        if case .unreachable = state.status { return true }
        return state.arkCaptureIssue != nil || state.status == .off
    }

    private var detail: String {
        if state.needsTarget { return tr("先选择要共享的应用。", "Choose an app before sending a request.") }
        if case .unreachable(let why) = state.status { return why }
        if let note = state.arkPermissionNote ?? state.arkCaptureIssue { return note }
        if state.status == .connecting {
            return state.listening || state.live ? tr("正在重连，麦克风已开启。", "Reconnecting. The mic is on.")
                : tr("正在连接本机服务，麦克风已关。", "Connecting. The microphone is off.")
        }
        if state.status == .off { return tr("点重连恢复服务。", "Reconnect to resume.") }
        if !state.arkFrameReady { return tr("请保持共享窗口可见，画面就绪后再开始。", "Keep the shared window visible until a frame arrives.") }
        if let warning = state.menuBarMicWarning { return tr("没有收到声音，请检查输入设备。", warning) }
        if !state.live, let error = state.liveDetail { return error }
        if state.live && !state.liveReady { return tr("正在连接，请等到「正在听」再说话。", "Wait for Listening before speaking.") }
        if !state.barDetail.isEmpty { return state.barDetail }
        if state.live { return tr("说完后稍停。直接开口可打断当前回复。", "Pause after speaking. Speak again to interrupt.") }
        return state.effectiveMode.note
    }

    var body: some View {
        VStack(spacing: 10) {
            HStack(spacing: 8) {
                SeedMark(size: 24)
                Text(tr("豆包 Seed", "Doubao Seed")).font(T.headline).foregroundStyle(P.ink).fixedSize()
                Button { state.showSettings(.privacy) } label: {
                    let app = state.sharedApp ?? tr("选择应用", "Choose app")
                    HStack(spacing: 5) {
                        Image(systemName: state.captureMode == .app ? "macwindow" : "display")
                        Text(state.captureMode == .app ? app : tr("整个屏幕", "Entire screen"))
                            .lineLimit(1).minimumScaleFactor(0.9).truncationMode(.middle)
                        Image(systemName: "chevron.down").font(.system(size: 9, weight: .bold))
                    }.font(T.callout)
                        .padding(.horizontal, 8).frame(minWidth: 72, maxWidth: 168, minHeight: 26, maxHeight: 26)
                        .foregroundStyle(P.ink2)
                        .background(P.quiet, in: RoundedRectangle(cornerRadius: 8))
                }.buttonStyle(.plain)
                    .layoutPriority(1)
                    .help(state.sendingText)
                Spacer(minLength: 3)
                StatusTag(text: connection.0, color: connection.1).fixedSize().layoutPriority(2)
                StopControl(action: state.stop).fixedSize().layoutPriority(2)
                Button(action: settings) { Image(systemName: "slider.horizontal.3") }
                    .buttonStyle(SeedIconButton(size: 28))
                    .accessibilityLabel(tr("设置", "Settings"))
                Button(action: hide) { Image(systemName: "xmark") }
                    .buttonStyle(SeedIconButton(size: 28))
                    .accessibilityLabel(tr("停止并收起", "Stop and hide"))
            }
            CommandComposer(state: state, continuous: true)
            ModeRail(mode: $state.mode, driveAllowed: state.driveConsent, lockedAction: { state.showSettings(.safety) }, compact: true)
            HStack(spacing: 6) {
                Image(systemName: state.effectiveMode.icon).font(T.caption).foregroundStyle(P.accent)
                Text(detail).font(T.callout).foregroundStyle(P.ink2).lineLimit(1).help(detail)
                Spacer(minLength: 4)
                if state.arkPermissionNote != nil {
                    Button(tr("查看授权", "Review")) { state.showDisclosure() }.buttonStyle(SeedActionLink())
                } else if retry {
                    Button(tr("重连", "Reconnect")) { state.retryArkAccess() }.buttonStyle(SeedActionLink())
                } else if !state.live && !state.listening {
                    SeedKeycap(text: state.companion.talk.display, small: true)
                    Text(tr("按住说话", "to talk")).font(T.caption).foregroundStyle(P.ink3)
                }
            }.frame(height: 20)
        }
        .padding(.horizontal, 16).padding(.vertical, 13).frame(width: 568)
        .background(LinearGradient(colors: [P.surface, P.surfaceSunken], startPoint: .top, endPoint: .bottom),
                    in: RoundedRectangle(cornerRadius: 21, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 21, style: .continuous).strokeBorder(P.hairline, lineWidth: 1))
        .tint(P.accent)
    }
}
