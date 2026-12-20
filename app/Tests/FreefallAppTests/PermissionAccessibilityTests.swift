import AppKit
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Test func permissionButtonsExposeTheStatusShownBesideThem() {
    let screen = tr("屏幕录制", "Screen Recording")
    let control = tr("辅助功能", ControlPermission.name(.init(majorVersion: 27, minorVersion: 3, patchVersion: 0)))
    let microphone = tr("麦克风", "Microphone")
    let settings = tr("系统设置", "System Settings")
    let allow = tr("允许", "Allow")
    let granted = tr("已授权", "Allowed")
    let missing = tr("未授权", "Not granted")

    // Render only synthetic rows. Never query permissions or invoke an action.
    func rows(allowed: Bool, request: Bool) -> some View {
        VStack {
            PermissionSettingRow(name: screen, allowed: allowed, request: false) {}
            PermissionSettingRow(name: control, allowed: !allowed, request: false) {}
            PermissionSettingRow(name: microphone, allowed: allowed, request: request) {}
        }
        .environment(\.accessibilityEnabled, true)
        .frame(width: 540, height: 200)
    }
    let host = NSHostingView(rootView: rows(allowed: false, request: true))
    host.frame = CGRect(x: 0, y: 0, width: 540, height: 200)

    func buttons() -> [String: String] {
        host.layoutSubtreeIfNeeded()
        var values = [String: String]()
        func visit(_ node: AnyObject) {
            if node.accessibilityRole?() == .button {
                let value: String = node.accessibilityValue?() ?? ""
                values[node.accessibilityLabel?() ?? ""] = value
            }
            for child in node.accessibilityChildren?() ?? [] { visit(child as AnyObject) }
        }
        visit(host)
        return values
    }

    #expect(buttons() == ["\(screen) \(settings)": missing, "\(control) \(settings)": granted,
                          "\(microphone) \(allow)": missing])
    host.rootView = rows(allowed: true, request: false)
    #expect(buttons() == ["\(screen) \(settings)": granted, "\(control) \(settings)": missing,
                          "\(microphone) \(settings)": granted])

    // A denied microphone still opens Settings, but its value changes.
    host.rootView = rows(allowed: false, request: false)
    #expect(buttons()["\(microphone) \(settings)"] == missing)
}
