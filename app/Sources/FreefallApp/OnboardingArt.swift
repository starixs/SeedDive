import FreefallClient
import FreefallCore
import SwiftUI

extension OnboardingTab {
    var titleForSetup: String {
        switch self {
        case .agent:
            return RaixisAccount.officialRaixisOnly
                ? tr("登录锐识账号", "Sign in to Raixis")
                : tr("模型与密钥", "Model & API key")
        case .permissions: return tr("权限与共享范围", "Permissions & sharing")
        }
    }
}

extension OnboardingView {
    var setupToolbar: some View {
        HStack(spacing: 10) {
            SeedWordmark(size: 17)
            Spacer()
            ForEach(OnboardingTab.allCases, id: \.self) { tab in
                if tab == .permissions {
                    Image(systemName: "chevron.right").font(T.caption).foregroundStyle(P.ink3)
                }
                let label = tab == .agent
                    ? (RaixisAccount.officialRaixisOnly ? tr("账号", "Account") : tr("模型", "Model"))
                    : tr("权限", "Permissions")
                Text("\(tab.number)  \(label)")
                    .foregroundStyle(flow.step.tab == tab ? P.accent : P.ink2)
            }
        }
        .font(T.label)
        .padding(.leading, 94).padding(.trailing, 94).frame(height: 56)
        .accessibilityElement(children: .ignore).obLabel(progressLabel)
    }
}
