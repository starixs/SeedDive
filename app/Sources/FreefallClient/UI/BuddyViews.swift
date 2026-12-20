import AppKit
import FreefallCore
import SwiftUI

private typealias Ink = Theme.Palette
private typealias TypeScale = Theme.Typography

extension View {
    /// Desktop overlays must stay opaque over arbitrary window content.
    func overlaySurface<S: Shape>(_ shape: S) -> some View {
        background(Ink.surface, in: shape)
            .overlay(shape.stroke(Theme.Accessibility.increaseContrast ? Ink.ink2 : Ink.hairlineStrong,
                                  lineWidth: 1).allowsHitTesting(false))
    }
}

/// A pointed flag and a detached beacon rather than a replacement mouse cursor.
/// The (3, 3) tip is the protocol hotspot, including in reduced-motion mode.
private struct PointerTip: Shape {
    func path(in rect: CGRect) -> Path {
        var p = Path()
        p.move(to: CGPoint(x: 3, y: 3))
        p.addLine(to: CGPoint(x: 19, y: 7))
        p.addLine(to: CGPoint(x: 9, y: 18))
        p.closeSubpath()
        return p
    }
}

struct PointerMedallion: View {
    let state: BuddyState
    let time: Double
    var body: some View {
        Group {
            switch state {
            case .idle, .working: SeedMark(size: 14, monochrome: true)
            case .thinking: PulseTrace(time: time)
            default: Image(systemName: state.symbol).font(.system(size: 9.5, weight: .bold))
            }
        }
        .foregroundStyle(.white)
        .frame(width: 18, height: 18)
        .background(Ink.brand, in: Circle())
        .overlay(Circle().stroke(.white, lineWidth: Theme.Accessibility.increaseContrast ? 2 : 1.5))
    }
}

struct PulseTrace: View {
    let time: Double
    var body: some View {
        HStack(spacing: 1.2) {
            ForEach(0..<3, id: \.self) { index in
                Circle().frame(width: 2.4, height: 2.4)
                    .offset(y: Theme.Motion.reduce ? 0 : sin(time * 6 - Double(index) * 1.3) * 1.6)
            }
        }
    }
}

public struct GuidePointer: View {
    public let state: BuddyState
    public var micLevel: Double
    public var time: Double
    public var breath: Double
    public var burst: Double?
    public init(state: BuddyState, micLevel: Double = 0, time: Double = 0, breath: Double = 0, burst: Double? = nil) {
        self.state = state
        self.micLevel = micLevel
        self.time = time
        self.breath = breath
        self.burst = burst
    }

    public var body: some View {
        let reduce = Theme.Motion.reduce
        let pulse = state == .listening ? min(1, max(0, micLevel)) * 0.16 : breath * 0.028
        ZStack {
            if let burst, !reduce, burst >= 0 && burst < 0.42 {
                Circle().stroke(Ink.brand, lineWidth: 1.5)
                    .frame(width: 20, height: 20)
                    .scaleEffect(1 + burst * 1.5).opacity(1 - burst / 0.42).position(x: 16, y: 16)
            }
            PointerTip().fill(Ink.brand)
                .overlay(PointerTip().stroke(Color.white, style: StrokeStyle(lineWidth: Theme.Accessibility.increaseContrast ? 2 : 1.5, lineJoin: .round)))
            PointerMedallion(state: state, time: time)
                .scaleEffect(reduce ? 1 : 1 + pulse)
                .position(x: 16, y: 16)
        }
        .frame(width: 28, height: 28)
        .animation(reduce ? nil : .easeOut(duration: 0.12), value: state)
        .accessibilityHidden(true)
    }
}

public struct ActivityBadge: View {
    public let state: BuddyState
    public let text: String
    public let time: Double
    public var onStop: () -> Void
    public init(state: BuddyState, text: String, time: Double = 0, onStop: @escaping () -> Void) {
        self.state = state
        self.text = text
        self.time = time
        self.onStop = onStop
    }

    private var title: String {
        if text == state.word || text.isEmpty { return state.localizedWord }
        return text
    }

    public var body: some View {
        HStack(spacing: 8) {
            Group {
                if state == .thinking { PulseTrace(time: time) }
                else { Image(systemName: state.symbol).font(.system(size: 11, weight: .bold)) }
            }
            .frame(width: 16, height: 16).foregroundStyle(Ink.accent)
            Text(title).font(TypeScale.label).lineLimit(2).help(title).foregroundStyle(Ink.ink)
                .frame(maxWidth: 300, alignment: .leading)
            Rectangle().fill(Ink.hairline).frame(width: 1, height: 14)
            Button(action: onStop) {
                Image(systemName: "stop.fill").font(.system(size: 10, weight: .bold))
                    .foregroundStyle(Ink.ink).frame(width: 28, height: 28)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .help(tr("停止任务", "Stop task"))
            .accessibilityLabel(tr("停止任务", "Stop task"))
        }
        .padding(.leading, 12).padding(.trailing, 4).padding(.vertical, 4)
        .overlaySurface(RoundedRectangle(cornerRadius: 12, style: .continuous))
        .fixedSize()
        .accessibilityElement(children: .contain)
        .accessibilityLabel("StarDive, \(title)")
    }
}

/// Esc rejects. The approve button deliberately has no Return shortcut.
/// Countdown expiry is a refusal, never a scheduled action.
public struct DecisionBar: View {
    public let summary: String
    public let remaining: Double
    public let total: Double
    public var hovering: Bool
    public var availableWidth: CGFloat
    public var onApprove: (BuddyModel.ConfirmSource) -> Void
    public var onCancel: () -> Void

