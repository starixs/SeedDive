import FreefallClient
import Security
import Testing

@Test func qwenFirstInstallAcceptsOnlyStdinAndNeverReplaces() {
    var reads = 0
    var writes: [String] = []
    func attempt(_ args: [String], tty: Bool = false, saved: Bool = false, input: String? = " test-value ") -> Bool {
        BailianKeyImport.run(arguments: args, interactive: tty, read: { reads += 1; return input },
                             exists: { saved }, insert: { writes.append($0); return true })
    }
    let flag = BailianKeyImport.flag
    #expect(!attempt([flag], tty: true))
    #expect(!attempt([flag, "argument"]))
    #expect(!attempt([flag + "=argument"]))
    #expect(!attempt([flag], saved: true))
    #expect(reads == 0 && writes.isEmpty)
    #expect(!attempt([flag], input: nil))
    #expect(!attempt([flag], input: " "))
    #expect(!attempt([flag], input: "two words"))
    #expect(writes.isEmpty)
    #expect(attempt([flag]))
    #expect(writes == ["test-value"])
}

@Test func failedKeyReplacementKeepsTheDraftForRetry() {
    var draft = KeychainDraft()
    draft.beginReplacement()
    draft.value = " example-value "
    #expect(draft.replacing)
    #expect(!draft.save { _ in false })
    #expect(draft.replacing)
    #expect(draft.saveFailed)
    #expect(draft.value == " example-value ")

    var written = ""
    #expect(draft.save { key in
        written = key
        return true
    })
    #expect(written == "example-value")
    #expect(!draft.replacing)
    #expect(!draft.saveFailed)
    #expect(draft.value.isEmpty)
}

@Test func whitespaceIsNotSentToKeychain() {
    var draft = KeychainDraft()
    draft.value = " \n"
    #expect(!draft.canSave)
    #expect(!draft.save { _ in
        Issue.record("Whitespace-only input reached the save operation")
        return true
    })
}

@Test func keychainReplaceDeletesAndReinsertsOnlyWhenDeleteAllowsIt() {
    var inserts = 0
    func insertSuccess() -> OSStatus { inserts += 1; return errSecSuccess }

    #expect(!KeychainWrite.replace(delete: { errSecAuthFailed }, insert: insertSuccess))
    #expect(inserts == 0)

    #expect(KeychainWrite.replace(delete: { errSecItemNotFound }, insert: insertSuccess))
    #expect(inserts == 1)

    #expect(KeychainWrite.replace(delete: { errSecSuccess }, insert: insertSuccess))
    #expect(inserts == 2)

    #expect(!KeychainWrite.replace(delete: { errSecSuccess }, insert: { errSecDuplicateItem }))
}
