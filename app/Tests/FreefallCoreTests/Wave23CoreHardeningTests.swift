import Foundation
import Testing
@testable import FreefallCore

@Suite struct Wave23CoreHardeningTests {
    // MARK: - ClientLogs rotation, 0600 permissions, FileHandle.seek tail, redaction

    @Test func clientLogStoreRotatesEnforces0600AndRedactsSecrets() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("client-logs-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let logURL = dir.appendingPathComponent("client.log")
        let store = ClientLogStore(logURL: logURL, maxFileBytes: 420, keepRotations: 3, mirrorToOSLog: false)

        // Emit lines containing sensitive tokens/cookies/query params and newlines
        store.log(
            .session,
            level: .warning,
            "route fail refresh_token=rt_secret12345 id_token=idt_abc999 client_secret=cs_xyz789 password=myPass!42\nCookie: sid=topsecret\nSet-Cookie: auth=hidden"
        )
        store.log(
            .brain,
            level: .error,
            "url https://api.example.com/v1?key=k1234567890&token=tok_abcdef&sig=sig999999 ghp_abcdefghijklmnopqrstuvwxyz0123456789 github_pat_11AAAAAA00000000000000_bbbbbbbbbbbb AKIAIOSFODNN7EXAMPLE"
        )
        // Drive rotation past 3 backups
        for i in 0..<25 {
            store.log(.audio, "route_retry_event_\(i) payload=\(String(repeating: "x", count: 80))")
        }
        store.flush()

        // Active log file permissions must be 0600
        let attrs = try FileManager.default.attributesOfItem(atPath: logURL.path)
        let perms = (attrs[.posixPermissions] as? NSNumber)?.intValue
        #expect(perms == 0o600)

        // Rotation keeps at most 3 backups (.1, .2, .3), never .4
        let rotated = BrainLogs.previous(logURL, keep: 3)
        #expect(rotated.count == 3)
        #expect(FileManager.default.fileExists(atPath: rotated[0].path))
        #expect(FileManager.default.fileExists(atPath: rotated[1].path))
        #expect(FileManager.default.fileExists(atPath: rotated[2].path))
        let fourth = dir.appendingPathComponent("client.4.log")
        #expect(!FileManager.default.fileExists(atPath: fourth.path))

        // Verify redaction across active + rotated logs via formatLine & logsForReport
        let formatted1 = ClientLogStore.formatLine(
            category: .session,
            level: .warning,
            message: "refresh_token=rt_secret12345 id_token=idt_abc999 client_secret=cs_xyz789 password=myPass!42\nCookie: sid=topsecret"
        )
        #expect(formatted1.hasPrefix(ClientLogStore.linePrefix))
        #expect(!formatted1.contains("\n"))
        #expect(!formatted1.contains("rt_secret12345"))
        #expect(!formatted1.contains("idt_abc999"))
        #expect(!formatted1.contains("cs_xyz789"))
        #expect(!formatted1.contains("myPass!42"))
        #expect(!formatted1.contains("sid=topsecret"))

        let formatted2 = ClientLogStore.formatLine(
            category: .brain,
            level: .error,
            message: "https://api.example.com/v1?key=k1234567890&token=tok_abcdef&sig=sig999999&owner_token=ot_query_secret owner_token=ot_kv_secret ghp_abcdefghijklmnopqrstuvwxyz0123456789 github_pat_11AAAAAA00000000000000_bbbbbbbbbbbb AKIAIOSFODNN7EXAMPLE"
        )
        #expect(!formatted2.contains("k1234567890"))
        #expect(!formatted2.contains("tok_abcdef"))
        #expect(!formatted2.contains("sig999999"))
        #expect(!formatted2.contains("ot_query_secret"))
        #expect(!formatted2.contains("ot_kv_secret"))
        #expect(!formatted2.contains("ghp_abcdefghijklmnopqrstuvwxyz"))
        #expect(!formatted2.contains("github_pat_11AAAAAA"))
        #expect(!formatted2.contains("AKIAIOSFODNN7EXAMPLE"))

        let reportLogs = store.logsForReport(maxBytes: 4096)
        #expect(reportLogs.count == 4)
        #expect(reportLogs[0].name == "client.log")
    }

    @Test func clientLogReadTailUsesSeekAndHandlesMultiByteUTF8Boundary() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("tail-seek-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let file = dir.appendingPathComponent("big.log")
        // Write > 1 MB prefix + multi-byte UTF-8 marker at the tail
        var data = Data(repeating: UInt8(ascii: "A"), count: 1_200_000)
        let marker = "\nstardive.client 2026-12-26T00:00:00.000Z [INFO] [session] 中文测试结束TAIL_OK\n"
        data.append(Data(marker.utf8))
        try data.write(to: file)

        let tail = try #require(ClientLogStore.readTail(from: file, maxBytes: 128))
        #expect(tail.utf8.count <= 128)
        #expect(tail.contains("中文测试结束TAIL_OK"))
        #expect(!tail.contains(String(repeating: "A", count: 200)))

        // Slice directly inside a 3-byte UTF-8 Chinese sequence without corrupting output
        let utf8File = dir.appendingPathComponent("utf8.log")
        try "前中后尾".write(to: utf8File, atomically: true, encoding: .utf8)
        // "前中后尾" is 12 UTF-8 bytes; reading 5 bytes slices in the middle of "后"
        let sliced = try #require(ClientLogStore.readTail(from: utf8File, maxBytes: 5))
        #expect(sliced == "尾")
    }

