import CoreGraphics
import Foundation
import SwiftUI
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Records what it was asked to say; never makes a sound.
final class FakeSpeech: SpeechEngine {
    let name = "fake"
    private let lock = NSLock()
    private var _spoken: [String] = []
    private var _stops = 0
    var beforeSpeak: (() -> Void)?
    var spoken: [String] { lock.lock(); defer { lock.unlock() }; return _spoken }
    var stops: Int { lock.lock(); defer { lock.unlock() }; return _stops }
    func speak(_ text: String) {
        beforeSpeak?()
        lock.lock(); _spoken.append(text); lock.unlock()
    }
    func stop() { lock.lock(); _stops += 1; lock.unlock() }
}

/// Records streamed PCM chunks; never makes a sound.
final class FakeSink: PCMSink {
    enum Event: Equatable { case play(Data), flush }
    private let lock = NSLock()
    private var _chunks: [Data] = []
    private var _flushes = 0
    private var _events: [Event] = []
    var beforePlay: ((Int) -> Void)?
    var afterPlay: ((Int) -> Void)?
    var chunks: [Data] { lock.lock(); defer { lock.unlock() }; return _chunks }
    var flushes: Int { lock.lock(); defer { lock.unlock() }; return _flushes }
    var events: [Event] { lock.lock(); defer { lock.unlock() }; return _events }
    func play(_ pcm: Data) {
        lock.lock()
        let index = _chunks.count
        lock.unlock()
        beforePlay?(index)
        lock.lock()
        _chunks.append(pcm)
        _events.append(.play(pcm))
        let count = _chunks.count
        lock.unlock()
        afterPlay?(count)
    }
    func flush() { lock.lock(); _flushes += 1; _events.append(.flush); lock.unlock() }
}

