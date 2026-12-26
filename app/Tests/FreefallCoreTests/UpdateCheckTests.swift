import Foundation
import Testing
@testable import FreefallCore

@Suite struct UpdateCheckTests {
    typealias V = UpdateCheck.Version
    static let sha = String(repeating: "a", count: 64)

    static func json(_ status: String, version: String = "0.3.0", tag: String? = nil, path: String? = nil,
                     extra: String = "") -> Data {
        let t = tag ?? "v" + version
        var s = #"{"status":"\#(status)","current":"0.2.0","version":"\#(version)","tag":"\#(t)","#
            + #""notes_url":"https://github.com/o/freefall/releases/tag/\#(t)","releases_url":"https://github.com/o/freefall/releases","#
            + #""asset":{"name":"StarDive-macOS.dmg","size":123,"sha256":"\#(sha)","team_id":null,"publisher":null}"#
        if let path { s += #","path":"\#(path)""# }
        return Data((s + extra + "}").utf8)
    }

    // MARK: versions

    @Test func versionCompare() {
        #expect(V("0.10.0")! > V("0.9.9")!)
        #expect(V("1.0.0")! > V("0.99.99")!)
        #expect(V("0.2.1")! > V("0.2.0")!)
        #expect(V("0.2.0")! == V("0.2.0")!)
        for bad in ["0.2", "v0.2.0", "0.2.0-rc1", "01.2.3", "", "1.2.3.4", "a.b.c", "1..3", "1234567.0.0"] {
            #expect(V(bad) == nil, "\(bad)")
        }
        #expect(UpdateCheck.isNewer("0.3.0", than: "0.2.0"))
        #expect(!UpdateCheck.isNewer("0.2.0", than: "0.2.0"))  // never a reinstall
        #expect(!UpdateCheck.isNewer("0.1.9", than: "0.2.0"))  // never a downgrade
        #expect(!UpdateCheck.isNewer("garbage", than: "0.2.0"))
        #expect(!UpdateCheck.isNewer("0.3.0", than: "garbage"))
    }

    // MARK: decision table

    @Test func optInOffMeansNoAutomaticCheck() {
        let now = Date()
        #expect(!UpdateCheck.shouldCheck(.daily, dailyOptIn: false, lastCheck: nil, now: now))
        #expect(!UpdateCheck.shouldCheck(.daily, dailyOptIn: false, lastCheck: now.addingTimeInterval(-90 * 86400), now: now))
        #expect(UpdateCheck.shouldCheck(.user, dailyOptIn: false, lastCheck: now, now: now))  // a click always checks
    }

    @Test func dailyCheckAtMostOnceADay() {
        let now = Date()
        #expect(UpdateCheck.shouldCheck(.daily, dailyOptIn: true, lastCheck: nil, now: now))
        #expect(!UpdateCheck.shouldCheck(.daily, dailyOptIn: true, lastCheck: now.addingTimeInterval(-3600), now: now))
        #expect(UpdateCheck.shouldCheck(.daily, dailyOptIn: true, lastCheck: now.addingTimeInterval(-86400), now: now))
        #expect(UpdateCheck.shouldCheck(.daily, dailyOptIn: true, lastCheck: now.addingTimeInterval(3600), now: now))  // clock went back
    }

    @Test func dailyCheckNeverDownloadsOnItsOwn() {
        let offer = UpdateCheck.parse(Self.json("available"), current: "0.2.0")
        #expect(UpdateCheck.next(after: offer, trigger: .daily) == .notifyOnly)
        #expect(UpdateCheck.next(after: offer, trigger: .user) == .askToDownload)
        #expect(UpdateCheck.next(after: .upToDate("up"), trigger: .daily) == .stayQuiet)
        #expect(UpdateCheck.next(after: .failed("x", releases: nil), trigger: .daily) == .stayQuiet)
        #expect(UpdateCheck.next(after: .upToDate("up"), trigger: .user) == .tellUser("up"))
        #expect(UpdateCheck.next(after: .failed("no net", releases: nil), trigger: .user) == .tellUser("no net"))
    }

    @Test func sessionActiveMeansInstallWaits() {
        #expect(UpdateCheck.installGate(taskRunning: true) == .waitForTask(UpdateCheck.stopTaskFirst))
        #expect(UpdateCheck.installGate(taskRunning: false) == .ready)
        #expect(UpdateCheck.stopTaskFirst.hasPrefix(tr("请先停止当前任务", "Stop the current task first")))
    }

    // MARK: parsing

    @Test func parsesAvailableAndDownloaded() {
        guard case .available(let o) = UpdateCheck.parse(Self.json("available"), current: "0.2.0") else {
            Issue.record("expected available"); return
        }
        #expect(o.version == "0.3.0" && o.tag == "v0.3.0" && o.asset.size == 123 && o.asset.teamID == nil && o.source == nil)
        #expect(o.releasesURL?.absoluteString == "https://github.com/o/freefall/releases")
        guard case .available(let oss) = UpdateCheck.parse(Self.json("available", extra: #","source":"starixs-oss""#), current: "0.2.0") else {
            Issue.record("expected available with source"); return
        }
        #expect(oss.source == "starixs-oss")
        let d = UpdateCheck.parse(Self.json("downloaded", path: "/p/Updates/StarDive-macOS.dmg"), current: "0.2.0")
        guard case .downloaded(let o2) = d else { Issue.record("expected downloaded"); return }
        #expect(o2.path == "/p/Updates/StarDive-macOS.dmg")
    }

    @Test func parsesOtherStatuses() {
        let up = Data(#"{"status":"up_to_date","message":"StarDive is up to date."}"#.utf8)
        #expect(UpdateCheck.parse(up, current: "0.2.0") == .upToDate("StarDive is up to date."))
        let err = Data(#"{"status":"error","error":"The update is not signed by StarDive's update key, so it was refused."}"#.utf8)
        #expect(UpdateCheck.parse(err, current: "0.2.0")
            == .failed("The update is not signed by StarDive's update key, so it was refused.", releases: nil))
        let nokey = Data(#"{"status":"no_key","message":"m","releases_url":"https://github.com/o/freefall/releases"}"#.utf8)
        #expect(UpdateCheck.parse(nokey, current: "0.2.0") == .noKey("m", releasesURL: URL(string: "https://github.com/o/freefall/releases")))
        let nobuild = Data(#"{"status":"no_build","message":"none"}"#.utf8)
        #expect(UpdateCheck.parse(nobuild, current: "0.2.0") == .noBuild("none"))
    }

    @Test func parseFailuresArePlain() {
        let bad: [Data] = [
            Data(), Data("not json".utf8), Data("{}".utf8), Data(#"{"status":"surprise"}"#.utf8),
            Data(#"{"status":"available"}"#.utf8),  // no version or asset
            Self.json("available", tag: "v9.9.9"),  // tag does not match version
            Self.json("downloaded"),  // downloaded without a path
            Self.json("downloaded", path: "relative/x.dmg"),
            Data(#"{"status":"available","version":"0.3.0","tag":"v0.3.0","asset":{"name":"x","size":0,"sha256":"ab"}}"#.utf8),
        ]
        for d in bad {
            #expect(UpdateCheck.parse(d, current: "0.2.0") == .failed(UpdateCheck.unreadable, releases: nil) || UpdateCheck.parse(d, current: "0.2.0") == .failed(UpdateCheck.unreadable, releases: URL(string: "https://github.com/o/freefall/releases")),
                    "\(String(decoding: d, as: UTF8.self))")
        }
    }

    @Test func refusesOfferThatIsNotNewer() {
        for v in ["0.2.0", "0.1.0"] {
            guard case .failed(let why, _) = UpdateCheck.parse(Self.json("available", version: v), current: "0.2.0") else {
                Issue.record("expected refusal for \(v)"); continue
            }
            #expect(why.contains(tr("不高于当前版本", "not be newer")))
        }
    }

    @Test func lastJSONLineWins() {
        var d = Data("note: update feed is the local test feed\n".utf8)
        d.append(Self.json("available"))
        if case .available = UpdateCheck.parse(d, current: "0.2.0") {} else { Issue.record("expected available") }
    }

    @Test func progressLines() {
        let p = UpdateCheck.progress(#"{"progress": 50, "total": 200}"#)
        #expect(p?.done == 50 && p?.total == 200)
        #expect(UpdateCheck.progress("note: x") == nil)
        #expect(UpdateCheck.progress(#"{"progress": 1, "total": 0}"#) == nil)
    }

    // MARK: commands

    @Test func argumentsAndInterpreter() throws {
        #expect(UpdateCheck.checkArguments(current: "0.2.0")
            == ["-m", "freefall.cli", "update", "check", "--json", "--current", "0.2.0", "--platform", "macos-arm64"])
        #expect(UpdateCheck.downloadArguments(current: "0.2.0", to: "/p/Updates").suffix(2) == ["--to", "/p/Updates"])
        let bundle = "/Applications/StarDive.app"
        let bundled = try BrainLaunch.pythonCommand(UpdateCheck.module, install: nil, bundlePath: bundle, uvCandidates: [],
                                                    exists: { $0 == BrainLaunch.bundledPython(bundlePath: bundle) })
        let r = UpdateCheck.Runner(command: bundled, environment: [:])
        #expect(r.prefix == ["-I", "-B", "-u"])
        let venv = try BrainLaunch.pythonCommand(UpdateCheck.module, install: .init(python: "/r/.venv/bin/python", root: "/r"),
                                                 bundlePath: bundle, uvCandidates: [],
                                                 exists: { ["/r/.venv/bin/python", "/r/pyproject.toml"].contains($0) })
        #expect(UpdateCheck.Runner(command: venv, environment: [:]).prefix == ["-I"])
    }

    @Test func runnerReadsJSONAndProgressFromAProcess() throws {
        // /bin/sh stands in for the brain: one progress line on stderr, the answer on stdout.
        let script = #"printf '{"progress": 5, "total": 10}\n' >&2; printf '%s\n' "$1""#
        let r = UpdateCheck.Runner(executable: "/bin/sh", prefix: ["-c", script, "sh"], environment: [:])
        var seen: [Int64] = []
        let lock = NSLock()
        let out = r.run([String(decoding: Self.json("available"), as: UTF8.self)], timeout: 10) { d, _ in
            lock.lock(); seen.append(d); lock.unlock()
        }
        let data = try #require(out)
        if case .available = UpdateCheck.parse(data, current: "0.2.0") {} else { Issue.record("expected available") }
        lock.lock(); defer { lock.unlock() }
        #expect(seen == [5])
    }

    @Test func runnerTimesOut() {
        let r = UpdateCheck.Runner(executable: "/bin/sleep", prefix: [], environment: [:])
        #expect(r.run(["5"], timeout: 0.3) == nil)
    }

    @Test func hotfixVersionComparisonParsingAndArguments() {
        typealias PV = UpdateCheck.PatchVersion
        #expect(PV("0.0.12.1")! > PV("0.0.12")!)
        #expect(PV("0.0.12.10")! > PV("0.0.12.2")!)
        #expect(PV("0.0.13")! > PV("0.0.12.99")!)
        #expect(UpdateCheck.isNewerPatch("0.0.12.1", than: "0.0.12"))
        #expect(!UpdateCheck.isNewerPatch("0.0.12.1", than: "0.0.12.1"))
        #expect(PV("0.0.12.01") == nil && PV("1.2.3.4.5") == nil)

        let avail = Self.json("available", version: "0.2.0.1", extra: #","kind":"brain_patch","source":"starixs-oss""#)
        guard case .available(let offer) = UpdateCheck.parse(avail, current: "0.2.0") else {
            Issue.record("expected hotfix available"); return
        }
        #expect(offer.isHotfix && offer.version == "0.2.0.1" && offer.source == "starixs-oss")

        let applied = Self.json("applied", version: "0.2.0.1",
                                extra: #","kind":"brain_patch","patch_dir":"/tmp/patches/versions/0.2.0.1""#)
        guard case .applied(let appOffer) = UpdateCheck.parse(applied, current: "0.2.0") else {
            Issue.record("expected applied"); return
        }
        #expect(appOffer.isHotfix && appOffer.path == "/tmp/patches/versions/0.2.0.1")

        // A full installer may never carry a 4-part hotfix version.
        let badInstaller = Self.json("available", version: "0.2.0.1", extra: #","kind":"installer""#)
        #expect(UpdateCheck.parse(badInstaller, current: "0.2.0") == .failed(UpdateCheck.unreadable, releases: URL(string: "https://github.com/o/freefall/releases")))

        #expect(UpdateCheck.checkWithHotfixArguments(current: "0.2.0", shellVersion: "0.2.0", patchRoot: "/p")
            == ["-m", "freefall.cli", "update", "check", "--json", "--current", "0.2.0", "--platform", "macos-arm64",
                "--include-hotfix", "--shell-version", "0.2.0", "--patch-root", "/p"])
        #expect(UpdateCheck.applyHotfixArguments(current: "0.2.0", shellVersion: "0.2.0", patchRoot: "/p").contains("apply-hotfix"))
        #expect(UpdateCheck.hotfixHealthArguments(ok: false, patchRoot: "/p").contains("--failed"))
    }

    @Test func validatedURLAllowsOfficialHostsAndLoopbackAndRejectsUntrusted() {
        let allowed = [
            "https://github.com/starixs/StarDive/releases",
            "https://github.com:443/starixs/StarDive/releases/tag/v0.3.0",
            "https://starixs.com/news/stardive",
            "https://www.starixs.com/downloads/stardive",
            "https://downloads.starixs.com/stardive",
            "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/releases",
            "http://127.0.0.1:8765/releases",
            "http://localhost:8000/notes",
            "https://localhost/notes",
            "http://[::1]:8000/releases",
        ]
        for raw in allowed {
            #expect(UpdateCheck.validatedURL(raw) != nil, "expected allowed URL: \(raw)")
        }

        let userinfo = "https://attacker" + "@github.com/starixs/StarDive/releases"
        let disallowed = [
            "",
            "http://github.com/starixs/StarDive/releases",
            "http://www.starixs.com/downloads",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://evil.com/releases",
            "https://github.com.evil.com/releases",
            "https://evil-starixs.com/releases",
            "https://github.com:8443/releases",
            "https://evil.com%2f.github.com/releases",
            "https://evil.com%40.starixs.com/releases",
            "http://127.0.0.1.evil.com/releases",
            userinfo,
        ]
        for raw in disallowed {
            #expect(UpdateCheck.validatedURL(raw) == nil, "expected rejected URL: \(raw)")
        }

        // `parse` strips untrusted `notes_url` / `releases_url` to nil rather than passing them to NSWorkspace.open.
        let tampered = Data("""
        {"status":"available","current":"0.2.0","version":"0.3.0","tag":"v0.3.0",\
        "notes_url":"file:///Applications/Calculator.app","releases_url":"https://evil.example/releases",\
        "asset":{"name":"StarDive.dmg","size":123,"sha256":"\(Self.sha)"}}
        """.utf8)
        guard case .available(let offer) = UpdateCheck.parse(tampered, current: "0.2.0") else {
            Issue.record("expected available offer with scrubbed URLs"); return
        }
        #expect(offer.notesURL == nil && offer.releasesURL == nil)

        let badNoKey = Data(#"{"status":"no_key","message":"m","releases_url":"http://github.com/o/r"}"#.utf8)
        #expect(UpdateCheck.parse(badNoKey, current: "0.2.0") == .noKey("m", releasesURL: nil))
    }

    @Test func runnerForcesSIGKILLOnSIGTERMResistantChild() {
        let r = UpdateCheck.Runner(executable: "/bin/sh", prefix: ["-c", "trap '' TERM; sleep 30"], environment: [:])
        let t0 = Date()
        let out = r.run([], timeout: 0.2)
        let elapsed = Date().timeIntervalSince(t0)
        #expect(out == nil)
        #expect(elapsed < 3.0, "Runner must SIGKILL SIGTERM-resistant child promptly (took \(elapsed)s)")
    }
}
