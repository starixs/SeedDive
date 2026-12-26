import AppKit
import FreefallClient
import FreefallCore

/// Settings > Privacy's per-app notes: runs the brain's `notes --json` with its
/// own Python (the bundled one first), off the main thread, and keeps what it
/// answered. The brain stores the notes; this only shows and edits them.
final class AppNotesModel: ObservableObject {
    @Published private(set) var answer = AppNotes.Answer(ok: true, error: nil, app: nil, apps: [:], enabled: true)
    @Published private(set) var error: String?
    @Published private(set) var working = false
    /// The running apps' names, as macOS reports them (localized).
    @Published private(set) var choices: [String] = []
    private let work = DispatchQueue(label: "com.starixs.StarDive-notes")
    private let appPath: String

    init(appPath: String = Bundle.main.bundleURL.path) {
        self.appPath = appPath
    }

    func refreshChoices() {
        let running = NSWorkspace.shared.runningApplications.map {
            (name: $0.localizedName, regular: $0.activationPolicy == .regular)
        }
        choices = AppNotes.choices(running: running, own: NSRunningApplication.current.localizedName)
    }

    func refresh() { run(AppNotes.listArguments) }
    func add(app: String, note: String, done: @escaping (Bool) -> Void = { _ in }) {
        run(AppNotes.addArguments(app: app, note: note), done: done)
    }
    func update(app: String, index: Int, note: String, ifVersion: String,
                done: @escaping (Bool) -> Void = { _ in }) {
        run(AppNotes.updateArguments(app: app, index: index, note: note, ifVersion: ifVersion), done: done)
    }
    func removeLine(app: String, index: Int, ifVersion: String,
                    done: @escaping (Bool) -> Void = { _ in }) {
        run(AppNotes.removeLineArguments(app: app, index: index, ifVersion: ifVersion), done: done)
    }
    func remove(_ removal: AppNoteRemoval, done: @escaping (Bool) -> Void = { _ in }) {
        run(removal.arguments, done: done)
    }

    private func run(_ arguments: [String], done: @escaping (Bool) -> Void = { _ in }) {
        guard !working else { return }
        guard let cmd = try? BrainLaunch.pythonCommand(
            arguments, install: BrainProcess.readInstall(), bundlePath: appPath,
            uvCandidates: BrainProcess.uvCandidates, exists: { FileManager.default.fileExists(atPath: $0) })
        else {
            error = BrainLaunch.notInstalledMessage
            done(false)
            return
        }
        working = true
        let runner = UpdateCheck.Runner(command: cmd)
        work.async { [weak self] in
            let got = runner.run(arguments, timeout: 30).flatMap(AppNotes.parse)
            DispatchQueue.main.async {
                guard let self else { return }
                self.working = false
                if let got {
                    self.answer = got
                    self.error = got.ok ? nil : got.error
                } else {
                    self.error = tr("本机服务暂无响应，请稍后重试。", "The brain did not answer. Try again in a moment.")
                }
                done(got?.ok == true)
            }
        }
    }
}

/// The draft stays on this Mac. Never reuse its index for a different list of notes.
struct AppNoteEdit {
    var app: String?
    var index: Int?
    var version: String?
    var draft = ""

    func conflicts(with apps: [String: [String]]) -> Bool {
        guard let app else { return false }
        return version != AppNotes.lineVersion(apps[app] ?? [])
    }

    mutating func didRemove(app: String, index: Int, lines: [String], success: Bool) {
        guard success, self.app == app, let selected = self.index,
              version == AppNotes.lineVersion(lines), lines.indices.contains(index) else { return }
        guard selected != index else {
            self = AppNoteEdit()
            return
        }
        var remaining = lines
        remaining.remove(at: index)
        if index < selected { self.index = selected - 1 }
        version = AppNotes.lineVersion(remaining)
    }

    mutating func didClear(app: String, success: Bool) {
        if success && self.app == app { self = AppNoteEdit() }
    }
}

/// Snapshot the displayed list when the user opens the confirmation dialog.
struct AppNoteRemoval {
    let app: String
    let arguments: [String]

    init(app: String, lines: [String]) {
        self.app = app
        arguments = AppNotes.removeArguments(app: app, ifVersion: AppNotes.lineVersion(lines))
    }
}
