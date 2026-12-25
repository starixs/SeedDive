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
        #expect(ShortcutRules.allowed(.defaultVoiceToggle, others: [.defaultTaskToggle, .defaultOpen, .defaultTalk], allowLeftShiftOnly: true))
        #expect(ShortcutRules.allowed(.defaultTaskToggle, others: [.defaultVoiceToggle, .defaultOpen, .defaultTalk], allowLeftShiftOnly: true))
        // Carbon-only shortcuts (default allowLeftShiftOnly: false) MUST reject bare Left Shift
        // so Push-to-Talk mode cannot hijack both Shift keys via Carbon.
        #expect(!ShortcutRules.allowed(.defaultVoiceToggle))
        #expect(!ShortcutRules.allowed(.defaultTaskToggle))
        // Generic (non-sided) Shift + Z and Left Shift + Esc remain blocked even when allowLeftShiftOnly is true.
        #expect(!ShortcutRules.allowed(Shortcut(keyCode: 6, modifiers: [.shift]), allowLeftShiftOnly: true))
        #expect(!ShortcutRules.allowed(Shortcut(keyCode: Shortcut.escapeKeyCode, modifiers: [.leftShift]), allowLeftShiftOnly: true))
    }

    @Test func leftShiftEventTapAndPrefixMatchingIgnoreRightShiftCapsLockAndFn() {
        let shiftBit: UInt64 = 0x0002_0000
        let capsBit: UInt64 = 0x0001_0000
        let fnBit: UInt64 = 0x0080_0000
        let cmdBit: UInt64 = 0x0010_0000
        let leftShiftFlags = shiftBit | Shortcut.deviceLeftShiftMask
        let rightShiftFlags = shiftBit | Shortcut.deviceRightShiftMask

        // Left Shift + Z / X match (even with Caps Lock or Fn on).
        #expect(Shortcut.defaultVoiceToggle.matchesEventTap(keyCode: 6, rawFlags: leftShiftFlags))
        #expect(Shortcut.defaultVoiceToggle.matchesEventTap(keyCode: 6, rawFlags: leftShiftFlags | capsBit | fnBit))
        #expect(Shortcut.defaultTaskToggle.matchesEventTap(keyCode: 7, rawFlags: leftShiftFlags))

        // Prefix matching must also tolerate CapsLock and Fn, while rejecting Right Shift and Cmd.
        #expect(Shortcut.defaultVoiceToggle.matchesModifierPrefix(flags: shiftBit | capsBit | fnBit, rawFlags: leftShiftFlags | capsBit | fnBit))
        #expect(!Shortcut.defaultVoiceToggle.matchesModifierPrefix(flags: shiftBit | capsBit, rawFlags: rightShiftFlags | capsBit))
        #expect(!Shortcut.defaultVoiceToggle.matchesModifierPrefix(flags: shiftBit | cmdBit, rawFlags: leftShiftFlags | cmdBit))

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

    @Test func companionSettingsBackfillsDefaultsPreservesReboundShiftCmdSpaceAndExplicitNil() throws {
        // Legacy saved settings JSON (including old `mute` field) gets Left Shift + Z and Left Shift + X.
        let legacyJSON = #"{"talk":{"keyCode":49,"modifiers":["control"]},"open":{"keyCode":49,"modifiers":["shift","cmd"]},"mute":{"keyCode":46,"modifiers":["shift","cmd"]},"memoryEnabled":true}"#
        let loaded = try JSONDecoder().decode(CompanionSettings.self, from: Data(legacyJSON.utf8))
        #expect(loaded.voiceToggle == Shortcut.defaultVoiceToggle)
        #expect(loaded.taskToggle == Shortcut.defaultTaskToggle)

        // Rebinding voiceToggle to ⇧⌘Space in Unified mode must survive restart
        // even though legacy `open` still holds default ⇧⌘Space.
        var rebound = CompanionSettings()
        rebound.voiceToggle = Shortcut.defaultOpen
        let reboundData = try JSONEncoder().encode(rebound)
        let reboundLoaded = try JSONDecoder().decode(CompanionSettings.self, from: reboundData)
        #expect(reboundLoaded.voiceToggle == Shortcut.defaultOpen)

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
