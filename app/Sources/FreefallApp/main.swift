import AppKit
import Carbon
import Combine
import Darwin
import FreefallClient
import FreefallCore
import SwiftUI

// StarDive hosts one on-demand desktop surface and secondary utility windows.
//
//   StarDive.app                      normal launch
//   FreefallApp --shot island|popover|onboarding|settings|privacy|history [--theme light|dark] [--frame-file PATH]
//                                     render one window with sample data for screenshots
//                                     (no brain connection, no microphone, no prompts)
//   StarDive --self-test DIR          onboarding to the Demo model and a dry run with the
//                                     app's own brain, settings isolated (see SelfTest.swift)
//   FreefallApp --render-onboarding DIR
//                                     every onboarding screen to PNG (ImageRenderer, light
//                                     and dark); needs no visible screen

final class AppDelegate: NSObject, NSApplicationDelegate {
    let state = AppState.shared
    var statusItem: NSStatusItem?
    private lazy var island = IslandSession(state: state)
    private lazy var islandPanel = IslandPanel(session: island)
    private lazy var pinnedSurfaces = PinnedSurfaceController(store: state.surfaceStore)
    private var permissionGuide: PermissionGuideController?
    var windows: [String: NSWindow] = [:]
    var hotkey: Hotkey?
    var stopHotkey: Hotkey?
    var openHotkey: Hotkey?
    var voiceHotkey: Hotkey?
    var taskHotkey: Hotkey?
    private let shortcutTap = GlobalShortcutTap()
    private var shortcutActivationObserver: NSObjectProtocol?
    private var indicatorObserver: AnyCancellable?
    private var sleepLockMonitor: SystemSleepLockMonitor?
    /// Built-in updates (design: src/freefall/update.py): nothing is asked until the user clicks
    /// tr("检查更新…", "Check for Updates…") or turns on the daily check.
    var updates: UpdateController?
    let updateItem = NSMenuItem(title: tr("检查更新…", "Check for Updates…"), action: nil, keyEquivalent: "")

