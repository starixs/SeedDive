import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// Draft selections stay in this sheet. Dismissing the sheet never starts
/// capture, and new screens are never added to an existing selection.
struct DisplaySelectionView: View {
    @ObservedObject var state: AppState
    let layout: DisplayTopology
    let done: () -> Void
    @ViewState private var active: UInt32
    @ViewState private var selected: Set<UInt32>
    @ViewState private var changed = false

    init(state: AppState, layout: DisplayTopology, done: @escaping () -> Void) {
        self.state = state
        self.layout = layout
        self.done = done
        let current = state.sharedDisplayID.flatMap { layout.roots[$0] }
            ?? Displays.containing(Displays.pointer)?.id ?? layout.main
        let valid = layout.sources.contains(current) ? current : layout.main
        _active = ViewState(initialValue: valid)
        // An inferred pointer display is only a starting suggestion. Moving
        // the picker must never make it a new, checked reference display.
        _selected = ViewState(initialValue: state.linkedDisplays?.layout == layout
            ? Set(state.linkedDisplays?.sources ?? []) : [])
    }

    private func name(_ id: UInt32) -> String {
        let name = Displays.screen(for: id)?.localizedName ?? tr("显示器", "Display")
        let count = layout.group(id).count
        let mirrors = count > 1 ? tr(" · \(count) 台镜像", " · \(count) mirrored") : ""
        return "\(name) · \(id)" + mirrors
    }

    private var ordered: [UInt32] {
        [active] + layout.sources.filter { selected.contains($0) && $0 != active }
    }

    private var map: some View {
        let screens = layout.geometries
        let areas = screens.map { CGRect(x: $0.x, y: $0.y, width: $0.widthPt, height: $0.heightPt) }
        let bounds = areas.reduce(CGRect.null) { $0.union($1) }
        return GeometryReader { proxy in
            ForEach(screens, id: \.id) { d in
                DisplayOutline(area: Self.project(d, bounds: bounds, size: proxy.size),
                               index: ordered.firstIndex(of: d.id))
            }
        }
        .frame(height: 90)
        .accessibilityHidden(true)
    }

    static func project(_ display: DisplayGeometry, bounds: CGRect, size: CGSize) -> CGRect {
        let scale: CGFloat = min(size.width / max(1, bounds.width), size.height / max(1, bounds.height))
        let x = size.width / 2 + (CGFloat(display.x) - bounds.midX) * scale
        let y = size.height / 2 + (CGFloat(display.y) - bounds.midY) * scale
        let width = CGFloat(display.widthPt) * scale
        let height = CGFloat(display.heightPt) * scale
        return CGRect(x: x, y: y, width: width, height: height)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(tr("多屏联动", "Linked displays")).font(T.display).accessibilityAddTraits(.isHeader)
            map
            PreferenceRow(tr("操作屏", "Input display")) {
                SeedSelect(
                    tr("操作屏", "Input display"),
                    selection: $active,
                    options: layout.sources.map { SeedSelectOption($0, title: name($0)) }
                )
                .frame(width: 260)
            }
            Text(tr("第 1 屏接收操作。勾选的其他屏幕仅供读取，镜像只共享一次。",
                    "Screen 1 accepts input. Other checked screens are read-only. Mirrors share one view."))
                .font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(layout.sources, id: \.self) { id in
                        Toggle(isOn: Binding(get: { id == active || selected.contains(id) }, set: { on in
                            if on { selected.insert(id) } else { selected.remove(id) }
                        })) {
                            HStack {
                                Text(name(id)).lineLimit(1).truncationMode(.middle)
                                Spacer()
                                if let i = ordered.firstIndex(of: id) {
                                    Text(i == 0 ? tr("第 1 屏 · 操作", "1 · Input") : tr("第 \(i+1) 屏 · 只读", "\(i+1) · Read-only"))
                                        .foregroundStyle(i == 0 ? P.accent : P.ink2)
                                }
                            }
                        }.disabled(id == active || (ordered.count >= 64 && !selected.contains(id)))
                    }
                }.padding(.vertical, 2)
            }
            .frame(height: min(146, CGFloat(layout.sources.count) * 32 + 4))
            Text(state.shownRecipients.isEmpty
                ? tr("所选画面仅在本机处理。", "Selected views stay on this Mac.")
                : tr("所选屏幕的可见内容可能发给\(state.recipientNames)。实时音视频打开时会持续发送画面和一路麦克风声音。",
                     "Visible content may go to \(state.recipientNames). Live video streams selected views and one microphone."))
                .font(T.callout).fixedSize(horizontal: false, vertical: true)
            if state.usesSeedRealtime {
                Text(tr("实时音视频的前台和后台模式可直接执行操作，包括发送消息。建议先选择指导或预演。",
                        "Live video can act directly in foreground and background modes, including sending messages. Try Guide or Dry Run first."))
                    .font(T.callout).foregroundStyle(P.hold).fixedSize(horizontal: false, vertical: true)
            }
            if ordered.count > 64 {
                Text(tr("最多可共享 64 个画面，请取消一块参考屏。", "Uncheck a reference screen to share at most 64 views."))
                    .foregroundStyle(P.danger)
            }
            if changed {
                Text(tr("布局已改变，请关闭后重新选择。", "Layout changed. Close and select again."))
                    .foregroundStyle(P.danger)
            }
            Divider()
            HStack {
                Button(tr("取消", "Cancel"), action: done).keyboardShortcut(.cancelAction)
                Spacer()
                Button(tr("确认共享 \(ordered.count) 个画面", "Share \(ordered.count) views")) {
                    guard Displays.inventory() == layout else { changed = true; return }
                    state.selectDisplays(layout, active: active, references: Array(ordered.dropFirst()))
                    done()
                }
                .buttonStyle(SeedPrimaryButton(large: true))
                .disabled(changed || ordered.count > 64)
            }
        }
        .font(T.body).foregroundStyle(P.ink).tint(P.accent)
        .padding(24).frame(width: 474).background(P.surface)
    }
}

private struct DisplayOutline: View {
    let area: CGRect
    let index: Int?

    var body: some View {
        let tint: Color = index == 0 ? P.accent : P.ink2
        let fill: Double = index == nil ? 0.03 : 0.12
        let border: Double = index == nil ? 0.3 : 1
        return ZStack {
            RoundedRectangle(cornerRadius: 5).fill(tint.opacity(fill))
            RoundedRectangle(cornerRadius: 5).stroke(tint.opacity(border), lineWidth: 1.5)
            if let index, area.width > 26, area.height > 22 {
                Text(String(index + 1)).font(T.label).foregroundStyle(tint)
            }
        }
        .frame(width: max(1, area.width - 5), height: max(1, area.height - 5))
        .position(x: area.midX, y: area.midY)
    }
}
