import Foundation

/// A global keyboard shortcut: one key plus modifiers. Pure, so the rules
/// (defaults, display, conflicts) are tested without registering anything.
public struct Shortcut: Codable, Equatable, Hashable, Sendable {
    public enum Modifier: String, Codable, CaseIterable, Comparable, Sendable {
        case control, option, shift, leftShift, cmd
        public var symbol: String {
            switch self {
            case .control: return "⌃"
            case .option: return "⌥"
            case .shift: return "⇧"
            case .leftShift: return tr("左⇧", "L⇧")
            case .cmd: return "⌘"
            }
        }
        /// Carbon `RegisterEventHotKey` modifier bits (cmdKey, shiftKey, optionKey, controlKey).
        public var carbon: UInt32 {
            switch self {
            case .cmd: return 0x0100
            case .shift, .leftShift: return 0x0200
            case .option: return 0x0800
            case .control: return 0x1000
            }
        }
        public static func < (a: Modifier, b: Modifier) -> Bool {
            allCases.firstIndex(of: a)! < allCases.firstIndex(of: b)!
        }
    }

    public var keyCode: UInt16
    public var modifiers: Set<Modifier>

    public init(keyCode: UInt16, modifiers: Set<Modifier>) {
        self.keyCode = keyCode
        self.modifiers = modifiers
    }

    /// "ctrl+space" -> Shortcut; nil when a key is unknown or there is no
    /// non-modifier key.
    public init?(_ combo: String) {
        guard let keys = Keys.parseCombo(combo) else { return nil }
        var mods = Set<Modifier>()
        var key: UInt16?
        for k in keys {
            switch k {
            case "control", "rightcontrol": mods.insert(.control)
            case "option", "rightoption": mods.insert(.option)
            case "leftshift": mods.insert(.leftShift)
            case "shift", "rightshift": mods.insert(.shift)
            case "cmd", "rightcmd": mods.insert(.cmd)
            default:
                guard key == nil, let c = Keys.codes[k], !Keys.isModifier(k) else { return nil }
                key = c
            }
        }
        guard let key else { return nil }
        self.init(keyCode: key, modifiers: mods)
    }

    /// Device-independent modifier bits excluding CapsLock (`0x10000`) and Fn (`0x800000`),
    /// so active CapsLock or Fn never breaks shortcut matching or Drive-mode exemption.
    public static let significantModifierMask: UInt64 = 0x0002_0000 | 0x0004_0000 | 0x0008_0000 | 0x0010_0000

    /// Hardware device-side modifier flags in `CGEventFlags.rawValue` /
    /// `NSEvent.ModifierFlags.rawValue` (IOKit `NX_DEVICELSHIFTKEYMASK` / `NX_DEVICERSHIFTKEYMASK`).
    public static let deviceLeftShiftMask: UInt64 = 0x0000_0002
    public static let deviceRightShiftMask: UInt64 = 0x0000_0004

    /// Push to talk, unchanged since 0.1: hold ⌃Space.
    public static let defaultTalk = Shortcut(keyCode: 49, modifiers: [.control])
    /// Open the command box from any app: ⇧⌘Space. Not ⌃⇧Space (the talk
    /// shortcut where macOS holds ⌃Space for input sources), not ⌃⌥ (the
    /// VoiceOver keys), and none of macOS's own Space shortcuts.
    public static let defaultOpen = Shortcut(keyCode: 49, modifiers: [.shift, .cmd])
    /// Wake / mute / unmute voice input without interrupting running tasks: Left Shift + Z.
    public static let defaultVoiceToggle = Shortcut(keyCode: 6, modifiers: [.leftShift])
    /// Stop (and in next phase pause/resume) active task without changing mic state: Left Shift + X.
    public static let defaultTaskToggle = Shortcut(keyCode: 7, modifiers: [.leftShift])

    /// True when the shortcut uses a device-side modifier (such as Left Shift)
    /// and therefore must be intercepted via `CGEventTap` rather than Carbon.
    public var requiresEventTap: Bool { modifiers.contains(.leftShift) }

    public var carbonModifiers: UInt32 { modifiers.reduce(0) { $0 | $1.carbon } }

