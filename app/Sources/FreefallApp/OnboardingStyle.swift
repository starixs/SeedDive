import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// Resolve the same shared colors the views draw for contrast checks.
@MainActor
enum SetupTheme {
    struct Pair: Equatable {
        let light: UInt32
        let dark: UInt32

        init(_ color: Color) {
            func hex(_ scheme: ColorScheme) -> UInt32 {
                var environment = EnvironmentValues()
                environment.colorScheme = scheme
                let rgb = color.resolve(in: environment)
                func byte(_ value: Float) -> UInt32 {
                    UInt32((min(1, max(0, value)) * 255).rounded())
                }
                return byte(rgb.red) << 16 | byte(rgb.green) << 8 | byte(rgb.blue)
            }
            light = hex(.light)
            dark = hex(.dark)
        }
    }

    static var inkHex: Pair { Pair(P.ink) }
    static var ink2Hex: Pair { Pair(P.ink2) }
    static var surfaceHex: Pair { Pair(P.surface) }
    static var cardHex: Pair { Pair(P.surfaceSunken) }
    static var elevatedHex: Pair { Pair(P.elevated) }
    static var cardOnHex: Pair { Pair(P.tint) }
    static var action: Color { P.brand }
    static var actionHex: Pair { Pair(P.brand) }
    static var actionTextHex: Pair { Pair(.white) }
    static var accentTextHex: Pair { Pair(P.accent) }
    static var okHex: Pair { Pair(P.success) }
    static var positiveHex: Pair { Pair(P.positive) }
    static var holdHex: Pair { Pair(P.hold) }
    static var warningHex: Pair { Pair(P.warning) }
    static var dangerHex: Pair { Pair(P.danger) }
    static var negativeHex: Pair { Pair(P.negative) }
    static var heroInkHex: Pair { inkHex }

    /// Text drawn on a background; the contrast test walks this list.
    static var textPairs: [(name: String, text: Pair, on: Pair)] {
        [
            ("ink on surface", inkHex, surfaceHex), ("ink2 on surface", ink2Hex, surfaceHex),
            ("ink on card", inkHex, cardHex), ("ink2 on card", ink2Hex, cardHex),
            ("ink on elevated", inkHex, elevatedHex), ("ink2 on elevated", ink2Hex, elevatedHex),
            ("ink on selected card", inkHex, cardOnHex), ("ink2 on selected card", ink2Hex, cardOnHex),
            ("accent on surface", accentTextHex, surfaceHex), ("accent on card", accentTextHex, cardHex),
            ("accent on selected card", accentTextHex, cardOnHex),
            ("ok on card", okHex, cardHex), ("ok on surface", okHex, surfaceHex),
            ("ok on positive pill", okHex, positiveHex),
            ("hold on warning pill", holdHex, warningHex),
            ("danger on negative pill", dangerHex, negativeHex),
            ("button text", actionTextHex, actionHex),
        ]
    }

    // Flat index background, also checked by the existing contrast tests.
    static var skyLight: [UInt32] { [cardHex.light] }
    static var skyDark: [UInt32] { [cardHex.dark] }

    // MARK: - WCAG

    static func luminance(_ hex: UInt32) -> Double {
        func ch(_ v: UInt32) -> Double {
            let c = Double(v) / 255
            return c <= 0.03928 ? c / 12.92 : pow((c + 0.055) / 1.055, 2.4)
        }
        return 0.2126 * ch((hex >> 16) & 0xFF) + 0.7152 * ch((hex >> 8) & 0xFF) + 0.0722 * ch(hex & 0xFF)
    }

    static func contrast(_ a: UInt32, _ b: UInt32) -> Double {
        let la = luminance(a), lb = luminance(b)
        return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)
    }
}

// MARK: - VoiceOver

/// What the onboarding views gave VoiceOver while rendering. Tests turn it on,
/// render each screen and check that every control has a label and a hint.
@MainActor
enum OBAccessibilityLog {
    struct Entry: Equatable { let label: String; let hint: String?; let control: Bool }
    static var recording = false
    static var entries: [Entry] = []
}

extension View {
    /// A control: label and hint for VoiceOver (and the onboarding accessibility test).
    @MainActor
    func obControl(_ label: String, hint: String, value: String? = nil) -> some View {
        if OBAccessibilityLog.recording { OBAccessibilityLog.entries.append(.init(label: label, hint: hint, control: true)) }
        return accessibilityLabel(label).accessibilityHint(hint).accessibilityValue(value ?? "")
    }

    /// Something VoiceOver reads that is not a control (a heading, a status).
    @MainActor
    func obLabel(_ label: String) -> some View {
        if OBAccessibilityLog.recording { OBAccessibilityLog.entries.append(.init(label: label, hint: nil, control: false)) }
        return accessibilityLabel(label)
    }
}

