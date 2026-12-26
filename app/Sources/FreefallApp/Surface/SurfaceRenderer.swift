import FreefallClient
import FreefallCore
import SwiftUI

private typealias R = Theme.Radius

/// Native SwiftUI renderer for StarDive's whitelisted Catalog v1 micro-surfaces
/// (10 primitives: Column, Row, Text, Badge, Countdown, Stopwatch, Checklist, KeyValue, ChoiceList, Button).
/// Strictly adheres to StarDive's design tokens and never executes arbitrary code.
struct SurfaceView: View {
    let entry: SurfaceStore.Entry
    @ObservedObject var store: SurfaceStore
    var compact: Bool = false

    @Environment(\.accessibilityReduceMotion) private var reducedMotion

    var body: some View {
        renderNode(entry.surface.rootID)
            .accessibilityElement(children: .contain)
            .accessibilityLabel(entry.surface.fallbackText)
    }

    private func renderNode(_ id: String) -> AnyView {
        guard let node = entry.surface.nodes[id] else {
            return AnyView(EmptyView())
        }
        switch node {
        case .column(_, let children, let gap):
            let spacing: CGFloat = gap == .md ? 10 : 6
            return AnyView(
                VStack(alignment: .leading, spacing: spacing) {
                    ForEach(children, id: \.self) { cid in
                        renderNode(cid)
                    }
                }
            )

        case .row(_, let children, let gap, let justify):
            let spacing: CGFloat = gap == .md ? 10 : 6
            return AnyView(
                HStack(alignment: .center, spacing: spacing) {
                    if justify == .end { Spacer(minLength: 0) }
                    ForEach(Array(children.enumerated()), id: \.element) { idx, cid in
                        if justify == .between && idx > 0 { Spacer(minLength: 6) }
                        renderNode(cid)
                    }
                    if justify == .start { Spacer(minLength: 0) }
                }
            )

        case .text(_, let textValue, let style):
            let resolved = textValue.resolve(in: entry.surface.data)
            return AnyView(
                Text(resolved)
                    .font(font(for: style))
                    .foregroundStyle(color(for: style))
                    .lineSpacing(style == .body ? Theme.Leading.compact : 2)
                    .fixedSize(horizontal: false, vertical: true)
            )

        case .badge(_, let textValue, let tone):
            let resolved = textValue.resolve(in: entry.surface.data)
            let colors = badgeColors(for: tone)
            return AnyView(
                Text(resolved)
                    .font(T.caption)
                    .foregroundStyle(colors.fg)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 3)
                    .background(colors.bg, in: Capsule())
            )

        case .countdown(let cid, _, _, let label, _, _):
            let state = entry.countdowns[cid]
            return AnyView(CountdownWidgetView(
                label: label ?? tr("倒计时", "Countdown"),
                state: state,
                compact: compact,
                reducedMotion: reducedMotion
            ))

        case .stopwatch(let cid, let label, _):
            let state = entry.stopwatches[cid]
            return AnyView(StopwatchWidgetView(
                label: label ?? tr("计时", "Stopwatch"),
                state: state,
                compact: compact,
                reducedMotion: reducedMotion
            ))

        case .checklist(let cid, let title, let items):
            let checkedMap = entry.checklistChecked[cid] ?? [:]
            return AnyView(ChecklistWidgetView(
                title: title,
                items: items,
                checkedMap: checkedMap,
                compact: compact
            ) { itemID in
                guard store.isCurrent(entry) else { return }
                store.toggleChecklistItem(surfaceID: entry.id, componentID: cid, itemID: itemID)
            })

        case .keyValue(_, let items):
            return AnyView(KeyValueWidgetView(
                items: items,
                data: entry.surface.data,
                compact: compact,
                onCopy: { if store.isCurrent(entry) { store.copyValue($0) } },
                onInsert: { if store.isCurrent(entry) { store.insertValue($0) } }
            ))

        case .choiceList(_, let items, let actionName):
            return AnyView(ChoiceListWidgetView(
                items: items,
                compact: compact
            ) { item, index in
                guard store.isCurrent(entry) else { return }
                store.selectChoice(surfaceID: entry.id, action: actionName, item: item, index: index)
            })

        case .button(_, let label, let tone, let localOp, let action):
            return AnyView(SurfaceButtonView(
                label: dynamicButtonLabel(base: label, localOp: localOp),
                systemImage: dynamicButtonIcon(localOp: localOp),
                tone: tone,
                compact: compact
            ) {
                guard store.isCurrent(entry) else { return }
                if let localOp {
                    let effectiveOp: SurfaceLocalOp
                    if localOp.op == .togglePause, entry.countdowns[localOp.target]?.isFinished == true {
                        effectiveOp = SurfaceLocalOp(target: localOp.target, op: .reset)
                    } else {
                        effectiveOp = localOp
                    }
                    store.performLocalOp(effectiveOp, surfaceID: entry.id)
                } else if let action {
                    store.triggerAction(action, surfaceID: entry.id)
                }
            })
        }
    }

    private func dynamicButtonLabel(base: String, localOp: SurfaceLocalOp?) -> String {
        guard let localOp else { return base }
        if localOp.op == .togglePause {
            if let state = entry.countdowns[localOp.target] {
                if state.isFinished { return tr("重来", "Reset") }
                return state.isPaused ? tr("继续", "Resume") : base
            }
            if let sw = entry.stopwatches[localOp.target] {
                return sw.isPaused ? tr("继续", "Resume") : base
            }
        }
        return base
    }

    private func dynamicButtonIcon(localOp: SurfaceLocalOp?) -> String? {
        guard let localOp else { return nil }
        switch localOp.op {
        case .togglePause:
            if let state = entry.countdowns[localOp.target] {
                if state.isFinished { return "arrow.counterclockwise" }
                return state.isPaused ? "play.fill" : "pause.fill"
            }
            if let sw = entry.stopwatches[localOp.target] {
                return sw.isPaused ? "play.fill" : "pause.fill"
            }
            return "pause.fill"
        case .reset:
            return "arrow.counterclockwise"
        case .dismiss:
            return "xmark"
        }
    }

    private func font(for style: SurfaceTextStyle) -> Font {
        switch style {
        case .title: return T.headline
        case .body: return T.body
        case .caption: return T.caption
        case .mono: return T.monoStrong
        }
    }

    private func color(for style: SurfaceTextStyle) -> Color {
        switch style {
        case .title, .mono: return P.ink
        case .body: return P.ink2
        case .caption: return P.ink3
        }
    }

    private func badgeColors(for tone: SurfaceBadgeTone) -> (fg: Color, bg: Color) {
        switch tone {
        case .neutral: return (P.ink2, P.quiet)
        case .info: return (P.accent, P.tint)
        case .success: return (P.success, P.positive)
        case .warning: return (P.hold, P.warning)
        case .danger: return (P.danger, P.negative)
        }
    }
}