    /// Device-independent modifier bits matching `CGEventFlags` / `NSEvent.ModifierFlags`.
    public var cgModifierFlags: UInt64 {
        var raw: UInt64 = 0
        if modifiers.contains(.control) { raw |= 0x0004_0000 }
        if modifiers.contains(.option) { raw |= 0x0008_0000 }
        if modifiers.contains(.shift) || modifiers.contains(.leftShift) { raw |= 0x0002_0000 }
        if modifiers.contains(.cmd) { raw |= 0x0010_0000 }
        return raw
    }

    /// From device-independent NSEvent/CGEvent modifier bits.
    public static func modifiers(fromFlags raw: UInt64) -> Set<Modifier> {
        var m = Set<Modifier>()
        if raw & 0x0004_0000 != 0 { m.insert(.control) }
        if raw & 0x0008_0000 != 0 { m.insert(.option) }
        if raw & 0x0002_0000 != 0 { m.insert(.shift) }
        if raw & 0x0010_0000 != 0 { m.insert(.cmd) }
        return m
    }

    /// From raw NSEvent/CGEvent flags (including hardware L/R Shift bits) when
    /// recording a shortcut in Settings: Left Shift alone becomes `.leftShift`;
    /// Right Shift alone stays `.shift` (rejected) and combined modifiers keep `.shift`.
    public static func modifiers(fromEventFlags raw: UInt64) -> Set<Modifier> {
        var m = Set<Modifier>()
        if raw & 0x0004_0000 != 0 { m.insert(.control) }
        if raw & 0x0008_0000 != 0 { m.insert(.option) }
        if raw & 0x0010_0000 != 0 { m.insert(.cmd) }
        if raw & 0x0002_0000 != 0 {
            let leftOnly = (raw & deviceLeftShiftMask) != 0 && (raw & deviceRightShiftMask) == 0
            m.insert(m.isEmpty && leftOnly ? .leftShift : .shift)
        }
        return m
    }

    /// Matches a live CGEvent keyDown against this shortcut, distinguishing
    /// hardware Left Shift from Right Shift and ignoring Caps Lock / Fn.
    public func matchesEventTap(keyCode code: UInt16, rawFlags: UInt64) -> Bool {
        guard code == keyCode else { return false }
        let nonShiftExpected = modifiers.intersection([.control, .option, .cmd])
        let nonShiftActual = Self.modifiers(fromFlags: rawFlags).intersection([.control, .option, .cmd])
        guard nonShiftActual == nonShiftExpected else { return false }
        let shiftDown = (rawFlags & 0x0002_0000) != 0
        if modifiers.contains(.leftShift) {
            return shiftDown
                && (rawFlags & Self.deviceLeftShiftMask) != 0
                && (rawFlags & Self.deviceRightShiftMask) == 0
        }
        if modifiers.contains(.shift) {
            return shiftDown
        }
        return !shiftDown
    }

    /// Whether a `flagsChanged` event is a valid modifier prefix for this
    /// shortcut during foreground (`drive`) takeover grace handling.
    public func matchesModifierPrefix(flags: UInt64, rawFlags: UInt64?) -> Bool {
        let effective = flags & Self.significantModifierMask
        let mask = cgModifierFlags
        guard mask != 0, effective != 0, (effective & ~mask) == 0 else { return false }
        if modifiers.contains(.leftShift), let rawFlags {
            return (rawFlags & Self.deviceLeftShiftMask) != 0
                && (rawFlags & Self.deviceRightShiftMask) == 0
        }
        return true
    }

    /// "⌃Space", "⌥⌘K".
    public var display: String {
        modifiers.sorted().map(\.symbol).joined() + Self.keyName(keyCode)
    }

    /// For VoiceOver: "Control and Space", "Option, Command and K".
    public var words: String {
        let mods = modifiers.sorted().map { m -> String in
            switch m {
            case .control: return "Control"
            case .option: return "Option"
            case .shift: return "Shift"
            case .leftShift: return "Left Shift"
            case .cmd: return "Command"
            }
        }
        let parts = mods + [Self.keyName(keyCode)]
        if parts.count == 1 { return parts[0] }
        return parts.dropLast().joined(separator: ", ") + " and " + parts.last!
    }

