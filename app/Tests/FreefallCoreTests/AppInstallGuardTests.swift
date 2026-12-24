import Foundation
import Testing
@testable import FreefallCore

@Suite struct AppInstallGuardTests {
    private let userHome = "/tmp/stardive-test-home"
    private var userApps: String { "\(userHome)/Applications" }

    @Test func installedInApplicationsPasses() {
        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "/Applications/StarDive.app",
            userApplicationsDir: userApps,
            environment: [:]
        ) == .ok)

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "\(userApps)/StarDive.app",
            userApplicationsDir: userApps,
            environment: [:]
        ) == .ok)
    }

    @Test func dmgTranslocationAndDownloadsPromptToMove() {
        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "/Volumes/StarDive/StarDive.app",
            userApplicationsDir: userApps,
            isReadOnlyVolume: true,
            environment: [:]
        ) == .needsMoveToApplications(reason: .diskImage, targetPath: "/Applications/StarDive.app"))

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "/private/var/folders/xx/yy/T/AppTranslocation/1234/d/StarDive.app",
            userApplicationsDir: userApps,
            isReadOnlyVolume: true,
            environment: [:]
        ) == .needsMoveToApplications(reason: .translocated, targetPath: "/Applications/StarDive.app"))

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "\(userHome)/Downloads/StarDive.app",
            userApplicationsDir: userApps,
            applicationsWritable: false,
            environment: [:]
        ) == .needsMoveToApplications(reason: .outsideApplications, targetPath: "\(userApps)/StarDive.app"))
    }

    @Test func developerBuildAndSkipEnvDoNotInterruptNormalDevelopment() {
        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "\(userHome)/StarDive/app/build/StarDive.app",
            environment: [:]
        ) == .ok)

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "/Volumes/StarDive/StarDive.app",
            environment: [AppInstallGuard.skipEnvKey: "1"]
        ) == .ok)

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "\(userHome)/Downloads/StarDive.app",
            environment: [:],
            isDebugBuild: true
        ) == .ok)

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "/usr/local/bin/FreefallApp",
            environment: [:]
        ) == .ok)
    }

    @Test func sourceTrashingProtectsDiskImagesAndDevBuilds() {
        #expect(AppInstallGuard.shouldTrashSourceAfterInstall(
            sourcePath: "\(userHome)/Downloads/StarDive.app",
            targetPath: "/Applications/StarDive.app",
            isReadOnlyVolume: false
        ))
        #expect(!AppInstallGuard.shouldTrashSourceAfterInstall(
            sourcePath: "/Volumes/StarDive/StarDive.app",
            targetPath: "/Applications/StarDive.app",
            isReadOnlyVolume: true
        ))
        #expect(!AppInstallGuard.shouldTrashSourceAfterInstall(
            sourcePath: "/private/var/folders/a/b/AppTranslocation/1/d/StarDive.app",
            targetPath: "/Applications/StarDive.app",
            isReadOnlyVolume: false
        ))
        #expect(!AppInstallGuard.shouldTrashSourceAfterInstall(
            sourcePath: "\(userHome)/StarDive/app/build/StarDive.app",
            targetPath: "/Applications/StarDive.app",
            isReadOnlyVolume: false
        ))
    }

    @Test func runningConflictDistinguishesSameAndDifferentInstalls() {
        #expect(AppInstallGuard.evaluateRunningConflict(
            currentPID: 100,
            currentBundlePath: "/Applications/StarDive.app",
            peers: [.init(pid: 100, bundlePath: "/Applications/StarDive.app")]
        ) == .none)

        #expect(AppInstallGuard.evaluateRunningConflict(
            currentPID: 200,
            currentBundlePath: "/Applications/StarDive.app/",
            peers: [
                .init(pid: 100, bundlePath: "/Applications/StarDive.app"),
                .init(pid: 200, bundlePath: "/Applications/StarDive.app"),
            ]
        ) == .sameInstall(pid: 100))

        let conflict = AppInstallGuard.evaluateRunningConflict(
            currentPID: 83453,
            currentBundlePath: "/Volumes/StarDive/StarDive.app",
            peers: [
                .init(pid: 83446, bundlePath: "\(userHome)/StarDive/app/build/StarDive.app"),
                .init(pid: 83453, bundlePath: "/Volumes/StarDive/StarDive.app"),
            ]
        )
        #expect(conflict == .differentInstall(peers: [
            .init(pid: 83446, bundlePath: "\(userHome)/StarDive/app/build/StarDive.app"),
        ]))
    }

    @Test func launchServicesRegistrationTargetsOnlyInstalledAppsOutsideTests() {
        #expect(AppInstallGuard.shouldRegisterRunningBundle(
            bundlePath: "/Applications/StarDive.app",
            userApplicationsDir: userApps,
            environment: [:]
        ))
        #expect(AppInstallGuard.shouldRegisterRunningBundle(
            bundlePath: "\(userApps)/StarDive.app",
            userApplicationsDir: userApps,
            environment: [:]
        ))

        // Never register DMG mounts, translocated bundles, dev builds, CLI binaries, or test runs.
        #expect(!AppInstallGuard.shouldRegisterRunningBundle(
            bundlePath: "/Volumes/StarDive/StarDive.app",
            userApplicationsDir: userApps,
            environment: [:]
        ))
        #expect(!AppInstallGuard.shouldRegisterRunningBundle(
            bundlePath: "/private/var/folders/xx/yy/T/AppTranslocation/1234/d/StarDive.app",
            userApplicationsDir: userApps,
            environment: [:]
        ))
        #expect(!AppInstallGuard.shouldRegisterRunningBundle(
            bundlePath: "\(userHome)/StarDive/app/build/StarDive.app",
            userApplicationsDir: userApps,
            environment: [:]
        ))
        #expect(!AppInstallGuard.shouldRegisterRunningBundle(
            bundlePath: "/Applications/StarDive.app",
            userApplicationsDir: userApps,
            environment: ["XCTestConfigurationFilePath": "/tmp/test.xctestconfiguration"]
        ))
        #expect(!AppInstallGuard.shouldRegisterRunningBundle(
            bundlePath: "/Applications/StarDive.app",
            userApplicationsDir: userApps,
            environment: [AppInstallGuard.skipEnvKey: "1"]
        ))
    }
}