    /// The main menu supplies editing shortcuts to focused text fields. The status
    /// item stays available when another app is active.
    func installMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu(title: "StarDive")
        appMenu.addItem(withTitle: tr("唤起 Agent Island", "Show Agent Island"), action: #selector(wakeIsland), keyEquivalent: "").target = self
        appMenu.addItem(withTitle: tr("设置…", "Settings…"), action: #selector(openSettingsWindow), keyEquivalent: ",").target = self
        appMenu.addItem(.separator())
        updateItem.target = updates
        updateItem.action = #selector(UpdateController.menuAction)
        appMenu.addItem(updateItem)
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: tr("退出 StarDive", "Quit StarDive"), action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        main.addItem(appItem)
        let editItem = NSMenuItem()
        let edit = NSMenu(title: tr("编辑", "Edit"))
        edit.addItem(withTitle: tr("撤销", "Undo"), action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: tr("重做", "Redo"), action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: tr("剪切", "Cut"), action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: tr("复制", "Copy"), action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: tr("粘贴", "Paste"), action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: tr("全选", "Select All"), action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit
        main.addItem(editItem)
        NSApp.mainMenu = main
    }

    func applicationDidFinishLaunching(_ n: Notification) {
        if AppInstallLifecycle.prepareLaunch(onMoveFailed: { [weak self] in self?.finishLaunch() }) == .terminateNow { return }
        finishLaunch()
    }

    private func finishLaunch() {
        // Apps a crashed or killed run asked for their accessibility tree go back first.
        try? FileManager.default.createDirectory(at: UpdateController.profile, withIntermediateDirectories: true)
        SecureFieldMask.manualStateFile = UpdateController.profile.appendingPathComponent("manual-accessibility.json")
        SecureFieldMask.restoreAfterCrash()
        let u = UpdateController(state: state)
        u.changed = { [weak self] in self?.refreshUpdateItem() }
        state.openUpdate = { [weak self, weak u] in
            self?.island.send(.dismiss)
            u?.menuAction()
        }
        state.checkForUpdates = { [weak u] in
            u?.menuAction()
        }
        state.rollbackUpdate = { [weak u] in
            u?.rollbackAction()
        }
        updates = u
        state.installingUpdate = { [weak u] in u?.phase == .installing }
        installMenu()
        u.start()
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.image = StatusIcon.image(running: false)
        item.button?.target = self
        item.button?.action = #selector(toggleIsland)
        item.button?.sendAction(on: [.leftMouseUp, .rightMouseUp])
        item.button?.setAccessibilityLabel("StarDive")
        statusItem = item
        recordingObserver = state.$testRun.sink { [weak self] run in
            self?.showRecording(run)
            DispatchQueue.main.async { self?.refreshIndicator() }
        }

        _ = islandPanel
        _ = pinnedSurfaces
        state.overlay.islandMode = true
        state.overlay.model.visible = state.showBuddy
        state.overlay.model.followPointer = state.followCursor
        state.overlay.show()
        indicatorObserver = state.observeMenuBar { [weak self] in
            // Published emits before the properties are set.
            DispatchQueue.main.async { self?.refreshIndicator() }
        }
        sleepLockMonitor = SystemSleepLockMonitor { [weak self] in
            self?.state.handleSystemSleep()
        }
        state.showDisclosure = { [weak self] in
            guard let self, self.windows["onboarding"]?.isVisible != true else { return }
            self.show("disclosure")
        }

        state.releaseCommandFocus = { [weak self] in self?.islandPanel.finishEditing() }
        state.islandWindowNumber = { [weak self] in self?.islandPanel.windowNumber }
        state.dismissIsland = { [weak self] in self?.island.send(.dismiss) }
        state.showSettings = { [weak self] pane in
            self?.state.settingsPane = pane
            self?.show("settings")
        }
        state.showHistory = { [weak self] in self?.show("history") }
        state.showFeedback = { [weak self] context in
            guard let self else { return }
            self.state.feedbackContext = context
            self.windows["feedback"]?.close()
            self.windows["feedback"] = nil
            self.show("feedback")
        }
        let guide = MainActor.assumeIsolated { PermissionGuideController(state: state) }
        permissionGuide = guide
        state.showPermissionGuide = { [weak guide] kind, fromSetup in
            guide?.present(focus: kind, fromSetup: fromSetup)
        }
        state.dismissPermissionGuide = { [weak guide] in guide?.dismiss() }
        state.quitApp = { NSApp.terminate(nil) }
        state.runOnboarding = { [weak self] in self?.rerunOnboarding() }
        state.shortcutsChanged = { [weak self] in self?.registerShortcuts() }
        registerShortcuts()
        shortcutActivationObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didBecomeActiveNotification, object: nil, queue: .main
        ) { [weak self] _ in
            guard let self else { return }
            // Re-arm or re-check the CGEventTap automatically when Accessibility is granted or revoked.
            if self.state.voiceShortcutNote != nil || self.state.taskShortcutNote != nil
                || (self.shortcutTap.hasBindings && !self.shortcutTap.isEnabled) {
                self.registerShortcuts()
            }
        }
        state.recordStatus()  // what `stardive-client doctor` reports for this app, not for a terminal
        // Look for a signed-in Codex CLI up front, so a user on the Demo model
        // or without a key is offered the ChatGPT plan without opening Settings.
        // A provider the user never chose is the first model that works here
        // (ModelChoice.firstWorking); the slow checks finish before connecting.
        if state.usesRaixis || state.usesHostedJev {
            state.refreshRaixisAccount()
        }
        let checkingPermissions = state.resumePermissionRepairs()
        let resumedPermissionFlow = state.consumePermissionFlowResume()
        if let resumed = resumedPermissionFlow {
            state.pickFirstModel { [weak self] in
                guard let self else { return }
                if self.state.edition.supportsChatGPTPlan, self.state.modelOffer != nil, self.state.chatgptSignIn == .unchecked {
                    self.state.checkChatGPTPlan()
                }
                if resumed.surface == .settings && self.state.onboarded {
                    self.state.connect()
                }
            }
            switch resumed.surface {
            case .onboarding:
                showOnboarding(resumePermissions: true)
            case .settings:
                state.showSettings(.privacy)
            }
        } else if !state.onboarded {
            state.pickFirstModel {}
            show("onboarding")
        } else {
            state.pickFirstModel { [weak self] in
                guard let self else { return }
                if self.state.edition.supportsChatGPTPlan, self.state.modelOffer != nil, self.state.chatgptSignIn == .unchecked {
                    self.state.checkChatGPTPlan()
                }
                self.state.connect()
                if checkingPermissions || self.state.needsScreenPermissionHelp {
                    self.state.showSettings(.privacy)
                } else if !self.state.defaults.bool(forKey: "islandIntroduced") {
                    self.showInvitation()
                }
            }
        }
    }

    /// Settings > General > Run onboarding again: a fresh flow from the welcome.
    /// The consent already given stays; the disclosure page asks again only for a new company.
    func rerunOnboarding() {
        windows["settings"]?.close()
        windows["onboarding"]?.close()
        windows["onboarding"] = nil
        show("onboarding")
    }

    /// Reopens onboarding directly on the permissions step after a macOS "Quit & Reopen".
    func showOnboarding(resumePermissions: Bool) {
        windows["onboarding"]?.close()
        windows["onboarding"] = nil
        show("onboarding", resumePermissions: resumePermissions)
    }

    /// Opening StarDive again (Dock, Finder, Spotlight) opens the command box,
    /// so it is reachable even when the menu-bar icon hides behind the notch.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !state.onboarded { show("onboarding") } else { openCommandBox() }
        return false
    }

