import Foundation
import FreefallCore
import Testing
@testable import FreefallClient

@Suite struct ControlTests {
    @Test func presentChoicesByPositionWithoutReusingStaleNumbers() {
        let rows = [AXElementInfo(role: "AXLink", title: "下载", x: 30, y: 50, w: 40, h: 20, n: 1),
                    AXElementInfo(role: "AXLink", title: "下载", x: 150, y: 50, w: 40, h: 20, n: 3)]
        #expect(VisibleControls.question("请选择目标 #1 #3", rows)?.contains("右") == true)
        #expect(VisibleControls.question("请选择目标 #2", rows) == nil)
        #expect(VisibleControls.question("请选择目标 #1", rows)?.contains("下载") == true)
    }

    @Test func localControlsOnlyExposeNamesAndGeometry() throws {
        var field = AXElementInfo(role: "AXSearchField", title: "搜索", id: "internal", value: "private", x: 10, y: 20, w: 90, h: 20)
        let item = try #require(VisibleControls.label(field))
        #expect(item.title == "搜索")
        #expect(item.value == nil && item.id == nil)
        field.enabled = false
        #expect(VisibleControls.label(field) == nil)
        field.enabled = true
        field.layer = "dialog"
        #expect(VisibleControls.label(field) == nil)
        field.layer = nil
        field.role = "AXSecureTextField"
        #expect(VisibleControls.label(field) == nil)
        field.role = "AXTextArea"
        field.title = "发消息"
        let area = try #require(VisibleControls.label(field))
        #expect(area.role == "AXTextArea" && area.title == "发消息" && area.value == nil && area.id == nil)
    }
}
