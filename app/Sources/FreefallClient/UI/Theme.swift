import AppKit
import SwiftUI
import FreefallCore

/// Shared desktop tokens. Solid controls and text stay legible above any desktop.
public enum Theme {
    /// Light/dark colour from two hex values (alpha optional).
    static func dynamic(_ light: UInt32, _ dark: UInt32, la: CGFloat = 1, da: CGFloat = 1) -> Color {
        Color(nsColor: NSColor(name: nil) { app in
            let isDark = app.bestMatch(from: [.darkAqua, .vibrantDark, .accessibilityHighContrastDarkAqua]) != nil
            return isDark ? NSColor(hex: dark, alpha: da) : NSColor(hex: light, alpha: la)
        })
    }

    public enum Palette {
        public static let brand = dynamic(0x005D78, 0x007994)
        public static let accent = dynamic(0x006781, 0x65D8FF)
        public static let cyan = dynamic(0x007D9D, 0x42D4FF)
        public static let indigo = dynamic(0x534B83, 0xB9B5E2)
        public static let sky = dynamic(0x006886, 0x76DBF8)
        public static let tint = dynamic(0xE1F6FB, 0x123D49)
        public static let hold = dynamic(0x945700, 0xFFC56D)
        public static let holdDeep = dynamic(0x7D4400, 0xF6BC58)
        public static let danger = dynamic(0xB62D40, 0xFF8D9C)
        public static let success = dynamic(0x146A50, 0x88D4B5)
        public static let ink = dynamic(0x171C1F, 0xF6F7F5)
        public static let ink2 = dynamic(0x50595D, 0xC6CCCE)
        public static let ink3 = dynamic(0x62696C, 0xA5AFB2)
        public static let hairline = dynamic(0xE4E3DF, 0x3D3D3C)
        public static let hairlineStrong = dynamic(0xC6C6C3, 0x5C5C5A)
        public static let surface = dynamic(0xFCFBF8, 0x1D2225)
        public static let surfaceSunken = dynamic(0xF2F1ED, 0x15191C)
        public static let materialTint = surface
        public static let midnight = Color(nsColor: NSColor(hex: 0x11171B))
        public static let shadow = dynamic(0x18191B, 0x000000, la: 0.10, da: 0.28)
        public static let quiet = dynamic(0xEFEFEB, 0x303133)
        public static let positive = dynamic(0xE6F3EC, 0x1E3830)
        public static let warning = dynamic(0xFFF5E2, 0x362D23)
        public static let negative = dynamic(0xFFF1F3, 0x422331)
        public static let primaryFill = LinearGradient(colors: [brand], startPoint: .leading, endPoint: .trailing)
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
        public static let backdrop = LinearGradient(colors: [Palette.surfaceSunken], startPoint: .topLeading, endPoint: .bottomTrailing)
    }

    public enum Typography {
        public static let display = Font.system(size: 26, weight: .semibold)
        public static let title = Font.system(size: 15, weight: .semibold)
        public static let headline = Font.system(size: 13, weight: .semibold)
        public static let body = Font.system(size: 13)
        public static let bubble = Font.system(size: 13.5, weight: .medium)
        public static let label = Font.system(size: 12, weight: .semibold)
        public static let callout = Font.system(size: 12)
        public static let caption = Font.system(size: 11, weight: .medium)
        public static let mono = Font.system(size: 11, design: .monospaced)
        public static let monoStrong = Font.system(size: 11, weight: .semibold, design: .monospaced)
    }

    public enum Radius {
        public static let bubble: CGFloat = 13, popover: CGFloat = 14, window: CGFloat = 14, card: CGFloat = 10
        public static let field: CGFloat = 8, button: CGFloat = 8, segment: CGFloat = 6, keycap: CGFloat = 4
    }

    public enum Space {
        public static let s4: CGFloat = 4, s6: CGFloat = 6, s8: CGFloat = 8, s12: CGFloat = 12
        public static let s16: CGFloat = 16, s20: CGFloat = 20, s24: CGFloat = 24, s32: CGFloat = 32
        public static let popoverPadding: CGFloat = 18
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
