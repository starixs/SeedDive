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

        let s3 = PermissionGuideState(focus: .microphone, grants: onlyScreenMissing)
        #expect(s3.active == .screenRecording)
    }

    @Test func grantingActivePermissionChainsAllThreeStepsIncludingMicrophone() {
        var state = PermissionGuideState(
            focus: .accessibility,
            grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)
        )
        #expect(state.update(grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)) == .unchanged)

        // Dropping before macOS flips trust marks awaiting effect; granting clears it.
        state.noteDropCompleted()
        #expect(state.droppedAwaitingEffect)

        let t1 = state.update(grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked))
        #expect(t1 == .completed(.accessibility, nextMissing: .screenRecording))
        #expect(state.completedKind == .accessibility)
        #expect(!state.droppedAwaitingEffect)

        state.focus(.screenRecording)
        #expect(state.completedKind == nil)

        // Screen Recording preflight true while refused is still not granted.
        let tRefused = state.update(
            grants: .init(screenRecording: true, accessibility: true, microphone: .notAsked),
            screenCaptureRefused: true
        )
        #expect(tRefused == .unchanged)

        // Granting Screen Recording while Microphone is still missing chains straight to Microphone.
        let t2 = state.update(
            grants: .init(screenRecording: true, accessibility: true, microphone: .notAsked),
            screenCaptureRefused: false
        )
        #expect(t2 == .completed(.screenRecording, nextMissing: .microphone))

        // When Microphone is already allowed, completing Screen Recording finishes all 3 steps.
        var finalState = PermissionGuideState(
            focus: .screenRecording,
            grants: .init(screenRecording: false, accessibility: true, microphone: .allowed)
        )
        let t3 = finalState.update(grants: .init(screenRecording: true, accessibility: true, microphone: .allowed))
        #expect(t3 == .completed(.screenRecording, nextMissing: nil))
    }

    @Test func flowResumeRoundTripsExpiresAndFindsNextMissingStep() {
        let resume = PermissionFlowResume(surface: .onboarding, pendingKind: .screenRecording, savedAt: 1000)
        let decoded = PermissionFlowResume.decode(from: resume.encoded(), now: 1045)
        #expect(decoded == resume)

        // Expired after 10 minutes.
        #expect(PermissionFlowResume.decode(from: resume.encoded(), now: 1700) == nil)

        // After Screen Recording is granted on relaunch, next missing step is Accessibility (or Microphone if AX is done).
        let needAX = InputReadiness.Permissions(screenRecording: true, accessibility: false, microphone: .notAsked)
        #expect(resume.nextMissing(in: needAX) == .accessibility)

        let needMic = InputReadiness.Permissions(screenRecording: true, accessibility: true, microphone: .notAsked)
        #expect(resume.nextMissing(in: needMic) == .microphone)

        let allDone = InputReadiness.Permissions(screenRecording: true, accessibility: true, microphone: .allowed)
        #expect(resume.nextMissing(in: allDone) == nil)
    }

    @Test func trackerWaitsDuringLaunchGraceTracksLiveWindowHidesOnOtherAppsAndDismissesWhenClosed() {
        var tracker = SystemSettingsTracker(startedAt: 100, launchGraceSeconds: 3.5)
        let rect1 = CGRect(x: 300, y: 260, width: 715, height: 540)
        let rect2 = CGRect(x: 420, y: 260, width: 715, height: 540)

        #expect(tracker.poll(settingsFrame: nil, settingsActive: false, now: 101.0, isDragging: false) == .wait)
        #expect(tracker.poll(settingsFrame: rect1, settingsActive: true, now: 101.2, isDragging: false) == .attach(rect1))
        #expect(tracker.poll(settingsFrame: rect2, settingsActive: true, now: 102.0, isDragging: false) == .attach(rect2))
        #expect(tracker.poll(settingsFrame: rect2, settingsActive: false, now: 102.2, isDragging: false) == .hideTemporarily)
        #expect(tracker.poll(settingsFrame: rect2, settingsActive: true, now: 102.4, isDragging: false) == .attach(rect2))
        #expect(tracker.poll(settingsFrame: rect2, settingsActive: false, now: 102.5, isDragging: true) == .attach(rect2))
        #expect(tracker.poll(settingsFrame: nil, settingsActive: false, now: 103.0, isDragging: false) == .dismiss)

        var neverOpened = SystemSettingsTracker(startedAt: 200, launchGraceSeconds: 3.5)
        #expect(neverOpened.poll(settingsFrame: nil, settingsActive: false, now: 204.0, isDragging: false) == .dismiss)
    }

    @Test func placementDocksTightlyBelowSystemSettingsAndClampsInsideScreen() {
        let screen = CGRect(x: 0, y: 40, width: 1440, height: 835)
        let bar = CGSize(width: 500, height: 64)

        let settings = CGRect(x: 360, y: 260, width: 720, height: 540)
        let placed = PermissionGuidePlacement.frame(panelSize: bar, settingsWindowFrame: settings, visibleScreen: screen)
        #expect(placed == CGRect(x: 470, y: 186, width: 500, height: 64))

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
        let appURL = URL(fileURLWithPath: "/Volumes/Sample/StarDive.app")
        #expect(PermissionGuideBundle.resolveDragURL(bundleURL: appURL) == appURL)

        let debugBinary = URL(fileURLWithPath: "/tmp/build/debug/FreefallApp")
        let fallback = PermissionGuideBundle.resolveDragURL(
            bundleURL: debugBinary,
            fallbackAppPath: "/Applications/StarDive.app",
            exists: { $0 == "/Applications/StarDive.app" }
        )
        #expect(fallback.path == "/Applications/StarDive.app")
    }

    @Test func instructionAndPostDropCopyAreConciseAndSpecific() {
        #expect(PermissionGuideCopy.instruction(appName: "StarDive", chinese: true) == "将「StarDive」拖到上面的列表中以完成授权")
        let screenPostDrop = PermissionGuideCopy.postDropInstruction(for: .screenRecording, chinese: true)
        #expect(screenPostDrop.contains("退出并重新打开"))
        #expect(screenPostDrop.contains("移除"))
        #expect(PermissionGuideCopy.postDropInstruction(for: .accessibility, chinese: true).contains("移除"))
    }

    @Test func flowResumeDetectsStalePermissionStillMissingAfterRelaunch() {
        let resume = PermissionFlowResume(surface: .onboarding, pendingKind: .screenRecording, savedAt: 1000)

        let stillOff = InputReadiness.Permissions(screenRecording: false, accessibility: true, microphone: .allowed)
        #expect(resume.stillMissingAfterRelaunch(in: stillOff))

        let stalePreflightRefused = InputReadiness.Permissions(screenRecording: true, accessibility: true, microphone: .allowed)
        #expect(resume.stillMissingAfterRelaunch(in: stalePreflightRefused, screenCaptureRefused: true))
        #expect(!resume.stillMissingAfterRelaunch(in: stalePreflightRefused, screenCaptureRefused: false))
    }
}