    static let named: [UInt16: String] = [
        49: "Space", 36: "Return", 48: "Tab", 51: "Delete", 53: "Esc", 117: "Fwd Delete",
        115: "Home", 119: "End", 116: "Page Up", 121: "Page Down",
        123: "←", 124: "→", 125: "↓", 126: "↑",
        122: "F1", 120: "F2", 99: "F3", 118: "F4", 96: "F5", 97: "F6", 98: "F7", 100: "F8",
        101: "F9", 109: "F10", 103: "F11", 111: "F12", 105: "F13", 107: "F14", 113: "F15",
        106: "F16", 64: "F17", 79: "F18", 80: "F19", 90: "F20",
    ]

    public static func keyName(_ code: UInt16) -> String {
        if let n = named[code] { return n }
        if let k = Keys.codes.first(where: { $0.value == code && $0.key.count == 1 && $0.key != "+" })?.key {
            return k.uppercased()
        }
        return "Key \(code)"
    }

    public static let escapeKeyCode: UInt16 = Keys.escapeKeyCode
    static let functionKeys: Set<UInt16> = [122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111, 105, 107, 113, 106, 64, 79, 80, 90]
    public var isFunctionKey: Bool { Self.functionKeys.contains(keyCode) }
}

/// What macOS itself holds on this Mac. With more than one keyboard input
/// source, macOS switches the source on ⌃Space (and ⌃⌥Space), which is also
/// StarDive's talk shortcut: holding it then changes the keyboard layout
/// instead of talking. Pure: the caller reads the two preference values.
public enum SystemShortcuts {
    /// The talk shortcut on a Mac where macOS holds ⌃Space: hold ⌃⇧Space.
    public static let fallbackTalk = Shortcut(keyCode: 49, modifiers: [.control, .shift])

    /// The enabled input-source shortcuts, from `AppleSymbolicHotKeys` in
    /// `com.apple.symbolichotkeys` (60 = previous source, 61 = next source).
    /// A Mac that never changed them has no entry: the macOS defaults apply.
    public static func inputSourceShortcuts(symbolicHotKeys: [String: Any]?) -> [Shortcut] {
        let defaults: [(id: String, shortcut: Shortcut)] = [
            ("60", Shortcut(keyCode: 49, modifiers: [.control])),
            ("61", Shortcut(keyCode: 49, modifiers: [.control, .option])),
        ]
        var out: [Shortcut] = []
        for d in defaults {
            guard let entry = symbolicHotKeys?[d.id] as? [String: Any] else {
                out.append(d.shortcut)
                continue
            }
            guard (entry["enabled"] as? NSNumber)?.boolValue ?? false else { continue }
            let parameters = ((entry["value"] as? [String: Any])?["parameters"] as? [NSNumber]) ?? []
            guard parameters.count >= 3, let key = UInt16(exactly: parameters[1].intValue) else {
                out.append(d.shortcut)
                continue
            }
            out.append(Shortcut(keyCode: key, modifiers: Shortcut.modifiers(fromFlags: parameters[2].uint64Value)))
        }
        return out
    }

    /// Keyboard layouts and input methods among `AppleEnabledInputSources`
    /// (`com.apple.HIToolbox`); the emoji palette and press-and-hold do not count.
    public static func keyboardSources(_ enabled: [[String: Any]]?) -> Int {
        (enabled ?? []).filter { ($0["InputSourceKind"] as? String) != "Non Keyboard Input Method" }.count
    }

    /// True when macOS acts on `s` itself: it switches the input source.
    public static func holds(_ s: Shortcut, symbolicHotKeys: [String: Any]?, keyboardSources: Int) -> Bool {
        keyboardSources > 1 && inputSourceShortcuts(symbolicHotKeys: symbolicHotKeys).contains(s)
    }

    /// The talk shortcut for a user who never picked one: ⌃Space, or ⌃⇧Space
    /// when macOS holds ⌃Space on this Mac.
    public static func defaultTalk(symbolicHotKeys: [String: Any]?, keyboardSources: Int) -> Shortcut {
        holds(Shortcut.defaultTalk, symbolicHotKeys: symbolicHotKeys, keyboardSources: keyboardSources)
            ? fallbackTalk : Shortcut.defaultTalk
    }