    @Test func clientLogStoreRefusesSymlinksForActiveFileRotatedBackupsAndParentDir() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("symlink-guard-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let victim = root.appendingPathComponent("victim.txt")
        try "UNTOUCHED".write(to: victim, atomically: true, encoding: .utf8)

        // 1. Active client.log is a symlink -> refuse write and refuse readTail
        let dir1 = root.appendingPathComponent("case1")
        try FileManager.default.createDirectory(at: dir1, withIntermediateDirectories: true)
        let symLog = dir1.appendingPathComponent("client.log")
        try FileManager.default.createSymbolicLink(at: symLog, withDestinationURL: victim)
        let store1 = ClientLogStore(logURL: symLog, maxFileBytes: 256, keepRotations: 3, mirrorToOSLog: false)
        store1.log(.session, "must not follow symlink")
        store1.flush()
        #expect(try String(contentsOf: victim, encoding: .utf8) == "UNTOUCHED")
        #expect(ClientLogStore.readTail(from: symLog, maxBytes: 1024) == nil)

        // 2. Rotated backup client.1.log is a symlink -> refuse rotation and write
        let dir2 = root.appendingPathComponent("case2")
        try FileManager.default.createDirectory(at: dir2, withIntermediateDirectories: true)
        let realLog2 = dir2.appendingPathComponent("client.log")
        try String(repeating: "x", count: 300).write(to: realLog2, atomically: true, encoding: .utf8)
        let symBackup = dir2.appendingPathComponent("client.1.log")
        try FileManager.default.createSymbolicLink(at: symBackup, withDestinationURL: victim)
        let store2 = ClientLogStore(logURL: realLog2, maxFileBytes: 256, keepRotations: 3, mirrorToOSLog: false)
        store2.log(.session, "rotation must abort when backup is symlink")
        store2.flush()
        #expect(try String(contentsOf: victim, encoding: .utf8) == "UNTOUCHED")
        #expect(ClientLogStore.isSymlink(symBackup))

        // 3. Parent log directory itself is a symlink -> refuse writing into target dir
        let realTargetDir = root.appendingPathComponent("real-target-dir")
        try FileManager.default.createDirectory(at: realTargetDir, withIntermediateDirectories: true)
        let symDir = root.appendingPathComponent("sym-dir")
        try FileManager.default.createSymbolicLink(at: symDir, withDestinationURL: realTargetDir)
        let logInSymDir = symDir.appendingPathComponent("client.log")
        let store3 = ClientLogStore(logURL: logInSymDir, maxFileBytes: 256, keepRotations: 3, mirrorToOSLog: false)
        store3.log(.session, "must not write through symlinked dir")
        store3.flush()
        #expect(!FileManager.default.fileExists(atPath: realTargetDir.appendingPathComponent("client.log").path))
    }

    // MARK: - FrameHistory fail-closed

    @Test func frameHistoryFailsClosedOnEvictedAndUnknownExplicitSeq() {
        var h = FrameHistory(staleMs: 1500)
        // Empty untouched history still accepts explicit seq (e.g. before first frame recorded)
        #expect(!h.isStale(seq: 1, now: 1.0))
        #expect(h.oldestKeptSeq == nil)

        // Record 70 frames to evict seq 1...6 (capacity = 64)
        for i in UInt32(1)...70 {
            h.record(seq: i, ts: Double(i), changedRect: [])
        }
        #expect(h.oldestKeptSeq == 7)
        // Evicted seqs MUST fail closed (true) even with point + heartbeat history
        #expect(h.isStale(seq: 1, now: 70.1, point: (100, 100)))
        #expect(h.isStale(seq: 6, now: 70.1, point: (100, 100)))
        // Unknown future/nonexistent explicit seq on non-empty history MUST fail closed (true)
        #expect(h.isStale(seq: 999, now: 70.1, point: (100, 100)))
        // Retained recent seq is fresh (seq 70 is latest; seq 7 has only empty heartbeat diffs after it)
        #expect(!h.isStale(seq: 70, now: 70.1))
        #expect(!h.isStale(seq: 7, now: 70.1, point: (100, 100)))
        // nil seq remains opt-out (non-frame-scoped command)
        #expect(!h.isStale(seq: nil, now: 70.1))
    }

    // MARK: - BrainLaunch.childEnvironment allowlist across all providers & extended redaction