// MARK: - Buttons (delegating to shared Seed button hierarchy)

typealias SetupPrimaryButton = SeedPrimaryButton

struct SetupTextButton: ButtonStyle {
    var accent = false
    @Environment(\.isEnabled) private var enabled
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 12.5, weight: .medium))
            .foregroundStyle(accent ? P.accent : P.ink2)
            .opacity(enabled ? (configuration.isPressed ? 0.62 : 1) : 0.45)
            .padding(.vertical, 8)
            .contentShape(Rectangle())
    }
}

struct SetupChoice: View {
    let title: String
    let line: String
    let selected: Bool
    var enabled = true
    let action: () -> Void
    var body: some View {
        let shape = RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
        Button(action: action) {
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(title).font(T.title).foregroundStyle(P.ink)
                    Text(line).font(T.callout).lineSpacing(Theme.Leading.callout).foregroundStyle(P.ink2)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 8)
                Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                    .font(.system(size: 18, weight: .medium))
                    .foregroundStyle(selected ? P.accent : P.ink3)
            }
            .padding(16)
            .background(selected ? P.elevated : P.surfaceSunken, in: shape)
            .overlay(shape.stroke(selected ? P.accent : P.hairline, lineWidth: selected ? 1.5 : 0.75))
            .shadow(color: selected ? P.shadowPaper : .clear, radius: selected ? 4 : 0, y: selected ? 1 : 0)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain).disabled(!enabled)
        .accessibilityElement(children: .ignore)
        .obControl(title, hint: line, value: selected ? tr("已选择", "Selected") : tr("未选择", "Not selected"))
        .accessibilityAddTraits(selected ? [.isButton, .isSelected] : .isButton)
    }
}

/// Tactile recessed segmented tray shared across Onboarding, Settings and Sheets.
struct SetupSegments<V: Hashable>: View {
    let label: String
    let options: [(value: V, title: String)]
    @Binding var selection: V
    var enabled = true

    var body: some View {
        let columns = min(4, max(1, options.count))
        let count = (options.count + columns - 1) / columns
        VStack(spacing: 4) {
            ForEach(0..<count, id: \.self) { row in
                HStack(spacing: 4) {
                    ForEach(0..<columns, id: \.self) { col in
                        let i = row * columns + col
                        if i < options.count { choice(options[i]) }
                        else { Color.clear.frame(maxWidth: .infinity, minHeight: 30) }
                    }
                }
            }
        }
        .padding(3)
        .background(P.tray, in: RoundedRectangle(cornerRadius: Theme.Radius.tray, style: .continuous))
        .animation(Theme.Motion.snappy, value: selection)
        .disabled(!enabled).opacity(enabled ? 1 : 0.48)
    }

    func choice(_ item: (value: V, title: String)) -> some View {
        let on = item.value == selection
        let shape = RoundedRectangle(cornerRadius: Theme.Radius.segment, style: .continuous)
        return Button { selection = item.value } label: {
            Text(item.title)
                .font(.system(size: 12.5, weight: on ? .semibold : .medium))
                .lineLimit(1).minimumScaleFactor(0.86)
                .foregroundStyle(on ? P.ink : P.ink2)
                .padding(.horizontal, 12).frame(maxWidth: .infinity, minHeight: 30)
                .background {
                    if on {
                        shape.fill(P.elevated)
                            .shadow(color: P.shadowPaper, radius: 3, y: 1)
                        shape.stroke(P.hairline, lineWidth: 0.75)
                    }
                }
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .obControl("\(label): \(item.title)", hint: tr("将\(label)设为\(item.title)", "Choose \(item.title) for \(label.lowercased())"),
                   value: on ? tr("已选择","Selected") : tr("未选择","Not selected"))
        .accessibilityAddTraits(on ? [.isButton, .isSelected] : .isButton)
    }
}

struct SetupSwitch: View {
    let title: String
    var detail: String?
    @Binding var isOn: Bool
    var hint: String
    var body: some View {
        Toggle(isOn: $isOn) {
            VStack(alignment: .leading, spacing: 4) {
                Text(title).font(T.headline).foregroundStyle(P.ink)
                if let detail {
                    Text(detail).font(T.callout).lineSpacing(Theme.Leading.callout).foregroundStyle(P.ink2)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .toggleStyle(SeedSwitch())
        .obControl(title, hint: hint, value: isOn ? tr("开","On") : tr("关","Off"))
    }
}

struct SetupStatus: View {
    let on: Bool
    var onText = tr("已开启","On")
    var offText = tr("未开启","Off")
    var accentOff = false
    var body: some View {
        StatusTag(
            text: on ? onText : offText,
            color: on ? P.success : (accentOff ? P.accent : P.ink2),
            symbol: on ? "checkmark" : nil,
            pillFill: on ? P.positive : (accentOff ? P.tint : P.quiet)
        )
    }
}
