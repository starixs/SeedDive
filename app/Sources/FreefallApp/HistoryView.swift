import FreefallClient
import FreefallCore
import SwiftUI

extension TaskRecord {
    var statusTitle: String {
        if needsInput == true { return tr("等你回答", "Needs an answer") }
        guard SeedLanguage.chinese else { return historyStatus.label }
        switch state {
        case "active": return "进行中"
        case "queued": return "排队中"
        case "done": return "已完成"
        case "stopped": return "已停止"
        case "interrupted": return "已中断"
        default: return "未知状态"
        }
    }
    var modeTitle: String { InputMode(rawValue: mode)?.title ?? mode }
}

extension TaskRecord {
    var historyResult: String {
        let replies = steps.compactMap(\.result).filter { !$0.isEmpty }
        var lines = notes.filter { !$0.isEmpty }
        if let last = replies.last, !lines.contains(last) { lines.append(last) }
        return lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var historyApps: [String] {
        var seen = Set<String>()
        return steps.compactMap(\.applicationName).filter { seen.insert($0).inserted }
    }
}

struct HistoryTiming {
    let values: [Double]
    let waiting: Double
    init(_ step: Step) {
        values = [step.see, step.send, step.think, step.act, step.app, step.check].map {
            guard let v = $0, v.isFinite else { return 0 }
            return max(0, v)
        }
        waiting = min(values[3], max(0, step.waitedMs ?? 0))
    }
    var total: Double { values.reduce(0, +) }
    var segments: [Double] {
        [values[0], values[1], values[2], values[3] - waiting, waiting, values[4], values[5]]
    }
}

struct HistoryView: View {
    @ObservedObject var state: AppState
    @ViewState var selection: String?
    @ViewState var query = ""
    @ViewState var hover: String?
    @ViewState var copyFeedback: String?

    private static func searchTerm(_ query: String) -> String { query.trimmingCharacters(in: .whitespacesAndNewlines) }

    static func filter(_ tasks: [TaskRecord], matching query: String) -> [TaskRecord] {
        let term = searchTerm(query)
        return term.isEmpty ? tasks : tasks.filter { task in
            ([task.title, task.historyResult] + task.historyApps).contains { $0.localizedCaseInsensitiveContains(term) }
        }
    }

    static func detailTask(from tasks: [TaskRecord], matching query: String, selection: String?) -> TaskRecord? {
        let visible = filter(tasks, matching: query)
        return visible.first { $0.id == selection } ?? visible.first { $0.state != "active" } ?? visible.first
    }

    private func groups(for tasks: [TaskRecord]) -> [(String, [TaskRecord])] {
        let cal = Calendar.current
        var today: [TaskRecord] = [], yesterday: [TaskRecord] = [], earlier: [TaskRecord] = []
        for task in tasks {
            if cal.isDateInToday(task.started) { today.append(task) }
            else if cal.isDateInYesterday(task.started) { yesterday.append(task) }
            else { earlier.append(task) }
        }
        return [(tr("今天", "Today"), today), (tr("昨天", "Yesterday"), yesterday), (tr("更早", "Earlier"), earlier)]
            .filter { !$0.1.isEmpty }
    }

    var body: some View {
        let visible = Self.detailTask(from: state.tasks, matching: query, selection: selection)
        HStack(spacing: 0) {
            index(visible?.id)
            Rectangle().fill(P.hairline).frame(width: 0.75)
            if let task = visible {
                detail(task).id(task.id)
            } else { empty }
        }
        .frame(width: 976, height: 640)
        .ignoresSafeArea().foregroundStyle(P.ink).tint(P.brand).background(P.surface)
        .onAppear { if selection == nil { selection = visible?.id } }
        .onChange(of: visible?.id) { _, _ in copyFeedback = nil }
    }