/// Everything offline: no capture, no microphone, no sound, no posted events.
@Suite struct GuideTests {
    @MainActor @Test(arguments: [0, 100, 399])
    func qwenCircleKeepsItsCenterOnAnOffsetDisplay(_ x: Int) throws {
        let overlay = OverlayController()
        var config = SessionConfig()
        config.captureEnabled = false
        let session = ClientSession(config: config, overlay: overlay, poster: RecordingPoster())
        let display = DisplayGeometry(id: 2, x: -200, y: 50, widthPt: 200, heightPt: 100, scale: 2)
        let map = Mapping(shotW: 400, shotH: 200, display: display)
        session.latest = map
        session.handle(Envelope(type: EventType.liveState, ts: 0,
                                data: ["on": true, "provider": .string(LiveProviders.qwenDirect)]))
        let center = map.toGlobal(Double(x), 80)
        session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: [
            "shape": "circle", "params": ["x": .number(Double(x)), "y": 80, "r": 20]
        ]))
        let ink = try #require(overlay.model.ink.last)
        #expect(abs(ink.rect.midX - center.x) < 0.001)
        #expect(abs(ink.rect.midY - center.y) < 0.001)
        #expect(ink.rect.size == CGSize(width: 20, height: 20))
        #expect(ink.clip == [ClientSession.area(map)])

        session.ink(InkDraw(shape: "rect", params: ["x": 100, "y": 80, "w": 40, "h": 40]))
        let box = try #require(overlay.model.ink.last)
        let corner = map.toGlobal(100, 80)
        #expect(box.rect.origin == CGPoint(x: corner.x, y: corner.y))
    }

    @MainActor @Test func qwenNorm1000InkMapsDirectlyWithoutPixelIntermediate() throws {
        let overlay = OverlayController()
        var config = SessionConfig()
        config.captureEnabled = false
        let session = ClientSession(config: config, overlay: overlay, poster: RecordingPoster())
        #expect(session.capabilities.contains("ink.norm1000"))
        let display = DisplayGeometry(id: 2, x: -320, y: 50, widthPt: 320, heightPt: 200, scale: 2)
        // Deliberately non-1000 screenshot pixels (1088x704) to prove norm_1000 bypasses pixel dimensions.
        let map = Mapping(shotW: 1088, shotH: 704, display: display)
        session.latest = map
        session.handle(Envelope(type: EventType.liveState, ts: 0,
                                data: ["on": true, "provider": .string(LiveProviders.qwenDirect)]))

        session.handle(Envelope(type: EventType.inkDraw, ts: 1, data: [
            "shape": "rect", "coord_space": "norm_1000", "frame_ts": 10.5, "epoch": 2,
            "params": ["x": 100, "y": 200, "w": 300, "h": 150, "label": "Save"],
        ]))
        let rectInk = try #require(overlay.model.ink.last)
        #expect(rectInk.rect == CGRect(x: -288, y: 90, width: 96, height: 30))
        #expect(rectInk.text == "Save")

        session.handle(Envelope(type: EventType.inkDraw, ts: 1, data: [
            "shape": "circle", "coord_space": "norm_1000", "frame_ts": 10.5, "epoch": 2,
            "params": ["x": 500, "y": 500, "r": 100, "label": "Center"],
        ]))
        let circleInk = try #require(overlay.model.ink.last)
        #expect(abs(circleInk.rect.midX - (-160)) < 0.001)
        #expect(abs(circleInk.rect.midY - 150) < 0.001)
        #expect(circleInk.rect.size == CGSize(width: 40, height: 40))

        session.handle(Envelope(type: EventType.inkDraw, ts: 1, data: [
            "shape": "arrow", "coord_space": "norm_1000", "frame_ts": 10.5, "epoch": 2,
            "params": ["x1": 100, "y1": 200, "x2": 900, "y2": 800, "label": "Here"],
        ]))
        let arrowInk = try #require(overlay.model.ink.last)
        #expect(arrowInk.rect.origin == CGPoint(x: -288, y: 90))
        #expect(arrowInk.end == CGPoint(x: -32, y: 210))

        session.handle(Envelope(type: EventType.inkDraw, ts: 1, data: [
            "shape": "text", "coord_space": "norm_1000", "frame_ts": 10.5, "epoch": 2,
            "color": "#d97706", "params": ["x": 500, "y": 500, "text": "⚠ 检查"],
        ]))
        let textInk = try #require(overlay.model.ink.last)
        #expect(textInk.rect.origin == CGPoint(x: -160, y: 150))
        #expect(textInk.calloutTone == .warn)
    }

    @MainActor @Test func smallCircleLeavesRoomForTheButtonTitle() throws {
        let ink = BuddyModel.Ink(shape: "circle", rect: CGRect(x: 12, y: 12, width: 16, height: 16),
                                 color: .blue, until: 5)
        let renderer = ImageRenderer(content: InkLayer(inks: [ink], origin: .zero, time: 1).frame(width: 40, height: 40))
        renderer.scale = 2
        let image = try #require(renderer.cgImage)
        let ctx = try #require(CGContext(data: nil, width: 80, height: 80, bitsPerComponent: 8,
                                        bytesPerRow: 320, space: CGColorSpaceCreateDeviceRGB(),
                                        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue))
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: 80, height: 80))
        let pixels = try #require(ctx.data).assumingMemoryBound(to: UInt8.self)
        func alpha(_ x: Int) -> UInt8 { pixels[(40 * 80 + x) * 4 + 3] }
        for x in [25, 54] { #expect(alpha(x) == 0) }  // Inside the marked control.
        for x in [22, 57] { #expect(alpha(x) > 128) }
        for x in [20, 59] { #expect(alpha(x) == 0) }  // Keep the outside edge.
    }

    @MainActor @Test func qwenInkRendersAtBothMappedEndpointsAndClears() throws {
        let overlay = OverlayController()
        var config = SessionConfig()
        config.captureEnabled = false
        let session = ClientSession(config: config, overlay: overlay, poster: RecordingPoster())
        let display = DisplayGeometry(id: 2, x: -320, y: 50, widthPt: 320, heightPt: 200, scale: 2)
        let map = Mapping(shotW: 640, shotH: 400, display: display)
        session.latest = map
        session.handle(Envelope(type: EventType.liveState, ts: 0,
                                data: ["on": true, "provider": .string(LiveProviders.qwenDirect)]))
        func draw(_ shape: String, _ params: JSONValue) {
            session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: ["shape": .string(shape), "params": params]))
        }
        for shape in ["arrow", "line"] {
            draw(shape, ["x1": 576, "y1": 120, "x2": 64, "y2": 120, "label": "target"])
            let item = try #require(overlay.model.ink.last)
            let a = map.toGlobal(576, 120), b = map.toGlobal(64, 120)
            #expect(item.rect.origin == CGPoint(x: a.x, y: a.y))
            #expect(item.end == CGPoint(x: b.x, y: b.y))
            #expect(item.text == "target" && item.clip == [ClientSession.area(map)])
            let layer = InkLayer(inks: [item], origin: CGPoint(x: -320, y: 50), time: BuddyModel.now)
                .frame(width: 320, height: 200)
            let image = try #require(ImageRenderer(content: layer).cgImage)
            let ctx = try #require(CGContext(data: nil, width: 320, height: 200, bitsPerComponent: 8,
                                             bytesPerRow: 1280, space: CGColorSpaceCreateDeviceRGB(),
                                             bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue))
            ctx.draw(image, in: CGRect(x: 0, y: 0, width: 320, height: 200))
            let pixels = try #require(ctx.data).assumingMemoryBound(to: UInt8.self)
            for x in [35, 160, 285] { #expect(pixels[(60 * 320 + x) * 4 + 3] > 0) }
            draw("clear", [:])
            #expect(overlay.model.ink.isEmpty)
        }
        for text in ["海", "海岛", "海岛收藏"] {
            draw("text", ["x": 320, "y": 200, "text": .string(text)])
        }
        let center = map.toGlobal(320, 200)
        #expect(overlay.model.ink.count == 1 && overlay.model.ink.last?.text == "海岛收藏")
        let caption = try #require(overlay.model.ink.last)
        #expect(CGPoint(x: caption.rect.midX, y: caption.rect.midY) == CGPoint(x: center.x, y: center.y))
        for n in 0..<32 {
            draw("line", ["x1": .number(Double(64 + n * 16)), "y1": 240,
                          "x2": .number(Double(80 + n * 16)), "y2": 240])
        }
        #expect(overlay.model.ink.count == 2 && overlay.model.ink.first?.text == "海岛收藏")
        session.latest = nil
        draw("clear", [:])
        #expect(overlay.model.ink.isEmpty)
    }

    @MainActor @Test func oldInkDoesNotFollowAMovedOrPausedWindow() {
        let overlay = OverlayController()
        var config = SessionConfig()
        config.captureEnabled = false
        let session = ClientSession(config: config, overlay: overlay, poster: RecordingPoster())
        session.handle(Envelope(type: EventType.liveState, ts: 0,
                                data: ["on": true, "provider": .string(LiveProviders.qwenDirect)]))
        func frame(_ seq: UInt32, _ x: Double) {
            let d = DisplayGeometry(id: 7, x: x, y: 50, widthPt: 320, heightPt: 200, scale: 2)
            session.recordFrame(CapturedFrame(jpeg: Data(), seq: seq, ts: session.clock.now(),
                                              width: 640, height: 400, display: d))
        }
        func mark(_ seq: Int) {
            session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: [
                "shape": "circle", "params": ["x": 320, "y": 200, "r": 40], "frame_seq": .number(Double(seq))
            ]))
        }
        frame(1, -320)
        frame(2, -320)
        mark(1)
        #expect(overlay.model.ink.count == 1)
        frame(3, -210)
        #expect(overlay.model.ink.isEmpty)
        mark(2)
        #expect(overlay.model.ink.isEmpty)
        frame(4, -320)
        mark(1)
        #expect(overlay.model.ink.isEmpty)
        mark(4)
        #expect(overlay.model.ink.count == 1)
        session.framesHeld = (.noBounds, session.clock.now())
        #expect(overlay.model.ink.isEmpty)
        session.framesHeld = nil
        frame(5, -320)
        mark(4)
        #expect(overlay.model.ink.isEmpty)
        mark(5)
        #expect(overlay.model.ink.count == 1)
    }

    @MainActor @Test func skydiveCalloutMapsFiveToneColorsAndStreamsInPlace() throws {
        let overlay = OverlayController()
        var config = SessionConfig()
        config.captureEnabled = false
        let session = ClientSession(config: config, overlay: overlay, poster: RecordingPoster())
        let display = DisplayGeometry(id: 2, x: -320, y: 50, widthPt: 320, heightPt: 200, scale: 2)
        let map = Mapping(shotW: 640, shotH: 400, display: display)
        session.latest = map
        session.handle(Envelope(type: EventType.liveState, ts: 0,
                                data: ["on": true, "provider": .string(LiveProviders.qwenDirect)]))

        func sendText(_ x: Double, _ y: Double, _ text: String, color: String?) {
            var data: [String: JSONValue] = [
                "shape": "text",
                "params": ["x": .number(x), "y": .number(y), "text": .string(text)],
                "ttl_ms": 8000,
            ]
            if let color { data["color"] = .string(color) }
            session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: .object(data)))
        }

        // Streaming warn callout merges into one ink item by tone and keeps shape="text", clip, and ⚠ prefix.
        for chunk in ["⚠ 请先", "⚠ 请先检查", "⚠ 请先检查价格再点保存"] {
            sendText(200, 160, chunk, color: "#d97706")
        }
        #expect(overlay.model.ink.count == 1)
        let warn = try #require(overlay.model.ink.last)
        #expect(warn.shape == "text" && warn.calloutTone == .warn)
        #expect(warn.text == "⚠ 请先检查价格再点保存")
        #expect(warn.clip == [ClientSession.area(map)])

        // A suffix tone arrives after the unstyled streaming preview.
        sendText(235, 160, "已核对", color: "#2563eb")
        let beforeFinal = overlay.model.ink.count
        sendText(235, 160, "✓ 已核对", color: "#16a34a")
        #expect(overlay.model.ink.count == beforeFinal)
        #expect(overlay.model.ink.last?.calloutTone == .ok)
        sendText(235, 160, "已核", color: "#2563eb")
        let beforeSuffix = overlay.model.ink.count
        sendText(235, 160, "✓ 已核对", color: "#16a34a")
        #expect(overlay.model.ink.count == beforeSuffix)
        #expect(overlay.model.ink.last?.text == "✓ 已核对")
        sendText(235, 160, "其他操作", color: "#2563eb")
        sendText(235, 160, "⚠ 独立提示", color: "#d97706")
        #expect(overlay.model.ink.count == beforeSuffix + 2)

        // Remaining fixed tone colors plus unknown fallbacks.
        sendText(240, 160, "普通提示", color: "#2563eb")
        let info = try #require(overlay.model.ink.last)
        sendText(280, 160, "✕ 无法提交", color: "#dc2626")
        let error = try #require(overlay.model.ink.last)
        sendText(320, 160, "✓ 已保存", color: "#16a34a")
        let ok = try #require(overlay.model.ink.last)
        sendText(360, 160, "备注说明", color: "#475569")
        let note = try #require(overlay.model.ink.last)

        #expect(info.calloutTone == .info && info.color == Theme.Palette.brand)
        #expect(error.calloutTone == .error && error.text == "✕ 无法提交")
        #expect(ok.calloutTone == .ok && ok.text == "✓ 已保存")
        #expect(note.calloutTone == .note)

        // Different tone at the same anchor does not merge into the previous tone.
        let beforeToneChange = overlay.model.ink.count
        sendText(360, 160, "⚠ 同锚点切警告", color: "#d97706")
        #expect(overlay.model.ink.count == beforeToneChange + 1 && overlay.model.ink.last?.calloutTone == .warn)

        for unknown in [nil, "", "#ef4444", "#123456", "orange"] as [String?] {
            sendText(400, 160, "回退", color: unknown)
            let fallback = try #require(overlay.model.ink.last)
            #expect(fallback.calloutTone == .info && fallback.color == Theme.Palette.brand)
        }

        // Skydive geometry shapes and non-Skydive text keep brand color and calloutTone == nil.
        session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: [
            "shape": "circle", "params": ["x": 100, "y": 100, "r": 20], "color": "#d97706"
        ]))
        session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: [
            "shape": "rect", "params": ["x": 100, "y": 100, "w": 40, "h": 40], "color": "#16a34a"
        ]))
        session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: [
            "shape": "arrow", "params": ["x1": 80, "y1": 80, "x2": 160, "y2": 80], "color": "#dc2626"
        ]))
        for geo in overlay.model.ink.suffix(3) {
            #expect(geo.calloutTone == nil && geo.color == Theme.Palette.brand)
        }
        let plainSession = ClientSession(config: config, overlay: OverlayController(), poster: RecordingPoster())
        plainSession.latest = map
        plainSession.handle(Envelope(type: EventType.inkDraw, ts: 0, data: [
            "shape": "text", "params": ["x": 200, "y": 160, "text": "Plain"], "color": "#d97706"
        ]))
        let plain = try #require(plainSession.overlay?.model.ink.last)
        #expect(plain.calloutTone == nil && plain.color == Theme.Palette.brand)
    }

    private struct Raster {
        let width: Int
        let height: Int
        let bytes: [UInt8]

        @MainActor static func render(_ view: some View, width: Int, height: Int) throws -> Raster {
            let renderer = ImageRenderer(content: view.frame(width: CGFloat(width), height: CGFloat(height)))
            renderer.scale = 1
            let image = try #require(renderer.cgImage)
            var bytes = [UInt8](repeating: 0, count: width * height * 4)
            try bytes.withUnsafeMutableBytes { raw in
                let ctx = try #require(CGContext(
                    data: raw.baseAddress, width: width, height: height,
                    bitsPerComponent: 8, bytesPerRow: width * 4,
                    space: CGColorSpaceCreateDeviceRGB(),
                    bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
                ))
                ctx.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
            }
            return Raster(width: width, height: height, bytes: bytes)
        }

        func pixel(_ x: Int, _ y: Int) -> (r: UInt8, g: UInt8, b: UInt8, a: UInt8) {
            let i = (y * width + x) * 4
            return (bytes[i], bytes[i + 1], bytes[i + 2], bytes[i + 3])
        }

        var opaqueBounds: CGRect? {
            var minX = width, minY = height, maxX = -1, maxY = -1
            for y in 0..<height {
                for x in 0..<width where pixel(x, y).a > 12 {
                    minX = min(minX, x); minY = min(minY, y)
                    maxX = max(maxX, x); maxY = max(maxY, y)
                }
            }
            guard maxX >= minX, maxY >= minY else { return nil }
            return CGRect(x: minX, y: minY, width: maxX - minX + 1, height: maxY - minY + 1)
        }

        var opaqueCount: Int {
            var count = 0
            for y in 0..<height {
                for x in 0..<width where pixel(x, y).a > 230 { count += 1 }
            }
            return count
        }

        func hasInkOutside(_ rect: CGRect) -> Bool {
            for y in 0..<height {
                for x in 0..<width where pixel(x, y).a > 0 {
                    if !rect.contains(CGPoint(x: Double(x) + 0.5, y: Double(y) + 0.5)) { return true }
                }
            }
            return false
        }
    }

    @MainActor @Test func skydiveCalloutDrawsCardOffAnchorInsideCornersClipAndLeavesPlainTextAlone() throws {
        let overlay = OverlayController()
        var config = SessionConfig()
        config.captureEnabled = false
        let session = ClientSession(config: config, overlay: overlay, poster: RecordingPoster())
        let display = DisplayGeometry(id: 2, x: -320, y: 50, widthPt: 320, heightPt: 200, scale: 2)
        let map = Mapping(shotW: 640, shotH: 400, display: display)
        session.latest = map
        session.handle(Envelope(type: EventType.liveState, ts: 0,
                                data: ["on": true, "provider": .string(LiveProviders.qwenDirect)]))

        let longText = "⚠ 请先核对右上角总价与收货地址后再确认提交 🎯\n第二行：Cmd+S 保存"
        let corners: [(Double, Double)] = [(12, 12), (628, 12), (12, 388), (628, 388), (320, 200)]
        for (sx, sy) in corners {
            session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: ["shape": "clear", "params": [:]]))
            session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: [
                "shape": "text",
                "params": ["x": .number(sx), "y": .number(sy), "text": .string(longText)],
                "color": "#d97706",
                "ttl_ms": 8000,
            ]))
            let ink = try #require(overlay.model.ink.last)
            let layer = InkLayer(inks: [ink], origin: CGPoint(x: -320, y: 50), time: BuddyModel.now)
                .environment(\.colorScheme, .light)
            let raster = try Raster.render(layer, width: 320, height: 200)
            let bounds = try #require(raster.opaqueBounds)
            // Card + leader stay inside the display without edge truncation.
            #expect(bounds.minX >= 1 && bounds.minY >= 1)
            #expect(bounds.maxX <= 319 && bounds.maxY <= 199)
            // Opaque paper card renders a substantial solid surface (not raw floating text).
            #expect(raster.opaqueCount > 1500)

            // No cross-screen bleed onto an adjacent display.
            let adjacent = InkLayer(inks: [ink], origin: CGPoint(x: 0, y: 50), time: BuddyModel.now)
                .environment(\.colorScheme, .light)
            let adjacentRaster = try Raster.render(adjacent, width: 320, height: 200)
            #expect(adjacentRaster.opaqueBounds == nil)
        }

        // All 5 fixed tones render pairwise distinct pixels, while unknown falls back to info.
        func renderedPixels(color: String) throws -> [UInt8] {
            session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: ["shape": "clear", "params": [:]]))
            session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: [
                "shape": "text",
                "params": ["x": 200, "y": 200, "text": "⚠ 检查状态"],
                "color": .string(color),
                "ttl_ms": 8000,
            ]))
            let ink = try #require(overlay.model.ink.last)
            let layer = InkLayer(inks: [ink], origin: CGPoint(x: -320, y: 50), time: BuddyModel.now)
                .environment(\.colorScheme, .light)
            return try Raster.render(layer, width: 320, height: 200).bytes
        }
        let toneRasters = try ["#2563eb", "#d97706", "#dc2626", "#16a34a", "#475569"].map { try renderedPixels(color: $0) }
        for i in 0..<toneRasters.count {
            for j in (i + 1)..<toneRasters.count {
                #expect(toneRasters[i] != toneRasters[j], "tone \(i) and \(j) rendered identically")
            }
        }
        #expect(try renderedPixels(color: "#123456") == toneRasters[0])

        // Private narrow window clip: zero pixels escape clip, yet legible content stays inside.
        let narrowClip = CGRect(x: 40, y: 30, width: 120, height: 72)
        var clippedInk = try #require(overlay.model.ink.last)
        clippedInk.rect = CGRect(x: -320 + 100, y: 50 + 66, width: 0, height: 0)
        clippedInk.text = "⚠ 窄窗口内提示文本不能溢出裁剪区域"
        clippedInk.clip = [narrowClip.offsetBy(dx: -320, dy: 50)]
        let clippedRaster = try Raster.render(
            InkLayer(inks: [clippedInk], origin: CGPoint(x: -320, y: 50), time: BuddyModel.now)
                .environment(\.colorScheme, .light),
            width: 320, height: 200
        )
        #expect(!clippedRaster.hasInkOutside(narrowClip))
        #expect(clippedRaster.opaqueCount > 400)

        // Non-Skydive plain text stays plain text (no opaque paper card).
        let plainSession = ClientSession(config: config, overlay: OverlayController(), poster: RecordingPoster())
        plainSession.latest = map
        plainSession.handle(Envelope(type: EventType.inkDraw, ts: 0, data: [
            "shape": "text",
            "params": ["x": 320, "y": 200, "text": "Plain"],
            "ttl_ms": 8000,
        ]))
        let plainInk = try #require(plainSession.overlay?.model.ink.last)
        let plainRaster = try Raster.render(
            InkLayer(inks: [plainInk], origin: CGPoint(x: -320, y: 50), time: BuddyModel.now)
                .environment(\.colorScheme, .light),
            width: 320, height: 200
        )
        #expect(plainRaster.opaqueCount > 0 && plainRaster.opaqueCount < 400)
    }

    static let acting: [Command] = [
        .move(x: 5, y: 5), .click(x: 5, y: 5, button: .left, count: 1), .click(x: 5, y: 5, button: .right, count: 2),
        .double(x: 5, y: 5), .drag(x1: 1, y1: 1, x2: 9, y2: 9), .scroll(x: 5, y: 5, dx: 0, dy: 40), .type(text: "hello"),
        .press(keys: ["return"]), .press(keys: ["cmd", "a"]), .hold(key: "shift"), .release(key: "shift"), .release(key: "all"),
        .holdMouse(button: .left), .releaseMouse, .pressElement(n: 1), .typeElement(n: 1, text: "Jev"), .focusElement(n: 1),
        .open(target: "Safari"),
    ]
    let m = Mapping(shotW: 1000, shotH: 500, display: DisplayGeometry(id: 1, x: 100, y: 50, widthPt: 500, heightPt: 250, scale: 2))

    // MARK: Guide never acts

    @Test func everyActingCommandIsRefusedInGuideMode() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .guide, targetApp: "FixtureApp", poster: poster)
        for c in Self.acting {
            let out = ex.execute(c, mapping: m)
            #expect(!out.ok && out.error == Executor.guideRefusal && out.planned.isEmpty, "\(c)")
        }
        // Element lines are refused before any target lookup or AX read.
        let snap = ElementSnapshot(role: "AXButton", name: "Send", frame: [0, 0, 10, 10], enabled: true, pid: 1)
        for c: Command in [.pressElement(n: 1), .typeElement(n: 1, text: "x"), .focusElement(n: 1)] {
            let out = ex.executeElement(c, node: AXNode.application(pid: 1), expected: snap, mapping: m)
            #expect(!out.ok && out.error == Executor.guideRefusal, "\(c)")
        }
        #expect(poster.log.isEmpty && ex.postedCount == 0 && ex.held.isEmpty)
        // A Guide executor without an injected poster never gets one that reaches the OS.
        #expect(Executor(mode: .guide).poster is RecordingPoster)
        #expect(Executor(mode: .guide).inputBackend == "none")
    }

    /// `open` posts no OS events but opens an app: Guide must refuse it
    /// before the executor's open path, so performOpen never runs.
    @Test func guideNeverOpensAnApp() {
        #expect(CommandParser.parse(#"open "Safari""#)?.command == .open(target: "Safari"))
        #expect(Command.open(target: "Safari").isGuideSafe == false)
        for target: String? in [nil, "Safari"] {  // with and without a target app
            let ex = Executor(mode: .guide, targetApp: target, poster: RecordingPoster())
            var resolved = 0, opened = 0
            ex.resolveOpen = { _ in resolved += 1; return .app(path: "/Applications/Safari.app") }
            ex.performOpen = { _, _ in opened += 1; return nil }
            let out = ex.execute(.open(target: "Safari"), mapping: m)
            #expect(!out.ok && out.error == Executor.guideRefusal && out.via == "none")
            #expect(ex.open("Safari").error == Executor.guideRefusal)  // the open path refuses on its own too
            #expect(opened == 0 && resolved == 0 && ex.postedCount == 0)
        }
        // The same executor in Background does reach performOpen (the stubs are live).
        let bg = Executor(mode: .background, poster: RecordingPoster())
        var opened = 0
        bg.resolveOpen = { _ in .app(path: "/Applications/Safari.app") }
        bg.performOpen = { _, _ in opened += 1; return nil }
        #expect(bg.execute(.open(target: "Safari"), mapping: m).ok && opened == 1)
    }

    @Test func showingCommandsRunInGuideAndPostNothing() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .guide, poster: poster)
        let show: [Command] = [.say(text: "hi"), .pointAt(x: 500, y: 250, label: "Here"), .draw(DrawSpec(shape: .circle, nums: [10, 10, 5])),
                               .draw(DrawSpec(shape: .arrow, nums: [0, 0, 9, 9])), .draw(DrawSpec(shape: .highlight, nums: [1, 1, 9, 9])),
                               .draw(DrawSpec(shape: .pen, nums: [1, 1, 9, 9])), .draw(DrawSpec(shape: .answer, text: "Hi")),
                               .clearInk, .note(text: "x"),
                               .wait(ms: 0), .inspect(x: 0, y: 0, w: 10, h: 10)]
        for c in show { #expect(ex.execute(c, mapping: m).ok, "\(c)") }
        let p = ex.execute(.pointAt(x: 500, y: 250, label: "Here"), mapping: m)
        #expect(p.via == "overlay" && p.cursor == CGPoint(x: 350.3, y: 175.3))
        #expect(poster.log.isEmpty && ex.postedCount == 0)
    }

    @MainActor @Test func guideSessionRefusesAClickLineFromTheWire() async {
        var cfg = SessionConfig()
        cfg.mode = .guide
        let s = ClientSession(config: cfg)
        s.latest = m
        var done: [(String, ExecOutcome)] = []
        var marks: [GuideMark] = []
        s.events.commandDone = { c, out in done.append((c.line, out)) }
        s.events.guide = { marks.append($0) }
        s.queue = [WireCommand(cmdID: "c1", line: "click 500 250", mode: "guide"),
                   WireCommand(cmdID: "c2", line: #"point 500 250 "Search""#, mode: "guide")]
        s.pump()  // the click runs on the executor queue; its refusal comes back on main
        await waitUntil { done.count == 2 }  // then the point line runs
        #expect(done.count == 2 && done[0].0 == "click 500 250" && done[0].1.error == Executor.guideRefusal)
        #expect(done[1].1.ok && done[1].1.via == "overlay")
        #expect(marks == [GuideMark(kind: "point", point: CGPoint(x: 350.3, y: 175.3), rect: CGRect(x: 350.3, y: 175.3, width: 0, height: 0),
                                    label: "Search")])
        #expect(s.executor.postedCount == 0)
        // A line for another mode is not run by a Guide session.
        s.queue = [WireCommand(cmdID: "c3", line: "click 1 1", mode: "background")]
        s.pump()
        #expect(done.last?.1.error == "mode_unavailable")
        #expect(!cfg.interruptsOnInput)  // the user's own clicks never stop a Guide answer
    }

    // MARK: Overlay marks and the companion

    @Test func marksUseTheFrameMapping() {
        func near(_ a: CGRect?, _ b: CGRect) -> Bool {
            guard let a else { return false }
            return abs(a.minX - b.minX) < 0.01 && abs(a.minY - b.minY) < 0.01 && abs(a.width - b.width) < 0.01 && abs(a.height - b.height) < 0.01
        }
        let circle = ClientSession.mark(for: .draw(DrawSpec(shape: .circle, nums: [500, 250, 100])), mapping: m)
        #expect(near(circle?.rect, CGRect(x: 300.3, y: 125.3, width: 100, height: 100)))  // 100 px = 50 pt at 2 px/pt
        let arrow = ClientSession.mark(for: .draw(DrawSpec(shape: .arrow, nums: [0, 0, 999, 499])), mapping: m)
        #expect(arrow?.point == CGPoint(x: 599.8, y: 299.8))
        let hl = ClientSession.mark(for: .draw(DrawSpec(shape: .highlight, nums: [0, 0, 1000, 500])), mapping: m)
        #expect(hl?.rect.map { abs($0.width - 500) < 0.2 && abs($0.height - 250) < 0.2 && abs($0.minX - 100) < 0.2 } == true)
        // `point #N` lands on the element's frame, read again on the client.
        let area = CGRect(x: 200, y: 100, width: 80, height: 20)
        let el = ClientSession.mark(for: .pointElement(n: 1, label: "Search"), mapping: m, area: area, at: CGPoint(x: 240, y: 110))
        #expect(el == GuideMark(kind: "point", point: CGPoint(x: 240, y: 110), rect: area, label: "Search"))
        #expect(ClientSession.mark(for: .clearInk, mapping: nil)?.kind == "clear")
        #expect(ClientSession.mark(for: .click(x: 1, y: 1, button: .left, count: 1), mapping: m) == nil)
    }

    @Test func staticPointHoldsAndInkFades() {
        let b = BuddyModel()
        let target = CGPoint(x: 640, y: 300)
        b.point(to: target, hold: 3)
        let t0 = BuddyModel.now
        #expect(b.pose.tip == target)
        #expect(abs(b.pose.tip.x - 640) < 0.5 && abs(b.pose.tip.y - 300) < 0.5)
        b.advance(pointer: .zero, now: t0 + 2.5)  // held: does not follow the pointer to 0,0
        #expect(abs(b.pose.tip.x - 640) < 0.5)
        b.draw(.init(shape: "label", rect: CGRect(origin: target, size: .zero), color: .blue, until: t0 + 6, text: "Search"))
        b.draw(.init(shape: "circle", rect: CGRect(x: 0, y: 0, width: 10, height: 10), color: .blue, until: t0 + 6,
                     clip: [CGRect(x: 0, y: 0, width: 5, height: 5)]))
        #expect(b.ink.count == 2 && b.ink[0].text == "Search")
        #expect(b.ink[0].opacity(at: t0 + 1) == 1 && b.ink[0].opacity(at: t0 + 5.6) < 1 && b.ink[0].opacity(at: t0 + 6) == 0)
        b.advance(pointer: .zero, now: t0 + 6.1)
        #expect(b.ink.isEmpty)  // faded out and gone
        b.draw(.init(shape: "circle", rect: .zero, color: .blue, until: t0 + 60))
        b.clearInk()
        #expect(b.ink.isEmpty && b.holdUntil == nil)
    }

    @MainActor @Test func escapeClearsInkAndStopsSpeech() {
        let s = ClientSession(config: SessionConfig())
        let fake = FakeSpeech()
        s.speaker = fake
        s.escapePressed()
        #expect(fake.stops == 1)
        // One Esc from the user (not ours) reaches onEscape; our own does not.
        let tap = UserInputTap(clock: SessionClock())
        var escapes = 0
        tap.onEscape = { escapes += 1 }
        tap.handle(ObservedInput(kind: .keyDown, keyCode: 53, userData: 0, time: 1))
        tap.handle(ObservedInput(kind: .keyDown, keyCode: 53, userData: StarDive.eventTag, time: 3))
        tap.handle(ObservedInput(kind: .keyDown, keyCode: 0, userData: 0, time: 5))
        #expect(escapes == 1)
    }

    // MARK: Spoken replies

    func sayEnvelope(_ text: String) -> Envelope { Envelope(type: EventType.say, ts: 0, data: ["text": .string(text)]) }

    @MainActor @Test func sayLinesAreSpokenInDryRunAndBackgroundWithoutACloudKey() {
        for mode: InputMode in [.dryRun, .background, .guide] {
            var cfg = SessionConfig()
            cfg.mode = mode
            cfg.speech = SpeechSettings(enabled: true, engine: .openai)  // the cloud voice picked, but there is no key
            cfg.speechKey = { nil }
            let s = ClientSession(config: cfg)
            #expect(s.speaker is SystemSpeech, "no key: the on-device voice, mode \(mode)")
            let fake = FakeSpeech()
            s.speaker = fake
            s.handle(sayEnvelope("Search is the field at the top."))
            s.handle(sayEnvelope("Then press Search."))
            #expect(fake.spoken == ["Search is the field at the top.", "Then press Search."], "mode \(mode)")
            // The talk shortcut and Esc twice both silence it.
            s.stopSpeaking()
            s.userStop()
            #expect(fake.stops == 2)
            s.handle(sayEnvelope("after stop"))
            #expect(fake.spoken.count == 2)  // stopped sessions stay quiet until the next request
        }
        // Voice off, and default settings (spoken replies are opt-in): no engine at all.
        #expect(Speech.make(SpeechSettings(enabled: false), openAIKey: { "k" }) == nil)
        #expect(Speech.make(SpeechSettings(), openAIKey: { "k" }) == nil)
        #expect(!SpeechSettings().enabled)
        // Turned on: the on-device voice, or the cloud voice with a key.
        #expect(Speech.make(SpeechSettings(enabled: true), openAIKey: { "k" }) is SystemSpeech)
        #expect(Speech.make(SpeechSettings(enabled: true, engine: .openai), openAIKey: { "  " }) is SystemSpeech)
        #expect(Speech.make(SpeechSettings(enabled: true, engine: .openai, voice: "nova"), openAIKey: { "k" }) is OpenAISpeech)
        // stardive-client and other configs without speech stay silent.
        #expect(ClientSession(config: SessionConfig()).speaker == nil)
    }

    @MainActor @Test func liveSessionsDoNotDoubleSpeak() throws {
        let s = ClientSession(config: SessionConfig())
        let fake = FakeSpeech()
        s.speaker = fake
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": "fake:x"]))
        s.handle(sayEnvelope("live talks itself"))
        #expect(fake.spoken.isEmpty)
    }

    @MainActor @Test func doubaoUsesOptedInLocalSpeechAndInterruptsItOnNewSpeech() {
        let s = ClientSession(config: SessionConfig())
        let fake = FakeSpeech()
        s.speaker = fake
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(LiveProviders.doubao)]))
        s.handle(sayEnvelope("silent"))
        #expect(fake.spoken.isEmpty)
        s.speakLive = true
        s.handle(sayEnvelope("在左边"))
        #expect(fake.spoken == ["在左边"])
        s.handle(Envelope(type: EventType.liveActivity, ts: 0, data: ["who": "user", "active": true, "interrupted": true]))
        #expect(fake.stops == 1)
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": false]))
        #expect(fake.stops == 2)
    }

    @MainActor @Test func doubaoOnlyAdvertisesRepliesTheMacWillSpeak() throws {
        func request(_ provider: String, speaker: SpeechEngine?, enabled: Bool = true) throws -> LiveStart {
            let session = ClientSession(config: SessionConfig())
            session.speakLive = enabled
            session.speaker = speaker
            var sent: Envelope?
            session.connection.sentTap = { sent = $0 }
            session.startLive(provider: provider)
            let message = try #require(sent)
            #expect(message.type == EventType.liveStart)
            return try message.payload(LiveStart.self)
        }

        let local = FakeSpeech()
        let cloud = OpenAISpeech(key: "fixture", voice: "nova", rate: 0.5, sink: FakeSink(),
                                 fetch: Self.slowFetch([], requests: Box([])))
        let fallback = Speech.make(SpeechSettings(enabled: true, engine: .openai), openAIKey: { nil })
        let ark = LiveProviders.doubao
        #expect(try request(ark, speaker: local) == LiveStart(provider: ark, speak: true))
        #expect(try request(ark, speaker: local, enabled: false).speak == false)
        #expect(try request(ark, speaker: nil).speak == false)
        for spec in ["ark:doubao-seed-preview", "ark:coze-preview", "ark:ep-custom"] {
            #expect(try request(spec, speaker: nil).speak == false)
            #expect(try request(spec, speaker: local).speak == true)
        }
        #expect(try request(ark, speaker: cloud).speak == false)
        #expect(try request(ark, speaker: fallback).speak == true)
        #expect(try request(LiveProviders.appDefault, speaker: cloud).speak == true)
    }

    @MainActor @Test func doubaoDoesNotHandLateSpeechToTheNextVoice() {
        let session = ClientSession(config: SessionConfig())
        let next = FakeSpeech()
        var displayed: [String] = []
        session.events.say = { displayed.append($0) }
        session.startLive(provider: LiveProviders.doubao)
        session.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(LiveProviders.doubao)]))
        session.stopLive()
        session.speaker = next
        session.handle(sayEnvelope("old reply"))
        #expect(next.spoken.isEmpty)
        session.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": false, "provider": .string(LiveProviders.doubao)]))
        session.handle(sayEnvelope("ordinary reply"))
        #expect(next.spoken == ["ordinary reply"])
        #expect(displayed == ["old reply", "ordinary reply"])
    }

    // MARK: Cloud voice, streamed

    /// A fetch that yields `chunks` one by one, waiting `gap` between them.
    static func slowFetch(_ chunks: [Data], gap: UInt64 = 40_000_000, requests: Box<[URLRequest]>) -> OpenAISpeech.Fetch {
        { req in
            requests.mutate { $0.append(req) }
            return AsyncThrowingStream { c in
                let t = Task {
                    for ch in chunks {
                        try? await Task.sleep(nanoseconds: gap)
                        if Task.isCancelled { break }
                        c.yield(ch)
                    }
                    c.finish()
                }
                c.onTermination = { _ in t.cancel() }
            }
        }
    }

    final class Box<T>: @unchecked Sendable {
        private let lock = NSLock()
        private var _value: T
        init(_ v: T) { _value = v }
        var value: T {
            get { lock.lock(); defer { lock.unlock() }; return _value }
            set { lock.lock(); _value = newValue; lock.unlock() }
        }
        func mutate(_ body: (inout T) -> Void) { lock.lock(); defer { lock.unlock() }; body(&_value) }
    }

    func waitUntil(_ cond: () -> Bool, timeout: Double = 2) async {
        let end = Date().addingTimeInterval(timeout)
        while !cond() && Date() < end { try? await Task.sleep(nanoseconds: 10_000_000) }
    }

    @Test func cloudVoiceStreamsAndStartsOnTheFirstChunk() async throws {
        let sink = FakeSink()
        let reqs = Box<[URLRequest]>([])
        let chunk = Data(repeating: 1, count: 4_800)
        let (stream, source) = AsyncThrowingStream<Data, Error>.makeStream()
        let tts = OpenAISpeech(key: "sk-test-123", voice: "nova", rate: 0.5, sink: sink, fetch: { req in
            reqs.mutate { $0.append(req) }
            return stream
        })
        tts.speak("Search is at the top.")
        // Hold back the rest until the first chunk plays, independent of scheduling.
        source.yield(chunk)
        await waitUntil { !sink.chunks.isEmpty }
        #expect(sink.chunks == [chunk])
        source.yield(chunk)
        source.yield(chunk)
        source.yield(Data([1, 2, 3]))
        source.finish()
        await waitUntil { sink.chunks.count == 4 }
        #expect(sink.chunks.map(\.count) == [4_800, 4_800, 4_800, 2])  // the odd tail byte is dropped
        let req = try #require(reqs.value.first)
        #expect(req.url == OpenAISpeech.endpoint && req.httpMethod == "POST")
        #expect(req.value(forHTTPHeaderField: "Authorization") == "Bearer sk-test-123")
        let body = try JSONSerialization.jsonObject(with: try #require(req.httpBody)) as? [String: Any]
        #expect(body?["model"] as? String == OpenAISpeech.model && body?["voice"] as? String == "nova")
        #expect(body?["response_format"] as? String == "pcm" && body?["input"] as? String == "Search is at the top.")
        #expect(body?["speed"] as? Double == 1.0)
    }

    @Test func stopCancelsCloudPlayback() async {
        let sink = FakeSink()
        let reqs = Box<[URLRequest]>([])
        let chunk = Data(repeating: 1, count: 4_800)
        let tts = OpenAISpeech(key: "k", sink: sink, fetch: Self.slowFetch(Array(repeating: chunk, count: 20), requests: reqs))
        tts.speak("one long line")
        tts.speak("a second line that must never play")
        await waitUntil { !sink.chunks.isEmpty }
        tts.stop()
        let played = sink.chunks.count
        try? await Task.sleep(nanoseconds: 300_000_000)
        #expect(sink.chunks.count == played && played < 20)  // nothing more after stop
        #expect(sink.flushes == 1)  // what was scheduled is dropped
        #expect(reqs.value.count == 1)  // the queued line was never fetched
        // It speaks again after a stop.
        tts.speak("again")
        await waitUntil { reqs.value.count == 2 }
        #expect(reqs.value.count == 2)
        tts.stop()
    }

    @Test func cloudErrorsFallBackAndNeverShowTheKey() async {
        let fallback = FakeSpeech()
        let errors = Box<[String]>([])
        let tts = OpenAISpeech(key: "sk-secret-999", sink: FakeSink(), fallback: fallback, fetch: { _ in
            AsyncThrowingStream { $0.finish(throwing: OpenAISpeech.FetchError.status(401)) }
        })
        tts.onError = { msg in errors.mutate { $0.append(msg) } }
        tts.speak("hello")
        await waitUntil { !fallback.spoken.isEmpty }
        #expect(fallback.spoken == ["hello"])
        #expect(errors.value.first?.contains("HTTP 401") == true)
        #expect(!errors.value.joined().contains("sk-secret"))
    }

    @Test func stopSynchronizesInFlightFirstChunkAndBlocksRestOfLargeYield() async {
        let sink = FakeSink()
        let reqs = Box<[URLRequest]>([])
        let chunk = Data(repeating: 3, count: OpenAISpeech.chunkBytes)
        let enteredPlay = Box(false), stopDone = Box(false), firstStreamEnded = Box(false)
        let releasePlay = DispatchSemaphore(value: 0)
        let secondChunk = Data(repeating: 9, count: OpenAISpeech.chunkBytes)
        let tail = Data([5, 6])

        sink.beforePlay = { index in
            guard index == 0 else { return }
            enteredPlay.value = true
            _ = releasePlay.wait(timeout: .now() + .seconds(2))
        }
        let tts = OpenAISpeech(key: "k", sink: sink, fetch: { req in
            let call = reqs.value.count
            reqs.mutate { $0.append(req) }
            return AsyncThrowingStream { c in
                if call == 0 {
                    c.onTermination = { _ in firstStreamEnded.value = true }
                    var big = Data()
                    for _ in 0..<4 { big.append(chunk) }
                    big.append(contentsOf: [1, 2, 3, 4])
                    c.yield(big)
                } else {
                    c.yield(secondChunk)
                    c.yield(tail)
                    c.finish()
                }
            }
        })

        tts.speak("first large line")
        tts.speak("queued second line")
        await waitUntil { enteredPlay.value }
        #expect(enteredPlay.value)

        nonisolated(unsafe) let stopTarget = tts
        DispatchQueue.global().async {
            stopTarget.stop()
            stopDone.value = true
        }
        await waitUntil { !tts.current(0) }
        releasePlay.signal()

        await waitUntil { stopDone.value }
        #expect(stopDone.value)
        let playedAtStop = sink.chunks.count
        await waitUntil { firstStreamEnded.value }
        #expect(firstStreamEnded.value)
        #expect(sink.chunks.count == playedAtStop && playedAtStop == 1)
        #expect(sink.events == [.play(chunk), .flush])
        #expect(reqs.value.count == 1)

        tts.speak("fresh line")
        await waitUntil { sink.chunks.count >= 3 }
        #expect(reqs.value.count == 2)
        #expect(sink.events == [.play(chunk), .flush, .play(secondChunk), .play(tail)])
        tts.stop()
    }

    @Test func stopSynchronizesInFlightTailChunkAndDropsQueuedLine() async {
        let sink = FakeSink()
        let reqs = Box<[URLRequest]>([])
        let enteredTail = Box(false), stopDone = Box(false)
        let releaseTail = DispatchSemaphore(value: 0)

        sink.beforePlay = { index in
            guard index == 0 else { return }
            enteredTail.value = true
            _ = releaseTail.wait(timeout: .now() + .seconds(2))
        }
        let tts = OpenAISpeech(key: "k", sink: sink, fetch: { req in
            reqs.mutate { $0.append(req) }
            return AsyncThrowingStream { c in
                c.yield(Data([1, 2, 3, 4, 5]))
                c.finish()
            }
        })

        tts.speak("short tail line")
        tts.speak("queued after tail")
        await waitUntil { enteredTail.value }
        #expect(enteredTail.value)

        nonisolated(unsafe) let stopTarget = tts
        DispatchQueue.global().async {
            stopTarget.stop()
            stopDone.value = true
        }
        await waitUntil { !tts.current(0) }
        releaseTail.signal()

        await waitUntil { stopDone.value }
        #expect(stopDone.value)
        #expect(sink.chunks.count == 1)
        #expect(sink.events == [.play(Data([1, 2, 3, 4])), .flush])
        #expect(reqs.value.count == 1)
    }

    @Test func speakDuringStopStartsOnlyAfterInFlightFallbackIsFlushed() async {
        let fallback = FakeSpeech(), sink = FakeSink()
        let entered = Box(false), stopped = Box(false)
        let release = DispatchSemaphore(value: 0)
        fallback.beforeSpeak = {
            entered.value = true
            _ = release.wait(timeout: .now() + .seconds(2))
        }
        let fresh = Data([7, 8])
        let tts = OpenAISpeech(key: "k", sink: sink, fallback: fallback, fetch: { _ in
            AsyncThrowingStream { c in
                if !entered.value {
                    c.finish(throwing: OpenAISpeech.FetchError.status(503))
                } else {
                    #expect(fallback.stops == 1 && sink.flushes == 1)
                    c.yield(fresh)
                    c.finish()
                }
            }
        })
        tts.speak("fallback in flight")
        await waitUntil { entered.value }
        #expect(entered.value)
        nonisolated(unsafe) let target = tts
        DispatchQueue.global().async {
            target.stop()
            stopped.value = true
        }
        await waitUntil { !tts.current(0) }
        #expect(!stopped.value && fallback.stops == 0)
        tts.speak("new line during stop")
        release.signal()
        await waitUntil { stopped.value && !sink.chunks.isEmpty }
        #expect(stopped.value && fallback.spoken == ["fallback in flight"])
        #expect(sink.events == [.flush, .play(fresh)])
    }

    @Test func reentrantStopInsideSinkPlayDoesNotDeadlockAndHaltsRemainingChunks() async {
        let sink = FakeSink()
        let reqs = Box<[URLRequest]>([])
        let chunk = Data(repeating: 7, count: OpenAISpeech.chunkBytes)
        let restartChunk = Data(repeating: 8, count: OpenAISpeech.chunkBytes)
        let firstStreamEnded = Box(false)

        let tts = OpenAISpeech(key: "k", sink: sink, fetch: { req in
            let call = reqs.value.count
            reqs.mutate { $0.append(req) }
            return AsyncThrowingStream { c in
                if call == 0 {
                    c.onTermination = { _ in firstStreamEnded.value = true }
                    var big = Data()
                    for _ in 0..<3 { big.append(chunk) }
                    big.append(contentsOf: [1, 2, 3, 4])
                    c.yield(big)
                } else {
                    c.yield(restartChunk)
                    c.finish()
                }
            }
        })
        sink.afterPlay = { count in if count == 1 { tts.stop() } }

        tts.speak("reentrant stop line")
        tts.speak("must not fetch")
        await waitUntil { firstStreamEnded.value }
        #expect(firstStreamEnded.value)
        #expect(sink.chunks.count == 1)
        #expect(sink.events == [.play(chunk), .flush])
        #expect(reqs.value.count == 1)

        tts.speak("after reentrant stop")
        await waitUntil { sink.chunks.count >= 2 }
        #expect(reqs.value.count == 2)
        #expect(sink.events == [.play(chunk), .flush, .play(restartChunk)])
        tts.stop()
    }

    @Test func reentrantStopInsideOnErrorDoesNotDeadlockAndSkipsFallback() async {
        let sink = FakeSink()
        let fallback = FakeSpeech()
        let reqs = Box<[URLRequest]>([])
        let errorSeen = Box(false)
        let okChunk = Data(repeating: 4, count: OpenAISpeech.chunkBytes)

        let tts = OpenAISpeech(key: "k", sink: sink, fallback: fallback, fetch: { req in
            let call = reqs.value.count
            reqs.mutate { $0.append(req) }
            return AsyncThrowingStream { c in
                if call == 0 {
                    c.finish(throwing: OpenAISpeech.FetchError.status(503))
                } else {
                    c.yield(okChunk)
                    c.finish()
                }
            }
        })
        tts.onError = { _ in tts.stop(); errorSeen.value = true }

        tts.speak("failing line")
        await waitUntil { errorSeen.value }
        #expect(errorSeen.value && fallback.spoken.isEmpty && fallback.stops == 1)

        tts.speak("recovered")
        await waitUntil { sink.chunks.count >= 1 }
        #expect(sink.chunks == [okChunk] && fallback.spoken.isEmpty)
        tts.stop()
    }
}

