import CoreGraphics
import Foundation
import Testing
@testable import FreefallCore

@Suite struct PermissionGuideTests {
    @Test func initialFocusTargetsDragCapablePermissionsAndIgnoresMicrophone() {
        let none = InputReadiness.Permissions(screenRecording: false, accessibility: false, microphone: .notAsked)
        let s1 = PermissionGuideState(grants: none)
        #expect(s1.active == .accessibility)

        let onlyScreenMissing = InputReadiness.Permissions(screenRecording: false, accessibility: true, microphone: .notAsked)
        let s2 = PermissionGuideState(grants: onlyScreenMissing)
        #expect(s2.active == .screenRecording)

        // Microphone does not use drag-to-list, so focusing it falls back to first missing drag permission.
        let s3 = PermissionGuideState(focus: .microphone, grants: onlyScreenMissing)
        #expect(s3.active == .screenRecording)
    }

    @Test func grantingActivePermissionReportsCompletionAndNextDragTarget() {
        var state = PermissionGuideState(
            focus: .accessibility,
            grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)
        )
        #expect(state.update(grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)) == .unchanged)

        let t1 = state.update(grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked))
        #expect(t1 == .completed(.accessibility, nextMissing: .screenRecording))
        #expect(state.completedKind == .accessibility)

        state.focus(.screenRecording)
        #expect(state.completedKind == nil)

        // Screen Recording preflight true while refused is still not granted.
        let tRefused = state.update(
            grants: .init(screenRecording: true, accessibility: true, microphone: .notAsked),
            screenCaptureRefused: true
        )
        #expect(tRefused == .unchanged)

        let t2 = state.update(
            grants: .init(screenRecording: true, accessibility: true, microphone: .notAsked),
            screenCaptureRefused: false
        )
        #expect(t2 == .completed(.screenRecording, nextMissing: nil))
    }

    @Test func trackerWaitsDuringLaunchGraceTracksLiveWindowHidesOnOtherAppsAndDismissesWhenClosed() {
        var tracker = SystemSettingsTracker(startedAt: 100, launchGraceSeconds: 3.5)
        let rect1 = CGRect(x: 300, y: 260, width: 715, height: 540)
        let rect2 = CGRect(x: 420, y: 260, width: 715, height: 540)

        // Still launching -> wait.
        #expect(tracker.poll(settingsFrame: nil, settingsActive: false, now: 101.0, isDragging: false) == .wait)

        // Window appears & active -> attach and follow movement.
        #expect(tracker.poll(settingsFrame: rect1, settingsActive: true, now: 101.2, isDragging: false) == .attach(rect1))
        #expect(tracker.poll(settingsFrame: rect2, settingsActive: true, now: 102.0, isDragging: false) == .attach(rect2))

        // User switches to another app while System Settings stays open -> hide temporarily without dismissing.
        #expect(tracker.poll(settingsFrame: rect2, settingsActive: false, now: 102.2, isDragging: false) == .hideTemporarily)

        // Switching back to System Settings -> reattaches cleanly.
        #expect(tracker.poll(settingsFrame: rect2, settingsActive: true, now: 102.4, isDragging: false) == .attach(rect2))

        // Mid-drag keeps bar alive even if focus momentarily shifts.
        #expect(tracker.poll(settingsFrame: rect2, settingsActive: false, now: 102.5, isDragging: true) == .attach(rect2))

        // Once System Settings closes -> dismiss immediately.
        #expect(tracker.poll(settingsFrame: nil, settingsActive: false, now: 103.0, isDragging: false) == .dismiss)

        // If System Settings never appeared past launch grace -> dismiss.
        var neverOpened = SystemSettingsTracker(startedAt: 200, launchGraceSeconds: 3.5)
        #expect(neverOpened.poll(settingsFrame: nil, settingsActive: false, now: 204.0, isDragging: false) == .dismiss)
    }

    @Test func placementDocksTightlyBelowSystemSettingsAndClampsInsideScreen() {
        let screen = CGRect(x: 0, y: 40, width: 1440, height: 835)
        let bar = CGSize(width: 452, height: 68)

        let settings = CGRect(x: 360, y: 260, width: 720, height: 540)
        let placed = PermissionGuidePlacement.frame(panelSize: bar, settingsWindowFrame: settings, visibleScreen: screen)
        #expect(placed == CGRect(x: 494, y: 182, width: 452, height: 68))

        let lowRight = CGRect(x: 1100, y: 60, width: 700, height: 500)
        let clamped = PermissionGuidePlacement.frame(panelSize: bar, settingsWindowFrame: lowRight, visibleScreen: screen)
        #expect(clamped.maxX == screen.maxX - 14)
        #expect(clamped.minY == screen.minY + 14)

        let fallback = PermissionGuidePlacement.frame(panelSize: bar, settingsWindowFrame: nil, visibleScreen: screen)
        #expect(fallback.midX == screen.midX)
        #expect(fallback.minY == screen.minY + 44)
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
    }

    @Test func instructionNamesTheAppConciseAndClear() {
        #expect(PermissionGuideCopy.instruction(appName: "StarDive", chinese: true) == "将「StarDive」拖到上面的列表中以完成授权")
        #expect(PermissionGuideCopy.instruction(appName: "StarDive", chinese: false).contains("StarDive"))
    }
}
