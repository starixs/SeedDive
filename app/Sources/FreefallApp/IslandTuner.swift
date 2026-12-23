#if DEBUG
import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

final class IslandTuner: NSObject, ObservableObject, NSWindowDelegate {
    static let shared = IslandTuner()
    @Published var motion = IslandMotion()
    @Published var preview: IslandSignal? = nil
    @Published var replay: Int = 0

    private var window: NSWindow?

    @MainActor func show() {
        if window == nil {
            preview = .thinking
            let panel = NSWindow(contentViewController: NSHostingController(rootView: TuningView(tuner: self)))
            panel.title = tr("岛屿动效", "Island Motion")
            panel.isReleasedWhenClosed = false
            panel.delegate = self
            panel.center()
            window = panel
        }
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func windowWillClose(_ notification: Notification) {
        preview = nil
        window = nil
    }
}

struct TuningView: View {
    @ObservedObject var tuner: IslandTuner
    private let defaults = IslandMotion()
    private let signals: [IslandSignal] = [.listening, .thinking, .working, .waiting, .done, .error]

    var body: some View {
        VStack(spacing: 12) {
            Picker(tr("预览状态", "Preview state"), selection: $tuner.preview) {
                ForEach(signals, id: \.self) { signal in
                    Text(title(signal)).tag(Optional(signal))
                }
            }
            .labelsHidden()
            .pickerStyle(.segmented)

            if let signal = tuner.preview {
                HStack(spacing: 18) {
                    preview(signal, size: 112)
                    VStack(alignment: .leading, spacing: 12) {
                        HStack {
                            preview(signal, size: 28)
                            Text(title(signal))
                            Text(tr("原尺寸 28 pt", "Actual size 28 pt")).foregroundStyle(.secondary)
                        }
                        HStack(spacing: 8) {
                            Text(tr("曲线", "Shape")).font(T.body).foregroundStyle(P.ink2)
                            SeedSelect(
                                tr("曲线", "Shape"),
                                selection: $tuner.motion.family,
                                options: [
                                    SeedSelectOption(IslandFamily.rose, title: tr("玫瑰", "Rose")),
                                    SeedSelectOption(IslandFamily.circle, title: tr("圆形", "Circle")),
                                    SeedSelectOption(IslandFamily.ripple, title: tr("涟漪", "Ripple")),
                                ]
                            )
                            .frame(width: 120)
                        }
                    }
                    Spacer()
                    VStack {
                        Button(tr("重播", "Replay")) { tuner.replay += 1 }
                        Button(tr("全部复位", "Reset all")) { tuner.motion = defaults }
                            .disabled(tuner.motion == defaults)
                    }
                }
            }
            Divider()
            HStack {
                Text(tr("参数", "Parameter"))
                Spacer()
                Text(tr("当前", "Value")).frame(width: 54)
                Text(tr("默认", "Default")).frame(width: 68)
            }
            .font(.caption)
            .foregroundStyle(.secondary)
            .padding(.horizontal, 14)

            ScrollView {
                VStack(spacing: 12) {
                    phase(.thinking, \.thinking)
                    phase(.working, \.working)
                    phase(.waiting, \.waiting)
                    GroupBox(tr("轨迹", "Path")) {
                        row(tr("底线宽度", "Guide width"), \.guideWidth, 1...5)
                        row(tr("底线浓度", "Guide tone"), \.guideTone, 0.05...0.4)
                        row(tr("前端宽度", "Head width"), \.headWidth, 2...8)
                        row(tr("淡化指数", "Fade power"), \.fadePower, 0.5...4)
                        row(tr("宽度指数", "Width power"), \.widthPower, 0.5...3)
                    }
                    GroupBox(tr("过渡与反馈", "Transitions and feedback")) {
                        row(tr("变形时长", "Morph duration"), \.morph, 0.1...1.5)
                        row(tr("淡出时长", "Fade duration"), \.fadeOut, 0.05...0.8)
                        row(tr("绘制时长", "Draw duration"), \.write, 0.1...1.2)
                        row(tr("标记宽度", "Mark width"), \.markWidth, 2...8)
                        row(tr("抖动幅度", "Shake"), \.shake, 0...4)
                        count(tr("粒子数", "Particles"), \.particleCount, 0...72)
                    }
                }
                .padding(.horizontal, 6)
            }
        }
        .padding(18)
        .frame(minWidth: 620, idealWidth: 650, minHeight: 480, idealHeight: 700)
        .background(Theme.Palette.surface)
    }

    private func preview(_ signal: IslandSignal, size: CGFloat) -> some View {
        IslandMotionPreview(signal: signal, size: size, motion: tuner.motion, replay: tuner.replay)
            .frame(width: size, height: size)
    }

    private func title(_ signal: IslandSignal) -> String {
        switch signal {
        case .idle: return tr("空闲", "Idle")
        case .waking: return tr("唤起", "Waking")
        case .listening: return tr("倾听", "Listening")
        case .thinking: return tr("思考", "Thinking")
        case .working: return tr("执行", "Working")
        case .waiting: return tr("等待", "Waiting")
        case .done: return tr("完成", "Done")
        case .error: return tr("出错", "Error")
        }
    }

    private func phase(_ signal: IslandSignal, _ path: WritableKeyPath<IslandMotion, IslandMotion.Phase>) -> some View {
        GroupBox(title(signal)) {
            row(tr("速度", "Speed"), path.appending(path: \.speed), 10...200, step: 1)
            row(tr("自转", "Spin"), path.appending(path: \.spin), 0...3)
            row(tr("拖尾", "Trail"), path.appending(path: \.trail), 0.05...0.8)
            row(tr("底线强度", "Guide strength"), path.appending(path: \.guide), 0.2...1)
            count(tr("花瓣数", "Petals"), path.appending(path: \.petals), 2...8)
        }
    }

    private func row(_ label: String, _ path: WritableKeyPath<IslandMotion, Double>,
                     _ range: ClosedRange<Double>, step: Double = 0.01) -> some View {
        slider(label, $tuner.motion[dynamicMember: path], defaults[keyPath: path], range, step)
    }

    private func count(_ label: String, _ path: WritableKeyPath<IslandMotion, Int>,
                       _ range: ClosedRange<Double>) -> some View {
        let value = Binding<Double>(
            get: { Double(tuner.motion[keyPath: path]) },
            set: { tuner.motion[keyPath: path] = Int($0.rounded()) }
        )
        return slider(label, value, Double(defaults[keyPath: path]), range, 1)
    }

    private func slider(_ label: String, _ value: Binding<Double>, _ initial: Double,
                        _ range: ClosedRange<Double>, _ step: Double) -> some View {
        let format = FloatingPointFormatStyle<Double>.number.precision(.fractionLength(step == 1 ? 0 : 2))
        return HStack {
            Text(label).frame(width: 130, alignment: .leading)
            Slider(value: value, in: range, step: step) { Text(label) }
                .labelsHidden()
            Text(value.wrappedValue, format: format).frame(width: 54)
            Button(initial.formatted(format)) { value.wrappedValue = initial }
                .frame(width: 68)
                .help(tr("恢复默认值", "Restore default"))
        }
        .monospacedDigit()
    }
}
#endif
