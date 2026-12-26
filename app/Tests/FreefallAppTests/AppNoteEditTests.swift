import Testing
import FreefallCore
@testable import FreefallApp

@Test func noteEditFollowsOnlyAConfirmedRemovalFromItsOwnSnapshot() {
    for count in 2...5 {
        for index in 0..<count {
            for removed in 0..<count where removed != index {
                let lines = (0..<count).map { "Note \($0)" }
                let version = AppNotes.lineVersion(lines)
                var edit = AppNoteEdit(app: "Sample", index: index, version: version, draft: "Draft")
                edit.didRemove(app: "Sample", index: removed, lines: lines, success: false)
                edit.didRemove(app: "Other", index: removed, lines: lines, success: true)
                #expect(edit.index == index && edit.version == version)
                edit.didRemove(app: "Sample", index: removed, lines: lines, success: true)
                var remaining = lines
                remaining.remove(at: removed)
                #expect(edit.index == (removed < index ? index - 1 : index))
                #expect(edit.version == AppNotes.lineVersion(remaining))
                #expect(edit.app == "Sample" && edit.draft == "Draft")
                #expect(!edit.conflicts(with: ["Sample": remaining, "Other": []]))
            }
        }
    }
}

@Test func staleNoteEditCannotAttachToAnIdenticalNeighbourOrAnotherApp() {
    let lines = ["Same", "Same", "Last"]
    let version = AppNotes.lineVersion(lines)
    var edit = AppNoteEdit(app: "Sample", index: 1, version: version, draft: "Draft")
    #expect(edit.conflicts(with: ["Sample": ["Same", "Last"]]))
    #expect(edit.conflicts(with: ["Other": lines]))
    edit.didRemove(app: "Sample", index: 0, lines: ["Same", "Last"], success: true)
    edit.didClear(app: "Sample", success: false)
    edit.didClear(app: "Other", success: true)
    #expect(edit.index == 1 && edit.version == version && edit.draft == "Draft")
    edit.didRemove(app: "Sample", index: 0, lines: lines, success: true)
    #expect(edit.index == 0 && !edit.conflicts(with: ["Sample": ["Same", "Last"]]))
    edit.didClear(app: "Sample", success: true)
    #expect(edit.app == nil && edit.index == nil && edit.version == nil && edit.draft.isEmpty)
}

@Test func clearingAnAppUsesTheListShownBeforeConfirmation() {
    var lines = ["草稿 A", "草稿 A", "草稿 B"]
    let previous = AppNotes.lineVersion(lines)
    let pending = AppNoteRemoval(app: "-Sample", lines: lines)
    lines.append("Added elsewhere")
    #expect(pending.app == "-Sample")
    #expect(pending.arguments == AppNotes.module + ["remove", "--if-version", previous, "--", "-Sample"])
    #expect(pending.arguments != AppNoteRemoval(app: "-Sample", lines: lines).arguments)
    var edit = AppNoteEdit(app: pending.app, index: 1, version: previous, draft: "Draft")
    edit.didClear(app: pending.app, success: false)
    #expect(edit.draft == "Draft" && edit.conflicts(with: [pending.app: lines]))
    edit.didClear(app: pending.app, success: true)
    #expect(edit.app == nil && edit.draft.isEmpty)
}