    /// Shown in the popover on the launch where a saved ⌃Space was changed.
    public static func movedNote(from old: Shortcut = Shortcut.defaultTalk, to new: Shortcut = fallbackTalk) -> String {
        tr("说话快捷键已改为 \(new.display)（系统用 \(old.display) 切换输入法），可在「设置 → 快捷键」修改。",
           "Your talk shortcut is now \(new.display). macOS uses \(old.display) to switch the keyboard input source on this Mac. Change it in Settings > Shortcuts.")
    }

    /// Shown in Settings > Shortcuts and the popover when the chosen shortcut is one macOS holds.
    public static func note(_ s: Shortcut) -> String {
        tr("\(s.display) 同时会切换输入法，建议改用其他组合键（如 \(fallbackTalk.display)）。",
           "\(s.display) also switches the keyboard input source on this Mac. Pick another shortcut, for example \(fallbackTalk.display).")
    }
}

/// "Is a key saved" answers, remembered for a few seconds. The popover asks
/// for every provider on each redraw while its model card shows, and each
/// answer is a Keychain query. `clear()` after a key is saved or removed.
public final class KeyPresence {
    private var seen: [String: (saved: Bool, at: Date)] = [:]
    private let lookup: (String) -> Bool
    private let now: () -> Date
    public let ttl: TimeInterval

    public init(ttl: TimeInterval = 5, now: @escaping () -> Date = Date.init, lookup: @escaping (String) -> Bool) {
        self.ttl = ttl
        self.now = now
        self.lookup = lookup
    }

    public func has(_ account: String) -> Bool {
        let t = now()
        // Compare with `<` only: on the macOS 27.3 SDK `Date >=` is back-deployed and
        // weakly imported, and macOS 27.2 does not export it (#1167).
        if let hit = seen[account], t.timeIntervalSince(hit.at) < ttl, !(t < hit.at) { return hit.saved }
        let saved = lookup(account)
        seen[account] = (saved, t)
        return saved
    }

    public func clear() { seen.removeAll() }
}

/// Which talk and stop shortcuts are safe to use. A `blocking` conflict is
/// refused in Settings; a warning is shown but the shortcut is kept.
public enum ShortcutRules {
    public struct Conflict: Equatable, Sendable {
        public var message: String
        public var blocking: Bool
    }

    struct Known {
        var combo: String
        var name: String
        var blocking = true
    }

    /// Common macOS system and app shortcuts (US layout key codes).
    static let known: [Known] = [
        Known(combo: "cmd+space", name: "Spotlight"),
        Known(combo: "option+cmd+space", name: "Finder search"),
        Known(combo: "control+cmd+space", name: "Emoji & Symbols"),
        Known(combo: "cmd+tab", name: "the app switcher"),
        Known(combo: "shift+cmd+tab", name: "the app switcher"),
        Known(combo: "cmd+`", name: "switching windows"),
        Known(combo: "cmd+q", name: "Quit"),
        Known(combo: "shift+cmd+q", name: "Log Out"),
        Known(combo: "control+cmd+q", name: "Lock Screen"),
        Known(combo: "option+cmd+escape", name: "Force Quit"),
        Known(combo: "cmd+w", name: "Close Window"),
        Known(combo: "cmd+h", name: "Hide"),
        Known(combo: "option+cmd+h", name: "Hide Others"),
        Known(combo: "cmd+m", name: "Minimize"),
        Known(combo: "cmd+,", name: "Settings in every app"),
        Known(combo: "control+cmd+f", name: "Full Screen"),
        Known(combo: "cmd+c", name: "Copy"),
        Known(combo: "cmd+v", name: "Paste"),
        Known(combo: "cmd+x", name: "Cut"),
        Known(combo: "cmd+z", name: "Undo"),
        Known(combo: "shift+cmd+z", name: "Redo"),
        Known(combo: "cmd+a", name: "Select All"),
        Known(combo: "cmd+s", name: "Save"),
        Known(combo: "cmd+p", name: "Print"),
        Known(combo: "cmd+n", name: "New"),
        Known(combo: "cmd+o", name: "Open"),
        Known(combo: "cmd+f", name: "Find"),
        Known(combo: "cmd+t", name: "New Tab"),
        Known(combo: "shift+cmd+3", name: "Screenshot"),
        Known(combo: "shift+cmd+4", name: "Screenshot"),
        Known(combo: "shift+cmd+5", name: "Screenshot"),
        Known(combo: "shift+cmd+/", name: "Help"),
        Known(combo: "control+up", name: "Mission Control"),
        Known(combo: "control+down", name: "App Exposé"),
        Known(combo: "control+left", name: "switching Spaces"),
        Known(combo: "control+right", name: "switching Spaces"),
        Known(combo: "control+space", name: "Select the previous input source (only with more than one keyboard input source)", blocking: false),
        Known(combo: "control+option+space", name: "Select the next input source (only with more than one keyboard input source)", blocking: false),
    ]

