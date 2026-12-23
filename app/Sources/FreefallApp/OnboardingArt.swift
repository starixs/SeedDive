import FreefallClient
import FreefallCore
import SwiftUI

extension OnboardingTab {
    var titleForSetup: String {
        titleForSetup(edition: .openSource)
    }

    func titleForSetup(edition: AppEdition) -> String {
        switch self {
        case .agent:
            return RaixisAccount.isRaixisOnly(edition: edition)
                ? tr("登录锐识账号", "Sign in to Raixis")
                : tr("模型与接入方式", "Model & connection")
        case .permissions:
            return tr("权限与共享范围", "Permissions & sharing")
        }
    }

    func shortLabel(edition: AppEdition) -> String {
        switch self {
        case .agent:
            return RaixisAccount.isRaixisOnly(edition: edition)
                ? tr("登录", "Sign in")
                : tr("模型", "Model")
        case .permissions:
            return tr("权限", "Permissions")
        }
    }
}

extension OnboardingView {
    var setupToolbar: some View {
        HStack(spacing: 12) {
            SeedWordmark(size: 17)
            Spacer()
            HStack(spacing: 8) {
                ForEach(OnboardingTab.allCases, id: \.self) { tab in
                    if tab == .permissions {
                        Image(systemName: "chevron.right")
                            .font(.system(size: 10, weight: .semibold))
                            .foregroundStyle(P.ink3)
                            .accessibilityHidden(true)
                    }
                    let active = flow.step.tab == tab
                    let label = tab.shortLabel(edition: state.edition)
                    HStack(spacing: 6) {
                        Text("\(tab.number)")
                            .font(.system(size: 11, weight: .semibold)).monospacedDigit()
                            .frame(width: 18, height: 18)
                            .foregroundStyle(active ? Color.white : P.ink2)
                            .background(active ? P.brand : P.quiet, in: Circle())
                        Text(label)
                            .font(.system(size: 12.5, weight: active ? .semibold : .medium))
                            .foregroundStyle(active ? P.ink : P.ink2)
                    }
                }
            }
        }
        .padding(.horizontal, 106)
        .frame(height: 60)
        .accessibilityElement(children: .ignore).obLabel(progressLabel)
    }
}
