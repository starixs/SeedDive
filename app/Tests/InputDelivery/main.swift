import AppKit
import FreefallCore
@testable import FreefallClient

// Only the child owns a window. AppKit converts coordinates differently for
// windows owned by the sender. Never accept a PID or a destination argument.
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
app.finishLaunching()
KeyboardLayout.shared.warmUp()
let rounds = 100
let events: [(String, Command, [NSEvent.EventType])] = [
    ("single", .click(x: 63, y: 24, button: .left, count: 1), [.leftMouseDown, .leftMouseUp]),
    ("double", .double(x: 63, y: 24), [.leftMouseDown, .leftMouseUp, .leftMouseDown, .leftMouseUp]),
    ("right", .click(x: 63, y: 24, button: .right, count: 1), [.rightMouseDown, .rightMouseUp]),
    ("chord", .press(keys: ["cmd", "o"]), [.keyDown,.keyUp])
]

func receive() {
    let screen = NSScreen.screens[0]
    let frame = CGRect(x: screen.visibleFrame.maxX - 210, y: screen.visibleFrame.minY + 20, width: 190, height: 70)
    let w = NSWindow(contentRect: frame, styleMask: [.titled], backing: .buffered, defer: false)
    w.title = "StarDive 输入测试"
    w.isReleasedWhenClosed = false
    w.orderFrontRegardless()
    w.acceptsMouseMovedEvents = true
    RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.3))
    guard w.isVisible else { exit(2) }
    let content = w.contentRect(forFrameRect: w.frame)
    let out = FileHandle.standardOutput
    out.write(Data("\(content.minX) \(screen.frame.height - content.maxY)\n".utf8))
    while let index = FileHandle.standardInput.readData(ofLength: 1).first, events.indices.contains(Int(index)) {
        let (name, _, types) = events[Int(index)]
        var received: [NSEvent] = []
        let deadline = Date(timeIntervalSinceNow: 0.4)
        while received.count < types.count, let ev = app.nextEvent(matching: .any, until: deadline, inMode: .default, dequeue: true) {
            guard ev.cgEvent?.getIntegerValueField(.eventSourceUserData) == StarDive.eventTag else { continue }
            if [.mouseMoved,.flagsChanged].contains(ev.type) { continue }
            received.append(ev)
        }
        let ok = received.map(\.type) == types && received.enumerated().allSatisfy { n,e in
            if name == "chord" {
                return e.keyCode == KeyboardLayout.shared.resolve("o") && e.modifierFlags.contains(.command)
            }
            return e.windowNumber == w.windowNumber && abs(e.locationInWindow.x - 63.5) < 1.1
                && abs(e.locationInWindow.y - 45.5) < 1.1 && e.clickCount == n / 2 + 1
        }
        if !ok {
            let info = "\(name) mismatch types=\(received.map { $0.type.rawValue }) points=\(received.map { $0.locationInWindow }) windows=\(received.map { $0.windowNumber }) expected=\(w.windowNumber)\n"
            FileHandle.standardError.write(Data(info.utf8))
        }
        out.write(Data([ok ? 1 : 0]))
    }
    w.close()
}

func run() throws -> Bool {
    guard CGEventPoster.canPost else { throw PostError.noPostAccess }
    let child = Process()
    child.executableURL = Bundle.main.executableURL
    child.arguments = ["--receiver"]
    let input = Pipe(), output = Pipe()
    child.standardInput = input
    child.standardOutput = output
    try child.run()
    defer {
        input.fileHandleForWriting.closeFile()
        child.waitUntilExit()
    }
    let reader = output.fileHandleForReading
    var line = Data()
    while let byte = reader.readData(ofLength: 1).first, byte != 10, line.count < 64 { line.append(byte) }
    let origin = String(decoding: line, as: UTF8.self).split(separator: " ").compactMap { Double($0) }
    guard origin.count == 2 else { throw PostError.createFailed("receiver window") }
    let display = DisplayGeometry(id: 1, x: origin[0], y: origin[1], widthPt: 190, heightPt: 70, scale: 1)
    let map = Mapping(shotW: 190, shotH: 70, display: display)
    let ex = Executor(mode: .background)
    ex.lastPID = child.processIdentifier
    var passed = true
    for (index, item) in events.enumerated() {
        var held = HeldState()
        let plan = try EventPlanner.plan(item.1, mapping: map, held: &held)
        var count = 0
        for _ in 0..<rounds {
            guard child.isRunning else { throw PostError.createFailed("receiver exited") }
            try ex.postAll(plan, to: .process(child.processIdentifier))
            input.fileHandleForWriting.write(Data([UInt8(index)]))
            guard let result = reader.readData(ofLength: 1).first else { throw PostError.createFailed("missing reply") }
            if result != 1 { passed = false; break }
            count += 1
        }
        print(item.0, count, "passed in", count == rounds ? rounds : count + 1, "attempts")
    }
    return passed && child.isRunning
}

if CommandLine.arguments.dropFirst() == ["--receiver"] { receive(); exit(0) }
do { exit(try run() ? 0 : 1) } catch { print("Integration blocked", error); exit(2) }
