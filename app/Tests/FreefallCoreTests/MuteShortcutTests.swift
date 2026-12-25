import Foundation
import Testing
@testable import FreefallCore

struct MuteShortcutTests {
    @Test func defaultVoiceAndTaskShortcutsAreLeftShiftZAndX() {
        #expect(Shortcut.defaultVoiceToggle == Shortcut(keyCode: 6, modifiers: [.leftShift]))
        #expect(Shortcut.defaultTaskToggle == Shortcut(keyCode: 7, modifiers: [.leftShift]))
        #expect(Shortcut.defaultVoiceToggle.requiresEventTap)
        #expect(Shortcut.defaultTaskToggle.requiresEventTap)
        #expect(!Shortcut.defaultOpen.requiresEventTap)
        #expect(ShortcutRules.allowed(.defaultVoiceToggle, others: [.defaultTaskToggle, .defaultOpen, .defaultTalk]))
        #expect(ShortcutRules.allowed(.defaultTaskToggle, others: [.defaultVoiceToggle, .defaultOpen, .defaultTalk]))
        // Generic (non-sided) Shift + Z and Left Shift + Esc remain blocked.
        #expect(!ShortcutRules.allowed(Shortcut(keyCode: 6, modifiers: [.shift])))
        #expect(!ShortcutRules.allowed(Shortcut(keyCode: Shortcut.escapeKeyCode, modifiers: [.leftShift])))
    }

    @Test func leftShiftEventTapMatchingIgnoresRightShiftAndCapsLock() {
        let shiftBit: UInt64 = 0x0002_0000
        let capsBit: UInt64 = 0x0001_0000
        let cmdBit: UInt64 = 0x0010_0000
        let leftShiftFlags = shiftBit | Shortcut.deviceLeftShiftMask
        let rightShiftFlags = shiftBit | Shortcut.deviceRightShiftMask

        // Left Shift + Z / X match (even with Caps Lock on).
        #expect(Shortcut.defaultVoiceToggle.matchesEventTap(keyCode: 6, rawFlags: leftShiftFlags))
        #expect(Shortcut.defaultVoiceToggle.matchesEventTap(keyCode: 6, rawFlags: leftShiftFlags | capsBit))
        #expect(Shortcut.defaultTaskToggle.matchesEventTap(keyCode: 7, rawFlags: leftShiftFlags))

        // Right Shift + Z / X must NOT match so users can still type uppercase Z / X.
        #expect(!Shortcut.defaultVoiceToggle.matchesEventTap(keyCode: 6, rawFlags: rightShiftFlags))
        #expect(!Shortcut.defaultTaskToggle.matchesEventTap(keyCode: 7, rawFlags: rightShiftFlags))

        // Extra modifiers (e.g. Left Shift + Cmd + Z) must NOT match Left Shift + Z.
        #expect(!Shortcut.defaultVoiceToggle.matchesEventTap(keyCode: 6, rawFlags: leftShiftFlags | cmdBit))

        // Recorder modifier extraction: Left Shift alone -> .leftShift; Right Shift alone -> .shift;
        // Left Shift + Cmd -> [.shift, .cmd] (standard Carbon shortcut).
        #expect(Shortcut.modifiers(fromEventFlags: leftShiftFlags) == [.leftShift])
        #expect(Shortcut.modifiers(fromEventFlags: rightShiftFlags) == [.shift])
        #expect(Shortcut.modifiers(fromEventFlags: leftShiftFlags | cmdBit) == [.shift, .cmd])
    }

    @Test func companionSettingsBackfillsLeftShiftDefaultsAndPreservesExplicitNil() throws {
        // Legacy saved settings JSON (including old `mute` field) gets Left Shift + Z and Left Shift + X.
        let legacyJSON = #"{"talk":{"keyCode":49,"modifiers":["control"]},"open":{"keyCode":49,"modifiers":["shift","cmd"]},"mute":{"keyCode":46,"modifiers":["shift","cmd"]},"memoryEnabled":true}"#
        let loaded = try JSONDecoder().decode(CompanionSettings.self, from: Data(legacyJSON.utf8))
        #expect(loaded.voiceToggle == Shortcut.defaultVoiceToggle)
        #expect(loaded.taskToggle == Shortcut.defaultTaskToggle)

        // Turning either shortcut off explicitly persists as nil.
        var turnedOff = CompanionSettings()
        turnedOff.voiceToggle = nil
        turnedOff.taskToggle = nil
        let encoded = try JSONEncoder().encode(turnedOff)
        let decoded = try JSONDecoder().decode(CompanionSettings.self, from: encoded)
        #expect(decoded.voiceToggle == nil)
        #expect(decoded.taskToggle == nil)
    }
}
