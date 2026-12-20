import Foundation
import Testing
@testable import FreefallCore

@Suite struct AppInstallGuardTests {
    private let userHome = "/tmp/seeddive-test-home"
    private var userApps: String { "\(userHome)/Applications" }

    @Test func installedInApplicationsPasses() {
        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "/Applications/SeedDive.app",
            userApplicationsDir: userApps,
            environment: [:]
        ) == .ok)

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "\(userApps)/SeedDive.app",
            userApplicationsDir: userApps,
            environment: [:]
        ) == .ok)
    }

    @Test func dmgTranslocationAndDownloadsPromptToMove() {
        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "/Volumes/SeedDive/SeedDive.app",
            userApplicationsDir: userApps,
            isReadOnlyVolume: true,
            environment: [:]
        ) == .needsMoveToApplications(reason: .diskImage, targetPath: "/Applications/SeedDive.app"))

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "/private/var/folders/xx/yy/T/AppTranslocation/1234/d/SeedDive.app",
            userApplicationsDir: userApps,
            isReadOnlyVolume: true,
            environment: [:]
        ) == .needsMoveToApplications(reason: .translocated, targetPath: "/Applications/SeedDive.app"))

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "\(userHome)/Downloads/SeedDive.app",
            userApplicationsDir: userApps,
            applicationsWritable: false,
            environment: [:]
        ) == .needsMoveToApplications(reason: .outsideApplications, targetPath: "\(userApps)/SeedDive.app"))
    }

    @Test func developerBuildAndSkipEnvDoNotInterruptNormalDevelopment() {
        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "\(userHome)/SeedDive/app/build/SeedDive.app",
            environment: [:]
        ) == .ok)

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "/Volumes/SeedDive/SeedDive.app",
            environment: [AppInstallGuard.skipEnvKey: "1"]
        ) == .ok)

        #expect(AppInstallGuard.evaluateInstall(
            bundlePath: "\(userHome)/Downloads/SeedDive.app",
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
            sourcePath: "\(userHome)/Downloads/SeedDive.app",
            targetPath: "/Applications/SeedDive.app",
            isReadOnlyVolume: false
        ))
        #expect(!AppInstallGuard.shouldTrashSourceAfterInstall(
            sourcePath: "/Volumes/SeedDive/SeedDive.app",
            targetPath: "/Applications/SeedDive.app",
            isReadOnlyVolume: true
        ))
        #expect(!AppInstallGuard.shouldTrashSourceAfterInstall(
            sourcePath: "/private/var/folders/a/b/AppTranslocation/1/d/SeedDive.app",
            targetPath: "/Applications/SeedDive.app",
            isReadOnlyVolume: false
        ))
        #expect(!AppInstallGuard.shouldTrashSourceAfterInstall(
            sourcePath: "\(userHome)/SeedDive/app/build/SeedDive.app",
            targetPath: "/Applications/SeedDive.app",
            isReadOnlyVolume: false
        ))
    }

    @Test func runningConflictDistinguishesSameAndDifferentInstalls() {
        #expect(AppInstallGuard.evaluateRunningConflict(
            currentPID: 100,
            currentBundlePath: "/Applications/SeedDive.app",
            peers: [.init(pid: 100, bundlePath: "/Applications/SeedDive.app")]
        ) == .none)

        #expect(AppInstallGuard.evaluateRunningConflict(
            currentPID: 200,
            currentBundlePath: "/Applications/SeedDive.app/",
            peers: [
                .init(pid: 100, bundlePath: "/Applications/SeedDive.app"),
                .init(pid: 200, bundlePath: "/Applications/SeedDive.app"),
            ]
        ) == .sameInstall(pid: 100))

        let conflict = AppInstallGuard.evaluateRunningConflict(
            currentPID: 83453,
            currentBundlePath: "/Volumes/SeedDive/SeedDive.app",
            peers: [
                .init(pid: 83446, bundlePath: "\(userHome)/SeedDive/app/build/SeedDive.app"),
                .init(pid: 83453, bundlePath: "/Volumes/SeedDive/SeedDive.app"),
            ]
        )
        #expect(conflict == .differentInstall(peers: [
            .init(pid: 83446, bundlePath: "\(userHome)/SeedDive/app/build/SeedDive.app"),
        ]))
    }
}
