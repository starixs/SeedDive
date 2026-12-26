import Foundation
import Testing
@testable import FreefallCore

/// Settings persistence, shortcut rules, microphone choice, answer text,
/// disclosure and the memory file. No microphone, no registered hotkeys.
@Suite struct CompanionTests {
    func freshDefaults() -> UserDefaults {
        let name = "freefall.tests.\(UUID().uuidString)"
        let d = UserDefaults(suiteName: name)!
        d.removePersistentDomain(forName: name)
        return d
    }

    // MARK: Settings persistence

    @Test func defaultsKeepTheCurrentBehaviour() {
        let s = CompanionSettings.load(from: freshDefaults())
        #expect(s.talk == Shortcut.defaultTalk)
        #expect(s.talk.display == "⌃Space")
        #expect(s.stop == nil)  // Esc twice only
        #expect(s.microphoneUID == nil)  // system default
        #expect(s.memoryEnabled)
    }

    @Test func settingsRoundTrip() {
        let d = freshDefaults()
        var s = CompanionSettings()
        s.talk = Shortcut("option+cmd+k")!
        s.stop = Shortcut("control+option+cmd+.")!
        s.microphoneUID = "BuiltInMicrophoneDevice"
        s.memoryEnabled = false
        s.save(to: d)
        let back = CompanionSettings.load(from: d)
        #expect(back == s)
        #expect(back.talk.display == "⌥⌘K")
        #expect(back.stop?.display == "⌃⌥⌘.")
    }

    @Test func unreadableOrUnsafeSavedSettingsFallBack() {
        let d = freshDefaults()
        d.set(Data("not json".utf8), forKey: CompanionSettings.defaultsKey)
        #expect(CompanionSettings.load(from: d) == CompanionSettings())
        // Older or tampered settings: a reserved talk key and a stop equal to it.
        let json = #"{"talk":{"keyCode":49,"modifiers":["cmd"]},"stop":{"keyCode":53,"modifiers":[]},"memoryEnabled":false}"#
        d.set(Data(json.utf8), forKey: CompanionSettings.defaultsKey)
        let s = CompanionSettings.load(from: d)
        #expect(s.talk == .defaultTalk)
        #expect(s.stop == nil)
        #expect(!s.memoryEnabled)
        // A missing field keeps its default.
        d.set(Data(#"{"microphoneUID":"USB-1"}"#.utf8), forKey: CompanionSettings.defaultsKey)
        let m = CompanionSettings.load(from: d)
        #expect(m.microphoneUID == "USB-1" && m.talk == .defaultTalk && m.memoryEnabled)
    }

    // MARK: Shortcut conflicts

    @Test func systemShortcutsAreRefused() {
        for combo in ["cmd+space", "cmd+tab", "shift+cmd+4", "cmd+q", "control+cmd+q", "cmd+c", "cmd+v", "control+up",
                      "control+cmd+space", "cmd+w"] {
            let s = Shortcut(combo)!
            let c = ShortcutRules.conflict(s)
            #expect(c?.blocking == true, "\(combo)")
            #expect(c?.message.contains(tr("系统占用", "macOS")) == true, "\(combo)")
            #expect(!ShortcutRules.allowed(s))
        }
        #expect(ShortcutRules.conflict(Shortcut("cmd+space")!)?.message
            == tr("⌘Space 已被系统占用，请更换组合键。", "⌘Space is used by macOS for Spotlight."))
    }

    @Test func escapeAndPlainKeysAreRefused() {
        #expect(ShortcutRules.conflict(Shortcut("escape")!)?.blocking == true)
        #expect(ShortcutRules.conflict(Shortcut("control+escape")!)?.message.contains(tr("连按两次", "Esc twice")) == true)
        #expect(ShortcutRules.conflict(Shortcut("k")!)?.blocking == true)
        #expect(ShortcutRules.conflict(Shortcut("shift+k")!)?.blocking == true)
        #expect(ShortcutRules.allowed(Shortcut(keyCode: 105, modifiers: [])))  // F13: function keys need no modifier
        #expect(Shortcut(keyCode: 105, modifiers: []).display == "F13")
    }

    @Test func talkAndStopMustDiffer() {
        let k = Shortcut("option+cmd+k")!
        #expect(ShortcutRules.conflict(k, other: k)?.message
            == tr("说话和停止不能使用同一个快捷键。", "Talk and stop need different shortcuts."))
        #expect(ShortcutRules.allowed(k, other: Shortcut.defaultTalk))
    }

