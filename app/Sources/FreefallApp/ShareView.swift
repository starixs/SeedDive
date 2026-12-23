import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

extension AppState {
    var sharingScope: String {
        if captureMode == .screen {
            if reviewDisplays { return tr("请重新确认共享范围", "Review sharing") }
            if let linkedDisplays {
                let n = linkedDisplays.sources.count - 1
                return tr("操作屏 \(linkedDisplays.foreground) 和 \(n) 块只读参考屏",
                          "Input display \(linkedDisplays.foreground) and \(n) read-only displays")
            }
            return sharedDisplayID.map { tr("显示器 \($0)", "Display \($0)") } ?? tr("整个屏幕", "Entire screen")
        }
        guard let app = sharedApp else { return tr("请选择要共享的应用", "Choose an app to share") }
        return tr("仅共享「\(app)」", "Share only \(app)")
    }
}

struct SharingControls: View {
    @ObservedObject var state: AppState
    let apps: [String]
    var onRefreshApps: (() -> Void)? = nil
    @ViewState private var layout: DisplayTopology?
    private struct Draft: Identifiable {
        let id = UUID()
        let layout: DisplayTopology
    }
    @ViewState private var draft: Draft?
    private var screens: [UInt32] { layout?.sources ?? [] }
    @Environment(\.onboardingStatic) private var isStatic

    private func name(_ id: UInt32?) -> String {
        guard let id else { return tr("开始共享时鼠标所在屏幕", "Pointer screen at start") }
        let title = Displays.screen(for: id)?.localizedName ?? tr("未连接", "Disconnected")
        return "\(title) · \(id)"
    }

    var body: some View {
        SetupSegments(label: tr("共享范围", "Sharing scope"), options: [
            (CaptureMode.screen, tr("整个屏幕", "Entire screen")),
            (CaptureMode.app, tr("仅一个应用", "One app"))
        ], selection: $state.captureMode)
        .onAppear { if !isStatic { layout = Displays.inventory() } }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didChangeScreenParametersNotification)) { _ in
            if !isStatic { layout = Displays.inventory() }
        }
        if state.captureMode == .app {
            PreferenceRow(tr("共享应用", "App to share")) {
                let prompt = tr("选择应用", "Choose an app")
                SeedSelect(
                    tr("共享应用", "App to share"),
                    selection: $state.privateApp,
                    options: SettingsView.appSelectOptions(apps: apps, emptyTitle: prompt, selection: state.privateApp),
                    placeholder: prompt,
                    fallbackTitle: state.privateApp.isEmpty ? nil : state.privateApp,
                    emptyText: tr("未检测到正在运行的应用", "No running apps found"),
                    onOpen: onRefreshApps
                )
                .frame(width: 240)
                .accessibilityLabel(tr("选择仅共享的应用", "App to share in Private mode"))
            }
        } else if state.linkedDisplays == nil && !state.reviewDisplays && (screens.count > 1 || state.sharedDisplayID != nil) {
            PreferenceRow(tr("共享显示器", "Display to share")) {
                let displayOptions: [SeedSelectOption<UInt32?>] = {
                    var list: [SeedSelectOption<UInt32?>] = [SeedSelectOption(nil, title: name(nil))]
                    list += screens.map { SeedSelectOption(Optional($0), title: name($0)) }
                    if let id = state.sharedDisplayID, !screens.contains(id) {
                        list.append(SeedSelectOption(Optional(id), title: name(id), isDisabled: true))
                    }
                    return list
                }()
                SeedSelect(tr("共享显示器", "Display to share"), selection: $state.sharedDisplayID, options: displayOptions)
                    .frame(width: 260)
            }
        }
        if state.captureMode == .screen, let layout,
           layout.members.count > 1 || state.reviewDisplays || state.linkedDisplays != nil {
            PreferenceRow(tr("多屏联动", "Linked displays")) {
                Button(state.linkedDisplays == nil ? tr("选择共享屏幕…", "Select displays…") : tr("调整共享范围…", "Edit selection…")) {
                    draft = Draft(layout: layout)
                }
                .sheet(item: $draft) { snapshot in
                    DisplaySelectionView(state: state, layout: snapshot.layout) { draft = nil }
                }
            }
            if layout.members.count > layout.sources.count || state.linkedDisplays != nil {
                Text(tr("\(layout.members.count) 台显示器，\(layout.sources.count) 个独立画面。镜像只采集一次。",
                        "\(layout.members.count) displays, \(layout.sources.count) distinct views. Mirrors share one capture."))
                    .font(T.callout).foregroundStyle(P.ink2)
            }
        }
    }
}

struct DisclosureView: View {
    @ObservedObject var state: AppState
    var done: () -> Void = {}

    @ViewState private var apps: [String] = []
    @Environment(\.onboardingStatic) private var isStatic

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 24) {
                    Text(tr("确认共享范围", "Review sharing"))
                        .font(T.display).accessibilityAddTraits(.isHeader)
                    PreferenceGroup(tr("共享范围", "Sharing scope"), icon: "macwindow") {
                        SharingControls(state: state, apps: apps) {
                            if !isStatic { apps = SettingsView.appChoices(state.privateApp) }
                        }
                        Text(state.captureMode == .app || state.linkedDisplays != nil || state.reviewDisplays ? state.sendingText :
                                tr("会共享当前显示器的可见窗口。要缩小范围，请选「仅一个应用」。",
                                   "Visible windows on the current display may be included. Choose One app to limit sharing."))
                            .font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
                    }
                    PreferenceGroup(tr("数据接收方", "Recipients"), icon: "lock.shield") {
                        Text(state.shownRecipients.isEmpty ? tr("仅这台 Mac", "Only this Mac") : state.recipientNames)
                            .font(.system(size: 17, weight: .semibold)).foregroundStyle(P.accent)
                        Text(state.disclosureText).font(T.body).lineSpacing(4).foregroundStyle(P.ink)
                            .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                        if let new = state.disclosureNewLine {
                            Label(new, systemImage: "plus.circle").font(T.label).foregroundStyle(P.hold)
                        }
                    }
                }.padding(24)
            }.scrollBounceBehavior(.basedOnSize)
            Rectangle().fill(P.hairline).frame(height: 1)
            HStack(spacing: 16) {
                Text(state.sharingScope).font(T.callout).lineLimit(2).truncationMode(.middle)
                    .foregroundStyle(state.needsTarget ? P.hold : P.ink2)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 0)
                Button(tr("确认共享并继续", "Confirm sharing")) {
                    state.acceptDisclosure()
                    done()
                }.buttonStyle(SeedPrimaryButton(large: true))
                    .fixedSize().disabled(state.needsTarget)
            }
            .padding(.horizontal, 24).padding(.vertical, 16)
        }
        .frame(width: 510, height: 508, alignment: .topLeading)
        .onAppear { apps = isStatic ? [state.privateApp].filter { !$0.isEmpty } : SettingsView.appChoices(state.privateApp) }
        .font(T.body).foregroundStyle(P.ink).tint(P.accent).background(P.surface)
    }
}
