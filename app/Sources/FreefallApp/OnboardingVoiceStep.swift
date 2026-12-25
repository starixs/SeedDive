import FreefallClient
import FreefallCore
import SwiftUI

extension OnboardingView {
    var showPointingExample: Bool {
        state.usesPushToTalkShortcut && primaryEnabled && grantedCount == 3 && state.shortcutNote == nil && state.provider != "Demo"
    }

    var pointingExample: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 8) {
                Text(tr("指向对比提问", "Point to compare"))
                    .font(T.section).foregroundStyle(P.ink)
                Spacer()
                StatusTag(text: tr("指导模式", "Guide mode"), color: P.accent, symbol: "scope", pillFill: P.tint)
            }
            SeedInsetDivider()
            HStack(spacing: 8) {
                Text(tr("指向 A，按住", "Point A, hold"))
                SeedKeycap(text: state.companion.talk.display, lit: true)
                Image(systemName: "arrow.right").font(.system(size: 11, weight: .semibold)).foregroundStyle(P.ink3).accessibilityHidden(true)
                Text(tr("移至 B 松开", "Move to B & release"))
            }
            .font(T.callout.weight(.medium)).foregroundStyle(P.ink)
        }
        .fixedSize(horizontal: false, vertical: true)
        .accessibilityElement(children: .combine)
    }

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
