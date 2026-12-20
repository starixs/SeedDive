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
        _selected = ViewState(initialValue: state.linkedDisplays?.layout == layout
            ? Set(state.linkedDisplays?.sources ?? [valid]) : [valid])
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
        let bounds = layout.geometries.reduce(CGRect.null) {
            $0.union(CGRect(x: $1.x, y: $1.y, width: $1.widthPt, height: $1.heightPt))
        }
        return GeometryReader { proxy in
            let scale = min(proxy.size.width / max(1, bounds.width), proxy.size.height / max(1, bounds.height))
            ForEach(layout.geometries, id: \.id) { d in
                let n = ordered.firstIndex(of: d.id)
                let color = active == d.id ? P.accent : P.ink2
                RoundedRectangle(cornerRadius: 5)
                    .fill(color.opacity(n == nil ? 0.03 : 0.12))
                    .overlay(RoundedRectangle(cornerRadius: 5).stroke(color.opacity(n == nil ? 0.3 : 1), lineWidth: 1.5))
                    .overlay {
                        if let n, d.widthPt * scale > 26, d.heightPt * scale > 22 {
                            Text(String(n + 1)).font(T.label).foregroundStyle(color)
                        }
                    }
                    .frame(width: max(1, d.widthPt * scale - 5), height: max(1, d.heightPt * scale - 5))
                    .position(x: proxy.size.width / 2 + (d.x + d.widthPt / 2 - bounds.midX) * scale,
                              y: proxy.size.height / 2 + (d.y + d.heightPt / 2 - bounds.midY) * scale)
            }
        }
        .frame(height: 90)
        .accessibilityHidden(true)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(tr("多屏联动", "Linked displays")).font(T.display).accessibilityAddTraits(.isHeader)
            map
            Picker(tr("操作屏", "Input display"), selection: Binding(get: { active }, set: { id in
                active = id
                selected.insert(id)
            })) {
                ForEach(layout.sources, id: \.self) { id in Text(name(id)).tag(id) }
            }
            Text(tr("第 1 屏接收操作。勾选的其他屏幕仅供读取，镜像只共享一次。",
                    "Screen 1 accepts input. Other checked screens are read-only. Mirrors share one view."))
                .font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(layout.sources, id: \.self) { id in
                        Toggle(isOn: Binding(get: { selected.contains(id) }, set: { on in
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
                        }.disabled(id == active || (selected.count >= 64 && !selected.contains(id)))
                    }
                }.padding(.vertical, 2)
            }
            .frame(height: min(146, CGFloat(layout.sources.count) * 32 + 4))
            Text(state.shownRecipients.isEmpty
                ? tr("所选画面仅在本机处理。", "Selected views stay on this Mac.")
                : tr("所选屏幕的可见内容可能发给\(state.recipientNames)。实时音视频打开时会持续发送画面和一路麦克风声音。",
                     "Visible content may go to \(state.recipientNames). Live video streams selected views and one microphone."))
                .font(T.callout).fixedSize(horizontal: false, vertical: true)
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
                .disabled(changed)
            }
        }
        .font(T.body).foregroundStyle(P.ink).tint(P.accent)
        .padding(24).frame(width: 474).background(P.surface)
    }
}