    private func showInvitation() {
        state.defaults.set(true, forKey: "islandIntroduced")
        island.invite()
    }

    func openCommandBox() {
        guard state.onboarded else { show("onboarding"); return }
        island.send(.invoke)
    }

    /// macOS acts on this shortcut itself: an input-source shortcut
    /// (symbolic hotkeys 60 and 61) with more than one keyboard input source.
    func systemHolds(_ s: Shortcut) -> Bool {
        SystemShortcuts.holds(s, symbolicHotKeys: AppState.symbolicHotKeys, keyboardSources: AppState.keyboardSources)
    }

    /// Register global shortcuts from Settings:
    /// - Unified hands-free mode: Voice toggle (default Left Shift + Z) and
    ///   Task toggle (default Left Shift + X). Esc twice is separate and always on.
    /// - Push-to-talk mode: legacy talk, open, and stop shortcuts plus optional voice/task toggles.
    func registerShortcuts() {
        hotkey = nil
        stopHotkey = nil
        openHotkey = nil
        voiceHotkey = nil
        taskHotkey = nil
        shortcutTap.stop()
        shortcutTap.setBindings([])

        var taken: [String] = []
        var tapBindings: [GlobalShortcutTap.Binding] = []
        let useTalk = state.usesPushToTalkShortcut
        let c = state.companion
        let talk = c.talk
        refreshIndicator()

        if useTalk {
            let h = Hotkey(id: 1, keyCode: UInt32(talk.keyCode), modifiers: talk.carbonModifiers,
                           down: { [weak self] in
                               guard let self else { return }
                               if state.onboarded { island.send(.beginSpeech) }
                               else { show("onboarding") }
                           },
                           up: { [weak self] in self?.island.send(.endSpeech) })
            if h.registered { hotkey = h } else { taken.append(talk.display) }

            if let stop = c.stop {
                let s = Hotkey(id: 2, keyCode: UInt32(stop.keyCode), modifiers: stop.carbonModifiers,
                               down: { [weak self] in self?.island.send(.stop) }, up: {})
                if s.registered { stopHotkey = s } else { taken.append(stop.display) }
            }

            var openProblem = CommandBox.openShortcutProblem(open: c.open, talk: talk, stop: c.stop,
                                                             systemHeld: c.open.map(systemHolds) ?? false)
            if let open = c.open, openProblem == nil {
                let o = Hotkey(id: 3, keyCode: UInt32(open.keyCode), modifiers: open.carbonModifiers,
                               down: { [weak self] in
                                   guard let self else { return }
                                   if state.onboarded { island.send(state.automaticIslandVoice ? .invoke : .edit) }
                                   else { show("onboarding") }
                               }, up: {})
                if o.registered {
                    openHotkey = o
                } else {
                    openProblem = CommandBox.openShortcutProblem(open: open, talk: talk, stop: c.stop,
                                                                 systemHeld: false, registered: false)
                }
            }
            state.openShortcutNote = openProblem
        } else {
            state.openShortcutNote = nil
        }

        let legacyOthers: [Shortcut] = useTalk ? [talk, c.stop, c.open].compactMap { $0 } : []
        var voiceNeedsTap = false
        var voiceProblem: String?
        let voiceAction: () -> Void = { [weak self] in
            guard let self else { return }
            guard self.state.onboarded else { self.show("onboarding"); return }
            self.island.wakeOrToggleVoice()
        }
        if let voice = c.voiceToggle {
            let others = legacyOthers + [c.taskToggle].compactMap { $0 }
            if let conflict = ShortcutRules.conflict(voice, others: others, allowLeftShiftOnly: true), conflict.blocking {
                voiceProblem = conflict.message
            } else if !voice.requiresEventTap && systemHolds(voice) {
                voiceProblem = SystemShortcuts.note(voice)
            } else if voice.requiresEventTap {
                voiceNeedsTap = true
                let hasMods = voice.cgModifierFlags != 0
                tapBindings.append(.init(
                    shortcut: voice,
                    preAction: { [weak self] in self?.state.session?.noteExemptShortcutTriggered(modifiersStillHeld: hasMods) },
                    action: voiceAction
                ))
            } else {
                let hasMods = voice.cgModifierFlags != 0
                let v = Hotkey(id: 4, keyCode: UInt32(voice.keyCode), modifiers: voice.carbonModifiers,
                               down: { [weak self] in
                                   self?.state.session?.noteExemptShortcutTriggered(modifiersStillHeld: hasMods)
                                   voiceAction()
                               }, up: {})
                if v.registered {
                    voiceHotkey = v
                } else {
                    voiceProblem = tr("\(voice.display) 已被其他应用占用，请更换收音快捷键。",
                                      "\(voice.display) is already used by another app. Pick another voice shortcut.")
                }
            }
        }

        var taskNeedsTap = false
        var taskProblem: String?
        let taskAction: () -> Void = { [weak self] in
            guard let self else { return }
            guard self.state.onboarded else { return }
            if self.state.hasActiveTask || self.state.listening {
                self.island.send(.stop)
            }
        }
        if let task = c.taskToggle {
            let others = legacyOthers + [c.voiceToggle].compactMap { $0 }
            if let conflict = ShortcutRules.conflict(task, others: others, allowLeftShiftOnly: true), conflict.blocking {
                taskProblem = conflict.message
            } else if !task.requiresEventTap && systemHolds(task) {
                taskProblem = SystemShortcuts.note(task)
            } else if task.requiresEventTap {
                taskNeedsTap = true
                let hasMods = task.cgModifierFlags != 0
                tapBindings.append(.init(
                    shortcut: task,
                    preAction: { [weak self] in self?.state.session?.noteExemptShortcutTriggered(modifiersStillHeld: hasMods) },
                    action: taskAction
                ))
            } else {
                let hasMods = task.cgModifierFlags != 0
                let t = Hotkey(id: 5, keyCode: UInt32(task.keyCode), modifiers: task.carbonModifiers,
                               down: { [weak self] in
                                   self?.state.session?.noteExemptShortcutTriggered(modifiersStillHeld: hasMods)
                                   taskAction()
                               }, up: {})
                if t.registered {
                    taskHotkey = t
                } else {
                    taskProblem = tr("\(task.display) 已被其他应用占用，请更换任务快捷键。",
                                     "\(task.display) is already used by another app. Pick another task shortcut.")
                }
            }
        }

        if !tapBindings.isEmpty {
            shortcutTap.onLazyModifierDown = { [weak self] in
                self?.state.session?.noteExemptModifierPrefixDown()
            }
            shortcutTap.onSwallowedModifierRelease = { [weak self] in
                self?.state.session?.noteExemptModifierReleased()
            }
            shortcutTap.setBindings(tapBindings)
            if !shortcutTap.start() {
                let permNote = tr("需要开启「辅助功能」权限，左 Shift 全局快捷键才能生效。",
                                  "Grant Accessibility permission to enable Left Shift global shortcuts.")
                if voiceNeedsTap && voiceProblem == nil { voiceProblem = permNote }
                if taskNeedsTap && taskProblem == nil { taskProblem = permNote }
            }
        }

        state.voiceShortcutNote = voiceProblem
        state.taskShortcutNote = taskProblem
        state.session?.exemptShortcuts = state.workingExemptShortcuts
        let held = useTalk && systemHolds(talk)
        state.shortcutNote = !taken.isEmpty
            ? tr("\(taken.joined(separator: "、")) 已被其他应用占用，请更换快捷键。",
                 "\(taken.joined(separator: " and ")) is already used by another app. Pick another shortcut.")
            : (held ? SystemShortcuts.note(talk) : nil)
        refreshIndicator()
    }