    static let table: [Shortcut: Known] = {
        var t: [Shortcut: Known] = [:]
        for k in known { if let s = Shortcut(k.combo) { t[s] = k } }
        return t
    }()

    /// Nil when `s` is fine. `other` is the other StarDive shortcut (talk vs stop).
    /// `allowLeftShiftOnly` is true ONLY for shortcuts intercepted via `GlobalShortcutTap`
    /// (`voiceToggle` / `taskToggle`); Carbon-registered shortcuts must reject bare Left Shift
    /// because Carbon cannot distinguish Left vs Right Shift.
    public static func conflict(_ s: Shortcut, other: Shortcut? = nil, allowLeftShiftOnly: Bool = false) -> Conflict? {
        if s.keyCode == Shortcut.escapeKeyCode {
            return Conflict(message: tr("Esc 固定用于急停（连按两次停止任务）。", "Esc is kept for stopping: Esc twice always stops everything."), blocking: true)
        }
        if let other, other == s {
            return Conflict(message: tr("说话和停止不能使用同一个快捷键。", "Talk and stop need different shortcuts."), blocking: true)
        }
        let weakModifiers: Set<Shortcut.Modifier> = allowLeftShiftOnly ? [.shift] : [.shift, .leftShift]
        let strong = s.modifiers.subtracting(weakModifiers)
        if strong.isEmpty && !s.isFunctionKey {
            return Conflict(
                message: allowLeftShiftOnly
                    ? tr("请加上 ⌃、⌥、⌘ 或使用左 Shift，避免正常打字时误触。", "Add ⌃, ⌥, ⌘ or use Left Shift so normal typing never triggers it.")
                    : tr("请加上 ⌃、⌥ 或 ⌘，避免正常打字时误触。", "Add ⌃, ⌥ or ⌘ so normal typing never triggers it."),
                blocking: true
            )
        }
        if let k = table[s] {
            return Conflict(message: tr("\(s.display) 已被系统占用，请更换组合键。", "\(s.display) is used by macOS for \(k.name)."), blocking: k.blocking)
        }
        return nil
    }

    /// True when Settings may save `s`.
    public static func allowed(_ s: Shortcut, other: Shortcut? = nil, allowLeftShiftOnly: Bool = false) -> Bool {
        !(conflict(s, other: other, allowLeftShiftOnly: allowLeftShiftOnly)?.blocking ?? false)
    }

    /// The same rules against every other StarDive shortcut (talk, stop, open).
    public static func conflict(_ s: Shortcut, others: [Shortcut], allowLeftShiftOnly: Bool = false) -> Conflict? {
        if s.keyCode != Shortcut.escapeKeyCode, others.contains(s) {
            return Conflict(message: tr("\(s.display) 已被 StarDive 其他快捷键占用，请更换。", "\(s.display) is already a StarDive shortcut. Each one needs its own keys."), blocking: true)
        }
        return conflict(s, other: nil, allowLeftShiftOnly: allowLeftShiftOnly)
    }

    public static func allowed(_ s: Shortcut, others: [Shortcut], allowLeftShiftOnly: Bool = false) -> Bool {
        !(conflict(s, others: others, allowLeftShiftOnly: allowLeftShiftOnly)?.blocking ?? false)
    }
}