private struct CountdownWidgetView: View {
    let label: String
    let state: CountdownState?
    let compact: Bool
    let reducedMotion: Bool

    var body: some View {
        let finished = state?.isFinished ?? false
        let paused = state?.isPaused ?? false
        let clock = state?.formattedClock ?? "00:00"
        let progress = state?.progress ?? 0

        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Image(systemName: finished ? "bell.badge.fill" : (paused ? "pause.circle.fill" : "timer"))
                    .font(.system(size: compact ? 13 : 14, weight: .semibold))
                    .foregroundStyle(finished ? P.hold : (paused ? P.ink3 : P.brand))
                Text(clock)
                    .font(.system(size: compact ? 20 : 24, weight: .semibold, design: .monospaced))
                    .monospacedDigit()
                    .foregroundStyle(finished ? P.holdDeep : P.ink)
                    .contentTransition(reducedMotion ? .identity : .numericText())
                Text(finished ? tr("时间到", "Time's up") : label)
                    .font(T.caption)
                    .foregroundStyle(finished ? P.hold : P.ink2)
                    .lineLimit(1)
            }
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    Capsule()
                        .fill(finished ? P.warning : P.tray)
                    Capsule()
                        .fill(finished ? P.hold : (paused ? P.ink3 : P.brand))
                        .frame(width: max(0, geo.size.width * (finished ? 1 : progress)))
                        .animation(reducedMotion ? nil : .linear(duration: 0.1), value: progress)
                }
            }
            .frame(height: 3.5)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(finished ? "\(label) \(tr("时间到", "Time's up"))" : "\(label) \(clock)")
    }
}

private struct StopwatchWidgetView: View {
    let label: String
    let state: StopwatchState?
    let compact: Bool
    let reducedMotion: Bool