    private var recordingObserver: AnyCancellable?
    private var recordingItem: NSStatusItem?
    private var recordingTick: Timer?

    private func showRecording(_ run: LocalTestRun?) {
        recordingTick?.invalidate()
        recordingTick = nil
        if let item = recordingItem { NSStatusBar.system.removeStatusItem(item) }
        recordingItem = nil
        guard let run else { return }
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        recordingItem = item
        guard let button = item.button else { return }
        button.target = self
        button.action = #selector(stopRecording)
        button.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
        button.contentTintColor = .systemRed
        button.image = NSImage(systemSymbolName: "stop.circle.fill", accessibilityDescription: nil)
        button.imagePosition = .imageLeading
        let stop = tr("停止录制", "Stop recording")
        button.setAccessibilityLabel(stop)
        let tick = Timer(timeInterval: 1, repeats: true) { [weak self, weak button, weak run] _ in
            guard let self, let run, let button else { return }
            button.title = " " + run.elapsed() + (self.state.testIssue == nil ? "" : " !")
            button.toolTip = self.state.testIssue.map { $0 + "\n" + stop }
                ?? tr("本机正在录制麦克风和共享画面。点击停止录制和监听。",
                      "Recording the microphone and shared screen locally. Click to stop recording and listening.")
        }
        recordingTick = tick
        RunLoop.main.add(tick, forMode: .common)
        tick.fire()
    }

