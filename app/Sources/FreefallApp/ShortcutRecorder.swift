import AppKit
import FreefallCore
import SwiftUI

/// Shows a shortcut and records a new one: press Change, then the keys.
/// Esc cancels. A shortcut macOS already uses is refused with the reason;
/// a soft conflict (input source switching) is kept with a warning.
struct ShortcutRecorder: View {
    var current: Shortcut?
    /// The other StarDive shortcuts: a new one must differ from each.
    var others: [Shortcut?]
    var clearable: Bool
    /// Only true for shortcuts dispatched via `GlobalShortcutTap` (`voiceToggle` / `taskToggle`).
    var allowLeftShiftOnly = false
    var onSet: (Shortcut?) -> Void

    @ViewState private var recording = false
    @ViewState private var monitor: Any?
    @ViewState private var resignObserver: NSObjectProtocol?
    @ViewState private var suspensionToken: UUID?
    @ViewState private var problem: ShortcutRules.Conflict?

    var body: some View {
        VStack(alignment: .trailing, spacing: 6) {
            HStack(spacing: 8) {
                SeedKeycap(text: recording ? tr("请按键", "Press keys") : current?.display ?? tr("未设置", "None"), lit: recording)
                Button(recording ? tr("取消", "Cancel") : tr("更改", "Change")) { recording ? stop() : start() }
                    .buttonStyle(SeedSecondaryButton())
                    .keyboardShortcut(recording ? .cancelAction : nil)
                if clearable, current != nil, !recording {
                    Button(tr("移除", "Remove")) {
                        problem = nil
                        onSet(nil)
                    }.buttonStyle(SeedActionLink(color: P.danger))
                }
            }
            if let p = problem ?? current.flatMap({ ShortcutRules.conflict($0, others: others.compactMap { $0 }, allowLeftShiftOnly: allowLeftShiftOnly) }) {
                Text(tr(p.blocking ? "组合键有冲突，请更换。" : "此组合键也可能用于切换输入法。", p.message))
                    .help(p.message)
                    .font(T.caption)
                    .foregroundStyle(p.blocking ? P.danger : P.hold)
                    .multilineTextAlignment(.trailing)
                    .frame(maxWidth: 280, alignment: .trailing)
            }
        }
        .onDisappear { stop() }
    }

    func start() {
        stop()
        problem = nil
        recording = true
        suspensionToken = GlobalShortcutTap.beginRecordingSuspension()
        resignObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didResignActiveNotification, object: nil, queue: .main
        ) { _ in
            stop()
        }
        monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { e in
            let raw = UInt64(e.modifierFlags.rawValue)
            let mods = allowLeftShiftOnly ? Shortcut.modifiers(fromEventFlags: raw) : Shortcut.modifiers(fromFlags: raw)
            let s = Shortcut(keyCode: e.keyCode, modifiers: mods)
            if s.keyCode == Shortcut.escapeKeyCode && s.modifiers.isEmpty {
                stop()
                return nil
            }
            let c = ShortcutRules.conflict(s, others: others.compactMap { $0 }, allowLeftShiftOnly: allowLeftShiftOnly)
            problem = c
            if !(c?.blocking ?? false) { onSet(s) }
            stop()
            return nil  // the recorded keys go nowhere else
        }
    }

    func stop() {
        recording = false
        if let token = suspensionToken {
            GlobalShortcutTap.endRecordingSuspension(token)
            suspensionToken = nil
        }
        if let obs = resignObserver {
            NotificationCenter.default.removeObserver(obs)
            resignObserver = nil
        }
        if let m = monitor { NSEvent.removeMonitor(m) }
        monitor = nil
    }
}