@Suite struct InkLayerCalloutTests {
    private static func makeSession(display: DisplayGeometry, skydive: Bool = true) -> (ClientSession, OverlayController, Mapping) {
        let overlay = OverlayController()
        var config = SessionConfig()
        config.captureEnabled = false
        let session = ClientSession(config: config, overlay: overlay, poster: RecordingPoster())
        let map = Mapping(shotW: Int(display.widthPt * display.scale),
                          shotH: Int(display.heightPt * display.scale),
                          display: display)
        session.latest = map
        if skydive {
            session.handle(Envelope(type: EventType.liveState, ts: 0,
                                    data: ["on": true, "provider": .string(LiveProviders.qwenDirect)]))
        }
        return (session, overlay, map)
    }

    private static func sendText(_ session: ClientSession, x: Double, y: Double, text: String,
                                 color: String? = "#2563eb", ttlMs: Int = 8000) {
        var data: [String: JSONValue] = [
            "shape": "text",
            "params": ["x": .number(x), "y": .number(y), "text": .string(text)],
            "ttl_ms": .number(Double(ttlMs)),
        ]
        if let color { data["color"] = .string(color) }
        session.handle(Envelope(type: EventType.inkDraw, ts: 0, data: .object(data)))
    }

    private static func measureText(_ text: String, fontSize: CGFloat, maxW: CGFloat, maxH: CGFloat) -> CGSize {
        let font = NSFont.systemFont(ofSize: fontSize, weight: .medium)
        let r = (text as NSString).boundingRect(
            with: CGSize(width: maxW, height: maxH),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            attributes: [.font: font]
        )
        return CGSize(width: ceil(r.width), height: ceil(r.height))
    }