    var body: some View {
        let paused = state?.isPaused ?? true
        let clock = state?.formattedClock ?? "00:00"

        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: paused ? "pause.circle.fill" : "stopwatch.fill")
                .font(.system(size: compact ? 13 : 14, weight: .semibold))
                .foregroundStyle(paused ? P.ink3 : P.success)
            Text(clock)
                .font(.system(size: compact ? 20 : 24, weight: .semibold, design: .monospaced))
                .monospacedDigit()
                .foregroundStyle(P.ink)
                .contentTransition(reducedMotion ? .identity : .numericText())
            Text(label)
                .font(T.caption)
                .foregroundStyle(P.ink2)
                .lineLimit(1)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(label) \(clock)")
    }
}

private struct ChecklistWidgetView: View {
    let title: String?
    let items: [SurfaceChecklistItem]
    let checkedMap: [String: Bool]
    let compact: Bool
    let onToggle: (String) -> Void

    var body: some View {
        let doneCount = items.filter { checkedMap[$0.id] ?? $0.checked }.count

        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                if let title, !title.isEmpty {
                    Text(title)
                        .font(T.headline)
                        .foregroundStyle(P.ink)
                        .lineLimit(1)
                }
                Spacer(minLength: 4)
                Text("\(doneCount)/\(items.count)")
                    .font(T.monoStrong)
                    .foregroundStyle(doneCount == items.count ? P.success : P.ink3)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(doneCount == items.count ? P.positive : P.quiet, in: Capsule())
            }
            VStack(alignment: .leading, spacing: 5) {
                ForEach(items) { item in
                    let isDone = checkedMap[item.id] ?? item.checked
                    Button { onToggle(item.id) } label: {
                        HStack(alignment: .top, spacing: 8) {
                            Image(systemName: isDone ? "checkmark.circle.fill" : "circle")
                                .font(.system(size: 14, weight: .medium))
                                .foregroundStyle(isDone ? P.success : P.ink3)
                                .padding(.top, 1)
                            Text(item.text)
                                .font(compact ? T.callout : T.body)
                                .foregroundStyle(isDone ? P.ink3 : P.ink)
                                .strikethrough(isDone, color: P.ink3)
                                .multilineTextAlignment(.leading)
                                .fixedSize(horizontal: false, vertical: true)
                            Spacer(minLength: 0)
                        }
                        .padding(.vertical, 2)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("\(item.text), \(isDone ? tr("已完成", "Completed") : tr("未完成", "Pending"))")
                }
            }
        }
    }
}

private struct KeyValueWidgetView: View {
    let items: [SurfaceKeyValueItem]
    let data: JSONValue?
    let compact: Bool
    let onCopy: (String) -> Void
    let onInsert: (String) -> Void

    @ViewState private var copiedIndex: Int?

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ForEach(Array(items.enumerated()), id: \.offset) { idx, item in
                let value = item.value.resolve(in: data)
                HStack(alignment: .center, spacing: 8) {
                    VStack(alignment: .leading, spacing: 1) {
                        Text(item.label)
                            .font(T.caption)
                            .foregroundStyle(P.ink3)
                            .lineLimit(1)
                        Text(value)
                            .font(compact ? T.callout : T.body)
                            .foregroundStyle(P.ink)
                            .textSelection(.enabled)
                            .lineLimit(2)
                    }
                    Spacer(minLength: 6)
                    HStack(spacing: 4) {
                        if item.copyable {
                            let isCopied = copiedIndex == idx
                            Button {
                                onCopy(value)
                                copiedIndex = idx
                                DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) {
                                    if copiedIndex == idx { copiedIndex = nil }
                                }
                            } label: {
                                HStack(spacing: 3) {
                                    Image(systemName: isCopied ? "checkmark" : "doc.on.doc")
                                        .font(.system(size: 10.5, weight: .semibold))
                                    Text(isCopied ? tr("已复制", "Copied") : tr("复制", "Copy"))
                                        .font(T.caption)
                                }
                                .foregroundStyle(isCopied ? P.success : P.ink)
                                .padding(.horizontal, 8)
                                .frame(minHeight: 24)
                                .background(isCopied ? P.positive : P.elevated, in: RoundedRectangle(cornerRadius: R.button, style: .continuous))
                                .overlay(
                                    RoundedRectangle(cornerRadius: R.button, style: .continuous)
                                        .strokeBorder(isCopied ? P.success.opacity(0.4) : P.hairlineStrong, lineWidth: 0.75)
                                )
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel("\(tr("复制", "Copy")) \(item.label)")
                        }
                        if item.insertable {
                            Button { onInsert(value) } label: {
                                HStack(spacing: 3) {
                                    Image(systemName: "text.insert")
                                        .font(.system(size: 10.5, weight: .semibold))
                                    Text(tr("填入", "Insert"))
                                        .font(T.caption)
                                }
                                .foregroundStyle(P.inkInverse)
                                .padding(.horizontal, 8)
                                .frame(minHeight: 24)
                                .background(P.brand, in: RoundedRectangle(cornerRadius: R.button, style: .continuous))
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel("\(tr("填入", "Insert")) \(item.label)")
                        }
                    }
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(P.surfaceSunken, in: RoundedRectangle(cornerRadius: R.tray, style: .continuous))
                .overlay(
                    RoundedRectangle(cornerRadius: R.tray, style: .continuous)
                        .strokeBorder(P.hairline, lineWidth: 0.75)
                )
            }
        }
    }
}

