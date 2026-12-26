import AppKit
import ApplicationServices
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct AXReadTests {
    static func position(_ x: CGFloat = 10, _ y: CGFloat = 20) -> CFTypeRef {
        var p = CGPoint(x: x, y: y)
        return AXValueCreate(.cgPoint, &p)!
    }
    static func size(_ w: CGFloat = 80, _ h: CGFloat = 24) -> CFTypeRef {
        var s = CGSize(width: w, height: h)
        return AXValueCreate(.cgSize, &s)!
    }

    final class Node {
        let key: String
        var values: [String: CFTypeRef]
        var children: [Node] = []
        init(_ key: String, role: String = "AXButton", title: String = "", subrole: String = "") {
            self.key = key
            values = [kAXRoleAttribute: role as CFString, kAXSubroleAttribute: subrole as CFString,
                      kAXTitleAttribute: title as CFString, kAXPositionAttribute: AXReadTests.position(),
                      kAXSizeAttribute: AXReadTests.size()]
        }
    }

    final class Tree {
        var reads: [(String, [String])] = []
        var childReads: [String] = []
        let mapping = Mapping(shotW: 800, shotH: 600,
                              display: DisplayGeometry(id: 0, x: 0, y: 0, widthPt: 800, heightPt: 600, scale: 1))
        func read(_ n: Node, _ names: [String]) -> AXAttributes {
            reads.append((n.key, names))
            return AXNode.readAttributes(names, copyMultiple: { names in names.map { n.values[$0] ?? kCFNull! } },
                                         copySingle: { n.values[$0] })
        }
        func children(_ n: Node) -> [Node] { childReads.append(n.key); return n.children }
        func collect(_ roots: [Node], limit: Int = 300, maxNodes: Int = 4000) -> [(Node, AXElementInfo, String?)] {
            AXSearch.collect(roots: roots, mapping: mapping, limit: limit, maxNodes: maxNodes, read: read, children: children)
        }
    }

    @Test func partialErrorsKeepTheirSlotsAndDoNotRetry() {
        var error = AXError.attributeUnsupported
        let axError = AXValueCreate(.axError, &error)!
        var singles = 0
        for missing in [axError as CFTypeRef, kCFNull!] {
            let values = AXNode.readAttributes(["first", "missing", "last"], copyMultiple: { _ in
                ["left" as CFString, missing, NSNumber(value: 42)]
            }, copySingle: { _ in singles += 1; return nil })
            #expect(values.string("first") == "left")
            #expect(values.string("missing") == nil && values.string("last") == "42")
        }
        #expect(singles == 0)
    }

    @Test(arguments: [0, 1, 3]) func malformedBatchesKeepTheSingleReadFallback(_ count: Int) {
        let names = [kAXRoleAttribute, kAXSubroleAttribute]
        var singles: [String] = []
        let values = AXNode.readAttributes(names, copyMultiple: { _ in Array(repeating: kCFNull!, count: count) },
                                           copySingle: { name in
            singles.append(name)
            return name == kAXRoleAttribute ? "AXTextField" as CFString : nil
        })
        #expect(singles == names)
        #expect(values.string(kAXRoleAttribute) == "AXTextField" && values.string(kAXSubroleAttribute) == nil)
    }

    @Test func failedBatchPreservesConversionsAndEnabledDefault() {
        let values = AXNode.readAttributes(["number", kAXEnabledAttribute, "absent"], copyMultiple: { _ in nil },
                                           copySingle: { name in
            name == "number" ? NSNumber(value: 3.5) : name == kAXEnabledAttribute ? kCFBooleanFalse : nil
        })
        #expect(values.string("number") == "3.5" && !values.enabled)
        #expect(AXAttributes(values: [:]).enabled)
    }

    @Test func emptyAndSingleAttributeReadsNeverStartABatch() {
        var singles: [String] = []
        var batches = 0
        for names in [[], [kAXValueAttribute]] {
            let a = AXNode.readAttributes(names, copyMultiple: { _ in batches += 1; return nil }, copySingle: { name in
                singles.append(name)
                return "text" as CFString
            })
            #expect(a.string(kAXValueAttribute) == (names.isEmpty ? nil : "text"))
        }
        #expect(batches == 0 && singles == [kAXValueAttribute])
    }

    @Test func snapshotsBatchFreshIdentityGeometryAndStateWithoutValues() throws {
        let n = Node("button", title: "Search")
        n.values[kAXDescriptionAttribute] = "Description" as CFString
        n.values["AXPlaceholderValue"] = "Hint" as CFString
        n.values[kAXIdentifierAttribute] = "search-id" as CFString
        let t = Tree()
        func snapshot() -> ElementSnapshot? { ElementReader.snapshot(pid: 42, read: { t.read(n, $0) }) }
        let before = try #require(snapshot())
        #expect(before == ElementSnapshot(role: "AXButton", name: "Search\u{1F}Description\u{1F}Hint\u{1F}search-id",
                                         frame: [10, 20, 80, 24], enabled: true, pid: 42))
        #expect(t.reads.count == 1 && t.reads[0].1.count == 8)
        #expect(!t.reads[0].1.contains(kAXValueAttribute) && !t.reads[0].1.contains(kAXChildrenAttribute))
        n.values[kAXTitleAttribute] = "Delete" as CFString
        #expect(ElementCheck.changed(before, snapshot()) == "label changed")
        n.values[kAXTitleAttribute] = "Search" as CFString
        n.values[kAXPositionAttribute] = Self.position(50, 20)
        #expect(ElementCheck.changed(before, snapshot()) == "frame changed")
        n.values[kAXPositionAttribute] = Self.position()
        n.values[kAXEnabledAttribute] = kCFBooleanFalse
        #expect(snapshot()?.enabled == false)
        n.values[kAXRoleAttribute] = "AXTextField" as CFString
        #expect(ElementCheck.changed(before, snapshot()) == "role changed")
        n.values[kAXRoleAttribute] = "AXButton" as CFString
        #expect(ElementCheck.changed(before, ElementReader.snapshot(pid: 7, read: { t.read(n, $0) })) == "element in another process")
    }

    @Test func missingAndInvalidSnapshotGeometryFailsClosed() {
        let n = Node("button", title: "Search")
        let t = Tree()
        n.values[kAXRoleAttribute] = nil
        #expect(ElementReader.snapshot(pid: 42, read: { t.read(n, $0) }) == nil)
        n.values[kAXRoleAttribute] = "AXButton" as CFString
        n.values[kAXPositionAttribute] = nil
        #expect(ElementReader.snapshot(pid: 42, read: { t.read(n, $0) }) == nil)
        n.values[kAXPositionAttribute] = Self.size()
        #expect(ElementReader.snapshot(pid: 42, read: { t.read(n, $0) }) == nil)
    }

    @Test(arguments: [true, false]) func secureRolesAndSubrolesPruneBothWalks(_ secureRole: Bool) {
        let secure = Node("password", role: secureRole ? "AXSecureTextField" : "AXTextField",
                          title: "Secret title", subrole: secureRole ? "" : "AXSecureTextField")
        let secret = Node("secret-child", role: "AXStaticText", title: "Hidden")
        secret.values[kAXValueAttribute] = "must never be read" as CFString
        secure.children = [secret]
        let t = Tree()
        #expect(t.collect([secure]).isEmpty)
        #expect(t.reads.count == 1 && t.reads[0].1 == [kAXRoleAttribute, kAXSubroleAttribute])
        #expect(t.childReads.isEmpty)
        #expect(AXSearch.dialogText(roots: [secure], title: "Dialog", read: t.read, children: t.children) == "Dialog")
        #expect(t.reads.count == 2 && t.childReads.isEmpty)
    }

    @Test func missingRoleDoesNotShiftASecureSubroleIntoAnotherSlot() {
        let secure = Node("password", role: "", subrole: "AXSecureTextField")
        secure.values[kAXRoleAttribute] = nil
        let t = Tree()
        #expect(t.collect([secure]).isEmpty)
        #expect(t.reads.count == 1 && t.childReads.isEmpty)
    }

    @Test func traversalOrderNodeLimitAndResultLimitArePreserved() {
        let a = Node("a", role: "AXWindow"), b = Node("b", role: "AXWindow")
        a.children = [Node("a1", title: "A1"), Node("a2", title: "A2")]
        b.children = [Node("b1", title: "B1"), Node("b2", title: "B2")]
        #expect(Tree().collect([a, b]).map { $0.0.key } == ["b1", "b2", "a1", "a2"])
        #expect(Tree().collect([a, b], maxNodes: 3).map { $0.0.key } == ["b1", "b2"])
        #expect(Tree().collect([a, b], limit: 1).map { $0.0.key } == ["b1"])
        #expect(Tree().collect([a, b], maxNodes: 0).isEmpty)
    }

    @Test func transientPriorityDeduplicationAndInheritedContextArePreserved() throws {
        let window = Node("window", role: "AXWindow")
        let behind = Node("behind", title: "Covered")
        let popover = Node("popover", role: "AXPopover")
        let action = Node("action", title: "Confirm")
        let menu = Node("menu", role: "AXMenu")
        let item = Node("item", role: "AXMenuItem", title: "Open")
        popover.children = [action]
        menu.children = [item]
        window.children = [behind, popover, menu]
        let transient = [(node: popover, layer: "popover", dialog: "Delete account?", row: "fixture" as String?),
                         (node: menu, layer: "menu", dialog: "", row: nil)]
        let t = Tree()
        func walk(_ limit: Int, _ maxNodes: Int = 4000) -> [(Node, AXElementInfo, String?)] {
            AXSearch.collect(roots: [window], transient: transient, mapping: t.mapping, limit: limit, maxNodes: maxNodes,
                             read: t.read, children: t.children, isSame: { $0 === $1 })
        }
        let all = walk(300)
        #expect(all.map { $0.0.key } == ["action", "item", "behind"])
        let info = try #require(all.first?.1)
        #expect(info.layer == "popover" && info.dialog == "Delete account?")
        #expect(all[0].2 == "fixture" && all[1].2 == nil && all[2].2 == nil)
        #expect(all[1].1.layer == "menu" && all[2].1.layer == nil)
        #expect(walk(1).map { $0.0.key } == ["action"])
        #expect(walk(300, 2).map { $0.0.key } == ["action"])
        #expect(walk(300, 1).isEmpty)
    }

    @Test func offscreenElementsDoNotReadValuesAndTextFieldsDoNotReadChildren() {
        let offscreen = Node("offscreen", title: "Outside")
        offscreen.values[kAXPositionAttribute] = Self.position(-10, 20)
        let t = Tree()
        #expect(t.collect([offscreen]).isEmpty)
        #expect(!t.reads.flatMap { $0.1 }.contains(kAXValueAttribute))
        let field = Node("field", role: "AXTextField", title: "Input")
        field.children = [Node("under-field", title: "Not traversed")]
        let textTree = Tree()
        #expect(textTree.collect([field]).map { $0.0.key } == ["field"])
        #expect(textTree.childReads.isEmpty)
    }

    @Test func dialogContextAndUnnamedAncestorReachTheWire() throws {
        let window = Node("window", role: "AXWindow", title: "Document title")
        let dialog = Node("dialog", role: "AXGroup", title: "Delete sample?", subrole: "AXApplicationDialog")
        let text = Node("warning", role: "AXStaticText")
        text.values[kAXValueAttribute] = "This cannot be undone." as CFString
        let button = Node("unnamed")
        dialog.children = [text, button]
        window.children = [dialog]
        let result = Tree().collect([window])
        let info = try #require(result.first { $0.0.key == "unnamed" }?.1)
        #expect(info.ancestor == "Delete sample?")
        #expect(info.dialog == "Delete sample? This cannot be undone.")
        #expect(info.x == 10 && info.y == 20 && info.w == 80 && info.h == 24)
        let t = Tree()
        #expect(AXSearch.dialogText(roots: [text], title: "Delete sample?", maxNodes: 0,
                                   read: t.read, children: t.children) == "Delete sample?")
        #expect(t.reads.isEmpty)
    }

    @Test func listedValuesAndHelpKeepTheirExistingBounds() throws {
        let n = Node("field", role: "AXTextField", title: "Field")
        n.values[kAXValueAttribute] = String(repeating: "文", count: 150) as CFString
        n.values[kAXHelpAttribute] = String(repeating: "Help", count: 60) as CFString
        let info = try #require(Tree().collect([n]).first?.1)
        #expect(info.value == String(repeating: "文", count: 120))
        #expect(info.help?.count == ElementContext.nameLimit)
    }

    @Test func axNodeDescriptionRedactsSecureFieldsWithoutReadingValue() {
        for (role, subrole) in [("AXSecureTextField", ""), ("AXTextField", "AXSecureTextField")] {
            var readCalled = false
            let desc = AXNode.formatDescription(
                role: role,
                subrole: subrole,
                title: "Password",
                label: "",
                identifier: "",
                readValue: {
                    readCalled = true
                    return "super-secret-password"
                }
            )
            #expect(!readCalled, "must never read value attribute on secure field \(role)/\(subrole)")
            #expect(desc == "\(role) 'Password' value='<redacted>'")
            #expect(!desc.contains("super-secret-password"))
        }

        let plain = AXNode.formatDescription(
            role: "AXTextField",
            subrole: "",
            title: "Search",
            label: "",
            identifier: "",
            readValue: { String(repeating: "a", count: 80) }
        )
        #expect(plain == "AXTextField 'Search' value='\(String(repeating: "a", count: 60))'")
    }
}
