import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// Native Raixis account card shared by Onboarding and Settings.
/// Uses `AppState.raixisStatus` and invokes `stardive whoami/login/logout --json`.
struct RaixisSignInCard: View {
    @ObservedObject var state: AppState
    var hero = false
    @Environment(\.onboardingStatic) var isStatic

    private var isOfficial: Bool { RaixisAccount.isRaixisOnly(edition: state.edition) }

    var body: some View {
        let active = isOfficial || state.usesRaixis
        SeedCard(
            padding: 16,
            fill: active ? P.elevated : P.surfaceSunken,
            border: active ? P.hairlineStrong : P.hairline,
            lineWidth: 0.75,
            elevated: active
        ) {
            VStack(alignment: .leading, spacing: 14) {
                header
                if isOfficial && !state.raixisStatus.isSignedIn {
                    SeedInsetDivider()
                    valueHighlights
                }
                statusBody
            }
        }
        .onAppear {
            if !isStatic && state.raixisStatus == .unchecked {
                state.refreshRaixisAccount()
            }
        }
    }

    private var valueHighlights: some View {
        HStack(spacing: 12) {
            highlightItem(icon: "eye", title: tr("看屏理解", "Screen context"), detail: tr("读懂当前窗口与报错", "Understands the active window"))
            highlightItem(icon: "waveform", title: tr("语音协作", "Voice control"), detail: tr("开口即问，支持连续语音", "Speak naturally or hands-free"))
            highlightItem(icon: "bolt", title: tr("开箱即用", "Zero setup"), detail: tr("免配密钥，按积分计费", "No API keys, pay by credits"))
        }
    }

