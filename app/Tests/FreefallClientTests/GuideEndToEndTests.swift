import AppKit
import Foundation

/// Launch a separate background instance. Only its owner terminates it.
enum TestFixtureApp {
    static let url = URL(fileURLWithPath: BrainProcessTests.root + "/app/build/FixtureApp.app")

    @MainActor static func launch(scenario: String? = nil) async throws -> NSRunningApplication {
        let config = NSWorkspace.OpenConfiguration()
        config.activates = false
        config.createsNewApplicationInstance = true
        if let scenario { config.environment = ["FIXTURE_SCENARIO": scenario] }
        return try await NSWorkspace.shared.openApplication(at: url, configuration: config)
    }
}
