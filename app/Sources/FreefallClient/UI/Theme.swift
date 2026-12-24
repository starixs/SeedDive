import AppKit
import SwiftUI
import FreefallCore

/// Shared desktop tokens. Solid controls and text stay legible above any desktop.
public enum Theme {
    /// Visual palette variant:
    /// - `brand`: preserves StarDive's warm paper & teal brand palette.
    /// - `paper`: pure-white canvas, cool paper surfaces, and Swiss-blue accent ("极简秩序 × 实物纸感").
    public enum Variant: String, CaseIterable, Sendable {
        case brand
        case paper
    }

    nonisolated(unsafe) public static var variant: Variant = {
        let raw = ProcessInfo.processInfo.environment["STARDIVE_DESIGN_VARIANT"]?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return raw.flatMap(Variant.init(rawValue:)) ?? .paper
    }()

    /// Light/dark colour from two hex values (alpha optional).
    static func dynamic(_ light: UInt32, _ dark: UInt32, la: CGFloat = 1, da: CGFloat = 1) -> Color {
        Color(nsColor: NSColor(name: nil) { app in
            let isDark = app.bestMatch(from: [.darkAqua, .vibrantDark, .accessibilityHighContrastDarkAqua]) != nil
            return isDark ? NSColor(hex: dark, alpha: da) : NSColor(hex: light, alpha: la)
        })
    }

    static func pair(brand: (UInt32, UInt32), paper: (UInt32, UInt32), la: CGFloat = 1, da: CGFloat = 1) -> Color {
        let chosen = variant == .paper ? paper : brand
        return dynamic(chosen.0, chosen.1, la: la, da: da)
    }

    public enum Palette {
        // 10% Single-brightest accent family
        // Successive ink fragments compare their color before joining a stroke.
        private static let teal = dynamic(0x005D78, 0x007590)
        private static let blue = dynamic(0x0066FF, 0x0D62E6)
        public static var brand: Color { variant == .paper ? blue : teal }
        public static var accent: Color { pair(brand: (0x005E78, 0x6AD6F7), paper: (0x0055D4, 0x6BA6FF)) }
        public static var cyan: Color { pair(brand: (0x007D9D, 0x42D4FF), paper: (0x0066FF, 0x4D94FF)) }
        public static var indigo: Color { pair(brand: (0x534B83, 0xB9B5E2), paper: (0x4F46E5, 0xA5B4FC)) }
        public static var sky: Color { pair(brand: (0x006886, 0x76DBF8), paper: (0x0055D4, 0x6BA6FF)) }
        public static var tint: Color { pair(brand: (0xE3F4F8, 0x133843), paper: (0xEBF3FF, 0x152B4D)) }

        // Semantic statuses
        public static var hold: Color { pair(brand: (0x8C5000, 0xFFC56D), paper: (0x8F4F00, 0xFFBF66)) }
        public static var holdDeep: Color { pair(brand: (0x7D4400, 0xF6BC58), paper: (0x7A4200, 0xF5B454)) }
        public static var danger: Color { pair(brand: (0xB62D40, 0xFF8D9C), paper: (0xC22538, 0xFF8594)) }
        public static var success: Color { pair(brand: (0x13694F, 0x7ED4B4), paper: (0x0E6B48, 0x6FD4A8)) }

        // 3-tier Ink hierarchy
        public static var ink: Color { pair(brand: (0x161B1E, 0xF5F7F8), paper: (0x111318, 0xF5F6FA)) }
        public static var ink2: Color { pair(brand: (0x4E575C, 0xBAC2C6), paper: (0x525866, 0xB4BAC6)) }
        public static var ink3: Color { pair(brand: (0x646D72, 0x95A0A5), paper: (0x6B7280, 0x8C93A3)) }
        public static var inkInverse: Color { pair(brand: (0xFFFFFF, 0x161B1E), paper: (0xFFFFFF, 0x111318)) }

        // Borders (Tier 1 subtle hairline, Tier 2 interactive control stroke)
        public static var hairline: Color { pair(brand: (0xE5E3DD, 0x2F353A), paper: (0xE7E9EE, 0x2A2E38)) }
        public static var hairlineStrong: Color { pair(brand: (0xCCCAC3, 0x475056), paper: (0xD2D6DF, 0x3D4352)) }

