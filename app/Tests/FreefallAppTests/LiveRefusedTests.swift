import FreefallCore
import Testing
@testable import FreefallApp

/// #1237: Live is refused while the voice stays on this Mac, and the refusal
/// names the setting that keeps it there. It used to name the "Voice stays on
/// this Mac" switch every time, also when that switch was off.
@MainActor
@Suite struct LiveRefusedTests {
    /// Live asked for and refused: nothing opened, no consent asked.
    func refused(model: String = "", voiceLocal: Bool = false, brain: Bool? = nil) -> (short: String, full: String) {
        let state = onboardingState()
        state.speechModel = model
        state.voiceLocal = voiceLocal
        state.brainReportsVoiceLocal = brain
        state.setLive(true)
        #expect(!state.live && !state.wantsLive && !state.needsDisclosure)
        #expect(state.overlay.model.state == .error && state.answerIsProblem)
        return (state.overlay.model.labelText, state.answer ?? "")
    }

    @Test func aSpeechModelIsNamedInsteadOfTheSwitch() {
        for brain in [nil, false, true] as [Bool?] {
            let said = refused(model: "sensevoice:small", brain: brain)
            #expect(said.short == tr("已选择 SenseVoice Small，连续语音关闭", "SenseVoice Small is picked: Live is off"))
            #expect(said.full.contains(tr("转写模型", "Settings > Voice > Speech recognition")) && said.full.contains(tr("云端", "Cloud")))
            #expect(!said.full.contains(tr("本机 Whisper", "Voice stays on this Mac")))  // that switch is off already
            // A brain someone else started ignores the picked model: no promise about where the voice goes.
            #expect(!said.full.contains("on this Mac"))
        }
    }

    @Test func theSwitchIsNamedWhenItIsOn() {
        let said = refused(voiceLocal: true, brain: true)
        #expect(said.short == tr("本机 Whisper 已开启，连续语音关闭", "Voice stays on this Mac: Live is off"))
        #expect(said.full.contains(tr("关闭本机 Whisper 服务", "turn off Voice stays on this Mac")) && !said.full.contains(tr("转写模型", "Speech recognition")))
    }

    /// Changing only one of them would leave Live refused.
    @Test func bothAreNamedWhenBothAreOn() {
        let said = refused(model: "qwen3-asr:1.7b", voiceLocal: true)
        #expect(said.short == tr("已选择 Qwen3-ASR 1.7B，连续语音关闭", "Qwen3-ASR 1.7B is picked: Live is off"))
        #expect(said.full.contains(tr("云端", "Cloud")) && said.full.contains(tr("关闭本机 Whisper 服务", "turn off Voice stays on this Mac")))
    }

    /// Both settings are off and the connected brain keeps the voice here by
    /// its own choice: no setting in the app to send the user to.
    @Test func theBrainIsNamedWhenNoSettingHereKeepsTheVoice() {
        let said = refused(brain: true)
        #expect(said.short == tr("当前服务仅限本机转写，连续语音关闭", "The brain keeps voice local: Live is off"))
        #expect(said.full.contains(tr("云端转写设置", "--stt")))
        #expect(!said.full.contains(tr("关闭本机 Whisper", "turn off")) && !said.full.contains(tr("改为云端", "choose Cloud")))
    }

    @Test func onboardingSaysASpeechModelKeepsLiveOff() {
        let state = onboardingState()
        #expect(!OnboardingView(state: state, flow: .walked(to: .voice)).speechNote.contains(tr("连续语音", "Live")))
        state.speechModel = "sensevoice:small"
        #expect(OnboardingView(state: state, flow: .walked(to: .voice)).speechNote.contains(tr("连续语音关闭", "Live mode stays off")))
    }
}
