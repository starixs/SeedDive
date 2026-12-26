import Testing
@testable import FreefallCore

@Suite struct CompanionNoticeTests {
    @Test func shortLinesFitTheOverlayAndNeverCutAWord() {
        let long = "Task failed: ProviderError: HTTP 429 from generativelanguage.googleapis.com: RESOURCE_EXHAUSTED"
        let fit = CompanionNotice.fit(long)
        #expect(fit.count <= 40)
        #expect(fit == "Task failed: ProviderError: HTTP 429…")
        #expect(CompanionNotice.fit("Blocked for safety") == "Blocked for safety")  // short text is kept
        #expect(CompanionNotice.fit("two\nlines   and  spaces") == "two lines and spaces")
        #expect(CompanionNotice.fit(String(repeating: "x", count: 60)).count == 40)  // one long word
        #expect(CompanionNotice.fit("Stopped because the window closed, and then something else") == "Stopped because the window closed, and…")
        #expect(CompanionNotice.fit("Stopped because the window had closed, then more") == "Stopped because the window had closed…")  // no dangling comma
    }

    @Test func everyErrorSaysWhatHappenedInFortyCharacters() {
        let long = String(repeating: "detail ", count: 30)
        for code in ["timeout", "stuck", "max_turns", "unverified", "instant", "insert", "agent_acting", "acting_lock", "audio", "audio_busy",
                     "audio_empty", "capture_start", "task", "error", "something_new"] {
            let n = CompanionNotice.error(code: code, message: long)
            #expect(n.short.count <= CompanionNotice.limit, "\(code): \(n.short)")
            if SeedLanguage.chinese {
                #expect(!n.short.isEmpty && !n.full.isEmpty)
            } else {
                #expect(!n.short.isEmpty && n.full == long.trimmingCharacters(in: .whitespaces))
            }
        }
    }

    @Test func aLongModelErrorGetsAPlainLineAndTheCardKeepsTheReason() {
        let quota = "Task failed: ProviderError: HTTP 429 from api.example.com: rate limit reached for requests"
        #expect(CompanionNotice.error(code: "task", message: quota).short == tr("模型繁忙或额度不足", "The model is busy or out of quota"))
        let key = "Task failed: ProviderError: HTTP 401 from api.example.com: invalid api key provided [redacted]"
        let n = CompanionNotice.error(code: "task", message: key)
        #expect(n.short == tr("模型拒绝了当前密钥", "The model refused the key"))
        #expect(n.full.contains("401"))
        #expect(n.full.contains(tr("重新检查密钥", "Re-enter the key in Settings > Models.")))
        let slow = "Task failed: ProviderError: the Codex turn took longer than 120 s, so it was stopped by StarDive"
        #expect(CompanionNotice.error(code: "task", message: slow).short == tr("模型响应超时", "The model took too long"))
    }

    /// A model failure says what to do next.
    @Test func aModelFailureSaysWhatToDoNext() {
        let quota = "Task failed: ProviderError: HTTP 429 from api.example.com: rate limit reached"
        #expect(CompanionNotice.error(code: "task", message: quota).full.contains(tr("请稍等片刻或切换其他模型。", "Wait a minute or pick another model.")))
        let net = "Task failed: ConnectError: could not connect to api.example.com"
        #expect(CompanionNotice.error(code: "task", message: net).full.hasSuffix(tr("请检查网络或代理设置后重试。", "Check your connection or proxy, then try again.")))
        // The brain already leads with the step: not said twice.
        let brain = "Model call failed (gemini): Wait a minute or pick another model. (the model call failed after one retry: HTTP 429)"
        let brainNotice = CompanionNotice.error(code: "task", message: brain)
        #expect(brainNotice.full.contains(tr("HTTP 429", brain)))
        // A short message gets the step too.
        #expect(CompanionNotice.error(code: "task", message: "HTTP 401").full.contains(tr("重新检查密钥", "Re-enter the key in Settings > Models.")))
        // Errors that are not about the model keep their words in English and stay concise in Chinese.
        let stopped = "Task exceeded its time limit"
        #expect(CompanionNotice.error(code: "timeout", message: stopped).full == tr("耗时过长，已停止", stopped))
        #expect(CompanionNotice.error(code: "task", message: "Blocked for safety").full == "Blocked for safety")
    }

    @Test func aDateInTheModelNameIsNotAnHTTPStatus() {
        let quota = "Model call failed (ollama:chat-20240401): HTTP 429 from localhost: too many requests"
        let busy = CompanionNotice.error(code: "error", message: quota)
        #expect(busy.short == tr("模型繁忙或额度不足", "The model is busy or out of quota"))
        #expect(busy.full.contains(tr("请稍等片刻或切换其他模型。", "Wait a minute or pick another model.")))

        let net = "Model call failed (ollama:chat-20240429): ConnectError: connection refused"
        let lost = CompanionNotice.error(code: "error", message: net)
        #expect(lost.short == tr("无法连接到模型服务", "Could not reach the model"))
        #expect(lost.full.hasSuffix(tr("请检查网络或代理设置后重试。", "Check your connection or proxy, then try again.")))
    }