    private func highlightItem(icon: String, title: String, detail: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Image(systemName: icon)
                    .font(.system(size: 11.5, weight: .semibold))
                    .foregroundStyle(P.accent)
                Text(title)
                    .font(T.label)
                    .foregroundStyle(P.ink)
            }
            Text(detail)
                .font(T.caption)
                .foregroundStyle(P.ink2)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(P.surfaceSunken, in: RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous))
        .accessibilityElement(children: .combine)
    }

    private var header: some View {
        let heroWelcome = hero && isOfficial && !state.raixisStatus.isSignedIn
        return HStack(spacing: 12) {
            SeedMark(size: heroWelcome ? 36 : 30)
                .padding(6)
                .background(P.surfaceSunken, in: RoundedRectangle(cornerRadius: Theme.Radius.tray, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: Theme.Radius.tray, style: .continuous).stroke(P.hairline, lineWidth: 0.75))
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(heroWelcome
                     ? tr("看屏、听懂、帮你操作桌面", "See, listen, and act on your Mac")
                     : tr("星图锐识账号", "Raixis Account"))
                    .font(T.title)
                    .foregroundStyle(P.ink)
                if heroWelcome {
                    Text(tr("登录锐识账号即可开箱使用", "Sign in with Raixis to get started"))
                        .font(T.callout)
                        .foregroundStyle(P.ink2)
                } else if !state.raixisStatus.isSignedIn && !isOfficial {
                    Text(tr("免配 API 密钥 · 按积分计费", "No API key needed · Pay by credits"))
                        .font(T.callout)
                        .foregroundStyle(P.ink2)
                }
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
                .buttonStyle(SeedPrimaryButton(large: isOfficial))
                .obControl(tr("登录 / 注册锐识账号", "Sign in / Sign up with Raixis"),
                           hint: tr("打开浏览器完成锐识账号注册或登录授权。", "Open Raixis in your browser to sign up or sign in."))

                if !isOfficial {
                    Button(tr("刷新状态", "Refresh")) {
                        state.refreshRaixisAccount(showError: true)
                    }
                    .buttonStyle(SeedSecondaryButton())
                    .obControl(tr("刷新锐识账号状态", "Refresh Raixis status"),
                               hint: tr("检查本机是否已保存锐识账号登录状态。", "Check your saved Raixis sign-in status."))
                }
                Spacer(minLength: 0)
            }

        case .signingIn:
            SeedCard(padding: 12, fill: P.tint, border: P.accent.opacity(0.25)) {
                HStack(spacing: 10) {
                    if !isStatic {
                        ProgressView().controlSize(.small)
                    }
                    Text(tr("等待浏览器完成授权…", "Waiting for browser sign-in…"))
                        .font(T.callout)
                        .foregroundStyle(P.ink)
                        .obLabel(tr("正在等待浏览器登录授权", "Waiting for Raixis sign-in in browser"))
                    Spacer(minLength: 8)
                    Button(tr("取消", "Cancel")) {
                        state.cancelRaixisSignIn()
                    }
                    .buttonStyle(SeedSecondaryButton())
                    .obControl(tr("取消登录", "Cancel sign-in"),
                               hint: tr("中止正在进行的锐识账号浏览器登录。", "Cancel the pending Raixis sign-in."))
                }
            }

        case .signedIn(let profile):
            let lowCredits = profile.credits <= 0 || profile.creditDebt > 0
            VStack(alignment: .leading, spacing: 12) {
                SeedCard(padding: 12, fill: P.surfaceSunken) {
                    HStack(spacing: 12) {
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
                        Spacer(minLength: 8)
                        StatusTag(
                            text: tr("积分 \(profile.credits)", "\(profile.credits) credits"),
                            color: lowCredits ? P.hold : P.accent,
                            symbol: "sparkles",
                            pillFill: lowCredits ? P.warning : P.tint
                        )
                        .accessibilityElement(children: .ignore)
                        .obLabel(tr("剩余积分 \(profile.credits)", "\(profile.credits) credits remaining"))
                    }
                }

                if lowCredits {
                    let warning = profile.creditDebt > 0
                        ? tr("当前欠费 \(profile.creditDebt) 积分", "Owes \(profile.creditDebt) credits")
                        : tr("积分余额不足", "Out of credits")
                    SeedCard(padding: 12, fill: P.warning, border: P.hold.opacity(0.32)) {
                        HStack(spacing: 12) {
                            Label(warning, systemImage: "exclamationmark.triangle.fill")
                                .font(T.headline)
                                .foregroundStyle(P.hold)
                                .obLabel(warning)
                            Spacer(minLength: 8)
                            Button(tr("立即充值", "Top up now")) {
                                NSWorkspace.shared.open(profile.rechargeURL)
                            }
                            .buttonStyle(SeedPrimaryButton())
                            .disabled(state.raixisSigningOut)
                            .obControl(tr("立即充值积分", "Top up credits now"),
                                       hint: tr("在浏览器中打开锐识积分充值页面。", "Open the Raixis credits recharge page in your browser."))
                        }
                    }
                }

                HStack(spacing: 12) {
                    if !state.usesRaixis {
                        Button(tr("使用锐识", "Use Raixis")) {
                            state.chooseModel(RaixisAccount.providerName)
                        }
                        .buttonStyle(SeedPrimaryButton())
                        .disabled(state.raixisSigningOut)
                        .obControl(tr("使用锐识模型", "Use Raixis"),
                                   hint: tr("切换到星图锐识服务。", "Switch to Raixis."))
                    }
                    Button(tr("刷新", "Refresh")) {
                        state.refreshRaixisAccount(showError: true)
                    }
                    .buttonStyle(SeedActionLink())
                    .disabled(state.raixisSigningOut)
                    .obControl(tr("刷新积分", "Refresh credits"),
                               hint: tr("重新获取锐识账号信息与积分余额。", "Refresh your Raixis account profile and credit balance."))

                    if !lowCredits {
                        Button(tr("充值积分", "Top up credits")) {
                            NSWorkspace.shared.open(profile.rechargeURL)
                        }
                        .buttonStyle(SeedActionLink())
                        .disabled(state.raixisSigningOut)
                        .obControl(tr("充值积分", "Top up credits"),
                                   hint: tr("在浏览器中打开锐识积分充值页面。", "Open the Raixis credits recharge page in your browser."))
                    }

                    Spacer(minLength: 4)

                    if state.raixisSigningOut {
                        HStack(spacing: 6) {
                            if !isStatic { ProgressView().controlSize(.small) }
                            Text(tr("正在退出…", "Signing out…")).font(T.caption).foregroundStyle(P.ink2)
                        }
                        .accessibilityElement(children: .ignore)
                        .obLabel(tr("正在退出锐识账号", "Signing out of Raixis"))
                    } else {
                        Button(tr("退出登录", "Sign out")) {
                            state.signOutRaixis()
                        }
                        .buttonStyle(SeedActionLink(color: P.ink2))
                        .obControl(tr("退出锐识账号", "Sign out of Raixis"),
                                   hint: tr("清除本机保存的锐识登录状态。", "Sign out and clear your saved Raixis session on this Mac."))
                    }
                }
            }

        case .failed(let message):
            SeedCard(padding: 12, fill: P.negative, border: P.danger.opacity(0.32)) {
                VStack(alignment: .leading, spacing: 10) {
                    Label(message, systemImage: "exclamationmark.triangle.fill")
                        .font(T.callout.weight(.medium))
                        .lineSpacing(Theme.Leading.compact)
                        .foregroundStyle(P.danger)
                        .fixedSize(horizontal: false, vertical: true)
                        .obLabel(message)
                    HStack(spacing: 8) {
                        Button(tr("重试登录锐识账号", "Retry Raixis sign-in")) {
                            state.signInRaixis()
                        }
                        .buttonStyle(SeedPrimaryButton())
                        .obControl(tr("重试登录锐识账号", "Retry Raixis sign-in"),
                                   hint: tr("重新打开浏览器登录锐识账号。", "Try signing in to your Raixis account again."))
                        Button(tr("刷新状态", "Refresh")) {
                            state.refreshRaixisAccount(showError: true)
                        }
                        .buttonStyle(SeedSecondaryButton())
                        .obControl(tr("刷新锐识账号状态", "Refresh Raixis status"),
                                   hint: tr("重新检查锐识账号登录状态。", "Check your Raixis sign-in status again."))
                        Spacer(minLength: 0)
                    }
                }
            }
        }
    }
}
