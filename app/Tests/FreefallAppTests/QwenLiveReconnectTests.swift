import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

private final class StubMic: MicrophoneStreaming {
    var deviceID: UInt32?
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var hasInputDevice = true
    var starts = 0
    var stops = 0
    func start() throws { starts += 1 }
    func stop() { stops += 1 }
}

@MainActor
struct QwenLiveReconnectTests {
    @Test func transientClassificationDistinguishesDropsFromRefusals() {
        // Retryable transient transport errors
        #expect(AppState.isTransientLiveError("live session closed"))
        #expect(AppState.isTransientLiveError("锐识实时服务暂不可用，请稍后重试。"))
        #expect(AppState.isTransientLiveError("锐识实时连接失败，请检查网络和登录状态。"))
        #expect(AppState.isTransientLiveError("ProviderError: Qwen realtime connection timed out"))
        #expect(AppState.isTransientLiveError("WebSocket connection refused (HTTP 503)"))

        // Non-retryable auth / billing / permission / limit errors
        #expect(!AppState.isTransientLiveError("锐识登录已过期，请重新登录。"))
        #expect(!AppState.isTransientLiveError("锐识积分不足，请充值后恢复监听。"))
        #expect(!AppState.isTransientLiveError("请确认锐识账号已开通千问实时语音。"))
        #expect(!AppState.isTransientLiveError("锐识实时连接过多，请关闭其他监听后重试。"))
        #expect(!AppState.isTransientLiveError("锐识实时服务拒绝了请求，请检查模型权限。"))
        #expect(!AppState.isTransientLiveError("no Qwen API key (set DASHSCOPE_API_KEY or QWEN_API_KEY)"))
        #expect(!AppState.isTransientLiveError("HTTP 401 Unauthorized"))
        #expect(!AppState.isTransientLiveError("HTTP 403 Forbidden"))
    }