    @Test func theLocalServerHintDoesNotGetProxyAdvice() {
        let local = "Model call failed (ollama:chat): Start your local model server (for Ollama: open the Ollama app "
            + "or run `ollama serve`), then try again. (the model call failed after one retry: ConnectError: connection refused)"
        let notice = CompanionNotice.error(code: "error", message: local)
        #expect(notice.short == tr("请先启动本地模型服务", "Start your local model server"))
        #expect(!notice.full.contains(tr("代理", "proxy")))

        let quoted = "Model call failed (remote:test): ConnectError: server quoted Start your local model server earlier"
        #expect(CompanionNotice.error(code: "error", message: quoted).full.hasSuffix(tr("请检查网络或代理设置后重试。", "Check your connection or proxy, then try again.")))
    }

    @Test func screenHoldNoticesFitAndDoNotClaimThatAnUnknownFieldIsAPassword() {
        let focus = "frame held: the focused element may be a password field and could not be checked"
        let page = "frame held: the focused field in a web page could not be checked"
        let prefix = "Task failed: the app stopped sending the screen: "
        let n = CompanionNotice.error(code: "error", message: prefix + focus)
        #expect(n.short == tr("焦点无法核实，已暂停共享", "Sharing paused. Can't verify focus."))
        #expect(n.full.contains(tr("无法判断", "couldn't check whether")))
        let cases = [focus, page, "frame held: focused password field has no bounds",
                     "frame held: Accessibility is off, so password fields cannot be hidden",
                     "frame held: the web page is too large to check for password fields",
                     "frame held: the web page shows no content to Accessibility",
                     "waiting for a fresh frame after capture resumed"]
        let labels = cases.map { CompanionNotice.error(code: "error", message: prefix + $0).short }
        #expect(Set(labels).count == cases.count)
        #expect(labels.allSatisfy { !$0.isEmpty && $0.count <= CompanionNotice.limit && !$0.contains("…") })
        #expect(labels.last == tr("暂停已解除，尚未收到新画面", "No fresh frame after sharing resumed."))
    }

