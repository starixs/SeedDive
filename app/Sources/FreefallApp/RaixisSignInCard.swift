import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// Native Raixis account card shared by Onboarding and Settings.
/// Uses `AppState.raixisStatus` and invokes `stardive whoami/login/logout --json`.
struct RaixisSignInCard: View {
    @ObservedObject var state: AppState
    @Environment(\.onboardingStatic) var isStatic

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            header
            statusBody
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .seedSurface(radius: 15, fill: state.usesRaixis ? P.tint : P.surface)
        .overlay(
            RoundedRectangle(cornerRadius: 15, style: .continuous)
                .stroke(state.usesRaixis ? P.accent : Color.clear, lineWidth: state.usesRaixis ? 1.25 : 0)
                .allowsHitTesting(false)
        )
        .onAppear {
            if !isStatic && state.raixisStatus == .unchecked {
                state.refreshRaixisAccount()
            }
        }
    }

    private var header: some View {
        HStack(spacing: 12) {
            SeedMark(size: 30)
                .padding(6)
                .background(P.surface, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 3) {
                Text(tr("锐识账号 · 豆包 Seed", "Raixis · Doubao Seed"))
                    .font(.system(size: 15, weight: .semibold))
                    .foregroundStyle(P.ink)
                Text(tr("注册并登录锐识账号即可使用看屏理解、中文语音与桌面操作，按积分计费，无需配置 API 密钥。",
                        "Sign up or sign in with Raixis for screen understanding, Chinese voice and desktop actions using credits — no API keys needed."))
                    .font(T.callout)
                    .foregroundStyle(P.ink2)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .accessibilityElement(children: .combine)
            Spacer(minLength: 4)
            if state.raixisStatus.isSignedIn {
                SetupStatus(on: true, onText: state.usesRaixis ? tr("已登录", "Signed in") : tr("可用", "Ready"))
                    .accessibilityElement(children: .ignore)
                    .obLabel(tr("锐识账号已登录", "Raixis account: signed in"))
            }
        }
    }

    @ViewBuilder
    private var statusBody: some View {
        switch state.raixisStatus {
        case .unchecked, .signedOut:
            HStack(spacing: 12) {
                Button(tr("登录 / 注册锐识账号", "Sign in / Sign up with Raixis")) {
                    state.signInRaixis()
                }
                .buttonStyle(SeedPrimaryButton())
                .obControl(tr("登录 / 注册锐识账号", "Sign in / Sign up with Raixis"),
                           hint: tr("打开浏览器完成锐识账号注册或登录授权。", "Open Raixis in your browser to sign up or sign in."))

                Button(tr("刷新", "Refresh")) {
                    state.refreshRaixisAccount(showError: true)
                }
                .buttonStyle(SeedActionLink())
                .obControl(tr("刷新锐识账号状态", "Refresh Raixis status"),
                           hint: tr("检查本机是否已保存锐识账号登录状态。", "Check your saved Raixis sign-in status."))
                Spacer(minLength: 0)
            }

        case .signingIn:
            HStack(spacing: 9) {
                if !isStatic {
                    ProgressView().controlSize(.small)
                }
                Text(tr("请在浏览器中完成锐识账号登录授权…", "Finish signing in to Raixis in your browser…"))
                    .font(T.callout)
                    .foregroundStyle(P.ink2)
                    .fixedSize(horizontal: false, vertical: true)
                    .obLabel(tr("正在等待浏览器登录授权", "Waiting for Raixis sign-in in browser"))
                Spacer(minLength: 4)
                Button(tr("取消", "Cancel")) {
                    state.cancelRaixisSignIn()
                }
                .buttonStyle(SeedActionLink())
                .obControl(tr("取消登录", "Cancel sign-in"),
                           hint: tr("中止正在进行的锐识账号浏览器登录。", "Cancel the pending Raixis sign-in."))
            }

        case .signedIn(let profile):
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 10) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(profile.label)
                            .font(T.headline)
                            .foregroundStyle(P.ink)
                            .lineLimit(1)
                        if !profile.email.isEmpty && profile.email != profile.label {
                            Text(profile.email)
                                .font(T.caption)
                                .foregroundStyle(P.ink2)
                                .lineLimit(1)
                        }
                    }
                    .accessibilityElement(children: .combine)
                    Spacer(minLength: 6)
                    let lowCredits = profile.credits <= 0 || profile.creditDebt > 0
                    StatusTag(
                        text: tr("积分 \(profile.credits)", "\(profile.credits) credits"),
                        color: lowCredits ? P.hold : P.accent,
                        symbol: "sparkles"
                    )
                    .accessibilityElement(children: .ignore)
                    .obLabel(tr("剩余积分 \(profile.credits)", "\(profile.credits) credits remaining"))
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 9)
                .background(P.surface, in: RoundedRectangle(cornerRadius: 10, style: .continuous))

                if profile.credits <= 0 || profile.creditDebt > 0 {
                    let warning = profile.creditDebt > 0
                        ? tr("当前存在 \(profile.creditDebt) 积分欠费，请充值后继续使用。",
                             "Your account owes \(profile.creditDebt) credits. Top up to continue.")
                        : tr("当前积分不足，请充值后继续使用。",
                             "You are out of credits. Top up to continue.")
                    Label(warning, systemImage: "exclamationmark.triangle.fill")
                        .font(T.callout)
                        .foregroundStyle(P.hold)
                        .fixedSize(horizontal: false, vertical: true)
                        .obLabel(warning)
                }

                HStack(spacing: 14) {
                    if !state.usesRaixis {
                        Button(tr("使用锐识", "Use Raixis")) {
                            state.chooseModel(RaixisAccount.providerName)
                        }
                        .buttonStyle(SeedPrimaryButton())
                        .disabled(state.raixisSigningOut)
                        .obControl(tr("使用锐识模型", "Use Raixis"),
                                   hint: tr("切换到锐识账号提供的豆包 Seed 模型。", "Switch to Doubao Seed powered by your Raixis account."))
                    }
                    Button(tr("刷新", "Refresh")) {
                        state.refreshRaixisAccount(showError: true)
                    }
                    .buttonStyle(SeedActionLink())
                    .disabled(state.raixisSigningOut)
                    .obControl(tr("刷新积分", "Refresh credits"),
                               hint: tr("重新获取锐识账号信息与积分余额。", "Refresh your Raixis account profile and credit balance."))

                    Button(tr("充值积分", "Top up credits")) {
                        NSWorkspace.shared.open(profile.rechargeURL)
                    }
                    .buttonStyle(SeedActionLink())
                    .disabled(state.raixisSigningOut)
                    .obControl(tr("充值积分", "Top up credits"),
                               hint: tr("在浏览器中打开锐识积分充值页面。", "Open the Raixis credits recharge page in your browser."))

                    Spacer(minLength: 4)

                    if state.raixisSigningOut {
                        HStack(spacing: 6) {
                            if !isStatic { ProgressView().controlSize(.small) }
                            Text(tr("正在退出…", "Signing out…")).font(T.caption).foregroundStyle(P.ink2)
                        }
                        .accessibilityElement(children: .ignore)
                        .obLabel(tr("正在退出锐识账号", "Signing out of Raixis"))
                    } else {
                        Button(tr("退出", "Sign out")) {
                            state.signOutRaixis()
                        }
                        .buttonStyle(SeedActionLink(color: P.ink2))
                        .obControl(tr("退出锐识账号", "Sign out of Raixis"),
                                   hint: tr("清除本机保存的锐识登录状态。", "Sign out and clear your saved Raixis session on this Mac."))
                    }
                }
            }

        case .failed(let message):
            VStack(alignment: .leading, spacing: 9) {
                Label(message, systemImage: "exclamationmark.triangle.fill")
                    .font(T.callout)
                    .foregroundStyle(P.danger)
                    .fixedSize(horizontal: false, vertical: true)
                    .obLabel(message)
                HStack(spacing: 12) {
                    Button(tr("重试登录锐识账号", "Retry Raixis sign-in")) {
                        state.signInRaixis()
                    }
                    .buttonStyle(SeedPrimaryButton())
                    .obControl(tr("重试登录锐识账号", "Retry Raixis sign-in"),
                               hint: tr("重新打开浏览器登录锐识账号。", "Try signing in to your Raixis account again."))
                    Button(tr("刷新", "Refresh")) {
                        state.refreshRaixisAccount(showError: true)
                    }
                    .buttonStyle(SeedActionLink())
                    .obControl(tr("刷新锐识账号状态", "Refresh Raixis status"),
                               hint: tr("重新检查锐识账号登录状态。", "Check your Raixis sign-in status again."))
                    Spacer(minLength: 0)
                }
            }
        }
    }
}
