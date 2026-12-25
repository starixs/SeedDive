import AppKit
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Test func modeRailExposesDriveAndBackgroundDirectlyWithoutLock() throws {
    var mode = InputMode.background
    let rail = ModeRail(mode: Binding(get: { mode }, set: { mode = $0 }))
        .environment(\.accessibilityEnabled, true)
        .frame(width: 460, height: 52)
    let host = NSHostingView(rootView: rail)
    host.frame = CGRect(x: 0, y: 0, width: 460, height: 52)
    host.layoutSubtreeIfNeeded()
    var buttons = [String: AnyObject]()
    func visit(_ node: AnyObject) {
        if node.accessibilityRole?() == .button { buttons[node.accessibilityLabel?() ?? ""] = node }
        for child in node.accessibilityChildren?() ?? [] { visit(child as AnyObject) }
    }
    visit(host)
    #expect(Set(buttons.keys) == Set(InputMode.allCases.map(\.title)))
    for option in InputMode.allCases {
        let btn = try #require(buttons[option.title])
        #expect(btn.accessibilityHelp?() == option.note)
        #expect(btn.isAccessibilityEnabled?() == true)
    }
    let drive = try #require(buttons[InputMode.drive.title])
    #expect(host.window == nil)
    _ = drive.accessibilityPerformPress?()
    #expect(mode == .drive)
}
