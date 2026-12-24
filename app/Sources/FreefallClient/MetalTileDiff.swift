import CoreGraphics
import CoreVideo
import Foundation
import FreefallCore
import Metal

/// Half-open pixel rectangle `[x0, x1) x [y0, y1)` in top-left frame pixel space.
public struct TilePixelRect: Equatable, Sendable {
    public var x0: Int32
    public var y0: Int32
    public var x1: Int32
    public var y1: Int32

    public init(x0: Int32, y0: Int32, x1: Int32, y1: Int32) {
        self.x0 = x0
        self.y0 = y0
        self.x1 = x1
        self.y1 = y1
    }

    /// Match `ScreenCapturer.redacted(_:fields:width:height:area:)` pixel for pixel:
    /// Quartz global points -> frame pixels, expanded outward by 2 px and clamped.
    public static func redactedRects(fields: [CGRect], width: Int, height: Int, area: DisplayGeometry) -> [TilePixelRect] {
        guard !fields.isEmpty, width > 0, height > 0, area.widthPt > 0, area.heightPt > 0 else { return [] }
        let sx = Double(width) / area.widthPt
        let sy = Double(height) / area.heightPt
        let extent = CGRect(x: 0, y: 0, width: width, height: height)
        var out: [TilePixelRect] = []
        out.reserveCapacity(fields.count)
        for f in fields where [f.origin.x, f.origin.y, f.size.width, f.size.height].allSatisfy(\.isFinite)
            && f.size.width > 0 && f.size.height > 0 {
            let top = (Double(f.minY) - area.y) * sy
            // Mirror CoreImage's bottom-left integral rounding, then flip back to top-left origin.
            let ciRect = CGRect(
                x: (Double(f.minX) - area.x) * sx,
                y: Double(height) - top - Double(f.height) * sy,
                width: Double(f.width) * sx,
                height: Double(f.height) * sy
            )
            let r = ciRect.insetBy(dx: -2, dy: -2).integral.intersection(extent)
            guard !r.isNull && !r.isEmpty else { continue }
            let x0 = Int32(max(0, min(width, Int(r.minX))))
            let x1 = Int32(max(0, min(width, Int(r.maxX))))
            let y0 = Int32(max(0, min(height, height - Int(r.maxY))))
            let y1 = Int32(max(0, min(height, height - Int(r.minY))))
            if x1 > x0 && y1 > y0 {
                out.append(TilePixelRect(x0: x0, y0: y0, x1: x1, y1: y1))
            }
        }
        return out
    }

    /// Convert top-left frame pixel `[x, y, w, h]` rectangles (from `CaptureSource.maskRects`).
    public static func allowedRects(rects: [[Int]], width: Int, height: Int) -> [TilePixelRect] {
        guard width > 0, height > 0 else { return [] }
        var out: [TilePixelRect] = []
        out.reserveCapacity(rects.count)
        for r in rects where r.count == 4 {
            let x0 = Int32(max(0, min(width, r[0])))
            let y0 = Int32(max(0, min(height, r[1])))
            let x1 = Int32(max(0, min(width, r[0] + r[2])))
            let y1 = Int32(max(0, min(height, r[1] + r[3])))
            if x1 > x0 && y1 > y0 {
                out.append(TilePixelRect(x0: x0, y0: y0, x1: x1, y1: y1))
            }
        }
        return out
    }
}

/// Output of one privacy-masked 32x32 tile summary and frame diff pass.
public struct TileDiffResult: Equatable, Sendable {
    public enum Backend: String, Equatable, Sendable {
        case metal
        case cpuFallback
    }

    public let cols: Int
    public let rows: Int
    /// Tightly packed 32x32 RGB bytes (`cols * rows * 3 == 3072`).
    public let rgb: [UInt8]
    /// BT.601 luma bytes (`cols * rows == 1024`), matching Pillow `convert("L")`.
    public let luma: [UInt8]
    /// Fraction of luma tiles differing by >= `lumaThreshold` from the committed baseline.
    public let lumaChangeRatio: Double
    /// Fraction of RGB tiles with max channel delta >= `rgbThreshold` from the committed baseline.
    public let rgbChangeRatio: Double
    public let backend: Backend

    public var base64RGB: String { Data(rgb).base64EncodedString() }
}

