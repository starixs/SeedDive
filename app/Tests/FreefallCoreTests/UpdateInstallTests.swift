import Foundation
import Security
import Testing
@testable import FreefallCore

/// Tiny app bundles in a temp folder (never /Applications). The DMG is a
/// plain folder "mounted" by copying, and signatures come from a file inside
/// each bundle, so team-ID rules are tested without certificates. One test
/// uses the real checker on an ad-hoc signed bundle.
@Suite(.serialized) struct UpdateInstallTests {
    struct FolderMounter: UpdateInstall.DiskImageMounting {
        func attach(_ dmg: URL, at mountPoint: URL) throws -> String? {
            let fm = FileManager.default
            try? fm.removeItem(at: mountPoint)
            try fm.copyItem(at: dmg, to: mountPoint)
            return nil
        }
        func detach(_ mountPoint: URL, device: String?) { try? FileManager.default.removeItem(at: mountPoint) }
    }

    /// Contents/Resources/sig.txt = "valid TEAM" (Developer ID, Apple anchor) |
    /// "selfsigned TEAM" (a team ID in a certificate Apple did not issue) |
    /// "tampered TEAM" (a Developer ID app whose signature no longer verifies) |
    /// "valid adhoc" | "broken". With `team`, only a Developer ID of that team is valid.
    struct FileSigner: UpdateInstall.SignatureChecking {
        func signature(of bundle: URL, team: String?) -> UpdateInstall.Signature {
            let s = (try? String(contentsOf: bundle.appendingPathComponent("Contents/Resources/sig.txt"), encoding: .utf8)) ?? "broken"
            let parts = s.split(separator: " ").map(String.init)
            // A Developer ID app changed on disk: the team is still readable, nothing verifies.
            if parts.first == "tampered", parts.count == 2 { return .init(valid: false, teamID: parts[1], adhoc: false) }
            guard ["valid", "selfsigned"].contains(parts.first ?? ""), parts.count == 2 else { return .unsigned }
            if parts[1] == "adhoc" { return .init(valid: team == nil, teamID: nil, adhoc: true) }
            let anchored = parts[0] == "valid" && parts[1] == team
            return .init(valid: team == nil || anchored, teamID: parts[1], adhoc: false)
        }
    }

    let root: URL
    let apps: URL  // stands in for /Applications
    let profile: URL
    let running: URL

    init() throws {
        root = FileManager.default.temporaryDirectory.appendingPathComponent("ff-update-\(UUID().uuidString.prefix(8))")
        apps = root.appendingPathComponent("Applications")
        profile = root.appendingPathComponent("profile")
        running = apps.appendingPathComponent("StarDive.app")
        try FileManager.default.createDirectory(at: apps, withIntermediateDirectories: true)
    }