    private func index(_ selected: String?) -> some View {
        let visible = Self.filter(state.tasks, matching: query)
        let groups = groups(for: visible)
        let completed = visible.filter(\.landed).count
        return VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 8) {
                SeedMark(size: 22)
                Text(tr("任务记录", "History")).font(.system(size: 18, weight: .semibold)).tracking(-0.2).accessibilityAddTraits(.isHeader)
                Spacer()
                if !Self.searchTerm(query).isEmpty {
                    Text(tr("\(visible.count) 条结果", "\(visible.count) \(visible.count == 1 ? "match" : "matches")"))
                        .font(T.caption).foregroundStyle(P.ink2).monospacedDigit()
                } else if completed > 0 {
                    Text(tr("已完成 \(completed)/\(visible.count)", "\(completed) of \(visible.count) done"))
                        .font(T.caption).foregroundStyle(P.ink2).monospacedDigit()
                } else if !visible.isEmpty {
                    Text("\(visible.count)").font(T.caption).foregroundStyle(P.ink2).monospacedDigit()
                }
            }.padding(.horizontal, 16).padding(.top, 36)
            HStack(spacing: 8) {
                Image(systemName: "magnifyingglass").font(.system(size: 12.5, weight: .medium)).foregroundStyle(P.ink3)
                TextField(tr("搜索任务", "Search tasks"), text: $query).textFieldStyle(.plain).font(T.body)
                    .accessibilityLabel(tr("搜索任务", "Search tasks"))
                if !query.isEmpty {
                    Button { query = "" } label: { Image(systemName: "xmark.circle.fill") }
                        .buttonStyle(SeedIconButton(size: 20)).accessibilityLabel(tr("清除搜索", "Clear search"))
                }
            }
            .padding(.horizontal, 12)
            .frame(height: 36)
            .background(P.elevated, in: RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous).stroke(P.hairlineStrong, lineWidth: 0.75))
            .shadow(color: P.shadowPaper, radius: 1, y: 1)
            .padding(.horizontal, 12)
            ScrollViewReader { reader in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 4) {
                        ForEach(groups, id: \.0) { group in
                            Text(group.0).font(T.caption).foregroundStyle(P.ink3).padding(.leading, 8)
                                .padding(.top, 12).padding(.bottom, 4).accessibilityAddTraits(.isHeader)
                            ForEach(group.1) { task in row(task, selected: selected == task.id) }
                        }
                    }.padding(.horizontal, 12).padding(.bottom, 16)
                }
                .scrollBounceBehavior(.basedOnSize)
                .onMoveCommand { direction in
                    guard direction == .up || direction == .down else { return }
                    let records = groups.flatMap(\.1)
                    guard let i = records.firstIndex(where: { $0.id == selected }) else { return }
                    selection = records[max(0, min(records.count - 1, i + (direction == .up ? -1 : 1)))].id
                }
                .onChange(of: selection) { _, id in
                    if let id { reader.scrollTo(id) }
                }
            }
        }.frame(width: 280).background(P.surfaceSunken)
    }

    func row(_ task: TaskRecord, selected: Bool) -> some View {
        let shape = RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous)
        return Button { selection = task.id } label: {
            HStack(alignment: .top, spacing: 8) {
                historyMark(task, on: selected ? P.elevated : hover == task.id ? P.quiet : P.surfaceSunken)
                VStack(alignment: .leading, spacing: 4) {
                    Text(task.title).font(.system(size: 13, weight: selected ? .semibold : .medium))
                        .foregroundStyle(P.ink).lineLimit(1).truncationMode(.middle)
                    HStack(spacing: 4) {
                        Text(task.started.formatted(date: .omitted, time: .shortened)).monospacedDigit()
                        Text("·").foregroundStyle(P.ink3)
                        Text(status(task)).foregroundStyle(isWaiting(task) ? P.hold : P.ink2)
                        Text("·").foregroundStyle(P.ink3)
                        Text(task.modeTitle).lineLimit(1).layoutPriority(-1)
                        Spacer(minLength: 1)
                    }.font(T.caption).foregroundStyle(P.ink2).lineLimit(1)
                }
            }
            .padding(.horizontal, 10).padding(.vertical, 10).frame(maxWidth: .infinity, alignment: .leading)
            .background {
                if selected {
                    shape.fill(P.elevated)
                        .shadow(color: P.shadowPaper, radius: 3, y: 1)
                    shape.stroke(P.hairline, lineWidth: 0.75)
                } else if hover == task.id {
                    shape.fill(P.quiet)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain).onHover { hover = $0 ? task.id : nil }.help(task.title)
        .accessibilityElement(children: .combine).accessibilityValue(status(task))
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    var empty: some View {
        let noTasks = Self.searchTerm(query).isEmpty
        return VStack(spacing: 16) {
            Image(systemName: noTasks ? "clock" : "magnifyingglass")
                .font(.system(size: 20, weight: .medium))
                .foregroundStyle(P.ink2)
                .frame(width: 48, height: 48)
                .background(P.surfaceSunken, in: RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous).stroke(P.hairline, lineWidth: 0.75))
                .accessibilityHidden(true)
            Text(noTasks ? tr("还没有任务记录", "No tasks yet") : tr("没有匹配的任务", "No matching tasks"))
                .font(T.title).foregroundStyle(P.ink)
            if noTasks, let key = state.workingPrimaryVoiceShortcut {
                HStack(spacing: 8) {
                    Text(tr("按", "Press")).font(T.callout).foregroundStyle(P.ink2)
                    SeedKeycap(text: key.display)
                    Text(tr("唤起小岛", "to open Agent Island")).font(T.callout).foregroundStyle(P.ink2)
                }
            } else if !noTasks {
                Button(tr("清除搜索", "Clear search")) { query = "" }.buttonStyle(SeedSecondaryButton())
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private func isWaiting(_ task: TaskRecord) -> Bool {
        state.current?.id == task.id && (state.pendingDecision != nil || (task.run == nil && state.waitingForDecision))
    }

    private func status(_ task: TaskRecord) -> String {
        isWaiting(task) ? tr("等你确认", "Needs approval") : task.statusTitle
    }

    @ViewBuilder private func historyMark(_ task: TaskRecord, on background: Color) -> some View {
        let status = isWaiting(task) ? IslandSignal.waiting : task.historySignal
        if status == .idle {
            Image(systemName: "stop.fill").font(T.caption).foregroundStyle(P.ink2)
                .frame(width: 18, height: 18).accessibilityHidden(true)
        } else {
            IslandMark(signal: status, size: 18, background: background, still: true)
        }
    }

    private func detail(_ task: TaskRecord) -> some View {
        let result = task.historyResult
        let waiting = isWaiting(task)
        let statusColor: Color = waiting ? P.hold : task.landed ? P.success : P.ink2
        let statusFill: Color = waiting ? P.warning : task.landed ? P.positive : P.quiet
        return VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 8) {
                StatusTag(
                    text: status(task),
                    color: statusColor,
                    symbol: task.landed && !waiting ? "checkmark" : nil,
                    pillFill: statusFill
                )
                StatusTag(text: task.modeTitle, color: P.ink2, symbol: InputMode(rawValue: task.mode)?.icon, pillFill: P.quiet)
                Spacer()
                Text(task.started.formatted(.dateTime.year().month().day().hour().minute().locale(Locale(identifier: SeedLanguage.current.rawValue))))
                    .font(T.caption).foregroundStyle(P.ink3).monospacedDigit()
            }
            .padding(.horizontal, 32).padding(.top, 36).padding(.bottom, 16)
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    HStack(alignment: .firstTextBaseline, spacing: 16) {
                        Text(task.title).font(T.display).tracking(-0.3)
                            .lineSpacing(Theme.Leading.compact).textSelection(.enabled).accessibilityAddTraits(.isHeader)
                        Spacer(minLength: 8)
                        HStack(spacing: 8) {
                            if !result.isEmpty {
                                let copied = copyFeedback == tr("已复制", "Copied")
                                Button {
                                    let ok = state.pasteboard.write(result)
                                    copyFeedback = ok ? tr("已复制", "Copied") : tr("复制失败", "Copy failed")
                                    if ok {
                                        DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
                                            if copyFeedback == tr("已复制", "Copied") { copyFeedback = nil }
                                        }
                                    }
                                } label: {
                                    Label(copied ? tr("已复制", "Copied") : (copyFeedback ?? tr("复制结果", "Copy result")),
                                          systemImage: copied ? "checkmark" : "doc.on.doc")
                                }
                                .buttonStyle(SeedSecondaryButton())
                                .fixedSize()
                            }
                            if task.state != "active" && task.state != "queued" {
                                Button {
                                    let summary = tr("任务反馈（\(task.modeTitle)，\(task.steps.count) 步）",
                                                     "Task feedback (\(task.modeTitle), \(task.steps.count) steps)")
                                    state.showFeedback(UserFeedback.Context(
                                        source: .history,
                                        prefilledTitle: summary,
                                        prefilledMode: task.mode
                                    ))
                                } label: {
                                    Label(tr("反馈", "Report"), systemImage: "exclamationmark.bubble")
                                }
                                .buttonStyle(SeedSecondaryButton())
                                .fixedSize()
                                .accessibilityLabel(tr("反馈此任务问题", "Report issue with this task"))
                            }
                        }
                    }
                    if waiting {
                        SeedCard(padding: 12, fill: P.warning, border: P.hold.opacity(0.32)) {
                            PreferenceHint(tr("请在 Agent Island 核对操作和对象。", "Review the action and target in Agent Island."), color: P.hold)
                        }
                    }
                    if !result.isEmpty {
                        Text(result).font(.system(size: 15)).lineSpacing(Theme.Leading.body).textSelection(.enabled)
                    } else {
                        Text(task.state == "active" || task.state == "queued"
                             ? tr("进行中", "In progress") : tr("暂无结果", "No result"))
                            .font(T.callout).foregroundStyle(P.ink2)
                    }
                    let hasApps = !task.historyApps.isEmpty
                    let approvals = task.approvals ?? []
                    let readableSteps = task.steps.filter { !$0.displayText.isEmpty }
                    if hasApps || !approvals.isEmpty || !readableSteps.isEmpty {
                        SeedCard(padding: 16) {
                            VStack(alignment: .leading, spacing: 14) {
                                if hasApps || !approvals.isEmpty {
                                    Grid(alignment: .topLeading, horizontalSpacing: 24, verticalSpacing: 12) {
                                        if hasApps {
                                            GridRow {
                                                Text(tr("应用", "Apps")).foregroundStyle(P.ink2)
                                                Text(task.historyApps.joined(separator: tr("、", ", ")))
                                            }
                                        }
                                        if !approvals.isEmpty {
                                            GridRow {
                                                Text(tr("已批准", "Approved")).foregroundStyle(P.ink2)
                                                VStack(alignment: .leading, spacing: 8) {
                                                    ForEach(Array(approvals.enumerated()), id: \.offset) { _, approval in
                                                        HStack(spacing: 8) {
                                                            Text(approval.action.title)
                                                            if let id = approval.commandID,
                                                               let app = task.steps.first(where: { $0.id == id })?.applicationName {
                                                                Text(app).foregroundStyle(P.ink2)
                                                            }
                                                            Text(approval.date.formatted(date: .omitted, time: .standard))
                                                                .font(T.mono).foregroundStyle(P.ink3)
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }.font(T.body)
                                }
                                if (hasApps || !approvals.isEmpty) && !readableSteps.isEmpty {
                                    SeedInsetDivider()
                                }
                                if !readableSteps.isEmpty {
                                    DisclosureGroup(tr("查看经过（\(readableSteps.count) 步）", "Steps (\(readableSteps.count))")) {
                                        VStack(alignment: .leading, spacing: 8) {
                                            ForEach(Array(readableSteps.enumerated()), id: \.offset) { idx, step in
                                                HStack(alignment: .firstTextBaseline, spacing: 8) {
                                                    Text("\(idx + 1).").font(T.caption).foregroundStyle(P.ink3).monospacedDigit()
                                                        .frame(width: 24, alignment: .trailing)
                                                    Text(step.displayText).font(T.callout).lineSpacing(Theme.Leading.compact)
                                                        .foregroundStyle(step.status == .failed ? P.danger : P.ink2)
                                                    Spacer(minLength: 0)
                                                }
                                            }
                                        }.padding(.top, 10)
                                    }
                                    .font(T.callout.weight(.medium)).foregroundStyle(P.ink2)
                                }
                            }
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 32).padding(.bottom, 32)
            }.scrollBounceBehavior(.basedOnSize)
            if state.current?.id == task.id {
                SeedInsetDivider()
                HStack(spacing: 12) {
                    Spacer()
                    if let decision = state.pendingDecision {
                        Button(tr("拒绝", "Decline")) { state.decline(decision) }.buttonStyle(SeedSecondaryButton())
                    }
                    StopControl(action: state.stop)
                }.padding(.horizontal, 32).frame(height: 64).background(P.surface)
            }
        }
    }
}