/// Metal-accelerated 32x32 grid downsampler and frame-diff engine for macOS capture.
///
/// Uses a 64-thread-per-tile threadgroup compute shader over zero-copy IOSurface
/// `CVMetalTextureCache` textures (with texture upload fallback for non-IOSurface
/// buffers and a bit-identical CPU fallback when no Metal device is available).
/// Applies secure-field redactions and Private-mode window masks directly inside
/// the reduction kernel so unmasked pixels never influence the emitted 32x32 grid.
///
/// Not thread-safe: invoke on a single serial queue (such as `ScreenCapturer.queue`).
public final class MetalTileDiffer {
    public static let cols = 32
    public static let rows = 32
    public static let tileCount = cols * rows
    public static let rgbByteCount = tileCount * 3
    public static let defaultLumaThreshold = 12
    public static let defaultRGBThreshold = 12

    public let lumaThreshold: Int
    public let rgbThreshold: Int

    private struct TileParams {
        var srcWidth: UInt32
        var srcHeight: UInt32
        var gridCols: UInt32
        var gridRows: UInt32
        var redactCount: UInt32
        var allowCount: UInt32
    }

    private final class MetalResources {
        let device: MTLDevice
        let commandQueue: MTLCommandQueue
        let gridPipeline: MTLComputePipelineState
        let diffPipeline: MTLComputePipelineState
        let textureCache: CVMetalTextureCache?
        let curRGB: MTLBuffer
        let prevRGB: MTLBuffer
        let curLuma: MTLBuffer
        let prevLuma: MTLBuffer
        let counts: MTLBuffer
        let dummyRect: MTLBuffer
        var uploadTexture: MTLTexture?

        init?() {
            guard let device = MTLCreateSystemDefaultDevice(),
                  let commandQueue = device.makeCommandQueue(),
                  let library = try? device.makeLibrary(source: MetalTileDiffer.shaderSource, options: nil),
                  let gridFn = library.makeFunction(name: "tile_grid_32x32_tg"),
                  let diffFn = library.makeFunction(name: "tile_diff_32x32"),
                  let gridPipeline = try? device.makeComputePipelineState(function: gridFn),
                  let diffPipeline = try? device.makeComputePipelineState(function: diffFn),
                  let curRGB = device.makeBuffer(length: MetalTileDiffer.rgbByteCount, options: .storageModeShared),
                  let prevRGB = device.makeBuffer(length: MetalTileDiffer.rgbByteCount, options: .storageModeShared),
                  let curLuma = device.makeBuffer(length: MetalTileDiffer.tileCount, options: .storageModeShared),
                  let prevLuma = device.makeBuffer(length: MetalTileDiffer.tileCount, options: .storageModeShared),
                  let counts = device.makeBuffer(length: MemoryLayout<UInt32>.stride * 2, options: .storageModeShared),
                  let dummyRect = device.makeBuffer(length: MemoryLayout<TilePixelRect>.stride, options: .storageModeShared)
            else {
                return nil
            }
            var cache: CVMetalTextureCache?
            _ = CVMetalTextureCacheCreate(kCFAllocatorDefault, nil, device, nil, &cache)
            self.device = device
            self.commandQueue = commandQueue
            self.gridPipeline = gridPipeline
            self.diffPipeline = diffPipeline
            self.textureCache = cache
            self.curRGB = curRGB
            self.prevRGB = prevRGB
            self.curLuma = curLuma
            self.prevLuma = prevLuma
            self.counts = counts
            self.dummyRect = dummyRect
        }

        func texture(for pb: CVPixelBuffer, width: Int, height: Int) -> (texture: MTLTexture, retained: CVMetalTexture?)? {
            if CVPixelBufferGetIOSurface(pb) != nil, let cache = textureCache {
                var cvTex: CVMetalTexture?
                let st = CVMetalTextureCacheCreateTextureFromImage(
                    kCFAllocatorDefault, cache, pb, nil, .bgra8Unorm, width, height, 0, &cvTex
                )
                if st == kCVReturnSuccess, let cvTex, let tex = CVMetalTextureGetTexture(cvTex) {
                    return (tex, cvTex)
                }
            }
            let tex: MTLTexture
            if let cached = uploadTexture, cached.width == width, cached.height == height {
                tex = cached
            } else {
                let desc = MTLTextureDescriptor.texture2DDescriptor(
                    pixelFormat: .bgra8Unorm, width: width, height: height, mipmapped: false
                )
                desc.usage = .shaderRead
                guard let created = device.makeTexture(descriptor: desc) else { return nil }
                uploadTexture = created
                tex = created
            }
            CVPixelBufferLockBaseAddress(pb, .readOnly)
            defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
            guard let base = CVPixelBufferGetBaseAddress(pb) else { return nil }
            tex.replace(
                region: MTLRegionMake2D(0, 0, width, height),
                mipmapLevel: 0,
                withBytes: base,
                bytesPerRow: CVPixelBufferGetBytesPerRow(pb)
            )
            return (tex, nil)
        }
    }