    @discardableResult
    static func makeApp(at url: URL, version: String, sig: String, id: String = "com.starixs.StarDive") throws -> URL {
        let fm = FileManager.default
        try fm.createDirectory(at: url.appendingPathComponent("Contents/MacOS"), withIntermediateDirectories: true)
        try fm.createDirectory(at: url.appendingPathComponent("Contents/Resources"), withIntermediateDirectories: true)
        let plist: [String: Any] = ["CFBundleIdentifier": id, "CFBundleShortVersionString": version,
                                    "CFBundleExecutable": "StarDive", "CFBundlePackageType": "APPL"]
        try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
            .write(to: url.appendingPathComponent("Contents/Info.plist"))
        try "#!/bin/sh\necho \(version)\n".write(to: url.appendingPathComponent("Contents/MacOS/StarDive"), atomically: true, encoding: .utf8)
        try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: url.appendingPathComponent("Contents/MacOS/StarDive").path)
        try sig.write(to: url.appendingPathComponent("Contents/Resources/sig.txt"), atomically: true, encoding: .utf8)
        return url
    }

    func dmg(version: String, sig: String, id: String = "com.starixs.StarDive") throws -> URL {
        let d = root.appendingPathComponent("dmg-\(version)-\(UUID().uuidString.prefix(4))")
        try Self.makeApp(at: d.appendingPathComponent("StarDive.app"), version: version, sig: sig, id: id)
        return d
    }

    func installer() -> UpdateInstaller {
        UpdateInstaller(profile: profile, signatures: FileSigner(), mounter: FolderMounter())
    }

    func version(_ app: URL) -> String? { UpdateInstaller.bundleInfo(app).version }

    func cleanup() { try? FileManager.default.removeItem(at: root) }

    // MARK: trust rules

    @Test func trustTable() {
        let team = UpdateInstall.Signature(valid: true, teamID: "ABCDE12345", adhoc: false)
        let other = UpdateInstall.Signature(valid: true, teamID: "ZZZZZ99999", adhoc: false)
        let adhoc = UpdateInstall.Signature(valid: true, teamID: nil, adhoc: true)
        #expect(UpdateInstall.trust(running: team, candidate: team, manifestTeamID: "ABCDE12345") == .accept(note: nil))
        guard case .refuse(let w1) = UpdateInstall.trust(running: team, candidate: other, manifestTeamID: "ABCDE12345") else {
            Issue.record("other team accepted"); return
        }
        #expect(w1.contains(tr("其他开发者签名", "different developer")))
        guard case .refuse(let w2) = UpdateInstall.trust(running: team, candidate: team, manifestTeamID: "ZZZZZ99999") else {
            Issue.record("manifest team mismatch accepted"); return
        }
        #expect(w2.contains(tr("签名清单中的开发者不匹配", "signed manifest names another developer")))
        if case .accept = UpdateInstall.trust(running: team, candidate: team, manifestTeamID: nil) { Issue.record("null manifest team accepted") }
        if case .accept = UpdateInstall.trust(running: team, candidate: adhoc, manifestTeamID: "ABCDE12345") { Issue.record("adhoc over team accepted") }
        if case .accept = UpdateInstall.trust(running: adhoc, candidate: .unsigned, manifestTeamID: nil) { Issue.record("broken accepted") }
        #expect(UpdateInstall.trust(running: adhoc, candidate: adhoc, manifestTeamID: nil) == .accept(note: UpdateInstall.adhocNote))
        #expect(UpdateInstall.adhocNote.contains(tr("未经公证", "not notarized")))
        let tampered = UpdateInstall.Signature(valid: false, teamID: "ABCDE12345", adhoc: false)
        #expect(UpdateInstall.trust(running: tampered, candidate: adhoc, manifestTeamID: nil) == .refuse(UpdateInstall.runningBroken))
        #expect(UpdateInstall.trust(running: tampered, candidate: team, manifestTeamID: "ABCDE12345")
            == .refuse(UpdateInstall.runningBroken))
        #expect(UpdateInstall.runningBroken == tr("当前安装的 StarDive 签名校验未通过，请重新下载安装包。", "Your installed StarDive's signature does not verify; reinstall from the releases page."))
    }

    // MARK: swap and rollback

    @Test func swapThenRollback() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "valid adhoc")
        let i = installer()
        let staged = try i.stage(dmg: try dmg(version: "0.3.0", sig: "valid adhoc"), runningApp: running,
                                 expectedVersion: "0.3.0", manifestTeamID: nil)
        #expect(staged.app.lastPathComponent == ".StarDive-update.app")
        #expect(staged.app.deletingLastPathComponent().path == apps.path)
        #expect(staged.note == UpdateInstall.adhocNote)
        #expect(version(running) == "0.2.0")  // staging changes nothing yet
        let state = try i.install(staged, runningApp: running)
        #expect(version(running) == "0.3.0")
        #expect(version(i.previousApp) == "0.2.0")
        #expect(state.fromVersion == "0.2.0" && state.toVersion == "0.3.0")
        #expect(!FileManager.default.fileExists(atPath: staged.app.path))
        #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])

        i.recordLaunch(version: "0.3.0")
        #expect(i.recordBrain(ok: false, version: "0.3.0") == .watching(failures: 1))
        #expect(i.rollbackVersion == nil)
        #expect(i.recordBrain(ok: false, version: "0.3.0") == .offerRollback(to: "0.2.0"))
        #expect(i.rollbackVersion == "0.2.0")
        try i.rollback(runningApp: running)
        #expect(version(running) == "0.2.0")
        #expect(!FileManager.default.fileExists(atPath: i.previousApp.path))
        #expect(i.load() == nil)
        #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
    }

    @Test func healthyBrainConfirmsAndNoRollbackIsOffered() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "valid adhoc")
        let i = installer()
        let s = try i.stage(dmg: try dmg(version: "0.3.0", sig: "valid adhoc"), runningApp: running,
                            expectedVersion: "0.3.0", manifestTeamID: nil)
        try i.install(s, runningApp: running)
        #expect(i.recordBrain(ok: false, version: "0.3.0") == .watching(failures: 1))
        #expect(i.recordBrain(ok: true, version: "0.3.0") == .confirmed)
        #expect(i.recordBrain(ok: false, version: "0.3.0") == .confirmed)  // a later failure is not the update's
        #expect(i.rollbackVersion == nil)
        #expect(i.recordBrain(ok: false, version: "9.9.9") == .nothingPending)
    }

    @Test func differentTeamIDRefusedAndAppUnchanged() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "valid ABCDE12345")
        let i = installer()
        #expect(throws: UpdateInstall.Failure.self) {
            try i.stage(dmg: try dmg(version: "0.3.0", sig: "valid ZZZZZ99999"), runningApp: running,
                        expectedVersion: "0.3.0", manifestTeamID: "ABCDE12345")
        }
        #expect(version(running) == "0.2.0")
        #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
        // The same team with the manifest naming it is accepted.
        let ok = try i.stage(dmg: try dmg(version: "0.3.0", sig: "valid ABCDE12345"), runningApp: running,
                             expectedVersion: "0.3.0", manifestTeamID: "ABCDE12345")
        #expect(ok.note == nil)
    }

    @Test func otherRefusalsLeaveAppUnchanged() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "valid adhoc")
        let i = installer()
        let cases: [(URL, String, String)] = [
            (try dmg(version: "0.3.0", sig: "broken"), "0.3.0", tr("签名已损坏", "code signature is broken")),
            (try dmg(version: "0.3.0", sig: "valid adhoc", id: "com.evil.app"), "0.3.0", tr("标识不匹配", "not StarDive")),
            (try dmg(version: "0.2.5", sig: "valid adhoc"), "0.3.0", tr("与目标版本 0.3.0 不符", "not 0.3.0")),
            (try dmg(version: "0.1.0", sig: "valid adhoc"), "0.1.0", tr("版本更旧", "older version")),
        ]
        for (d, expected, words) in cases {
            do {
                _ = try i.stage(dmg: d, runningApp: running, expectedVersion: expected, manifestTeamID: nil)
                Issue.record("accepted: \(words)")
            } catch let f as UpdateInstall.Failure {
                #expect(f.message.contains(words), "\(f.message)")
            }
            #expect(version(running) == "0.2.0")
            #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
        }
        let empty = root.appendingPathComponent("empty-dmg")
        try FileManager.default.createDirectory(at: empty, withIntermediateDirectories: true)
        #expect(throws: UpdateInstall.Failure.self) {
            try i.stage(dmg: empty, runningApp: running, expectedVersion: "0.3.0", manifestTeamID: nil)
        }
        let mounts = (try? FileManager.default.contentsOfDirectory(atPath: i.updatesDir.path)) ?? []
        #expect(mounts.isEmpty, "mount points left: \(mounts)")
    }

    @Test func stagedCopyTamperedBeforeInstallIsRefused() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "valid adhoc")
        let i = installer()
        let s = try i.stage(dmg: try dmg(version: "0.3.0", sig: "valid adhoc"), runningApp: running,
                            expectedVersion: "0.3.0", manifestTeamID: nil)
        try "broken".write(to: s.app.appendingPathComponent("Contents/Resources/sig.txt"), atomically: true, encoding: .utf8)
        #expect(throws: UpdateInstall.Failure.self) { try i.install(s, runningApp: running) }
        #expect(version(running) == "0.2.0")
    }

    // MARK: the real signature checker

    @Test func realCheckerReadsAdhocSignature() throws {
        defer { cleanup() }
        let app = try Self.makeApp(at: apps.appendingPathComponent("Signed.app"), version: "0.3.0", sig: "n/a")
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/codesign")
        p.arguments = ["--force", "--sign", "-", app.path]
        p.standardError = FileHandle.nullDevice
        try p.run()
        p.waitUntilExit()
        try #require(p.terminationStatus == 0)
        let checker = UpdateInstall.SecSignatureChecker()
        let sig = checker.signature(of: app, team: nil)
        #expect(sig.valid && sig.adhoc && sig.teamID == nil)
        let runningSig = checker.runningSignature(of: app)
        #expect(runningSig == sig)
        // Signed, but not by an Apple-issued Developer ID of that team: refused.
        #expect(!checker.signature(of: app, team: "ABCDE12345").valid)
        #expect(!checker.signature(of: app, team: "bad\" or true").valid)  // never reaches the requirement text
        try "changed".write(to: app.appendingPathComponent("Contents/MacOS/StarDive"), atomically: true, encoding: .utf8)
        #expect(!checker.signature(of: app, team: nil).valid)
        #expect(!checker.runningSignature(of: app).valid)
        #expect(!checker.signature(of: root.appendingPathComponent("missing.app"), team: nil).valid)
    }

    @Test func stageChecksSignaturePairOnlyOnce() throws {
        final class CountingSigner: UpdateInstall.SignatureChecking {
            let base = FileSigner()
            var runningCalls = 0
            var candidateCalls = 0
            func runningSignature(of bundle: URL) -> UpdateInstall.Signature {
                runningCalls += 1
                return UpdateInstall.defaultRunningSignature(using: base, of: bundle)
            }
            func signature(of bundle: URL, team: String?) -> UpdateInstall.Signature {
                candidateCalls += 1
                return base.signature(of: bundle, team: team)
            }
        }
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "valid ABCDE12345")
        let signer = CountingSigner()
        let i = UpdateInstaller(profile: profile, signatures: signer, mounter: FolderMounter())
        let staged = try i.stage(dmg: try dmg(version: "0.3.0", sig: "valid ABCDE12345"), runningApp: running,
                                 expectedVersion: "0.3.0", manifestTeamID: "ABCDE12345")
        #expect(staged.note == nil)
        #expect(signer.runningCalls == 1)
        #expect(signer.candidateCalls == 1)
    }

    @Test func developerIDRequirementIsAppleAnchoredAndCompiles() throws {
        let text = try #require(UpdateInstall.developerIDRequirement(team: "ABCDE12345"))
        #expect(text == "anchor apple generic and certificate leaf[field.1.2.840.113635.100.6.1.13] "
            + "and certificate leaf[subject.OU] = \"ABCDE12345\"")
        var req: SecRequirement?
        #expect(SecRequirementCreateWithString(text as CFString, [], &req) == errSecSuccess)
        for bad in ["", "abcde12345", "ABCDE1234", "ABCDE123456", "ABCDE\"1234", "ABCDE 1234"] {
            #expect(UpdateInstall.developerIDRequirement(team: bad) == nil, "\(bad)")
        }
    }

    @Test func selfSignedTeamIDIsNotTrusted() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "valid ABCDE12345")
        let i = installer()
        do {
            _ = try i.stage(dmg: try dmg(version: "0.3.0", sig: "selfsigned ABCDE12345"), runningApp: running,
                            expectedVersion: "0.3.0", manifestTeamID: "ABCDE12345")
            Issue.record("a self-signed certificate carrying the team ID was accepted")
        } catch let f as UpdateInstall.Failure {
            #expect(f.message.contains(tr("签名已损坏", "code signature is broken")), "\(f.message)")
        }
        #expect(version(running) == "0.2.0")
        #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
    }

    @Test func runningAppWithUnanchoredTeamFallsBackToTheManifestRule() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "selfsigned ABCDE12345")
        let s = try installer().stage(dmg: try dmg(version: "0.3.0", sig: "valid adhoc"), runningApp: running,
                                      expectedVersion: "0.3.0", manifestTeamID: nil)
        #expect(s.note == UpdateInstall.adhocNote)
    }

    @Test func tamperedRunningDeveloperIDAppRefusesEvenAnAdhocCandidate() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "tampered ABCDE12345")
        for sig in ["valid adhoc", "valid ABCDE12345"] {
            do {
                _ = try installer().stage(dmg: try dmg(version: "0.3.0", sig: sig), runningApp: running,
                                          expectedVersion: "0.3.0", manifestTeamID: "ABCDE12345")
                Issue.record("staged \(sig) over a tampered install")
            } catch let f as UpdateInstall.Failure {
                #expect(f.message == UpdateInstall.runningBroken, "\(f.message)")
            }
            #expect(version(running) == "0.2.0")
            #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
        }
    }

    @Test func symlinkedAppInTheImageIsRefused() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "valid adhoc")
        let elsewhere = try Self.makeApp(at: root.appendingPathComponent("elsewhere/StarDive.app"), version: "0.3.0",
                                         sig: "valid adhoc")
        let image = root.appendingPathComponent("dmg-link")
        try FileManager.default.createDirectory(at: image, withIntermediateDirectories: true)
        try FileManager.default.createSymbolicLink(at: image.appendingPathComponent("StarDive.app"),
                                                   withDestinationURL: elsewhere)
        do {
            _ = try installer().stage(dmg: image, runningApp: running, expectedVersion: "0.3.0", manifestTeamID: nil)
            Issue.record("a symlinked StarDive.app was staged")
        } catch let f as UpdateInstall.Failure {
            #expect(f.message.contains(tr("不是有效应用包", "a link or a file")), "\(f.message)")
        }
        #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
    }

    @Test func wholeDiskFromAttachPlist() {
        let plist = """
        <?xml version="1.0" encoding="UTF-8"?>
        <plist version="1.0"><dict><key>system-entities</key><array>
        <dict><key>dev-entry</key><string>/dev/disk7</string></dict>
        <dict><key>dev-entry</key><string>/dev/disk7s1</string><key>mount-point</key><string>/m</string></dict>
        </array></dict></plist>
        """
        #expect(UpdateInstall.Hdiutil.wholeDisk(plist: Data(plist.utf8)) == "/dev/disk7")
        #expect(UpdateInstall.Hdiutil.wholeDisk(plist: Data("junk".utf8)) == nil)
    }

    // MARK: rollback path & signature hardening + irreversible install commit

    @Test func rollbackRefusesTamperedPathsSymlinksBundleIDAndSignatures() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.2.0", sig: "valid ABCDE12345")
        let i = installer()
        let staged = try i.stage(dmg: try dmg(version: "0.3.0", sig: "valid ABCDE12345"), runningApp: running,
                                 expectedVersion: "0.3.0", manifestTeamID: "ABCDE12345")
        let baseState = try i.install(staged, runningApp: running)
        #expect(version(running) == "0.3.0")

        func writeState(previousPath: String, fromVersion: String = "0.2.0") throws {
            var s = baseState
            s.fromVersion = fromVersion
            s.previousPath = previousPath
            s.brainFailures = UpdateInstall.failuresBeforeRollback
            try i.save(s)
        }

        // 1. External path outside profile
        let external = try Self.makeApp(at: root.appendingPathComponent("external/StarDive.app"),
                                        version: "0.2.0", sig: "valid ABCDE12345")
        try writeState(previousPath: external.path)
        #expect(i.rollbackVersion == nil)
        #expect(throws: UpdateInstall.Failure.self) { try i.rollback(runningApp: running) }
        #expect(version(running) == "0.3.0")

        // 2. Path traversal (`..`)
        try writeState(previousPath: profile.path + "/Updates/../StarDive-previous.app")
        #expect(i.rollbackVersion == nil)
        #expect(throws: UpdateInstall.Failure.self) { try i.rollback(runningApp: running) }
        try writeState(previousPath: profile.path + "/../external/StarDive.app")
        #expect(throws: UpdateInstall.Failure.self) { try i.rollback(runningApp: running) }
        #expect(version(running) == "0.3.0")

        // 3. Symlink at StarDive-previous.app (with and without trailing slash)
        let savedBackup = root.appendingPathComponent("saved-backup.app")
        try FileManager.default.moveItem(at: i.previousApp, to: savedBackup)
        try FileManager.default.createSymbolicLink(at: i.previousApp, withDestinationURL: external)
        for path in [i.previousApp.path, i.previousApp.path + "/"] {
            try writeState(previousPath: path)
            #expect(i.rollbackVersion == nil)
            #expect(throws: UpdateInstall.Failure.self) { try i.rollback(runningApp: running) }
            #expect(version(running) == "0.3.0")
        }
        try FileManager.default.removeItem(at: i.previousApp)
        try FileManager.default.moveItem(at: savedBackup, to: i.previousApp)
        try writeState(previousPath: i.previousApp.path)

        // 4. Bundle ID mismatch
        try FileManager.default.removeItem(at: i.previousApp)
        try Self.makeApp(at: i.previousApp, version: "0.2.0", sig: "valid ABCDE12345", id: "com.evil.app")
        #expect(throws: UpdateInstall.Failure.self) { try i.rollback(runningApp: running) }
        #expect(version(running) == "0.3.0")
        #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])

        // 5. Invalid CFBundleShortVersionString
        try FileManager.default.removeItem(at: i.previousApp)
        try Self.makeApp(at: i.previousApp, version: "not-semver", sig: "valid ABCDE12345")
        #expect(throws: UpdateInstall.Failure.self) { try i.rollback(runningApp: running) }
        #expect(version(running) == "0.3.0")

        // 6. Broken / wrong-team / self-signed / ad-hoc signatures against Developer ID running app
        for badSig in ["broken", "valid ZZZZZ99999", "selfsigned ABCDE12345", "valid adhoc"] {
            try FileManager.default.removeItem(at: i.previousApp)
            try Self.makeApp(at: i.previousApp, version: "0.2.0", sig: badSig)
            #expect(throws: UpdateInstall.Failure.self, "should refuse backup sig: \(badSig)") {
                try i.rollback(runningApp: running)
            }
            #expect(version(running) == "0.3.0")
            #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
        }

        // 7. Restoring a legitimate matching Developer ID backup succeeds
        try FileManager.default.removeItem(at: i.previousApp)
        try Self.makeApp(at: i.previousApp, version: "0.2.0", sig: "valid ABCDE12345")
        #expect(i.rollbackVersion == "0.2.0")
        try i.rollback(runningApp: running)
        #expect(version(running) == "0.2.0")
        #expect(i.load() == nil)
        #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
    }

    @Test func rollbackWithRealSignatureCheckerRefusesTamperedBackup() throws {
        defer { cleanup() }
        func adhocSign(_ app: URL) throws {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/codesign")
            p.arguments = ["--force", "--sign", "-", app.path]
            p.standardError = FileHandle.nullDevice
            try p.run()
            p.waitUntilExit()
            try #require(p.terminationStatus == 0)
        }
        try Self.makeApp(at: running, version: "0.2.0", sig: "n/a")
        try adhocSign(running)
        let d = try dmg(version: "0.3.0", sig: "n/a")
        try adhocSign(d.appendingPathComponent("StarDive.app"))

        let realInstaller = UpdateInstaller(profile: profile, signatures: UpdateInstall.SecSignatureChecker(),
                                            mounter: FolderMounter())
        let staged = try realInstaller.stage(dmg: d, runningApp: running, expectedVersion: "0.3.0", manifestTeamID: nil)
        try realInstaller.install(staged, runningApp: running)
        #expect(version(running) == "0.3.0")

        // Tamper with the backup binary so real SecStaticCodeCheckValidity fails.
        try "tampered".write(to: realInstaller.previousApp.appendingPathComponent("Contents/MacOS/StarDive"),
                             atomically: true, encoding: .utf8)
        #expect(throws: UpdateInstall.Failure.self) { try realInstaller.rollback(runningApp: running) }
        #expect(version(running) == "0.3.0")
        #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
    }

    @Test func installSucceedsBestEffortWhenPostReplaceBackupAndStateFail() throws {
        defer {
            try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: profile.path)
            cleanup()
        }
        try Self.makeApp(at: running, version: "0.2.0", sig: "valid adhoc")
        let i = installer()
        var warnings: [String] = []
        i.onWarning = { warnings.append($0) }
        let staged = try i.stage(dmg: try dmg(version: "0.3.0", sig: "valid adhoc"), runningApp: running,
                                 expectedVersion: "0.3.0", manifestTeamID: nil)

        // 1. Make profile read-only so `moveItem(to: previousApp)` fails AFTER
        // `replaceItemAt` has already committed the new bundle on disk.
        // Must not throw and must not record an invalid `previousPath`.
        try FileManager.default.setAttributes([.posixPermissions: 0o500], ofItemAtPath: profile.path)
        let state = try i.install(staged, runningApp: running)
        #expect(state.fromVersion == "0.2.0" && state.toVersion == "0.3.0")
        #expect(state.previousPath.isEmpty)
        #expect(version(running) == "0.3.0")
        #expect(warnings.count == 1)
        #expect(i.load() == nil)
        #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])

        // 2. Make profile writable again, but place a directory at `stateURL` so
        // `moveItem(to: previousApp)` succeeds while `save(state)` fails.
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: profile.path)
        try FileManager.default.createDirectory(at: i.stateURL, withIntermediateDirectories: true)
        warnings.removeAll()
        let staged2 = try i.stage(dmg: try dmg(version: "0.4.0", sig: "valid adhoc"), runningApp: running,
                                  expectedVersion: "0.4.0", manifestTeamID: nil)
        let state2 = try i.install(staged2, runningApp: running)
        #expect(state2.fromVersion == "0.3.0" && state2.toVersion == "0.4.0")
        #expect(state2.previousPath == i.previousApp.path)
        #expect(version(running) == "0.4.0")
        #expect(version(i.previousApp) == "0.3.0")
        #expect(warnings.count == 1)
        #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
    }

    @Test func checkAndCheckRollbackRefuseSymlinkStagedAndMissingCandidateIdentifier() throws {
        defer { cleanup() }
        try Self.makeApp(at: running, version: "0.3.0", sig: "valid ABCDE12345")
        let realTarget = try Self.makeApp(at: root.appendingPathComponent("real/StarDive.app"),
                                          version: "0.4.0", sig: "valid ABCDE12345")
        let linkStaged = UpdateInstaller.stagedApp(next: running)
        try FileManager.default.createSymbolicLink(at: linkStaged, withDestinationURL: realTarget)

        let i = installer()
        // 1. `check` refuses a symlink at staged even when it points at a valid newer bundle.
        #expect(throws: UpdateInstall.Failure.self) {
            try i.check(staged: linkStaged, runningApp: running, expectedVersion: "0.4.0", manifestTeamID: "ABCDE12345")
        }

        // 2. `checkRollback` refuses a symlink at staged.
        let fakeState = UpdateInstall.State(fromVersion: "0.4.0", toVersion: "0.3.0",
                                            appPath: running.path, previousPath: i.previousApp.path)
        #expect(throws: UpdateInstall.Failure.self) {
            try i.checkRollback(staged: linkStaged, runningApp: running, state: fakeState)
        }
        try FileManager.default.removeItem(at: linkStaged)

        // 3. `checkRollback` refuses nil, empty, or mismatched candidate signing identifier
        // whenever `running.identifier` is non-empty.
        struct IdentSigner: UpdateInstall.SignatureChecking {
            let runningURL: URL
            let candidateIdentifier: String?
            func signature(of bundle: URL, team: String?) -> UpdateInstall.Signature {
                let ident = bundle.standardizedFileURL == runningURL.standardizedFileURL
                    ? "com.starixs.StarDive"
                    : candidateIdentifier
                return UpdateInstall.Signature(valid: true, teamID: "ABCDE12345", adhoc: false, identifier: ident)
            }
        }
        let prevStaged = try Self.makeApp(at: linkStaged, version: "0.2.0", sig: "valid ABCDE12345")
        let rollbackState = UpdateInstall.State(fromVersion: "0.2.0", toVersion: "0.3.0",
                                                appPath: running.path, previousPath: i.previousApp.path)
        for badIdent in [nil as String?, "", "com.evil.other"] {
            let strictInstaller = UpdateInstaller(
                profile: profile,
                signatures: IdentSigner(runningURL: running, candidateIdentifier: badIdent),
                mounter: FolderMounter()
            )
            #expect(throws: UpdateInstall.Failure.self, "should refuse candidate identifier \(String(describing: badIdent))") {
                try strictInstaller.checkRollback(staged: prevStaged, runningApp: running, state: rollbackState)
            }
        }
        // Matching non-empty signing identifier passes.
        let matchingInstaller = UpdateInstaller(
            profile: profile,
            signatures: IdentSigner(runningURL: running, candidateIdentifier: "com.starixs.StarDive"),
            mounter: FolderMounter()
        )
        try matchingInstaller.checkRollback(staged: prevStaged, runningApp: running, state: rollbackState)
    }
}