    @Test func calloutLayoutAvoidsAnchorAndStaysInsideContainerAcrossCornersAndUnicode() throws {
        let container = CGRect(x: 0, y: 0, width: 320, height: 200)
        let samples = [
            "⚠ 请先核对右上角总价与收货地址，确认无误后再点击提交按钮 🎯",
            "✓ 已定位导出入口\n第二行：按 Cmd+Shift+E 导出 PDF\n第三行：e\u{0301} 👨‍👩‍👧‍👦",
            "✕ https://example.com/very/long/unspaced/path/segment/for/wrapping/check",
        ]
        let anchors = [
            CGPoint(x: 0, y: 0), CGPoint(x: 320, y: 0),
            CGPoint(x: 0, y: 200), CGPoint(x: 320, y: 200),
            CGPoint(x: 160, y: 100), CGPoint(x: 160, y: 6), CGPoint(x: 160, y: 194),
        ]
        for text in samples {
            for anchor in anchors {
                let layout = try #require(InkLayer.calloutLayout(anchor: anchor, container: container) { size, maxW, maxH in
                    Self.measureText(text, fontSize: size, maxW: maxW, maxH: maxH)
                })
                #expect(container.contains(layout.card), "card escaped container for \(anchor)")
                #expect(!layout.card.contains(layout.dot), "card overlapped anchor \(anchor)")
                #expect(layout.leader != nil)
            }
        }
    }

    @Test func calloutLayoutDegradesCleanlyInNarrowPrivateWindows() throws {
        let narrowBoxes = [
            CGRect(x: 40, y: 30, width: 140, height: 84),
            CGRect(x: 40, y: 30, width: 112, height: 68),
            CGRect(x: 40, y: 30, width: 88, height: 54),
        ]
        let text = "⚠ 窄窗口内长中文提示信息需要自动降级排布且不能溢出"
        for box in narrowBoxes {
            for anchor in [
                CGPoint(x: box.minX + 6, y: box.minY + 6),
                CGPoint(x: box.maxX - 6, y: box.maxY - 6),
                CGPoint(x: box.midX, y: box.midY),
            ] {
                let layout = try #require(InkLayer.calloutLayout(anchor: anchor, container: box) { size, maxW, maxH in
                    Self.measureText(text, fontSize: size, maxW: maxW, maxH: maxH)
                })
                #expect(layout.narrow)
                #expect(!layout.card.insetBy(dx: -3, dy: -3).contains(layout.dot))
                #expect(layout.leader != nil)
                #expect(box.contains(layout.card))
                #expect(layout.text.width >= 20 && layout.text.height >= 12)
            }
        }
    }

    @Test func calloutKeepsTheDotVisibleWhenEvenOneLineCannotFit() throws {
        let box = CGRect(x: 0, y: 0, width: 50, height: 36)
        let anchor = CGPoint(x: box.midX, y: box.midY)
        let layout = try #require(InkLayer.calloutLayout(anchor: anchor, container: box) { _, width, height in
            CGSize(width: width, height: height)
        })
        #expect(layout.dot == anchor && layout.card.isNull && layout.leader == nil)
    }

    @MainActor @Test func skydiveCalloutPreservesTtlClearTakeoverAndVariableLengthStreaming() throws {
        let display = DisplayGeometry(id: 3, x: 0, y: 0, widthPt: 400, heightPt: 260, scale: 2)
        let (session, overlay, _) = Self.makeSession(display: display, skydive: true)

        // Variable-length streaming: short -> long multiline -> revised, still 1 merged ink item.
        for chunk in ["⚠ 请", "⚠ 请先核对", "⚠ 请先核对总价与数量\n确认后再提交", "⚠ 请先核对总价"] {
            Self.sendText(session, x: 200, y: 200, text: chunk, color: "#d97706", ttlMs: 4000)
        }
        #expect(overlay.model.ink.count == 1)
        let item = try #require(overlay.model.ink.first)
        #expect(item.shape == "text" && item.calloutTone == .warn && item.text == "⚠ 请先核对总价")

        // TTL expiry removes it cleanly.
        overlay.model.advance(pointer: .zero, now: item.until + 0.1)
        #expect(overlay.model.ink.isEmpty)

        // Escape / clear removes it immediately.
        Self.sendText(session, x: 200, y: 200, text: "✓ 已完成", color: "#16a34a", ttlMs: 8000)
        #expect(overlay.model.ink.count == 1)
        session.escapePressed()
        #expect(overlay.model.ink.isEmpty)

        // Frame hold (takeover / paused sharing) clears and rejects new callouts.
        Self.sendText(session, x: 200, y: 200, text: "✕ 暂停前", color: "#dc2626", ttlMs: 8000)
        #expect(overlay.model.ink.count == 1)
        session.framesHeld = (.noBounds, session.clock.now())
        #expect(overlay.model.ink.isEmpty)
        Self.sendText(session, x: 200, y: 200, text: "✕ 暂停期间", color: "#dc2626", ttlMs: 8000)
        #expect(overlay.model.ink.isEmpty)
    }
}