    private let metal: MetalResources?
    private var hasBaseline = false
    private var baselineRGB: [UInt8] = []
    private var baselineLuma: [UInt8] = []

    /// True when the Metal GPU compute pipeline is active.
    public var usesMetal: Bool { metal != nil }

    public init(lumaThreshold: Int = defaultLumaThreshold, rgbThreshold: Int = defaultRGBThreshold, forceCPU: Bool = false) {
        self.lumaThreshold = max(1, lumaThreshold)
        self.rgbThreshold = max(1, rgbThreshold)
        self.metal = forceCPU ? nil : MetalResources()
    }

    /// Compute the privacy-masked 32x32 RGB/luma grid and diff ratios against the
    /// committed baseline without advancing the baseline.
    /// Returns `nil` when geometry is invalid or Private-mode `allowed` is empty.
    public func compute(
        _ pb: CVPixelBuffer,
        width: Int,
        height: Int,
        redacted: [TilePixelRect] = [],
        allowed: [TilePixelRect]? = nil
    ) -> TileDiffResult? {
        guard width > 0, height > 0 else { return nil }
        if let allowed, allowed.isEmpty { return nil }
        if let metal, let result = computeMetal(metal, pb: pb, width: width, height: height, redacted: redacted, allowed: allowed) {
            return result
        }
        return computeCPU(pb, width: width, height: height, redacted: redacted, allowed: allowed)
    }

    /// Advance the diff baseline after the frame has been emitted.
    public func commit(_ result: TileDiffResult) {
        guard result.rgb.count == Self.rgbByteCount, result.luma.count == Self.tileCount else { return }
        baselineRGB = result.rgb
        baselineLuma = result.luma
        if let metal {
            result.rgb.withUnsafeBytes { src in
                if let ptr = src.baseAddress { memcpy(metal.prevRGB.contents(), ptr, Self.rgbByteCount) }
            }
            result.luma.withUnsafeBytes { src in
                if let ptr = src.baseAddress { memcpy(metal.prevLuma.contents(), ptr, Self.tileCount) }
            }
        }
        hasBaseline = true
    }

    public func reset() {
        hasBaseline = false
        baselineRGB.removeAll(keepingCapacity: true)
        baselineLuma.removeAll(keepingCapacity: true)
    }

    /// Pure reference comparator between two 32x32 RGB grids.
    public static func diffRatios(
        beforeRGB: [UInt8],
        afterRGB: [UInt8],
        lumaThreshold: Int = defaultLumaThreshold,
        rgbThreshold: Int = defaultRGBThreshold
    ) -> (lumaRatio: Double, rgbRatio: Double) {
        guard beforeRGB.count == rgbByteCount, afterRGB.count == rgbByteCount else { return (1.0, 1.0) }
        var lumaChanged = 0
        var rgbChanged = 0
        for i in 0..<tileCount {
            let o = i * 3
            let r1 = Int(beforeRGB[o]), g1 = Int(beforeRGB[o + 1]), b1 = Int(beforeRGB[o + 2])
            let r2 = Int(afterRGB[o]), g2 = Int(afterRGB[o + 1]), b2 = Int(afterRGB[o + 2])
            let l1 = (r1 * 299 + g1 * 587 + b1 * 114 + 500) / 1000
            let l2 = (r2 * 299 + g2 * 587 + b2 * 114 + 500) / 1000
            if abs(l1 - l2) >= lumaThreshold { lumaChanged += 1 }
            let dr = abs(r1 - r2), dg = abs(g1 - g2), db = abs(b1 - b2)
            if max(dr, max(dg, db)) >= rgbThreshold { rgbChanged += 1 }
        }
        return (Double(lumaChanged) / Double(tileCount), Double(rgbChanged) / Double(tileCount))
    }

