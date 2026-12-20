import Foundation
import Testing
@testable import FreefallCore

@Suite struct PermissionRecoveryTests {
    @Test func settingsURLsKeepLegacyPrimaryAndExtensionFallback() {
        let urls = PermissionRecovery.settingsURLs(for: "Privacy_Accessibility").map(\.absoluteString)
        #expect(urls == [
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
            "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_Accessibility",
            "x-apple.systempreferences:com.apple.preference.security",
        ])
    }

    @Test func bundleIdentifierValidationBlocksInjection() {
        #expect(PermissionRecovery.isSafeBundleIdentifier("com.starixs.SeedDive"))
        #expect(PermissionRecovery.isSafeBundleIdentifier("com.starixs.Seed-Dive_2"))

        for bad in [
            "",
            "SeedDive",
            ".com.starixs.SeedDive",
            "com.starixs..SeedDive",
            "com.starixs.SeedDive; rm -rf /",
            "com.starixs.SeedDive\" && whoami",
            "com.starixs.SeedDive$(id)",
            "com.starixs.SeedDive\nwhoami",
        ] {
            #expect(!PermissionRecovery.isSafeBundleIdentifier(bad), "expected reject for \(bad)")
            #expect(PermissionRecovery.tccutilArguments(for: .accessibility, bundleID: bad) == nil)
            #expect(PermissionRecovery.adminResetAppleScript(for: .accessibility, bundleID: bad) == nil)
        }
    }

    @Test func tccutilArgumentsAlwaysScopeToBundleID() {
        #expect(PermissionRecovery.tccutilArguments(for: .accessibility, bundleID: "com.starixs.SeedDive")
                == ["reset", "Accessibility", "com.starixs.SeedDive"])
        #expect(PermissionRecovery.tccutilArguments(for: .screenRecording, bundleID: "com.starixs.SeedDive")
                == ["reset", "ScreenCapture", "com.starixs.SeedDive"])
    }

    @Test func batchAdminResetDeduplicatesServicesInSingleScript() {
        let script = PermissionRecovery.adminResetAppleScript(
            for: [.accessibility, .screenRecording, .accessibility],
            bundleID: "com.starixs.SeedDive"
        )
        #expect(script == "do shell script \"/usr/bin/tccutil reset Accessibility com.starixs.SeedDive && /usr/bin/tccutil reset ScreenCapture com.starixs.SeedDive\" with administrator privileges")
        #expect(PermissionRecovery.adminResetAppleScript(for: [], bundleID: "com.starixs.SeedDive") == nil)
    }

    @Test func detectsUserCancellationFromOsascriptOutput() {
        #expect(PermissionRecovery.isUserCancelled(exitCode: 1, stderr: "execution error: User canceled. (-128)"))
        #expect(PermissionRecovery.isUserCancelled(exitCode: 1, stderr: "执行错误：用户已取消。(-128)"))
        #expect(!PermissionRecovery.isUserCancelled(exitCode: 0, stderr: ""))
        #expect(!PermissionRecovery.isUserCancelled(exitCode: 1, stderr: "tccutil: Failed to reset Accessibility"))
    }

    @Test func missingResettablePermissionsTracksMissingAccessibilityAndScreen() {
        let bothMissing = InputReadiness.Permissions(screenRecording: false, accessibility: false, microphone: .denied)
        #expect(PermissionRecovery.missingResettablePermissions(from: bothMissing) == [.accessibility, .screenRecording])

        let axOnly = InputReadiness.Permissions(screenRecording: true, accessibility: false, microphone: .allowed)
        #expect(PermissionRecovery.missingResettablePermissions(from: axOnly) == [.accessibility])

        let allGood = InputReadiness.Permissions(screenRecording: true, accessibility: true, microphone: .allowed)
        #expect(PermissionRecovery.missingResettablePermissions(from: allGood).isEmpty)
    }
}