    @Test func hostedQwenLiveRetriesTransientDropWithBackoffAndCancelsOnPause() throws {
        let suite = "QwenLiveReconnectTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = StubMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, skydiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in { } }

        let clock: TimeInterval = 10
        state.audioClock = { clock }
        var scheduled: [(TimeInterval, DispatchWorkItem)] = []
        state.scheduleReconnect = { delay, work in scheduled.append((delay, work)) }

        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        client.connection.mediaTap = { _ in }
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true

        state.setLive(true)
        #expect(state.live && sent.last?.type == EventType.liveStart)

        // Acknowledge live session ready
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(state.liveReady)

        // Simulate transient gateway drop (4503 / network drop)
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false,
            "provider": .string(LiveProviders.raixisSkydive),
            "error": .string("锐识实时服务暂不可用，请稍后重试。"),
        ]))
        #expect(state.live && !state.liveReady)
        #expect(scheduled.count == 1 && scheduled[0].0 == 1)
        #expect(mic.stops == 0)

        // Audio captured while disconnected must NOT be sent or buffered for replay
        let beforeRecoveryFrames = client.connection.sentFrames
        mic.onChunk?(Data(repeating: 1, count: 640))
        #expect(client.connection.sentFrames == beforeRecoveryFrames)

        // Fire first retry -> sends live.start again, and once acknowledged fresh audio flows without replaying downtime audio
        scheduled[0].1.perform()
        #expect(sent.filter { $0.type == EventType.liveStart }.count == 2)
        client.handle(Envelope(type: EventType.liveState, ts: 2.5, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(state.liveReady)
        #expect(client.connection.sentFrames == beforeRecoveryFrames)
        mic.onChunk?(Data(repeating: 2, count: 640))
        #expect(client.connection.sentFrames == beforeRecoveryFrames + 1)

        // Second transient drop backs off to 2s
        client.handle(Envelope(type: EventType.liveState, ts: 3, data: [
            "on": false,
            "provider": .string(LiveProviders.raixisSkydive),
            "error": .string("live session closed"),
        ]))
        #expect(scheduled.count == 2 && scheduled[1].0 == 2)

        // User pauses while backoff timer is pending -> cancels retry cleanly
        state.pauseListening()
        #expect(!state.live && state.listeningPaused)
        #expect(scheduled[1].1.isCancelled)
        #expect(mic.stops == 1)
    }

    @Test func hostedQwenLiveDoesNotRetryBillingOrAuthRefusal() {
        let suite = "QwenLiveReconnectTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = StubMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, skydiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in { } }

        var scheduled = 0
        state.scheduleReconnect = { _, _ in scheduled += 1 }

        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true

        state.setLive(true)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false,
            "provider": .string(LiveProviders.raixisSkydive),
            "error": .string("锐识积分不足，请充值后恢复监听。"),
        ]))
        #expect(scheduled == 0)
        #expect(!state.live)
        #expect(state.answerIsProblem && state.answer?.contains("积分不足") == true)
    }

    @Test func localizeLiveErrorHandlesQwenMessagesInChineseWithoutLeakingSkydive() {
        guard SeedLanguage.chinese else { return }
        let missingKey = AppState.localizeLiveError("no Qwen API key (set DASHSCOPE_API_KEY or QWEN_API_KEY)")
        #expect(missingKey.contains("DASHSCOPE_API_KEY") && !missingKey.lowercased().contains("skydive"))

        let timeout = AppState.localizeLiveError("ProviderError: Qwen realtime connection timed out")
        #expect(timeout.contains("千问实时语音") && timeout.contains("超时"))

        let http503 = AppState.localizeLiveError("Qwen realtime connection refused (HTTP 503)")
        #expect(http503.contains("千问实时语音") && http503.contains("503"))

        let hosted = AppState.localizeLiveError("锐识积分不足，请充值后恢复监听。")
        #expect(hosted == "锐识积分不足，请充值后恢复监听。")

        #expect(AppState.localizeLiveError("InvalidApiKey").contains("密钥"))
        #expect(AppState.localizeLiveError("Arrearage").contains("欠费"))
        #expect(AppState.localizeLiveError("Throttling.RateQuota").contains("频繁"))
        #expect(AppState.localizeLiveError("ModelNotFound").contains("模型"))
        #expect(AppState.localizeLiveError("DataInspectionFailed").contains("安全审核"))
        #expect(AppState.localizeLiveError("data_inspection_failed").contains("安全审核"))
        #expect(AppState.localizeLiveError("WebSocket close 4422").contains("安全审核"))
        #expect(AppState.localizeLiveError("realtime_timeout").contains("超时"))
    }

    @Test func transientClassificationHandlesGranularQwenErrorCodes() {
        #expect(AppState.isTransientLiveError("锐识实时语音连接超时，请稍后重试。"))
        #expect(AppState.isTransientLiveError("千问实时语音连接超时，请稍后重试。"))
        #expect(AppState.isTransientLiveError("千问实时服务暂不可用，请稍后重试。"))
        #expect(AppState.isTransientLiveError("千问实时连接已断开，请重试。"))
        #expect(AppState.isTransientLiveError("千问实时响应超时，请稍后重试。"))
        #expect(AppState.isTransientLiveError("WebSocket close 4503"))

        #expect(!AppState.isTransientLiveError("锐识实时语音请求无效，请更新客户端或稍后重试。"))
        #expect(!AppState.isTransientLiveError("锐识实时请求过于频繁，请稍后重试。"))
        #expect(!AppState.isTransientLiveError("千问 API 密钥无效或已过期，请检查密钥设置。"))
        #expect(!AppState.isTransientLiveError("千问账户欠费或额度不足，请充值后再试。"))
        #expect(!AppState.isTransientLiveError("当前千问 API 密钥无权访问所选实时模型，请检查模型权限。"))
        #expect(!AppState.isTransientLiveError("所选千问实时模型不存在或未开通，请检查模型名称。"))
        #expect(!AppState.isTransientLiveError("当前内容未通过安全审核，请换一种说法重试。"))
        #expect(!AppState.isTransientLiveError("千问实时请求参数无效，请检查模型配置。"))
        #expect(!AppState.isTransientLiveError("HTTP 402 Payment Required"))
        #expect(!AppState.isTransientLiveError("HTTP 429 Too Many Requests"))
        #expect(!AppState.isTransientLiveError("InvalidApiKey"))
        #expect(!AppState.isTransientLiveError("Arrearage"))
        #expect(!AppState.isTransientLiveError("DataInspectionFailed"))
        #expect(!AppState.isTransientLiveError("data_inspection_failed"))
        #expect(!AppState.isTransientLiveError("WebSocket close 4422"))
        #expect(!AppState.isTransientLiveError("当前画面或内容未通过安全审核，请切换窗口或换一种说法重试。"))
    }
}