    private func computeMetal(
        _ m: MetalResources,
        pb: CVPixelBuffer,
        width: Int,
        height: Int,
        redacted: [TilePixelRect],
        allowed: [TilePixelRect]?
    ) -> TileDiffResult? {
        guard let bound = m.texture(for: pb, width: width, height: height),
              let cb = m.commandQueue.makeCommandBuffer(),
              let enc = cb.makeComputeCommandEncoder()
        else { return nil }
        // Keep `bound.retained` alive until GPU work completes.
        let retainedTex = bound.retained

        let countsPtr = m.counts.contents().assumingMemoryBound(to: UInt32.self)
        countsPtr[0] = 0
        countsPtr[1] = 0

        let allowList = allowed ?? []
        var params = TileParams(
            srcWidth: UInt32(width),
            srcHeight: UInt32(height),
            gridCols: UInt32(Self.cols),
            gridRows: UInt32(Self.rows),
            redactCount: UInt32(redacted.count),
            allowCount: UInt32(allowList.count)
        )

        enc.setComputePipelineState(m.gridPipeline)
        enc.setTexture(bound.texture, index: 0)
        enc.setBuffer(m.curRGB, offset: 0, index: 0)
        enc.setBuffer(m.curLuma, offset: 0, index: 1)
        enc.setBytes(&params, length: MemoryLayout<TileParams>.stride, index: 2)
        if redacted.isEmpty {
            enc.setBuffer(m.dummyRect, offset: 0, index: 3)
        } else {
            let len = MemoryLayout<TilePixelRect>.stride * redacted.count
            if len <= 4096 {
                redacted.withUnsafeBytes { enc.setBytes($0.baseAddress!, length: len, index: 3) }
            } else if let buf = m.device.makeBuffer(bytes: redacted, length: len, options: .storageModeShared) {
                enc.setBuffer(buf, offset: 0, index: 3)
            } else {
                enc.endEncoding()
                return nil
            }
        }
        if allowList.isEmpty {
            enc.setBuffer(m.dummyRect, offset: 0, index: 4)
        } else {
            let len = MemoryLayout<TilePixelRect>.stride * allowList.count
            if len <= 4096 {
                allowList.withUnsafeBytes { enc.setBytes($0.baseAddress!, length: len, index: 4) }
            } else if let buf = m.device.makeBuffer(bytes: allowList, length: len, options: .storageModeShared) {
                enc.setBuffer(buf, offset: 0, index: 4)
            } else {
                enc.endEncoding()
                return nil
            }
        }
        enc.dispatchThreadgroups(
            MTLSize(width: Self.cols, height: Self.rows, depth: 1),
            threadsPerThreadgroup: MTLSize(width: 8, height: 8, depth: 1)
        )

        if hasBaseline {
            enc.memoryBarrier(scope: .buffers)
            enc.setComputePipelineState(m.diffPipeline)
            enc.setBuffer(m.curRGB, offset: 0, index: 0)
            enc.setBuffer(m.prevRGB, offset: 0, index: 1)
            enc.setBuffer(m.curLuma, offset: 0, index: 2)
            enc.setBuffer(m.prevLuma, offset: 0, index: 3)
            enc.setBuffer(m.counts, offset: 0, index: 4)
            var thresholds = SIMD2<UInt32>(UInt32(lumaThreshold), UInt32(rgbThreshold))
            enc.setBytes(&thresholds, length: MemoryLayout<SIMD2<UInt32>>.stride, index: 5)
            enc.dispatchThreads(
                MTLSize(width: Self.tileCount, height: 1, depth: 1),
                threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1)
            )
        }
        enc.endEncoding()
        cb.commit()
        cb.waitUntilCompleted()
        _ = retainedTex
        if cb.status != .completed { return nil }

