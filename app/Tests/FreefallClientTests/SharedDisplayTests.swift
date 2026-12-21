import Foundation
import Testing
@testable import FreefallClient
import FreefallCore

/// Synthetic Quartz bounds. No real display, process, input or permission needed.
@Suite struct SharedDisplayTests {
    let main = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1440, heightPt: 900, scale: 2)
    let left = DisplayGeometry(id: 2, x: -1920, y: -80, widthPt: 1920, heightPt: 1080, scale: 1)
    let right = DisplayGeometry(id: 3, x: 1440, y: 0, widthPt: 1024, heightPt: 768, scale: 1)
    let process = ProcessIdentity(pid: 27, startSec: 100, startUsec: 0)
    typealias Window = (x: Double, y: Double, w: Double, h: Double)

    @Test func unplugToMainRevalidatesCropAndCoordinates() {
        let current: Window = (100, 75, 420, 320)
        #expect(ScreenCapturer.movedDisplay(from: left.id, displays: [main], windows: [current]) == main.id)
        #expect(ScreenCapturer.viewOwner(displays: [main], windows: [current]) == main.id)
        #expect(ScreenCapturer.viewOwner(displays: [main], windows: [(-1400, 10, 320, 200)]) == nil)
        #expect(!ScreenCapturer.validRegion(left, capturedOn: left, active: [main]))
        var moved = left
        moved.x = 1440
        #expect(!ScreenCapturer.validRegion(left, capturedOn: left, active: [main, moved]))
        #expect(!ScreenCapturer.validRegion(left, capturedOn: moved, active: [main, moved]))
        #expect(ScreenCapturer.validRegion(moved, capturedOn: moved, active: [main, moved]))
        var scaled = moved
        scaled.scale = 2
        #expect(!ScreenCapturer.validRegion(moved, capturedOn: moved, active: [main, scaled]))
    }

    @Test func onlyMovesWhenTheWholeAppHasOneDestination() {
        let a: Window = (120, 100, 420, 368)
        let b: Window = (-900, 200, 420, 368)
        func moved(_ windows: [Window]) -> UInt32? {
            ScreenCapturer.movedDisplay(from: main.id, displays: [main, left, right], windows: windows)
        }
        #expect(moved([b]) == left.id)
        #expect(moved([b, (-660, 80, 140, 50)]) == left.id)
        #expect(moved([(1440, 0, 420, 368)]) == right.id)
        #expect(moved([a]) == nil)
        #expect(moved([]) == nil)
        #expect(moved([(-500, 0, 1, 1)]) == nil)
        #expect(moved([(-40, 100, 420, 368)]) == nil)
        #expect(moved([a, b]) == nil)
        #expect(moved([b, (1500, 10, 420, 368)]) == nil)
        #expect(moved([(4000, 0, 420, 368)]) == nil)
    }

    @MainActor @Test func retiringTheScreenDropsItsCoordinatesAndOldUIReads() {
        var config = SessionConfig()
        config.captureMode = .app
        config.targetApp = "SharedFixture"
        let session = ClientSession(config: config)
        var retirements = 0
        session.events.willMoveCapture = { retirements += 1 }
        let map = Displays.mapping(for: main)
        session.frames[1] = map
        session.latest = map
        session.pendingElements = (1, map)
        session.retireDisplay()
        #expect(retirements == 1)
        #expect(session.stopped)
        #expect(session.frames.isEmpty && session.latest == nil && session.pendingElements == nil)
        session.resumeInput()
        #expect(!session.stopped && session.latest == nil)
    }
}