        // 60% Canvas / 30% Tactile Paper Surface / Elevated Control / Recessed Tray
        public static var surface: Color { pair(brand: (0xFCFBF8, 0x1B2023), paper: (0xFFFFFF, 0x16181D)) }
        public static var surfaceSunken: Color { pair(brand: (0xF3F2EE, 0x14181B), paper: (0xF5F6F8, 0x1E2128)) }
        public static var elevated: Color { pair(brand: (0xFFFFFF, 0x262D31), paper: (0xFFFFFF, 0x2B303B)) }
        public static var tray: Color { pair(brand: (0xE6E4DD, 0x101316), paper: (0xE8EBF1, 0x12141A)) }
        public static var materialTint: Color { surface }
        public static let midnight = Color(nsColor: NSColor(hex: 0x11171B))
        public static var shadow: Color { pair(brand: (0x161B1E, 0x000000), paper: (0x111318, 0x000000), la: 0.08, da: 0.28) }
        public static var shadowPaper: Color { pair(brand: (0x161B1E, 0x000000), paper: (0x111318, 0x000000), la: 0.06, da: 0.24) }
        public static var shadowFloat: Color { pair(brand: (0x161B1E, 0x000000), paper: (0x111318, 0x000000), la: 0.12, da: 0.36) }
        public static var quiet: Color { pair(brand: (0xEAE9E4, 0x262C30), paper: (0xECEEF2, 0x252932)) }
        public static var positive: Color { pair(brand: (0xE6F4ED, 0x19342B), paper: (0xE8F6EF, 0x153127)) }
        public static var warning: Color { pair(brand: (0xFDF3E1, 0x352B1E), paper: (0xFEF4E3, 0x342A1B)) }
        public static var negative: Color { pair(brand: (0xFDECEF, 0x3D1F28), paper: (0xFDECEE, 0x3B1E26)) }
        public static var primaryFill: LinearGradient { LinearGradient(colors: [brand], startPoint: .leading, endPoint: .trailing) }
    }

    public enum Gradient {
        public static func colors(for s: BuddyState) -> [Color] {
            switch s {
            case .waiting, .paused: return [Color(nsColor: NSColor(hex: 0xE89719)), Color(nsColor: NSColor(hex: 0xAA5700))]
            case .error: return [Color(nsColor: NSColor(hex: 0xFB6373)), Color(nsColor: NSColor(hex: 0xB71D3B))]
            case .done, .listening: return [Color(nsColor: NSColor(hex: 0x13BEB2)), Color(nsColor: NSColor(hex: 0x00746D))]
            default: return [Palette.cyan, Palette.brand, Palette.indigo]
            }
        }
        public static func body(for s: BuddyState) -> LinearGradient {
            LinearGradient(colors: colors(for: s), startPoint: .topLeading, endPoint: .bottomTrailing)
        }
        public static var backdrop: LinearGradient { LinearGradient(colors: [Palette.surfaceSunken], startPoint: .topLeading, endPoint: .bottomTrailing) }
    }

    /// 5-tier desktop typography ramp calibrated for CJK + Latin readability.
    public enum Typography {
        public static let display = Font.system(size: 24, weight: .semibold)
        public static let pageTitle = Font.system(size: 20, weight: .semibold)
        public static let title = Font.system(size: 16, weight: .semibold)
        public static let section = Font.system(size: 13.5, weight: .semibold)
        public static let headline = Font.system(size: 13.5, weight: .semibold)
        public static let body = Font.system(size: 13.5, weight: .regular)
        public static let bubble = Font.system(size: 13.5, weight: .medium)
        public static let label = Font.system(size: 12, weight: .semibold)
        public static let callout = Font.system(size: 12.5, weight: .regular)
        public static let caption = Font.system(size: 11.5, weight: .medium)
        public static let mono = Font.system(size: 11.5, design: .monospaced)
        public static let monoStrong = Font.system(size: 11.5, weight: .semibold, design: .monospaced)
    }

    /// Explicit CJK-friendly line spacing tokens (prevents dense line stacking).
    public enum Leading {
        public static let body: CGFloat = 6
        public static let callout: CGFloat = 4.5
        public static let compact: CGFloat = 3
    }

    public enum Radius {
        public static let bubble: CGFloat = 14, popover: CGFloat = 16, window: CGFloat = 16, card: CGFloat = 12
        public static let tray: CGFloat = 10, control: CGFloat = 8
        public static let field: CGFloat = 8, button: CGFloat = 8, segment: CGFloat = 7.5, keycap: CGFloat = 6
    }

