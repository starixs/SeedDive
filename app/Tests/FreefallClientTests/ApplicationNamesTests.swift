import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct ApplicationNamesTests {
    private struct Running: ApplicationNames.Running {
        var bundleIdentifier: String?
        var localizedName: String?
        var executableURL: URL?
        var bundleURL: URL?
    }

    @Test func runningAppNameTiesNeverFallThrough() {
        let a = URL(fileURLWithPath: "/Fixture/A.app", isDirectory: true)
        let b = URL(fileURLWithPath: "/Fixture/B.app", isDirectory: true)
        let tool = URL(fileURLWithPath: "/Fixture/Tool", isDirectory: false)
        let one = Running(bundleIdentifier: "demo.writer", localizedName: "Writer", executableURL: tool, bundleURL: a)
        let two = Running(bundleIdentifier: "demo.writer", localizedName: "Writer", executableURL: tool, bundleURL: b)
        for order in [[one, two], [two, one]] {
            for name in ["demo.writer", "WRITER", "Tool"] {
                let result = ApplicationNames.running(name, in: order) { .app(path: "/Fixture/Fallback.app") }
                #expect(result == nil)
            }
        }
    }

    @Test func runningNamesKeepTheirPriorityAndCanShareABundle() {
        let a = URL(fileURLWithPath: "/Fixture/A.app", isDirectory: true)
        let b = URL(fileURLWithPath: "/Fixture/B.app", isDirectory: true)
        let one = Running(bundleIdentifier: "demo.writer", localizedName: "Writer", bundleURL: a)
        let two = Running(localizedName: "demo.writer", executableURL: b.appendingPathComponent("Writer"), bundleURL: b)
        func resolve(_ name: String, _ apps: [Running]) -> OpenTarget? {
            ApplicationNames.running(name, in: apps) { .app(path: "/Fixture/Fallback.app") }
        }
        #expect(resolve("demo.writer", [two, one]) == .app(path: a.path))
        #expect(resolve("Writer", [two, one]) == .app(path: a.path))
        #expect(resolve("Writer", [one, one]) == .app(path: a.path))
        #expect(resolve("Writer", [one, Running(localizedName: "Writer")]) == nil)
        #expect(resolve("Writer", [Running(localizedName: "Writer")]) == .app(path: "/Fixture/Fallback.app"))
        #expect(resolve("Writer", [Running(localizedName: "Writer"), Running(localizedName: "Writer")]) == nil)
        #expect(resolve("Unknown", [one]) == .app(path: "/Fixture/Fallback.app"))

        let missing = Running(bundleIdentifier: "demo.writer")
        let alias = Running(localizedName: "demo.writer", bundleURL: a)
        #expect(resolve("demo.writer", [missing, two, alias]) == nil)
        #expect(resolve("demo.writer", [alias, two, missing]) == nil)
        #expect(resolve("demo.writer", [missing, two]) == .app(path: b.path))
        #expect(resolve("Writer", [Running(localizedName: "Writer"), two]) == .app(path: b.path))
    }

    /// A locale this Mac does not use, so the name is only in another language.
    private func otherLocale() throws -> String {
        try #require(Locale.availableIdentifiers.sorted().first { $0.count == 2 && !Locale.preferredLanguages.contains($0) })
    }

    /// Metadata only. The test bundles contain no executable.
    @discardableResult
    private func writeApp(in directory: URL, file: String = UUID().uuidString, id: String? = nil,
                          name: String = UUID().uuidString, localized alias: String? = nil) throws -> URL {
        let url = directory.appendingPathComponent("\(file).app")
        let contents = url.appendingPathComponent("Contents")
        try FileManager.default.createDirectory(at: contents, withIntermediateDirectories: true)
        let info = ["CFBundleIdentifier": id ?? "example.\(UUID().uuidString)",
                    "CFBundleName": name, "CFBundlePackageType": "APPL"]
        try PropertyListSerialization.data(fromPropertyList: info, format: .xml, options: 0)
            .write(to: contents.appendingPathComponent("Info.plist"))
        if let alias {
            let resources = contents.appendingPathComponent("Resources/\(try otherLocale()).lproj")
            try FileManager.default.createDirectory(at: resources, withIntermediateDirectories: true)
            try PropertyListSerialization.data(fromPropertyList: ["CFBundleDisplayName": alias], format: .xml, options: 0)
                .write(to: resources.appendingPathComponent("InfoPlist.strings"))
        }
        return url
    }

    private func tempDir() -> URL {
        FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    }

    private func path(_ target: OpenTarget?) -> String? {
        guard case .app(let path) = target else { return nil }
        return URL(fileURLWithPath: path).resolvingSymlinksInPath().path
    }

    private func real(_ url: URL) -> String { url.resolvingSymlinksInPath().path }

    @Test func exactLocalizedNameResolvesOnlyOneBundle() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let name = "Δ42 Tools"
        let first = try writeApp(in: dir, localized: name)
        let id = try #require(Bundle(url: first)?.bundleIdentifier)
        func resolve(_ query: String) -> OpenTarget? {
            ApplicationNames.installed(query, directories: [dir.path])
        }
        #expect(path(resolve("  " + name.lowercased())) == real(first))
        #expect(resolve("Tools") == nil)
        #expect(resolve("CFBundleDisplayName") == nil)
        #expect(resolve("../" + name) == nil)
        try writeApp(in: dir, localized: name)
        #expect(resolve(name) == nil)
        #expect(path(resolve(id)) == real(first))
    }

    /// An app's translated name never takes another app's filename, bundle
    /// identifier or Info.plist name: the bundle that really has it wins.
    @Test func localizedNameNeverMatchesAnotherAppsBundle() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let alpha = try writeApp(in: dir, file: "Alpha", id: "example.alpha", name: "Alpha Writer")
        try writeApp(in: dir, file: "Beta1", localized: "Alpha")
        try writeApp(in: dir, file: "Beta2", localized: "example.alpha")
        try writeApp(in: dir, file: "Beta3", localized: "Alpha Writer")
        for query in ["Alpha", "alpha.app", "example.alpha", "EXAMPLE.ALPHA", "Alpha Writer"] {
            #expect(path(ApplicationNames.installed(query, directories: [dir.path])) == real(alpha), "\(query)")
        }
        #expect(ApplicationNames.match("example.alpha", url: alpha) == .identity)
        #expect(ApplicationNames.match("example.alpha", url: dir.appendingPathComponent("Beta2.app")) == .localized)
    }

    /// Two apps with the same identity are ambiguous even when a third has
    /// that name as a translation: nothing is opened.
    @Test func ambiguousIdentityIsRefusedNotHandedToATranslation() throws {
        let one = tempDir(), two = tempDir()
        defer { [one, two].forEach { try? FileManager.default.removeItem(at: $0) } }
        try writeApp(in: one, file: "Gamma")
        try writeApp(in: two, file: "Gamma")
        try writeApp(in: one, file: "Delta", localized: "Gamma")
        #expect(ApplicationNames.installed("Gamma", directories: [one.path, two.path]) == nil)
    }

    // MARK: - Private mode: only the shared app opens, whatever name is used

    private func executor(target: String, dir: URL, mode: InputMode = .drive) -> (Executor, () -> [OpenTarget]) {
        let ex = Executor(mode: mode, targetApp: target, poster: RecordingPoster())
        ex.resolveOpen = { ApplicationNames.installed($0, directories: [dir.path]) }
        var opened: [OpenTarget] = []
        ex.performOpen = { target, _ in opened.append(target); return nil }
        ex.runningPID = { _ in nil }
        return (ex, { opened })
    }

    @Test func privateModeOpensTheSharedAppByItsLocalizedOrBundleName() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let shared = try writeApp(in: dir, file: "SharedApp", id: "example.sharedapp", localized: "Partagé")
        for target in ["SharedApp", "example.sharedapp"] {
            for query in ["Partagé", "example.sharedapp", "SharedApp"] {
                let (ex, opened) = executor(target: target, dir: dir, mode: .background)
                let out = ex.open(query)
                #expect(out.ok, "target \(target), open \(query): \(out.error ?? "")")
                #expect(opened().map(path) == [real(shared)])
            }
        }
    }

    @Test func privateModeRefusesOtherAppsByLocalizedOrBundleName() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        try writeApp(in: dir, file: "SharedApp", id: "example.sharedapp")
        // Excluded: every app but the shared one, including one whose
        // translated name is the shared app's name or bundle identifier.
        try writeApp(in: dir, file: "Other", id: "example.other", localized: "Autre")
        let impostor = tempDir()
        defer { try? FileManager.default.removeItem(at: impostor) }
        try writeApp(in: impostor, file: "Impostor", id: "example.impostor", localized: "SharedApp")
        try writeApp(in: impostor, file: "Impostor2", id: "example.impostor2", localized: "example.sharedapp")
        for target in ["SharedApp", "example.sharedapp"] {
            for query in ["Autre", "example.other", "Other"] {
                let (ex, opened) = executor(target: target, dir: dir, mode: .background)
                #expect(ex.open(query).error == "off_target_app", "target \(target), open \(query)")
                #expect(opened().isEmpty)
            }
            // The shared app is not installed here: its name must not reach the impostors.
            for query in ["SharedApp", "example.sharedapp"] {
                let (ex, opened) = executor(target: target, dir: impostor, mode: .background)
                #expect(ex.open(query).error == "off_target_app", "target \(target), open \(query)")
                #expect(opened().isEmpty)
            }
        }
    }

    /// A translated name only picks the app `open` targets: the shared app
    /// (targetApp, which decides capture and input in Private mode) is the
    /// same afterwards, and a session without one does not gain one.
    @Test func openingByLocalizedNameNeverChangesTheSharedApp() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let shared = try writeApp(in: dir, file: "SharedApp", id: "example.sharedapp", localized: "Partagé")
        let other = try writeApp(in: dir, file: "Other", id: "example.other", localized: "Autre")
        for mode in InputMode.allCases {
            for target in ["SharedApp", "example.sharedapp"] {
                let (ex, opened) = executor(target: target, dir: dir, mode: mode)
                #expect(ex.open("Partagé").ok)
                #expect(ex.open("Autre").error == "off_target_app")
                #expect(ex.targetApp == target)
                #expect(opened().map(path) == [real(shared)])
            }
            let ex = Executor(mode: mode, poster: RecordingPoster())
            ex.resolveOpen = { ApplicationNames.installed($0, directories: [dir.path]) }
            var opened: [OpenTarget] = []
            ex.performOpen = { target, _ in opened.append(target); return nil }
            ex.runningPID = { _ in nil }
            #expect(ex.open("Autre").ok)
            #expect(ex.targetApp == nil)
            #expect(opened.map(path) == [real(other)])
        }
    }
}