    @MainActor @objc func stopRecording() { state.stopTestRecording() }

    @MainActor func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if state.testRun != nil {
            let alert = NSAlert()
            alert.messageText = tr("本机仍在录制", "Local recording is still active")
            alert.informativeText = tr("退出会结束录制和监听，并保存已录下的内容。", "Quitting ends recording and listening and saves the recording.")
            alert.addButton(withTitle: tr("继续录制", "Keep recording"))
            alert.addButton(withTitle: tr("停止录制并退出", "Stop recording and quit"))
            guard alert.runModal() == .alertSecondButtonReturn else { return .terminateCancel }
            state.stopTestRecording()
        }
        guard let save = state.testSave else { return .terminateNow }
        Task { @MainActor in
            await save.value
            sender.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }

    func applicationWillTerminate(_ n: Notification) {
        shortcutTap.stop()
        if let obs = shortcutActivationObserver {
            NotificationCenter.default.removeObserver(obs)
            shortcutActivationObserver = nil
        }
        sleepLockMonitor?.stop()
        sleepLockMonitor = nil
        permissionGuide?.dismiss()
        state.session?.close()
        state.cancelChatGPTSignIn?()  // a `codex login` still waiting stops with the app
        state.cancelRaixisSignIn()  // a `stardive login` still waiting stops with the app
        state.cancelRaixisRefresh()  // an in-flight `stardive whoami` stops with the app
        state.cancelFeedbackSubmission()  // an in-flight `stardive feedback` stops with the app
        HistoryStore.shared.flush()
        state.brain.stop()  // only stops a brain this app started
        SecureFieldMask.restoreManualAccessibility()  // Electron apps and browsers go back as they were
    }

    /// A local idle session leaves just the status mark. Keep destination
    /// text exposed during activity and for remote screen connections.
    func refreshIndicator() {
        guard let item = statusItem, let b = item.button else { return }
        let activity = state.menuBarActivity
        b.image = StatusIcon.image(running: activity.isActive)
        let voiceHint: String
        if state.testRun != nil {
            voiceHint = tr("本机录制中。暂停监听不会停止录制。点红色计时器停止录制。", "Recording locally. Pausing listening keeps recording. Click the red timer to stop.")
        } else if state.live {
            voiceHint = state.hostedVoice
                ? ListeningGuidance.menuBarLiveHint
                : tr("实时聆听已开启。连按两次 Esc 暂停并关麦。", "Hands-free listening is on. Press Esc twice to pause and mute.")
        } else if state.listeningPaused && !state.listening {
            voiceHint = ListeningGuidance.menuBarPausedHint
        } else if state.automaticIslandVoice && !state.listening {
            voiceHint = tr("唤起小岛即开始倾听。", "Show the island to start listening.")
        } else if !state.usesPushToTalkShortcut {
            if let key = state.workingPrimaryVoiceShortcut {
                voiceHint = tr("按 \(key.display) 唤醒并开麦。", "Press \(key.display) to wake and open the mic.")
            } else {
                voiceHint = tr("点击菜单栏图标唤起小岛。", "Click the menu bar icon to summon the island.")
            }
        } else {
            voiceHint = tr("按住 \(state.companion.talk.display) 说话。", "Hold \(state.companion.talk.display) to talk.")
        }
        if state.status == .connected {
            let text = state.menuBarText
            let showScope = activity.isActive || BrainLaunch.localEndpoint(state.brainURL) == nil
            item.length = showScope ? NSStatusItem.variableLength : NSStatusItem.squareLength
            b.imagePosition = showScope ? .imageLeading : .imageOnly
            b.title = showScope ? " " + text.title : ""
            let warning = state.menuBarMicWarning.map { "\($0). " } ?? ""
            b.toolTip = tr("\(warning)\(text.detail)。", "\(warning)\(text.detail). ") + voiceHint
            b.setAccessibilityLabel(state.menuBarAccessibilityLabel(sending: text.detail))
        } else {
            item.length = NSStatusItem.squareLength
            b.title = ""
            b.imagePosition = .imageOnly
            b.toolTip = tr("StarDive 暂未发送数据。", "StarDive is idle. ") + voiceHint
            b.setAccessibilityLabel(state.menuBarAccessibilityLabel)
        }
    }

