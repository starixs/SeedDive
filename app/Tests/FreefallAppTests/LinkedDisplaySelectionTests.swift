import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor @Suite(.serialized) struct LinkedDisplaySelectionTests {
    let layout = DisplayTopology([
        ScreenEndpoint(id: 11, rect: CGRect(x: 0, y: 0, width: 1280, height: 960), scale: 1),
        ScreenEndpoint(id: 12, rect: CGRect(x: -1440, y: 30, width: 1440, height: 900), scale: 2),
        ScreenEndpoint(id: 13, parent: 12, active: false, rect: .zero, scale: 1)
    ], main: 11)!

    @Test func scopeIsLocalExplicitAndClearedOnPrivateMode() {
        let state = onboardingState()
        state.quietSessions = true
        #expect(state.linkedDisplays == nil)
        state.pendingText = ["old request"]
        state.selectDisplays(layout, active: 11, references: [13, 12])
        #expect(state.linkedDisplays?.sources == [11, 12])
        #expect(state.sharedDisplayID == 11 && state.pendingText.isEmpty)
        #expect(state.sharingScope.contains("11") && state.sendingText.contains("11"))
        state.selectDisplays(layout, active: 12, references: [11])
        #expect(state.linkedDisplays?.sources == [12, 11])
        #expect(state.sharedDisplayID == 12)
        state.captureMode = .app
        #expect(state.linkedDisplays == nil)
        state.captureMode = .screen
        #expect(state.linkedDisplays == nil)
        state.selectDisplays(layout, active: 12, references: [11])
        state.selectDisplays(layout, active: 12, references: [])
        #expect(state.linkedDisplays == nil && state.sharedDisplayID == 12)
    }

    @Test func noSilentFallbackOrReplayAfterReplug() {
        let state = onboardingState()
        state.quietSessions = true
        state.selectDisplays(layout, active: 11, references: [12])
        let session = ClientSession(config: SessionConfig())
        let old = ClientSession(config: SessionConfig())
        state.wire(session)
        state.wire(old)
        state.session = session
        state.pendingText = ["discard this"]
        old.events.sharingEnded("display_changed")
        #expect(!state.reviewDisplays)
        session.events.sharingEnded("display_changed")
        #expect(state.reviewDisplays && state.needsTarget && state.linkedDisplays == nil)
        #expect(state.session == nil && state.pendingText.isEmpty)
        state.connect()
        #expect(state.session == nil)
        state.selectDisplays(layout, active: 11, references: [])
        #expect(!state.reviewDisplays && state.linkedDisplays == nil)
    }

    @Test func selectionSheetLaysOutAndDoesNotStartCapture() throws {
        _ = NSApplication.shared
        let state = onboardingState()
        state.quietSessions = true
        var done = false
        let sheet = DisplaySelectionView(state: state, layout: layout) { done = true }
        let host = NSHostingView(rootView: sheet)
        let size = host.fittingSize
        #expect(size.width == 474 && size.height > 280 && size.height < 680)
        #expect(!done && state.linkedDisplays == nil && state.session == nil)
    }

    @Test func monitorDiagramPreservesNegativeOriginsAndRelativeSize() {
        let bounds = CGRect(x: -1440, y: 0, width: 2720, height: 960)
        let size = CGSize(width: 272, height: 120)
        let mapped = layout.geometries.map { DisplaySelectionView.project($0, bounds: bounds, size: size) }
        #expect(mapped == [CGRect(x: 144, y: 12, width: 128, height: 96),
                           CGRect(x: 0, y: 15, width: 144, height: 90)])
    }
}
