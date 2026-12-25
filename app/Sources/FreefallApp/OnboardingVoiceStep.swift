import FreefallClient
import FreefallCore
import SwiftUI

extension OnboardingView {
    var talkHint: String {
        if let issue = state.shortcutNote { return issue }
        if !state.usesPushToTalkShortcut {
            if let key = state.workingPrimaryVoiceShortcut?.display {
                return micGranted ? tr("按 \(key) 唤醒并开麦直接说话", "Press \(key) to wake the island and speak")
                    : tr("开启麦克风后，按 \(key) 唤醒并开麦说话", "Allow microphone access, then press \(key) to speak")
            }
            return micGranted ? tr("唤起小岛直接说话", "Summon the island to speak")
                : tr("开启麦克风后，唤起小岛即可直接说话", "Allow microphone access to speak from the island")
        }
        let key = state.companion.talk.display
        return micGranted ? tr("按住 \(key) 说话", "Hold \(key) to talk")
            : tr("开启麦克风后，按住 \(key) 说话", "Allow microphone access to talk with \(key)")
    }

    var speechNote: String {
        state.speechModel.isEmpty && !state.voiceLocal
            ? tr("仅在选择后下载。稍后可以在语音设置中更改。", "Nothing downloads until you pick a model. You can continue without one and pick it later in Settings > Voice.")
            : tr("语音留在本机，连续语音关闭，转写的文字仍会发送给所选模型。", "Your voice stays on this Mac, so Live mode stays off. The text of what you say still goes to your model.")
    }
}