    @objc func toggleIsland() {
        guard let b = statusItem?.button else { return }
        if let e = NSApp.currentEvent, e.type == .rightMouseUp || e.modifierFlags.contains(.control) {
            statusMenu().popUp(positioning: nil, at: NSPoint(x: 0, y: b.bounds.height + 4), in: b)
            return
        }
        if island.phase == .hidden || island.phase == .invitation {
            openCommandBox()
        } else {
            island.send(.dismiss)
        }
    }

    /// Right-click (or Control-click) on the menu-bar icon.
    func statusMenu() -> NSMenu {
        let m = NSMenu()
        m.autoenablesItems = false
        let title = NSMenuItem(title: "StarDive", action: nil, keyEquivalent: "")
        title.image = SeedMark.menuIcon(active: false)
        title.isEnabled = false
        m.addItem(title)
        m.addItem(.separator())
        let history = NSMenuItem(title: tr("任务记录", "History"), action: #selector(openHistoryWindow), keyEquivalent: "")
        history.target = self
        history.image = NSImage(systemSymbolName: "clock.arrow.circlepath", accessibilityDescription: nil)
        m.addItem(history)
        let wake = m.addItem(withTitle: tr("唤起 Agent Island", "Show Agent Island"), action: #selector(wakeIsland), keyEquivalent: "")
        wake.target = self
        wake.image = NSImage(systemSymbolName: "waveform", accessibilityDescription: nil)
        if state.testRun != nil {
            let record = m.addItem(withTitle: tr("停止录制", "Stop recording"), action: #selector(stopRecording), keyEquivalent: "")
            record.target = self
            record.image = NSImage(systemSymbolName: "stop.circle.fill", accessibilityDescription: nil)
        }
        if state.live {
            let pause = m.addItem(withTitle: tr("静音麦克风", "Mute microphone"), action: #selector(stopListening), keyEquivalent: "")
            pause.target = self
            pause.image = NSImage(systemSymbolName: "mic.slash", accessibilityDescription: nil)
        } else if state.listeningPaused && state.usesUnifiedIsland {
            let resume = m.addItem(withTitle: tr("取消静音", "Unmute microphone"), action: #selector(resumeListening), keyEquivalent: "")
            resume.target = self
            resume.image = NSImage(systemSymbolName: "mic.fill", accessibilityDescription: nil)
        }
        if state.hasActiveTask || state.listening {
            let stop = m.addItem(withTitle: tr("停止任务", "Stop Task"), action: #selector(stopIsland), keyEquivalent: "")
            stop.target = self
            stop.image = NSImage(systemSymbolName: "stop.fill", accessibilityDescription: nil)
        }
        if let u = updates {
            let check = NSMenuItem(title: u.menuTitle, action: #selector(UpdateController.menuAction), keyEquivalent: "")
            check.image = NSImage(systemSymbolName: "arrow.down.circle", accessibilityDescription: nil)
            check.target = u
            check.isEnabled = u.menuEnabled
            m.addItem(check)
            if let old = u.installer.rollbackVersion {
                let back = NSMenuItem(title: tr("退回 StarDive \(old)…", "Go back to StarDive \(old)…"), action: #selector(UpdateController.rollbackAction),
                                      keyEquivalent: "")
                back.image = NSImage(systemSymbolName: "arrow.uturn.backward", accessibilityDescription: nil)
                back.target = u
                m.addItem(back)
            }
            m.addItem(.separator())
        }
        #if DEBUG
        let tuner = m.addItem(withTitle: tr("调试岛屿动效…", "Tune Island Motion…"), action: #selector(tuneMotion), keyEquivalent: "")
        tuner.target = self
        #endif
        let feedback = NSMenuItem(title: tr("反馈与报障…", "Send Feedback…"), action: #selector(openFeedbackWindow), keyEquivalent: "")
        feedback.image = NSImage(systemSymbolName: "bubble.left.and.exclamationmark.bubble.right", accessibilityDescription: nil)
        feedback.target = self
        m.addItem(feedback)
        let settings = NSMenuItem(title: tr("设置…", "Settings…"), action: #selector(openSettingsWindow), keyEquivalent: ",")
        settings.image = NSImage(systemSymbolName: "slider.horizontal.3", accessibilityDescription: nil)
        settings.target = self
        m.addItem(settings)
        let exit = m.addItem(withTitle: tr("退出 StarDive", "Quit StarDive"), action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        exit.image = NSImage(systemSymbolName: "power", accessibilityDescription: nil)
        return m
    }

    #if DEBUG
    @MainActor @objc func tuneMotion() { IslandTuner.shared.show() }
    #endif

    @objc func wakeIsland() { openCommandBox() }
    @objc func stopListening() {
        if state.live { island.wakeOrToggleVoice() }
    }
    @objc func resumeListening() {
        if !state.live { island.wakeOrToggleVoice() }
    }
    @objc func stopIsland() { island.send(.stop) }

    @objc func openHistoryWindow() { show("history") }
    @objc func openSettingsWindow() { show("settings") }
    @objc func openFeedbackWindow() { state.showFeedback(UserFeedback.Context(source: .menuBar)) }

    /// The app menu's update item follows the update phase (title, progress, enabled).
    func refreshUpdateItem() {
        guard let u = updates else { return }
        updateItem.title = u.menuTitle
        updateItem.isEnabled = u.menuEnabled
    }

    func show(_ name: String, resumePermissions: Bool = false) {
        state.cancelLiveStart()
        if !state.canStop { island.send(.dismiss) }
        if !resumePermissions, let w = windows[name] {
            w.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            return
        }
        let w = AppWindows.make(name, state: state, resumePermissions: resumePermissions) { [weak self] in
            self?.windows[name]?.close()
            if name == "onboarding" {
                self?.state.connect()
                self?.showInvitation()
            }
        }
        w.isReleasedWhenClosed = false
        w.center()
        windows[name] = w
        if name == "disclosure" {
            NotificationCenter.default.addObserver(
                forName: NSWindow.willCloseNotification, object: w, queue: .main
            ) { [weak self] _ in
                MainActor.assumeIsolated {
                    guard let self, !self.state.disclosureAccepted else { return }
                    self.state.wantsLive = false
                }
            }
        }
        w.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
}

enum AppWindows {
    static func make(_ name: String, state: AppState, resumePermissions: Bool = false, onboardingDone: @escaping () -> Void = {}) -> NSWindow {
        let view: AnyView
        var style: NSWindow.StyleMask = [.titled, .closable, .miniaturizable]
        var title = "StarDive"
        switch name {
        case "onboarding":
            // A first run or post-Quit-&-Reopen return picks up directly at the
            // permissions step; Run onboarding again starts from the agent page.
            let flow: OnboardingFlow
            if resumePermissions {
                flow = .walked(to: .share)
            } else if state.onboarded {
                flow = OnboardingFlow()
            } else {
                flow = OnboardingFlow.resume(saved: state.onboardingResumeStep,
                                             .init(consentCovered: state.disclosureAccepted,
                                                   permissionsGranted: PermissionsModel.allGranted))
            }
            view = AnyView(OnboardingView(state: state, flow: flow, finish: onboardingDone))
            style.insert(.fullSizeContentView)
        case "settings":
            view = AnyView(SettingsView(state: state))
            title = tr("设置", "Settings")
            style.insert(.fullSizeContentView)
        case "history":
            view = AnyView(HistoryView(state: state))
            title = tr("任务记录", "History")
            style.insert(.fullSizeContentView)
        case "feedback":
            view = AnyView(FeedbackView(state: state, context: state.feedbackContext, dismiss: onboardingDone))
            title = UserFeedback.prefersOfficialFlow(edition: state.edition)
                ? tr("提交反馈", "Send feedback")
                : tr("反馈与报障", "Feedback & issues")
            style.insert(.fullSizeContentView)
        case "disclosure":
            view = AnyView(DisclosureView(state: state, done: onboardingDone))
            title = tr("确认共享范围", "What StarDive sends")
        default:
            view = AnyView(AgentIsland(state: state))
        }
        return window(view, title: title, style: style)
    }

    /// Switching a titled window to full-size content after creation used
    /// to leave an extra title-bar strip under the SwiftUI hierarchy.
    static func window<V: View>(_ view: V, title: String = "StarDive",
                                style: NSWindow.StyleMask = [.titled, .fullSizeContentView]) -> NSWindow {
        let host = NSHostingController(rootView: view)
        let fillsTitleBar = style.contains(.fullSizeContentView)
        if fillsTitleBar { host.safeAreaRegions = [] }
        let size = host.view.fittingSize
        if fillsTitleBar { host.sizingOptions = [] }
        let window = NSWindow(contentRect: NSRect(origin: .zero, size: size), styleMask: style, backing: .buffered, defer: false)
        window.title = title
        window.backgroundColor = NSColor(P.surface)
        if fillsTitleBar {
            window.titleVisibility = .hidden
            window.titlebarAppearsTransparent = true
        }
        window.contentViewController = host
        if fillsTitleBar { window.setFrame(NSRect(origin: window.frame.origin, size: size), display: false) }
        return window
    }

    static func replaceStep<V: View>(_ next: V, in window: NSWindow) {
        let host = NSHostingController(rootView: next)
        host.safeAreaRegions = []
        host.sizingOptions = []
        let frame = window.frame
        window.contentViewController = host
        window.setFrame(frame, display: false)
    }
}

/// Template art inherits the menu bar contrast in both appearances.
enum StatusIcon {
    static func image(running: Bool) -> NSImage { SeedMark.menuIcon(active: running) }
}

/// Global hotkey with press and release (push to talk), via Carbon.
final class Hotkey {
    var ref: EventHotKeyRef?
    var handler: EventHandlerRef?
    let id: UInt32
    let down: () -> Void
    let up: () -> Void
    /// False when another app already registered the same shortcut.
    private(set) var registered = false

    init(id: UInt32, keyCode: UInt32, modifiers: UInt32, down: @escaping () -> Void, up: @escaping () -> Void) {
        self.id = id
        self.down = down
        self.up = up
        var types = [EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed)),
                     EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyReleased))]
        let me = Unmanaged.passUnretained(self).toOpaque()
        InstallEventHandler(GetApplicationEventTarget(), { _, event, data in
            guard let data, let event else { return OSStatus(eventNotHandledErr) }
            let hk = Unmanaged<Hotkey>.fromOpaque(data).takeUnretainedValue()
            var hid = EventHotKeyID()
            GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID), nil,
                              MemoryLayout<EventHotKeyID>.size, nil, &hid)
            // Each shortcut has its own handler: pass the others' events on.
            guard hid.id == hk.id else { return OSStatus(eventNotHandledErr) }
            if GetEventKind(event) == UInt32(kEventHotKeyPressed) { hk.down() } else { hk.up() }
            return noErr
        }, 2, &types, me, &handler)
        let status = RegisterEventHotKey(keyCode, modifiers, EventHotKeyID(signature: OSType(0x4646_4C4C), id: id),
                                         GetApplicationEventTarget(), 0, &ref)
        registered = status == noErr
    }

    deinit {
        if let ref { UnregisterEventHotKey(ref) }
        if let handler { RemoveEventHandler(handler) }
    }
}

// MARK: - Entry

// Prevent broken child pipes or sockets from terminating the GUI process with SIGPIPE.
signal(SIGPIPE, SIG_IGN)

let argv = CommandLine.arguments
if argv.dropFirst().contains(where: { $0.hasPrefix(ArkKeyImport.flag) || $0.hasPrefix(BailianKeyImport.flag) }) {
    if RaixisAccount.isRaixisOnly(edition: .current) {
        fputs("StarDive 仅支持锐识账号登录，不再支持导入第三方 API 密钥。请在应用内登录锐识账号或运行 stardive login。\n", stderr)
        exit(2)
    }
    if argv.dropFirst().contains(where: { $0.hasPrefix(ArkKeyImport.flag) }) {
        let saved = ArkKeyImport.run(arguments: Array(argv.dropFirst()), interactive: isatty(STDIN_FILENO) != 0,
                                    read: { readLine() })
        print(saved ? "方舟密钥已保存到钥匙串。" : "未导入方舟密钥。")
        exit(saved ? 0 : 1)
    }
    if argv.dropFirst().contains(where: { $0.hasPrefix(BailianKeyImport.flag) }) {
        let saved = BailianKeyImport.run(arguments: Array(argv.dropFirst()), interactive: isatty(STDIN_FILENO) != 0,
                                         read: { readLine() })
        print(saved ? "千问密钥已保存到钥匙串。" : "未导入千问密钥。")
        exit(saved ? 0 : 1)
    }
}
let app = NSApplication.shared
if let i = argv.firstIndex(of: "--render-catalog"), i + 1 < argv.count {
    exit(MainActor.assumeIsolated { CatalogRender.run(to: argv[i + 1]) } ? 0 : 1)
} else if let i = argv.firstIndex(of: "--render-onboarding"), i + 1 < argv.count {
    exit(MainActor.assumeIsolated { OnboardingRender.run(to: argv[i + 1]) } ? 0 : 1)
} else if let i = argv.firstIndex(of: "--shot"), i + 1 < argv.count {
    MainActor.assumeIsolated { Shots.run(name: argv[i + 1], argv: argv) }
} else if let i = argv.firstIndex(of: "--self-test"), i + 1 < argv.count {
    SelfTest.run(outDir: argv[i + 1])
} else {
    let delegate = AppDelegate()
    app.delegate = delegate
    app.setActivationPolicy(.regular)
    withExtendedLifetime(delegate) { app.run() }
}