    @Test func screenHoldEnvelopesDoNotEchoOrClassifyUntrustedFocusText() {
        let unknown = "frame held: sensitive-marker HTTP 401"
        let cases = [
            ("error", "Task failed: the app stopped sending the screen: \(unknown)"),
            ("stopped", "Task stopped: the app stopped sending the screen: \(unknown)"),
            ("instant", "Nothing was done: the app stopped sending the screen (\(unknown))."),
            ("unverified", "Task ended without verification: model said done but the app held the screen until the deadline (\(unknown)), so it was not checked")
        ]
        for (code, message) in cases {
            let n = CompanionNotice.error(code: code, message: message)
            #expect(n.short == tr("屏幕共享已暂停", "Screen sharing paused."))
            #expect(!n.full.contains("sensitive-marker") && !n.full.contains("401"))
        }
        let quoted = "Model call failed (fixture): HTTP 401. " + cases[0].1
        #expect(CompanionNotice.error(code: "error", message: quoted).short
                == tr("模型拒绝了当前密钥", "The model refused the key"))
        #expect(CompanionNotice.error(code: "audio", message: cases[0].1).short
                == tr("未能识别语音", "I could not hear that"))
    }

    @Test func aShortErrorIsShownAsItIs() {
        let n = CompanionNotice.error(code: "audio_empty", message: "No audio: hold the talk keys")
        #expect(n.short == tr("未能识别语音", "No audio: hold the talk keys") && n.full == n.short)
    }

    @Test func theConnectionNoticesFitAndExplain() {
        let r = CompanionNotice.reconnecting(reason: "The network connection was lost.", attempt: 2, of: 5)
        #expect(r.short == tr("连接已断开，正在重连", "Lost the brain. Reconnecting") && r.short.count <= 40)
        #expect(r.full.contains(tr("第 2/5 次", "try 2 of 5")))
        let g = CompanionNotice.gaveUp(reason: "Could not connect to the server.", tries: 5)
        #expect(g.short == tr("无法连接运行服务", "Can't reach the desktop service") && g.short.count <= 40)
        #expect(g.full.contains(tr("尝试 5 次后", "after 5 tries")))
        #expect(g.full.contains(tr("设置 → 高级与关于 → 运行服务", "Settings > Advanced & About > Desktop service")))
        #expect(CompanionNotice.reconnected.short == tr("已重新连接", "Back online"))
    }

    /// #1237: the label says which setting keeps Live off, whole, for every model.
    @Test func liveRefusedFitsTheLabelForEveryCause() {
        for model in LocalSpeechModel.all.map(Optional.some) + [nil] {
            for whisperServer in [true, false] {
                let n = CompanionNotice.liveRefused(model: model, whisperServer: whisperServer)
                #expect(n.short.hasSuffix(tr("连续语音关闭", ": Live is off")), "\(n.short)")  // not cut
                #expect(n.short.count <= CompanionNotice.limit)
                // The bubble shows 4 lines and the card 6: what to do comes first, and it stays short.
                #expect(n.full.hasPrefix(tr("如需开启连续语音，", "To use Live, ")) && n.full.count <= 200, "\(n.full.count): \(n.full)")
                if let model { #expect(n.short.contains(model.name) && n.full.contains(tr("云端", "choose Cloud"))) }
            }
        }
    }

    @Test func retriesBackOffThenStop() {
        let p = ReconnectPolicy()
        #expect((1...5).compactMap { p.delay(before: $0) } == [0.5, 1, 2, 4, 8])
        #expect(p.delay(before: 6) == nil && p.delay(before: 0) == nil && p.tries == 5)
    }

    @Test func maxTurnsNoticePreservesActualTurnCountAndExtensions() {
        #expect(CompanionNotice.maxTurnsCounts(from: "Stopped after 10 turns without finishing")?.turns == 10)
        #expect(CompanionNotice.maxTurnsCounts(from: "Stopped after 10 turns without finishing")?.extended == nil)
        #expect(CompanionNotice.maxTurnsCounts(from: "Stopped after 1 turn without finishing")?.turns == 1)
        let ext = CompanionNotice.maxTurnsCounts(from: "Stopped after 16 turns (extended 6) without finishing")
        #expect(ext?.turns == 16 && ext?.extended == 6)

        let plain = CompanionNotice.error(code: "max_turns", message: "Stopped after 10 turns without finishing")
        #expect(plain.short.count <= CompanionNotice.limit)
        #expect(plain.short.contains("10"))
        #expect(plain.full.contains("10"))

        let extended = CompanionNotice.error(code: "max_turns", message: "Stopped after 16 turns (extended 6) without finishing")
        #expect(extended.short.count <= CompanionNotice.limit)
        #expect(extended.short.contains("16") && extended.short.contains("6"))
        #expect(extended.full.contains("16") && extended.full.contains("6"))

        let fallback = CompanionNotice.error(code: "max_turns", message: "")
        #expect(fallback.short == tr("已达最大步数，任务停止", "Ran out of steps before finishing"))
    }

    @Test func listeningGuidanceStaysConciseWithoutTokenOrCreditNagging() {
        #expect(ListeningGuidance.pauseAccessibility == tr("暂停聆听", "Pause listening"))
        #expect(ListeningGuidance.resumeAccessibility == tr("继续聆听", "Resume listening"))
        #expect(!ListeningGuidance.listeningCaption.isEmpty)
        #expect(ListeningGuidance.pauseHelp.contains(tr("暂停聆听", "Pause listening")))
        #expect(ListeningGuidance.pausedHeadline == tr("暂停聆听", "Listening paused"))
        #expect(ListeningGuidance.pausedCaption.contains(tr("麦克风", "mic")))
        #expect(ListeningGuidance.settingsHint.contains(tr("暂停聆听", "pause listening")))
        for text in [ListeningGuidance.listeningCaption, ListeningGuidance.pausedHeadline,
                     ListeningGuidance.pausedCaption, ListeningGuidance.pauseHelp,
                     ListeningGuidance.settingsHint, ListeningGuidance.menuBarLiveHint] {
            #expect(!text.contains("冻结"))
            #expect(!text.localizedCaseInsensitiveContains("token"))
            #expect(!text.contains("积分"))
            #expect(!text.localizedCaseInsensitiveContains("credit"))
        }
    }

    @Test func voiceprintWaveMovesWhenListeningAndStaysStillWhenPaused() {
        let pausedA = VoiceprintWaveMath.barHeights(active: false, level: nil, time: 0.0)
        let pausedB = VoiceprintWaveMath.barHeights(active: false, level: 4, time: 1.7)
        #expect(pausedA.count == 5)
        #expect(pausedA == pausedB)
        #expect(pausedA == VoiceprintWaveMath.pausedHeights)

        let liveT0 = VoiceprintWaveMath.barHeights(active: true, level: 0, time: 0.0)
        let liveT1 = VoiceprintWaveMath.barHeights(active: true, level: 0, time: 0.45)
        #expect(liveT0.count == 5 && liveT0 != liveT1)
        #expect(liveT0.allSatisfy { $0 >= 0.18 && $0 <= 1.0 })

        let quietPeak = VoiceprintWaveMath.barHeights(active: true, level: 0, time: 0.2).max() ?? 0
        let loudPeak = VoiceprintWaveMath.barHeights(active: true, level: 5, time: 0.2).max() ?? 0
        #expect(loudPeak > quietPeak)

        let captured = [0.35, 0.82, 0.61, 0.94, 0.29]
        #expect(VoiceprintWaveMath.freeze(lastHeights: captured) == captured)
        #expect(VoiceprintWaveMath.freeze(lastHeights: []) == VoiceprintWaveMath.pausedHeights)
    }
}