    public init(summary: String, remaining: Double, total: Double, hovering: Bool = false, availableWidth: CGFloat = 620,
                onApprove: @escaping (BuddyModel.ConfirmSource) -> Void, onCancel: @escaping () -> Void) {
        self.summary = summary
        self.remaining = remaining
        self.total = total
        self.hovering = hovering
        self.availableWidth = availableWidth
        self.onApprove = onApprove
        self.onCancel = onCancel
    }

    public var body: some View {
        let seconds = max(0, Int(remaining.rounded(.up)))
        let note = hovering ? tr("已暂停，剩余 \(seconds) 秒", "Paused, \(seconds) s left")
            : tr("\(seconds) 秒后自动拒绝", "Auto-decline in \(seconds) s")
        let compact = availableWidth < 408
        let layout = compact ? AnyLayout(VStackLayout(alignment: .trailing, spacing: 12))
                             : AnyLayout(HStackLayout(spacing: 16))
        layout {
            VStack(alignment: .leading, spacing: 4) {
                Text(summary).font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(Ink.ink).lineSpacing(2).lineLimit(8)
                    .fixedSize(horizontal: false, vertical: true).help(summary)
                HStack(spacing: 4) {
                    ZStack {
                        Circle().stroke(Ink.hairlineStrong, lineWidth: 1.5)
                        Circle().trim(from: 0, to: total > 0 ? min(1, max(0, remaining / total)) : 0)
                            .stroke(Ink.ink2, style: StrokeStyle(lineWidth: 1.5, lineCap: .round))
                            .rotationEffect(.degrees(-90))
                        if hovering { Image(systemName: "pause.fill").font(.system(size: 7)) }
                    }
                    .frame(width: 12, height: 12)
                    .accessibilityHidden(true)
                    Text(note).font(TypeScale.callout.monospacedDigit()).lineLimit(1).minimumScaleFactor(0.8)
                        .accessibilityHidden(true)  // The group reads the full countdown.
                }
                .foregroundStyle(Ink.ink2)
            }
            .frame(width: min(320, max(164, availableWidth - (compact ? 32 : 232))), alignment: .leading)
            HStack(spacing: 8) {
                Button(tr("拒绝", "Decline"), action: onCancel)
                    .buttonStyle(DecisionButton(color: Ink.ink, filled: false))
                    .keyboardShortcut(.cancelAction)
                Button(tr("允许本次", "Allow once")) { onApprove(Self.buttonSource()) }
                    .buttonStyle(DecisionButton(color: .white, filled: true))
            }
        }
        .padding(.horizontal, 16).padding(.vertical, 12)
        .overlaySurface(RoundedRectangle(cornerRadius: 12, style: .continuous))
        .fixedSize()
        .accessibilityElement(children: .contain)
        .accessibilityLabel(BuddyModel.Confirm.spokenPrompt(summary, remaining: remaining, paused: hovering))
        .accessibilityAction(named: tr("拒绝", "Decline"), onCancel)
        .accessibilityAction(named: tr("允许本次", "Allow once")) { onApprove(.accessibility) }
    }

    static func buttonSource() -> BuddyModel.ConfirmSource {
        switch (NSApp as NSApplication?)?.currentEvent?.type {
        case .keyDown?, .keyUp?: return .key
        default: return .click
        }
    }
}

struct DecisionButton: ButtonStyle {
    let color: Color
    let filled: Bool
    func makeBody(configuration: Configuration) -> some View {
        configuration.label.font(TypeScale.label).foregroundStyle(color)
            .padding(.horizontal, 12).frame(height: 32)
            .background(filled ? Ink.brand : Ink.quiet, in: RoundedRectangle(cornerRadius: 8))
            .contentShape(Rectangle())
            .opacity(configuration.isPressed ? 0.76 : 1)
            .animation(Theme.Motion.reduce ? nil : .easeOut(duration: 0.12), value: configuration.isPressed)
    }
}

public struct CaptionOutline: Shape {
    public var tailOnLeft: Bool
    public func path(in rect: CGRect) -> Path {
        let radii = RectangleCornerRadii(topLeading: tailOnLeft ? 4 : 12, bottomLeading: 12,
                                         bottomTrailing: 12, topTrailing: tailOnLeft ? 12 : 4)
        return UnevenRoundedRectangle(cornerRadii: radii, style: .continuous).path(in: rect)
    }
}

public struct VoiceCaption: View {
    public let bubble: BuddyModel.Bubble
    public let time: Double
    public let tailOnLeft: Bool
    public var body: some View {
        let transcript = bubble.style == .transcript
        let shown = String(bubble.text.prefix(bubble.visible(at: time)))
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 4) {
                if transcript { Image(systemName: "waveform").font(TypeScale.caption).foregroundStyle(Ink.ink2) }
                else { SeedMark(size: 14) }
                Text(transcript ? tr("你说", "You") : "StarDive")
                    .font(TypeScale.caption).foregroundStyle(transcript ? Ink.ink2 : Ink.accent)
            }
            Text(shown).font(TypeScale.bubble).foregroundStyle(Ink.ink).lineLimit(4)
                .fixedSize(horizontal: false, vertical: true)
        }
        .frame(maxWidth: 206, alignment: .leading)
        .padding(.horizontal, 12).padding(.vertical, 12)
        .overlaySurface(CaptionOutline(tailOnLeft: tailOnLeft))
        .opacity(bubble.opacity(at: time))
        .accessibilityHidden(true)
    }
}