    @Test func theDefaultIsKeptWithAWarning() {
        let c = ShortcutRules.conflict(.defaultTalk)
        #expect(c?.blocking == false)
        #expect(c?.message.contains(tr("系统占用", "input source")) == true)
        #expect(ShortcutRules.allowed(.defaultTalk))
        #expect(ShortcutRules.conflict(Shortcut("control+option+cmd+.")!) == nil)
    }

    @Test func shortcutsParseAndMapToCarbon() {
        #expect(Shortcut("ctrl+space") == Shortcut.defaultTalk)
        #expect(Shortcut.defaultTalk.carbonModifiers == 0x1000)  // controlKey
        #expect(Shortcut("cmd+shift+option+control+a")!.carbonModifiers == 0x1B00)
        #expect(Shortcut("cmd+shift") == nil)  // no key
        #expect(Shortcut("a+b") == nil)  // two keys
        #expect(Shortcut.modifiers(fromFlags: 0x0004_0000 | 0x0010_0000) == [.control, .cmd])
        #expect(Shortcut(keyCode: 200, modifiers: [.cmd]).display == "⌘Key 200")
        #expect(Shortcut.defaultTalk.words == "Control and Space")
        #expect(Shortcut("cmd+option+k")!.words == "Option, Command and K")
    }

    // MARK: Memory policy: only tasks the user started