        let rgb = Array(UnsafeBufferPointer(start: m.curRGB.contents().assumingMemoryBound(to: UInt8.self), count: Self.rgbByteCount))
        let luma = Array(UnsafeBufferPointer(start: m.curLuma.contents().assumingMemoryBound(to: UInt8.self), count: Self.tileCount))
        let lumaRatio = hasBaseline ? Double(countsPtr[0]) / Double(Self.tileCount) : 1.0
        let rgbRatio = hasBaseline ? Double(countsPtr[1]) / Double(Self.tileCount) : 1.0
        return TileDiffResult(
            cols: Self.cols,
            rows: Self.rows,
            rgb: rgb,
            luma: luma,
            lumaChangeRatio: lumaRatio,
            rgbChangeRatio: rgbRatio,
            backend: .metal
        )
    }

    private func computeCPU(
        _ pb: CVPixelBuffer,
        width: Int,
        height: Int,
        redacted: [TilePixelRect],
        allowed: [TilePixelRect]?
    ) -> TileDiffResult? {
        CVPixelBufferLockBaseAddress(pb, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
        guard let rawBase = CVPixelBufferGetBaseAddress(pb) else { return nil }
        let base = rawBase.assumingMemoryBound(to: UInt8.self)
        let bpr = CVPixelBufferGetBytesPerRow(pb)
        let allowList = allowed ?? []
        let hasMask = !redacted.isEmpty || !allowList.isEmpty

        var rgb = [UInt8](repeating: 0, count: Self.rgbByteCount)
        var luma = [UInt8](repeating: 0, count: Self.tileCount)
        var lumaChanged = 0
        var rgbChanged = 0

        for gy in 0..<Self.rows {
            let y0 = (gy * height) / Self.rows
            let y1 = max(y0 + 1, ((gy + 1) * height) / Self.rows)
            for gx in 0..<Self.cols {
                let x0 = (gx * width) / Self.cols
                let x1 = max(x0 + 1, ((gx + 1) * width) / Self.cols)
                var sr = 0, sg = 0, sb = 0
                for py in y0..<y1 {
                    let row = base + py * bpr
                    let py32 = Int32(py)
                    for px in x0..<x1 {
                        if hasMask && Self.isMasked(x: Int32(px), y: py32, redacted: redacted, allowed: allowList) {
                            continue
                        }
                        let o = px * 4
                        sb &+= Int(row[o + 0])
                        sg &+= Int(row[o + 1])
                        sr &+= Int(row[o + 2])
                    }
                }
                let count = (x1 - x0) * (y1 - y0)
                let r = UInt8(min(255, max(0, Int((Double(sr) / Double(count)) + 0.5))))
                let g = UInt8(min(255, max(0, Int((Double(sg) / Double(count)) + 0.5))))
                let b = UInt8(min(255, max(0, Int((Double(sb) / Double(count)) + 0.5))))
                let lNum = Int(r) * 299 + Int(g) * 587 + Int(b) * 114 + 500
                let l = UInt8(lNum / 1000)

                let idx = gy * Self.cols + gx
                let o = idx * 3
                luma[idx] = l
                rgb[o + 0] = r
                rgb[o + 1] = g
                rgb[o + 2] = b
                if hasBaseline {
                    if abs(Int(l) - Int(baselineLuma[idx])) >= lumaThreshold { lumaChanged += 1 }
                    let dr = abs(Int(r) - Int(baselineRGB[o + 0]))
                    let dg = abs(Int(g) - Int(baselineRGB[o + 1]))
                    let db = abs(Int(b) - Int(baselineRGB[o + 2]))
                    if max(dr, max(dg, db)) >= rgbThreshold { rgbChanged += 1 }
                }
            }
        }
        let lumaRatio = hasBaseline ? Double(lumaChanged) / Double(Self.tileCount) : 1.0
        let rgbRatio = hasBaseline ? Double(rgbChanged) / Double(Self.tileCount) : 1.0
        return TileDiffResult(
            cols: Self.cols,
            rows: Self.rows,
            rgb: rgb,
            luma: luma,
            lumaChangeRatio: lumaRatio,
            rgbChangeRatio: rgbRatio,
            backend: .cpuFallback
        )
    }

    private static func isMasked(x: Int32, y: Int32, redacted: [TilePixelRect], allowed: [TilePixelRect]) -> Bool {
        if !allowed.isEmpty {
            var inside = false
            for r in allowed {
                if x >= r.x0 && x < r.x1 && y >= r.y0 && y < r.y1 {
                    inside = true
                    break
                }
            }
            if !inside { return true }
        }
        for r in redacted {
            if x >= r.x0 && x < r.x1 && y >= r.y0 && y < r.y1 {
                return true
            }
        }
        return false
    }

    private static let shaderSource = """
    #include <metal_stdlib>
    using namespace metal;

    struct RectPx {
        int x0;
        int y0;
        int x1;
        int y1;
    };

    struct TileParams {
        uint srcWidth;
        uint srcHeight;
        uint gridCols;
        uint gridRows;
        uint redactCount;
        uint allowCount;
    };

    inline bool isMasked(int x, int y, constant RectPx* redacts, uint redactCount, constant RectPx* allows, uint allowCount) {
        if (allowCount > 0u) {
            bool inside = false;
            for (uint i = 0u; i < allowCount; ++i) {
                RectPx r = allows[i];
                if (x >= r.x0 && x < r.x1 && y >= r.y0 && y < r.y1) {
                    inside = true;
                    break;
                }
            }
            if (!inside) return true;
        }
        for (uint i = 0u; i < redactCount; ++i) {
            RectPx r = redacts[i];
            if (x >= r.x0 && x < r.x1 && y >= r.y0 && y < r.y1) {
                return true;
            }
        }
        return false;
    }

    // 8x8 = 64 threads cooperate per tile for exact full-pixel box average.
    // Reads full 32-bit float from bgra8Unorm so integer 0..255 sums match CPU exactly.
    kernel void tile_grid_32x32_tg(
        texture2d<float, access::read> srcTex [[texture(0)]],
        device uchar* outRGB [[buffer(0)]],
        device uchar* outLuma [[buffer(1)]],
        constant TileParams& p [[buffer(2)]],
        constant RectPx* redacts [[buffer(3)]],
        constant RectPx* allows [[buffer(4)]],
        uint2 tgid [[threadgroup_position_in_grid]],
        uint2 lid [[thread_position_in_threadgroup]],
        uint lidx [[thread_index_in_threadgroup]]
    ) {
        if (tgid.x >= p.gridCols || tgid.y >= p.gridRows) return;
        uint x0 = (tgid.x * p.srcWidth) / p.gridCols;
        uint x1 = max(x0 + 1u, ((tgid.x + 1u) * p.srcWidth) / p.gridCols);
        uint y0 = (tgid.y * p.srcHeight) / p.gridRows;
        uint y1 = max(y0 + 1u, ((tgid.y + 1u) * p.srcHeight) / p.gridRows);

        bool hasMask = (p.redactCount > 0u || p.allowCount > 0u);
        uint3 localSum = uint3(0u);
        for (uint py = y0 + lid.y; py < y1; py += 8u) {
            for (uint px = x0 + lid.x; px < x1; px += 8u) {
                if (!hasMask || !isMasked(int(px), int(py), redacts, p.redactCount, allows, p.allowCount)) {
                    float4 c = srcTex.read(uint2(px, py));
                    localSum += uint3(uint(c.r * 255.0f + 0.5f), uint(c.g * 255.0f + 0.5f), uint(c.b * 255.0f + 0.5f));
                }
            }
        }

        threadgroup uint3 shared[64];
        shared[lidx] = localSum;
        threadgroup_barrier(mem_flags::mem_threadgroup);

        for (uint stride = 32u; stride > 0u; stride >>= 1u) {
            if (lidx < stride) {
                shared[lidx] += shared[lidx + stride];
            }
            threadgroup_barrier(mem_flags::mem_threadgroup);
        }

        if (lidx == 0u) {
            uint count = (x1 - x0) * (y1 - y0);
            uint3 s = shared[0];
            uchar r = uchar(clamp(int((float(s.x) / float(count)) + 0.5f), 0, 255));
            uchar g = uchar(clamp(int((float(s.y) / float(count)) + 0.5f), 0, 255));
            uchar b = uchar(clamp(int((float(s.z) / float(count)) + 0.5f), 0, 255));
            uchar luma = uchar((uint(r) * 299u + uint(g) * 587u + uint(b) * 114u + 500u) / 1000u);
            uint idx = tgid.y * p.gridCols + tgid.x;
            outLuma[idx] = luma;
            outRGB[idx * 3u + 0u] = r;
            outRGB[idx * 3u + 1u] = g;
            outRGB[idx * 3u + 2u] = b;
        }
    }

    kernel void tile_diff_32x32(
        device const uchar* curRGB [[buffer(0)]],
        device const uchar* prevRGB [[buffer(1)]],
        device const uchar* curLuma [[buffer(2)]],
        device const uchar* prevLuma [[buffer(3)]],
        device atomic_uint* counts [[buffer(4)]],
        constant uint2& thresholds [[buffer(5)]],
        uint tid [[thread_position_in_grid]]
    ) {
        if (tid >= 1024u) return;
        int dl = abs(int(curLuma[tid]) - int(prevLuma[tid]));
        if (uint(dl) >= thresholds.x) {
            atomic_fetch_add_explicit(&counts[0], 1u, memory_order_relaxed);
        }
        uint o = tid * 3u;
        int dr = abs(int(curRGB[o]) - int(prevRGB[o]));
        int dg = abs(int(curRGB[o + 1u]) - int(prevRGB[o + 1u]));
        int db = abs(int(curRGB[o + 2u]) - int(prevRGB[o + 2u]));
        if (uint(max(dr, max(dg, db))) >= thresholds.y) {
            atomic_fetch_add_explicit(&counts[1], 1u, memory_order_relaxed);
        }
    }
    """
}