    /// Strict 4pt spatial scale.
    public enum Space {
        public static let s4: CGFloat = 4, s6: CGFloat = 6, s8: CGFloat = 8, s12: CGFloat = 12
        public static let s16: CGFloat = 16, s20: CGFloat = 20, s24: CGFloat = 24, s32: CGFloat = 32
        public static let s40: CGFloat = 40, s48: CGFloat = 48
        public static let popoverPadding: CGFloat = 16
    }

    public enum Motion {
        public static var reduce: Bool { NSWorkspace.shared.accessibilityDisplayShouldReduceMotion }
        static func spring(_ r: Double, _ d: Double) -> Animation {
            reduce ? .linear(duration: 0) : .spring(response: r, dampingFraction: d)
        }
        public static var snappy: Animation { spring(0.22, 0.94) }
        public static var buddy: Animation { spring(0.30, 0.90) }
        public static var soft: Animation { spring(0.38, 0.94) }
        public static var pop: Animation { spring(0.26, 0.82) }
    }

    public enum Duration {
        public static let micro = 0.10, fast = 0.16, base = 0.22, slow = 0.34
    }

    public enum Buddy {
        public static let size: CGFloat = 28
        public static let tip = CGPoint(x: 3, y: 3)
        public static let tipToCenter = CGSize(width: 13, height: 13)
        public static let restOffset = CGSize(width: 24, height: 20)
        public static let breathPeriod: Double = 3.6
        public static let pillGap: CGFloat = 22
    }

    public enum Accessibility {
        public static var increaseContrast: Bool { NSWorkspace.shared.accessibilityDisplayShouldIncreaseContrast }
        public static var reduceTransparency: Bool { NSWorkspace.shared.accessibilityDisplayShouldReduceTransparency }
    }
}

/// Protocol states used by the pointer. One mapping from protocol labels, in one place.
public enum BuddyState: String, CaseIterable, Sendable {
    case idle, listening, thinking, working, waiting, paused, error, done

    public init(label: String) {
        switch label {
        case "Listening": self = .listening
        case "Thinking": self = .thinking
        case "Working": self = .working
        case "Paused": self = .paused
        case "Waiting for you": self = .waiting
        default: self = .idle
        }
    }

    public var word: String {
        switch self {
        case .idle: return ""
        case .listening: return "Listening"
        case .thinking: return "Thinking"
        case .working: return "Working"
        case .waiting: return "Waiting for you"
        case .paused: return "Paused"
        case .error: return "Error"
        case .done: return "Done"
        }
    }

    public var localizedWord: String {
        switch self {
        case .idle: return tr("已就绪", "Ready")
        case .listening: return tr("正在听", word)
        case .thinking: return tr("理解中", word)
        case .working: return tr("执行中", word)
        case .waiting: return tr("等待确认", word)
        case .paused: return tr("已暂停", word)
        case .error: return tr("遇到问题", word)
        case .done: return tr("已完成", word)
        }
    }

    public var symbol: String {
        switch self {
        case .idle: return "circle"
        case .listening: return "waveform"
        case .thinking: return "ellipsis"
        case .working: return "cursorarrow.click.2"
        case .waiting: return "hand.raised"
        case .paused: return "pause.fill"
        case .error: return "exclamationmark"
        case .done: return "checkmark"
        }
    }

    public var dot: Color {
        switch self {
        case .waiting, .paused: return Theme.Palette.hold
        case .error: return Theme.Palette.danger
        case .done, .listening: return Theme.Palette.success
        default: return Theme.Palette.accent
        }
    }
}

extension NSColor {
    convenience init(hex: UInt32, alpha: CGFloat = 1) {
        self.init(srgbRed: CGFloat((hex >> 16) & 0xFF) / 255, green: CGFloat((hex >> 8) & 0xFF) / 255,
                  blue: CGFloat(hex & 0xFF) / 255, alpha: alpha)
    }
}

/// Opaque panels keep text readable over arbitrary window content.
public struct LayeredPanel<S: Shape>: ViewModifier {
    let shape: S
    public func body(content: Content) -> some View {
        content.background(Theme.Palette.surface, in: shape)
            .overlay(shape.stroke(Theme.Accessibility.increaseContrast ? Theme.Palette.ink.opacity(0.35) : Theme.Palette.hairline,
                                  lineWidth: Theme.Accessibility.increaseContrast ? 1 : 0.5))
            .shadow(color: Theme.Palette.shadow, radius: 8, y: 3)
    }
}

extension View {
    public func layeredPanel<S: Shape>(_ shape: S, material _: Material = .ultraThinMaterial) -> some View {
        modifier(LayeredPanel(shape: shape))
    }
}