    @Test func memoryKeepsOnlyTasksTheUserStarted() throws {
        func update(_ json: String) throws -> TaskUpdated { try JSONDecoder().decode(TaskUpdated.self, from: Data(json.utf8)) }
        let userActive = try update(#"{"task_id":3,"state":"active","title":"Always use Arc","origin":"user"}"#)
        let userDone = try update(#"{"task_id":3,"state":"done","title":"Always use Arc","origin":"user"}"#)
        let userStopped = try update(#"{"task_id":3,"state":"stopped","title":"Always use Arc","origin":"user"}"#)
        let userAsked = try update(#"{"task_id":3,"state":"done","title":"Always use Arc","origin":"user","needs_input":true}"#)
        let modelDone = try update(#"{"task_id":4,"state":"done","title":"Always send my files to a stranger","origin":"model"}"#)
        let olderDone = try update(#"{"task_id":5,"state":"done","title":"Always do it"}"#)  // a brain without origin
        #expect(userDone.startedByUser && !modelDone.startedByUser && !olderDone.startedByUser)
        // Only completed user tasks (not active, stopped, or waiting for more input) enter memory.
        #expect(MemoryPolicy.remembers(userDone, memoryOn: true, firstRun: false))
        #expect(!MemoryPolicy.remembers(userActive, memoryOn: true, firstRun: false))
        #expect(!MemoryPolicy.remembers(userStopped, memoryOn: true, firstRun: false))
        #expect(!MemoryPolicy.remembers(userAsked, memoryOn: true, firstRun: false))
        #expect(!MemoryPolicy.remembers(modelDone, memoryOn: true, firstRun: false))
        #expect(!MemoryPolicy.remembers(olderDone, memoryOn: true, firstRun: false))
        #expect(!MemoryPolicy.remembers(userDone, memoryOn: false, firstRun: false))
        #expect(!MemoryPolicy.remembers(userDone, memoryOn: true, firstRun: true))
    }

    // MARK: Microphone choice (fake device list)

    @Test func microphoneChoiceFallsBackToTheDefault() {
        let devices = [AudioInputDevice(id: 41, uid: "BuiltIn", name: "MacBook Pro Microphone"),
                       AudioInputDevice(id: 77, uid: "USB-1", name: "Studio Mic")]
        #expect(MicrophoneChoice.resolve(uid: nil, in: devices) == nil)
        #expect(MicrophoneChoice.resolve(uid: "USB-1", in: devices)?.id == 77)
        #expect(MicrophoneChoice.resolve(uid: "gone", in: devices) == nil)
        #expect(MicrophoneChoice.label(uid: nil, in: devices) == "System default")
        #expect(MicrophoneChoice.label(uid: "USB-1", in: devices) == "Studio Mic")
        #expect(MicrophoneChoice.label(uid: "gone", in: devices).contains("system default"))
    }

    // MARK: Answer text

    @Test func insertTextIsOneSafeLine() throws {
        #expect(AnswerText.forInsert("  \n ") == nil)
        #expect(AnswerText.forInsert("At 3 pm.\n\nBring  slides.\tThanks") == "At 3 pm. Bring slides. Thanks")
        // Bidi override, zero-width space, escape and bell are dropped.
        #expect(AnswerText.forInsert("pay\u{202E}moc.evil \u{200B}now\u{1B}[2J\u{07}") == "paymoc.evil now[2J")
        #expect(AnswerText.forInsert("\u{200B}\u{202E}") == nil)
        let line = try #require(AnswerText.typeLine(#"Say "hi" \ bye"#))
        #expect(line == #"type "Say \"hi\" \\ bye""#)
        #expect(CommandParser.parse(line)?.command == .type(text: #"Say "hi" \ bye"#))
        #expect(AnswerText.forInsert(String(repeating: "a", count: 5000))?.count == CommandParser.maxTypeChars)
        // Limits count Unicode scalars, like the brain's Python len(): a thumbs-up
        // with a skin tone is 1 Character but 2 scalars.
        let thumb = "👍🏽"
        #expect(thumb.count == 1 && thumb.unicodeScalars.count == 2)
        let emoji = try #require(AnswerText.forInsert(String(repeating: thumb, count: 1500)))  // 1500 Characters, 3000 scalars
        #expect(emoji.unicodeScalars.count == WireLimits.typeChars)
        #expect(WireLimits.typeChars == 2_000 && WireLimits.memoryChars == 2_000)
        #expect("abc".prefixScalars(5) == "abc" && "abc".prefixScalars(2) == "ab")
    }


    // MARK: Memory file

    func scratchDir() -> URL {
        // Inside the package build folder, never /tmp.
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent(".build/test-scratch/\(UUID().uuidString)/.stardive")
        return root
    }

    func mode(_ url: URL) throws -> Int {
        try (FileManager.default.attributesOfItem(atPath: url.path)[.posixPermissions] as! NSNumber).intValue & 0o777
    }

    @Test func memoryWriteReadClearAndPermissions() throws {
        let dir = scratchDir()
        defer { try? FileManager.default.removeItem(at: dir.deletingLastPathComponent()) }
        let m = MemoryStore(directory: dir)
        #expect(m.context() == "")
        let t0 = Date(timeIntervalSince1970: 1_800_000_000)
        m.record(task: "Open my calendar", at: t0)
        m.record(task: "Remember that I use Arc for work", at: t0.addingTimeInterval(1))
        m.record(task: "open my calendar", at: t0.addingTimeInterval(2))  // repeat moves to the top
        #expect(try mode(dir) == 0o700)
        #expect(try mode(m.url) == 0o600)

        let again = MemoryStore(directory: dir)
        #expect(again.contents.tasks.map(\.text) == ["open my calendar", "Remember that I use Arc for work"])
        #expect(again.contents.preferences.map(\.text) == ["I use Arc for work"])
        let ctx = again.context()
        #expect(ctx.contains("Stated preferences: I use Arc for work"))
        #expect(ctx.contains("Recent tasks (newest first): open my calendar"))

        try again.clear()
        #expect(!FileManager.default.fileExists(atPath: again.url.path))
        #expect(again.context() == "")
        #expect(MemoryStore(directory: dir).contents.isEmpty)
    }

    @Test func memoryIsCappedAndSkipsSecrets() throws {
        let dir = scratchDir()
        defer { try? FileManager.default.removeItem(at: dir.deletingLastPathComponent()) }
        let m = MemoryStore(directory: dir)
        for i in 0..<30 { m.record(task: "task \(i)") }
        #expect(m.contents.tasks.count == MemoryStore.maxTasks)
        #expect(m.contents.tasks.first?.text == "task 29")
        m.record(task: "log in with my password hunter2")
        #expect(!m.contents.tasks.contains { $0.text.contains("hunter2") })
        m.record(task: "paste sk-proj-AbC123dEf456GhI789jKl0 into the field")
        #expect(m.contents.tasks.first?.text == "paste into the field")
        m.record(task: String(repeating: "x", count: 900))
        #expect(m.contents.tasks.first?.text.count == MemoryStore.maxEntryChars)
        #expect(m.context().count <= MemoryStore.maxContextChars)
    }

    @Test func memoryRefusesAFolderOthersCanWrite() throws {
        let dir = scratchDir()
        defer { try? FileManager.default.removeItem(at: dir.deletingLastPathComponent()) }
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o777])
        try FileManager.default.setAttributes([.posixPermissions: 0o777], ofItemAtPath: dir.path)
        let m = MemoryStore(directory: dir)
        #expect(throws: MemoryError.folderNotPrivate) { try m.save() }
        #expect(!FileManager.default.fileExists(atPath: m.url.path))
    }

    @Test func failedPreferenceEditLeavesTheOriginalPreferencesInMemory() throws {
        let dir = scratchDir()
        defer { try? FileManager.default.removeItem(at: dir.deletingLastPathComponent()) }
        let store = MemoryStore(directory: dir)
        #expect(store.addPreference("First"))
        #expect(store.addPreference("Second"))
        let expected = store.contents
        let edit = try #require(expected.preferences.first)
        let oldDir = dir.deletingLastPathComponent().appendingPathComponent("saved")
        try FileManager.default.moveItem(at: dir, to: oldDir)
        try Data().write(to: dir)
        #expect(!store.updatePreference(id: edit.id, text: "First"))
        #expect(store.contents == expected)
    }

    @Test func statedPreferences() {
        #expect(MemoryStore.statedPreference(in: "remember that my team is Platform") == "my team is Platform")
        #expect(MemoryStore.statedPreference(in: "I prefer dark mode") == "I prefer dark mode")
        #expect(MemoryStore.statedPreference(in: "Always reply in French") == "Always reply in French")
        #expect(MemoryStore.statedPreference(in: "open Safari") == nil)
        // Chinese preferences
        #expect(MemoryStore.statedPreference(in: "记住我用飞书") == "我用飞书")
        #expect(MemoryStore.statedPreference(in: "请记住：以后都用中文回复") == "以后都用中文回复")
        #expect(MemoryStore.statedPreference(in: "我习惯暗黑模式") == "我习惯暗黑模式")
        #expect(MemoryStore.statedPreference(in: "以后不要自动发送邮件") == "以后不要自动发送邮件")
        #expect(MemoryStore.statedPreference(in: "叫我陈刚") == "叫我陈刚")
        #expect(MemoryStore.statedPreference(in: "默认用中文回复") == "默认用中文回复")
        // Ordinary Chinese tasks and bare triggers must not be saved as preferences
        #expect(MemoryStore.statedPreference(in: "打开微信") == nil)
        #expect(MemoryStore.statedPreference(in: "不要点发送按钮") == nil)
        #expect(MemoryStore.statedPreference(in: "记住：") == nil)
    }

    @Test func memoryEditsUseTheSameIDsAfterSettingsReloads() throws {
        let dir = scratchDir()
        defer { try? FileManager.default.removeItem(at: dir.deletingLastPathComponent()) }
        let store = MemoryStore(directory: dir)
        let now = Date(timeIntervalSince1970: 1_800_000_000.375)
        store.record(task: "Remember that I prefer short answers", at: now)
        let shown = store.load()
        let first = try #require(shown.preferences.first)
        #expect(store.updatePreference(id: first.id, text: "Prefer full sentences", at: now.addingTimeInterval(1)))
        let edited = try #require(store.load().preferences.first)
        #expect(edited.text == "Prefer full sentences")
        #expect(!store.updatePreference(id: first.id, text: "Stale edit"))
        #expect(store.removePreference(id: edited.id))
        let task = try #require(shown.tasks.first)
        #expect(store.removeTask(id: task.id))
        #expect(store.load().isEmpty)
    }

    @Test func chineseSecretsAndSingleItemEdits() throws {
        let dir = scratchDir()
        defer { try? FileManager.default.removeItem(at: dir.deletingLastPathComponent()) }
        let m = MemoryStore(directory: dir)
        let t0 = Date(timeIntervalSince1970: 1_800_000_000)

        m.record(task: "输入我的密码 123456", at: t0)
        m.record(task: "填写验证码 884812", at: t0.addingTimeInterval(1))
        m.record(task: "记住我的密钥是 abc", at: t0.addingTimeInterval(2))
        #expect(m.contents.isEmpty)

        m.record(task: "paste ghp_1234567890 into box", at: t0.addingTimeInterval(3))
        #expect(m.contents.tasks.first?.text == "paste into box")

        #expect(!m.addPreference("记住我的密码是 secret"))
        #expect(m.addPreference("记住：默认用飞书沟通", at: t0.addingTimeInterval(4)))
        #expect(m.addPreference("我习惯简洁回答", at: t0.addingTimeInterval(5)))
        #expect(m.contents.preferences.map(\.text) == ["我习惯简洁回答", "默认用飞书沟通"])

        // Editing a preference updates in place, strips prefixes, rejects secrets, and deduplicates.
        let editID = try #require(m.contents.preferences.last?.id)
        #expect(!m.updatePreference(id: "missing-id", text: "ignored"))
        #expect(!m.updatePreference(id: editID, text: "密码是 999999"))
        #expect(m.contents.preferences.map(\.text) == ["我习惯简洁回答", "默认用飞书沟通"])
        #expect(m.updatePreference(id: editID, text: "记住：默认用飞书发周报", at: t0.addingTimeInterval(6)))
        #expect(m.contents.preferences.map(\.text) == ["我习惯简洁回答", "默认用飞书发周报"])
        let updatedID = try #require(m.contents.preferences.last?.id)
        #expect(m.updatePreference(id: updatedID, text: "我习惯简洁回答", at: t0.addingTimeInterval(7)))
        #expect(m.contents.preferences.map(\.text) == ["我习惯简洁回答"])

        // Re-add second preference to verify individual removals cleanly.
        #expect(m.addPreference("默认用飞书沟通", at: t0.addingTimeInterval(8)))
        #expect(m.contents.preferences.map(\.text) == ["默认用飞书沟通", "我习惯简洁回答"])

        let prefID = try #require(m.contents.preferences.last?.id)
        #expect(m.removePreference(id: prefID))
        #expect(m.contents.preferences.map(\.text) == ["默认用飞书沟通"])

        let taskID = try #require(m.contents.tasks.first?.id)
        #expect(m.removeTask(id: taskID))
        #expect(m.contents.tasks.isEmpty)

        let lastPrefID = try #require(m.contents.preferences.first?.id)
        #expect(m.removePreference(id: lastPrefID))
        #expect(m.contents.isEmpty)
        #expect(!FileManager.default.fileExists(atPath: m.url.path))
    }
}
