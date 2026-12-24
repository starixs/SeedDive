import AppKit
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

struct SkydiveReplayTests {
    let id = "ep-20261223T043615Z-0123456789abcdef0123456789abcdef"

    @Test func onlyCurrentRequestAcceptsAnExactEpisodeID() {
        for invalid in [nil, id + "\n", id.uppercased(), "../" + id, id + "/index.html", String(id.dropLast())] {
            var replay = SkydiveReplay.requested
            replay.acknowledge(invalid)
            #expect(replay == .unconfirmed)
        }
        var replay = SkydiveReplay.requested
        replay.disconnected()
        replay.acknowledge(id)
        #expect(replay == .unconfirmed)
        replay = .idle
        replay.acknowledge(id)
        #expect(replay == .idle)
    }

    @Test func openOnlyAfterStopReplyAndNeverFollowLinks() throws {
        let fm = FileManager.default
        let base = fm.temporaryDirectory.appending(path: UUID().uuidString)
        let root = base.appending(path: "Skydive Replays")
        let episode = root.appending(path: id)
        let index = episode.appending(path: "index.html")
        try fm.createDirectory(at: episode, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: base) }
        try Data().write(to: index)
        var replay = SkydiveReplay.requested
        replay.acknowledge(id)
        #expect(replay.destination(folder: false, root: root) == nil)
        replay.stop(waitForReply: true)
        #expect(replay.destination(folder: false, root: root) == nil)
        replay.stop(waitForReply: false)
        #expect(replay.destination(folder: false, root: root)?.path == index.path)
        #expect(SkydiveReplay.idle.destination(folder: true, root: root)?.path == root.path)
        let outside = base.appending(path: "other.html")
        try fm.moveItem(at: index, to: outside)
        #expect(replay.destination(folder: false, root: root) == nil)
        try fm.createSymbolicLink(at: index, withDestinationURL: outside)
        #expect(replay.destination(folder: false, root: root) == nil)
    }
}

@MainActor
@Test func skydiveReplayIsOnlyInOpenSourceDeveloperTools() throws {
    let tools = tr("开发者工具", "Developer tools")
    let record = tr("录制本次实测", "Record this session")
    for edition in [AppEdition.openSource, .official] {
        let state = onboardingState(edition: edition)
        state.onboarded = true
        state.quietSessions = true
        state.autoStartBrain = true
        state.keyIsSaved = { $0 == Bailian.key }
        state.liveProvider = LiveProviders.qwenDirect
        let settings = SettingsView(state: state)
        func labels(_ content: some View, expandTools: Bool = false) -> Set<String> {
            let host = NSHostingView(rootView: VStack { content }
                .environment(\.onboardingStatic, true)
                .environment(\.accessibilityEnabled, true))
            host.frame = CGRect(x: 0, y: 0, width: 610, height: 1800)
            host.layoutSubtreeIfNeeded()
            var result = Set<String>()
            var disclosure: AnyObject?
            func visit(_ node: AnyObject) {
                if node.accessibilityRole?() == .staticText {
                    let value: String = node.accessibilityValue?() ?? ""
                    result.insert(value)
                }
                if let label = node.accessibilityLabel?() {
                    result.insert(label)
                    if label == tools { disclosure = node }
                }
                for child in node.accessibilityChildren?() ?? [] { visit(child as AnyObject) }
            }
            visit(host)
            if expandTools {
                _ = disclosure?.accessibilityPerformPress?()
                host.layoutSubtreeIfNeeded()
                result.removeAll()
                visit(host)
            }
            return result
        }
        let voice = labels(settings.voice)
        let about = labels(settings.about)
        #expect(voice.contains(tr("开始监听", "Start listening")) == (edition == .openSource))
        #expect(!voice.contains(record))
        #expect(!voice.contains(tools))
        #expect(about.contains(tr("复制诊断报告", "Copy diagnostic report")))
        #expect(about.contains(tools) == (edition == .openSource))
        #expect(!about.contains(record))
        if edition == .openSource {
            let expanded = labels(settings.about, expandTools: true)
            #expect(expanded.contains(record))
            #expect(!state.live && !state.reviewingReplay && state.replay == .idle)
        } else {
            state.recordSkydive()
            #expect(!state.reviewingReplay && !state.live && state.replay == .idle)
        }

        state.provider = RaixisAccount.providerName
        state.model = RaixisAccount.defaultModel
        state.raixisStatus = .signedIn(.init(email: "", displayName: "", credits: 2, skydiveAvailable: true))
        state.keyIsSaved = { _ in Issue.record("Hosted voice checked a local key"); return false }
        let hosted = labels(settings.voice)
        #expect(hosted.contains(tr("千问实时语音", "Qwen Live")))
        #expect(hosted.contains(state.liveAudioNote))
        #expect(hosted.contains(settings.cloudSpeechNote))
        state.wantsLive = true
        #expect(state.shownRecipients.contains(Disclosure.raixisSkydiveRecipient))
        #expect(state.disclosureText.contains(tr("阿里云千问", "Alibaba Cloud Qwen")))
        #expect(state.shownRecipients.contains("Raixis"))
        #expect(state.recipientNames == tr("星图锐识、阿里云千问", "Raixis and Alibaba Cloud Qwen"))
        let disclosure = labels(DisclosureView(state: state))
        state.wantsLive = false
        for label in voice.union(about).union(hosted).union(disclosure) {
            #expect(!label.localizedCaseInsensitiveContains("Skydive"))
            #expect(!label.localizedCaseInsensitiveContains("SeedDive"))
        }
        #expect(!hosted.contains(tr("千问 API 密钥", "Qwen API key")))
        #expect(!hosted.contains(tr("开始监听", "Start listening")))
        #expect(!labels(settings.about).contains(tools))
        state.recordSkydive()
        #expect(!state.reviewingReplay && !state.live && state.replay == .idle)
    }
}