    @Test func childEnvironmentAppliesAllowlistToAllProviders() {
        let fixtureHome = "/tmp/stardive-fixture-home"
        let baseEnv: [String: String] = [
            "HOME": fixtureHome,
            "PATH": "/usr/bin:/bin",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
            "NO_PROXY": "127.0.0.1,localhost",
            "AWS_SECRET_ACCESS_KEY": "aws-super-secret",
            "GITHUB_TOKEN": "ghp_secret123456789012345678901234567890",
            "DATABASE_URL": "postgres://user:pass@host/db",
            "FREEFALL_DEXTER_KEY": "own-server",
            "FREEFALL_PROVIDER": "openai:gpt-6-luna",
            "FREEFALL_CUSTOM_TOKEN": "ff-secret-token",
            "FREEFALL_INTERNAL_SECRET": "ff-secret-value",
            "FREEFALL_SIGNING_KEY": "ff-signing-key",
            "OPENAI_API_KEY": "sk-ambient-must-strip",
        ]

        // Open-source general provider: strips arbitrary secrets and FREEFALL_*_TOKEN/_SECRET/_KEY,
        // keeps safe base + proxy + non-secret FREEFALL_* + explicit FREEFALL_DEXTER_KEY
        let openAI = BrainLaunch.childEnvironment(
            base: baseEnv,
            keys: ["OPENAI_API_KEY": "sk-keychain-key"],
            providerSpec: "openai:gpt-6-luna",
            edition: .openSource
        )
        #expect(openAI["HOME"] == fixtureHome)
        #expect(openAI["HTTPS_PROXY"] == "http://127.0.0.1:7890")
        #expect(openAI["FREEFALL_DEXTER_KEY"] == "own-server")
        #expect(openAI["FREEFALL_PROVIDER"] == "openai:gpt-6-luna")
        #expect(openAI["FREEFALL_CUSTOM_TOKEN"] == nil)
        #expect(openAI["FREEFALL_INTERNAL_SECRET"] == nil)
        #expect(openAI["FREEFALL_SIGNING_KEY"] == nil)
        #expect(openAI["OPENAI_API_KEY"] == "sk-keychain-key")
        #expect(openAI["AWS_SECRET_ACCESS_KEY"] == nil)
        #expect(openAI["GITHUB_TOKEN"] == nil)
        #expect(openAI["DATABASE_URL"] == nil)

        // Strict provider (raixis:/ark:/bailian:): also strips proxy and FREEFALL_* vars
        let ark = BrainLaunch.childEnvironment(
            base: baseEnv,
            keys: ["ARK_API_KEY": "ark-key"],
            providerSpec: "ark:doubao-seed-2-2-turbo",
            edition: .openSource
        )
        #expect(ark["HOME"] == fixtureHome)
        #expect(ark["ARK_API_KEY"] == "ark-key")
        #expect(ark["HTTPS_PROXY"] == nil)
        #expect(ark["FREEFALL_DEXTER_KEY"] == nil)
        #expect(ark["AWS_SECRET_ACCESS_KEY"] == nil)
        #expect(ark["GITHUB_TOKEN"] == nil)
    }

    // MARK: - DiagnosticReport includes client.log lines, MediaStats, and FinalReviewStats

    @Test func diagnosticReportEmitsClientLogsMediaStatsAndFinalReviewStats() {
        var review = FinalReviewStats()
        review.totalActionsEvaluated = 12
        review.actionsAllowed = 9
        review.vetoedGate1TemporalEpoch = 1
        review.vetoedGate2ReadOnlyOrTarget = 1
        review.vetoedGate3SurfaceMutation = 1
        review.vetoedGate4HighRisk = 0
        review.annotationsEvaluated = 4
        review.annotationsVetoed = 1
        review.waitCreditsApplied = 2
        review.interruptsRecorded = 1

        let facts = DiagnosticReport.Facts(
            appVersion: "1.2.3",
            macOS: "macOS 15",
            macModel: "Mac15,6",
            mode: "drive",
            captureMode: "screen",
            provider: "OpenAI",
            model: "gpt-6-luna",
            modelKey: "saved",
            brain: "connected at ws://127.0.0.1:8765/v1/session",
            permissions: .init(screenRecording: true, accessibility: true, microphone: .allowed),
            lastTask: nil,
            lastProblem: nil,
            mediaStats: .init(sentFrames: 120, droppedFrames: 5, sentEvents: 33),
            finalReviewStats: review
        )

        let clientLine = ClientLogStore.formatLine(
            category: .audio,
            level: .warning,
            message: "mic route change retry=1 owner=tok_secret_owner"
        )
        let text = DiagnosticReport.text(
            facts,
            logs: [(name: "client.log", text: clientLine + "\nignored raw text\n")],
            secrets: ["tok_secret_owner"]
        )
        #expect(text.contains("Media: sentFrames=120, droppedFrames=5, sentEvents=33"))
        #expect(text.contains("FinalReview: evaluated=12, allowed=9, g1=1, g2=1, g3=1, g4=0, ann=4/1, waitCredits=2, interrupts=1"))
        #expect(text.contains("--- client.log: 1 lines kept, 1 left out ---"))
        #expect(text.contains("mic route change retry=1"))
        #expect(!text.contains("tok_secret_owner"))
        #expect(!text.contains("ignored raw text"))
    }
}
