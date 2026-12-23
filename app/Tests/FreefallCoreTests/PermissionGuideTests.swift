import CoreGraphics
import Foundation
import Testing
@testable import FreefallCore

@Suite struct PermissionGuideTests {
    @Test func initialFocusPicksFirstMissingAndRespectsExplicitFocus() {
        let none = InputReadiness.Permissions(screenRecording: false, accessibility: false, microphone: .notAsked)
        let s1 = PermissionGuideState(grants: none)
        #expect(s1.active == .accessibility)
        #expect(s1.grantedCount == 0)
        #expect(!s1.allGranted)

        let onlyScreenMissing = InputReadiness.Permissions(screenRecording: false, accessibility: true, microphone: .allowed)
        let s2 = PermissionGuideState(grants: onlyScreenMissing)
        #expect(s2.active == .screenRecording)
        #expect(s2.grantedCount == 2)

        let explicit = PermissionGuideState(focus: .microphone, grants: none)
        #expect(explicit.active == .microphone)
    }

    @Test func grantingActiveStepAutoAdvancesUntilAllThreeComplete() {
        var state = PermissionGuideState(
            focus: .accessibility,
            grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)
        )

        // No change yet.
        #expect(state.update(grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)) == .unchanged)

        // Accessibility granted -> advances to Screen Recording.
        let t1 = state.update(grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked))
        #expect(t1 == .advanced(completed: .accessibility, next: .screenRecording))
        #expect(state.active == .screenRecording)
        #expect(state.lastCompleted == .accessibility)

        // Screen Recording preflight true BUT refused -> still not granted!
        let tRefused = state.update(
            grants: .init(screenRecording: true, accessibility: true, microphone: .notAsked),
            screenCaptureRefused: true
        )
        #expect(tRefused == .unchanged)
        #expect(state.active == .screenRecording)
        #expect(!state.isActiveGranted)

        // Screen Recording genuinely granted -> advances to Microphone.
        let t2 = state.update(
            grants: .init(screenRecording: true, accessibility: true, microphone: .notAsked),
            screenCaptureRefused: false
        )
        #expect(t2 == .advanced(completed: .screenRecording, next: .microphone))
        #expect(state.active == .microphone)

        // Microphone granted -> all complete.
        let t3 = state.update(grants: .init(screenRecording: true, accessibility: true, microphone: .allowed))
        #expect(t3 == .allComplete(completed: .microphone))
        #expect(state.allGranted)
        #expect(state.grantedCount == 3)
    }

    @Test func dragSupportMatchesMacOSPrivacyPanes() {
        #expect(PermissionKind.accessibility.supportsAppDrag)
        #expect(PermissionKind.screenRecording.supportsAppDrag)
        #expect(!PermissionKind.microphone.supportsAppDrag)
    }

    @Test func placementDocksBelowSystemSettingsAndClampsToVisibleScreen() {
        let screen = CGRect(x: 0, y: 40, width: 1440, height: 835)
        let panel = CGSize(width: 540, height: 210)

        // Plenty of space beneath System Settings -> centered below with 12 pt gap.
        let settings = CGRect(x: 360, y: 310, width: 720, height: 500)
        let placed = PermissionGuidePlacement.frame(panelSize: panel, settingsWindowFrame: settings, visibleScreen: screen)
        #expect(placed == CGRect(x: 450, y: 88, width: 540, height: 210))

        // System Settings near bottom-right -> clamped inside visible screen with margin.
        let lowRight = CGRect(x: 1050, y: 70, width: 700, height: 500)
        let clamped = PermissionGuidePlacement.frame(panelSize: panel, settingsWindowFrame: lowRight, visibleScreen: screen)
        #expect(clamped.maxX == screen.maxX - 16)
        #expect(clamped.minY == screen.minY + 16)

        // No System Settings window visible yet -> centered near bottom.
        let fallback = PermissionGuidePlacement.frame(panelSize: panel, settingsWindowFrame: nil, visibleScreen: screen)
        #expect(fallback.midX == screen.midX)
        #expect(fallback.minY == screen.minY + 40)
    }

    @Test func quartzRectConvertsToAppKitCoordinates() {
        let quartz = CGRect(x: 200, y: 120, width: 700, height: 480)
        let appKit = PermissionGuidePlacement.appKitRect(fromQuartz: quartz, mainScreenHeight: 900)
        #expect(appKit == CGRect(x: 200, y: 300, width: 700, height: 480))
    }

    @Test func bundleResolutionPrefersAppBundleThenApplicationsFallback() {
        let appURL = URL(fileURLWithPath: "/Users/test/Desktop/StarDive.app")
        #expect(PermissionGuideBundle.resolveDragURL(bundleURL: appURL) == appURL)

        let debugBinary = URL(fileURLWithPath: "/tmp/build/debug/FreefallApp")
        let fallback = PermissionGuideBundle.resolveDragURL(
            bundleURL: debugBinary,
            fallbackAppPath: "/Applications/StarDive.app",
            exists: { $0 == "/Applications/StarDive.app" }
        )
        #expect(fallback.path == "/Applications/StarDive.app")

        let noFallback = PermissionGuideBundle.resolveDragURL(
            bundleURL: debugBinary,
            fallbackAppPath: "/Applications/StarDive.app",
            exists: { _ in false }
        )
        #expect(noFallback == debugBinary)
    }

    @Test func copyUsesActiveMacOSControlPermissionName() {
        let macOS272 = OperatingSystemVersion(majorVersion: 27, minorVersion: 2, patchVersion: 0)
        let copy = PermissionGuideCopy.make(for: .accessibility, microphone: .notAsked, version: macOS272, chinese: true)
        #expect(copy.headline.contains(ControlPermission.deviceControlChineseName))
        #expect(copy.dragBadge != nil)

        let micAsk = PermissionGuideCopy.make(for: .microphone, microphone: .notAsked, chinese: true)
        #expect(micAsk.dragBadge == nil)
        #expect(micAsk.headline.contains("允许"))

        let micDenied = PermissionGuideCopy.make(for: .microphone, microphone: .denied, chinese: true)
        #expect(micDenied.headline.contains("开关"))
    }
}