private struct ChoiceListWidgetView: View {
    let items: [SurfaceChoiceItem]
    let compact: Bool
    let onSelect: (SurfaceChoiceItem, Int) -> Void

    @ViewState private var hoveredID: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ForEach(Array(items.enumerated()), id: \.element.id) { idx, item in
                let hovered = hoveredID == item.id
                Button { onSelect(item, idx + 1) } label: {
                    HStack(alignment: .center, spacing: 9) {
                        Text("\(idx + 1)")
                            .font(T.monoStrong)
                            .foregroundStyle(hovered ? P.inkInverse : P.accent)
                            .frame(width: 22, height: 22)
                            .background(hovered ? P.brand : P.tint, in: Circle())
                        VStack(alignment: .leading, spacing: 1) {
                            Text(item.title)
                                .font(compact ? T.label : T.headline)
                                .foregroundStyle(P.ink)
                                .lineLimit(1)
                            if let subtitle = item.subtitle, !subtitle.isEmpty {
                                Text(subtitle)
                                    .font(T.caption)
                                    .foregroundStyle(P.ink2)
                                    .lineLimit(1)
                            }
                        }
                        Spacer(minLength: 6)
                        if let badge = item.badge, !badge.isEmpty {
                            Text(badge)
                                .font(T.caption)
                                .foregroundStyle(P.accent)
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2)
                                .background(P.tint, in: Capsule())
                        }
                        Image(systemName: "chevron.right")
                            .font(.system(size: 10.5, weight: .semibold))
                            .foregroundStyle(P.ink3)
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 8)
                    .background(hovered ? P.tint.opacity(0.65) : P.surfaceSunken, in: RoundedRectangle(cornerRadius: R.tray, style: .continuous))
                    .overlay(
                        RoundedRectangle(cornerRadius: R.tray, style: .continuous)
                            .strokeBorder(hovered ? P.accent.opacity(0.55) : P.hairline, lineWidth: 0.75)
                    )
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .onHover { inside in hoveredID = inside ? item.id : (hoveredID == item.id ? nil : hoveredID) }
                .accessibilityLabel("\(idx + 1). \(item.title)")
            }
        }
    }
}

private struct SurfaceButtonView: View {
    let label: String
    let systemImage: String?
    let tone: SurfaceButtonTone
    let compact: Bool
    let action: () -> Void

    var body: some View {
        let colors = buttonColors
        Button(action: action) {
            HStack(spacing: 4) {
                if let systemImage {
                    Image(systemName: systemImage)
                        .font(.system(size: compact ? 10.5 : 11.5, weight: .semibold))
                }
                if !(compact && systemImage == "xmark") {
                    Text(label)
                        .font(compact ? T.caption : T.label)
                        .lineLimit(1)
                }
            }
            .foregroundStyle(colors.fg)
            .padding(.horizontal, compact && systemImage == "xmark" ? 7 : 10)
            .frame(minHeight: compact ? 26 : 30)
            .background(colors.bg, in: RoundedRectangle(cornerRadius: R.button, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: R.button, style: .continuous)
                    .strokeBorder(colors.border, lineWidth: 0.75)
            )
        }
        .buttonStyle(.plain)
        .accessibilityLabel(label)
    }

    private var buttonColors: (fg: Color, bg: Color, border: Color) {
        switch tone {
        case .primary:
            return (P.inkInverse, P.brand, Color.clear)
        case .secondary:
            return (P.ink, P.elevated, P.hairlineStrong)
        case .danger:
            return (P.danger, P.negative, P.danger.opacity(0.35))
        }
    }
}
