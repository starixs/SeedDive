import AppKit
import CoreImage
import CoreImage.CIFilterBuiltins
import FreefallClient
import FreefallCore
import SwiftUI

/// Loads and caches the official WeChat feedback group QR code:
/// 1. Shows the newer of the local cached remote QR and bundled fallback (`Resources/StarDive/wechat-feedback-qr.png`) immediately.
/// 2. When opened in live runtime, silently checks the validated Raixis backend URL so ops can
///    rotate the 7-day WeChat group QR from Raixis Admin without shipping a new app.
/// 3. Never overwrites cache with invalid/HTML payloads and cancels in-flight fetches on disappear.
@MainActor
final class FeedbackWeChatQRStore: ObservableObject {
    enum LoadState: Equatable {
        case idle
        case loading
        case ready
        case unavailable
    }

    typealias RemoteFetcher = @Sendable (URL) async -> Data?

    @Published private(set) var image: NSImage?
    @Published private(set) var loadState: LoadState = .idle

    private let bundledURLs: [URL]
    private let cacheURL: URL?
    private let remoteURL: URL?
    private let fetchRemote: RemoteFetcher
    private var refreshTask: Task<Void, Never>?

    init(
        bundledURLs: [URL] = UserFeedback.WeChatGroup.bundledCandidates(
            resources: Bundle.main.resourceURL,
            bundlePath: Bundle.main.bundlePath
        ),
        cacheURL: URL? = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first
            .map(UserFeedback.WeChatGroup.cacheFileURL(cachesDirectory:)),
        remoteURL: URL? = UserFeedback.WeChatGroup.resolvedRemoteURL(),
        fetchRemote: @escaping RemoteFetcher = { await FeedbackWeChatQRStore.defaultRemoteFetch($0) }
    ) {
        self.bundledURLs = bundledURLs
        self.cacheURL = cacheURL
        self.remoteURL = remoteURL
        self.fetchRemote = fetchRemote
    }

    func loadLocalIfNeeded() {
        guard image == nil else { return }
        let cached = cacheURL.flatMap { url -> (NSImage, Date)? in
            guard let img = Self.readValidImage(at: url) else { return nil }
            let mtime = (try? FileManager.default.attributesOfItem(atPath: url.path)[.modificationDate] as? Date) ?? .distantPast
            return (img, mtime)
        }
        let bundled = bundledURLs.lazy.compactMap { url -> (NSImage, Date)? in
            guard let img = Self.readValidImage(at: url) else { return nil }
            let mtime = (try? FileManager.default.attributesOfItem(atPath: url.path)[.modificationDate] as? Date) ?? .distantPast
            return (img, mtime)
        }.first

        switch (cached, bundled) {
        case let (.some(c), .some(b)):
            image = (c.1 >= b.1) ? c.0 : b.0
            loadState = .ready
        case let (.some(c), .none):
            image = c.0
            loadState = .ready
        case let (.none, .some(b)):
            image = b.0
            loadState = .ready
        case (.none, .none):
            break
        }
    }

    func refresh(allowRemote: Bool) {
        refreshTask?.cancel()
        refreshTask = Task { [weak self] in
            guard let self else { return }
            await self.refreshNow(allowRemote: allowRemote)
        }
    }

    /// Deterministic async entry point used by `refresh(allowRemote:)` and offline unit tests.
    func refreshNow(allowRemote: Bool) async {
        loadLocalIfNeeded()
        guard allowRemote, let remoteURL else {
            if image == nil {
                loadState = .unavailable
            }
            return
        }
        if image == nil {
            loadState = .loading
        }
        let data = await fetchRemote(remoteURL)
        guard !Task.isCancelled else { return }
        applyRemoteResult(data)
    }

    func cancel() {
        refreshTask?.cancel()
        refreshTask = nil
    }

    private func applyRemoteResult(_ data: Data?) {
        refreshTask = nil
        if let data,
           UserFeedback.WeChatGroup.isValidImageData(data),
           let decoded = NSImage(data: data),
           decoded.size.width > 0, decoded.size.height > 0 {
            if let cacheURL {
                let dir = cacheURL.deletingLastPathComponent()
                try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
                try? data.write(to: cacheURL, options: .atomic)
            }
            image = decoded
            loadState = .ready
        } else if image != nil {
            loadState = .ready
        } else {
            loadState = .unavailable
        }
    }

    private static func readValidImage(at url: URL) -> NSImage? {
        guard let data = try? Data(contentsOf: url),
              UserFeedback.WeChatGroup.isValidImageData(data),
              let img = NSImage(data: data),
              img.size.width > 0, img.size.height > 0
        else { return nil }
        return img
    }

    nonisolated static func defaultRemoteFetch(_ url: URL) async -> Data? {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 8
        config.timeoutIntervalForResource = 12
        config.waitsForConnectivity = false
        let session = URLSession(configuration: config)
        defer { session.finishTasksAndInvalidate() }

        var request = URLRequest(url: url)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.setValue("image/png,image/jpeg,image/webp;q=0.9", forHTTPHeaderField: "Accept")
        do {
            let (data, response) = try await session.data(for: request)
            guard let http = response as? HTTPURLResponse,
                  http.statusCode == 200,
                  UserFeedback.WeChatGroup.isValidImageData(data)
            else { return nil }
            return data
        } catch {
            return nil
        }
    }
}

/// Generates a crisp offline sample QR code solely for static UI previews and screenshot harnesses
/// when a formal bundled WeCom QR asset is not yet present on disk.
enum WeChatPreviewQR {
    private static let context = CIContext()

    static func makeImage(payload: String = UserFeedback.WeChatGroup.previewSamplePayload) -> NSImage? {
        let filter = CIFilter.qrCodeGenerator()
        filter.message = Data(payload.utf8)
        filter.correctionLevel = "M"
        guard let output = filter.outputImage else { return nil }
        let scaled = output.transformed(by: CGAffineTransform(scaleX: 10, y: 10))
        guard let cgImage = context.createCGImage(scaled, from: scaled.extent) else { return nil }
        return NSImage(cgImage: cgImage, size: NSSize(width: scaled.extent.width, height: scaled.extent.height))
    }
}

/// Crisp vector WeChat double-bubble icon (`#07C160`). Eyes and the overlap cut-out use
/// `.destinationOut` so the icon sits cleanly on both light/dark bars and tinted hover pills.
struct WeChatBrandIcon: View {
    var size: CGFloat = 16
    private static let wechatGreen = Color(nsColor: NSColor(srgbRed: 7 / 255, green: 193 / 255, blue: 96 / 255, alpha: 1))

    var body: some View {
        Canvas { ctx, sz in
            let w = sz.width
            let h = sz.height
            let k = min(w, h) / 24.0
            let ox = (w - 24 * k) / 2
            let oy = (h - 24 * k) / 2
            func r(_ x: CGFloat, _ y: CGFloat, _ rw: CGFloat, _ rh: CGFloat) -> CGRect {
                CGRect(x: ox + x * k, y: oy + y * k, width: rw * k, height: rh * k)
            }
            func pt(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
                CGPoint(x: ox + x * k, y: oy + y * k)
            }

            // Back-left speech bubble + tail
            var back = Path()
            back.addEllipse(in: r(1.0, 2.4, 14.6, 12.2))
            back.move(to: pt(4.0, 13.0))
            back.addLine(to: pt(2.6, 16.4))
            back.addLine(to: pt(6.8, 14.2))
            back.closeSubpath()
            ctx.fill(back, with: .color(Self.wechatGreen))

            // Transparent separation halo behind the front-right bubble
            var cut = Path()
            cut.addEllipse(in: r(8.8, 8.2, 14.2, 11.8))
            ctx.blendMode = .destinationOut
            ctx.fill(cut, with: .color(.black))

            // Front-right speech bubble + tail
            ctx.blendMode = .normal
            var front = Path()
            front.addEllipse(in: r(9.8, 9.2, 12.6, 10.2))
            front.move(to: pt(19.6, 17.8))
            front.addLine(to: pt(21.4, 21.0))
            front.addLine(to: pt(17.4, 19.0))
            front.closeSubpath()
            ctx.fill(front, with: .color(Self.wechatGreen))

            // Transparent eyes in both bubbles
            ctx.blendMode = .destinationOut
            ctx.fill(Path(ellipseIn: r(5.0, 6.7, 1.9, 1.9)), with: .color(.black))
            ctx.fill(Path(ellipseIn: r(10.0, 6.7, 1.9, 1.9)), with: .color(.black))
            ctx.fill(Path(ellipseIn: r(13.3, 12.7, 1.7, 1.7)), with: .color(.black))
            ctx.fill(Path(ellipseIn: r(17.5, 12.7, 1.7, 1.7)), with: .color(.black))
        }
        .compositingGroup()
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }
}

/// Rounded popover card with an integrated downward caret so border and shadow wrap seamlessly.
struct FeedbackPopoverBubbleShape: Shape {
    var cornerRadius: CGFloat = 12
    var arrowWidth: CGFloat = 14
    var arrowHeight: CGFloat = 7
    var arrowCenterX: CGFloat = 72

    func path(in rect: CGRect) -> Path {
        let r = min(cornerRadius, rect.width / 2, (rect.height - arrowHeight) / 2)
        let bodyBottom = rect.maxY - arrowHeight
        let clampedX = min(max(arrowCenterX, rect.minX + r + arrowWidth / 2 + 2),
                           rect.maxX - r - arrowWidth / 2 - 2)
        let arrowRight = clampedX + arrowWidth / 2
        let arrowLeft = clampedX - arrowWidth / 2

        var p = Path()
        p.move(to: CGPoint(x: rect.minX + r, y: rect.minY))
        p.addLine(to: CGPoint(x: rect.maxX - r, y: rect.minY))
        p.addArc(center: CGPoint(x: rect.maxX - r, y: rect.minY + r),
                 radius: r, startAngle: .degrees(-90), endAngle: .degrees(0), clockwise: false)
        p.addLine(to: CGPoint(x: rect.maxX, y: bodyBottom - r))
        p.addArc(center: CGPoint(x: rect.maxX - r, y: bodyBottom - r),
                 radius: r, startAngle: .degrees(0), endAngle: .degrees(90), clockwise: false)
        p.addLine(to: CGPoint(x: arrowRight, y: bodyBottom))
        p.addLine(to: CGPoint(x: clampedX, y: rect.maxY))
        p.addLine(to: CGPoint(x: arrowLeft, y: bodyBottom))
        p.addLine(to: CGPoint(x: rect.minX + r, y: bodyBottom))
        p.addArc(center: CGPoint(x: rect.minX + r, y: bodyBottom - r),
                 radius: r, startAngle: .degrees(90), endAngle: .degrees(180), clockwise: false)
        p.addLine(to: CGPoint(x: rect.minX, y: rect.minY + r))
        p.addArc(center: CGPoint(x: rect.minX + r, y: rect.minY + r),
                 radius: r, startAngle: .degrees(180), endAngle: .degrees(270), clockwise: false)
        p.closeSubpath()
        return p
    }
}

/// Upward-opening WeChat feedback group QR card.
/// Keeps a forced pure-white quiet zone (`#FFFFFF`) in both light and dark modes,
/// and omits any hardcoded expiry label because ops rotates the live QR from Raixis Admin.
struct WeChatFeedbackPopoverCard: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var store: FeedbackWeChatQRStore
    var preview: Bool = false
    var arrowCenterX: CGFloat = 72
    var onRetry: () -> Void = {}

    private let qrInnerSize: CGFloat = 152
    private let quietPadding: CGFloat = 14

    private var displayedImage: NSImage? {
        if let real = store.image { return real }
        if preview { return WeChatPreviewQR.makeImage() }
        return nil
    }

    var body: some View {
        let bubble = FeedbackPopoverBubbleShape(cornerRadius: 12, arrowWidth: 14, arrowHeight: 7, arrowCenterX: arrowCenterX)
        VStack(spacing: 10) {
            Text(tr("StarDive 反馈群", "StarDive Feedback Group"))
                .font(.system(size: 13.5, weight: .semibold))
                .foregroundStyle(P.ink)
                .accessibilityAddTraits(.isHeader)

            qrSurface

            Text(tr("使用微信扫码入群", "Scan with WeChat to join"))
                .font(T.caption)
                .foregroundStyle(P.ink2)
        }
        .padding(.horizontal, 16)
        .padding(.top, 14)
        .padding(.bottom, 14 + 7) // Extra 7 pt reserves space for the bottom caret
        .frame(width: 214)
        .background {
            bubble
                .fill(P.elevated)
                .shadow(color: P.shadowFloat, radius: 14, y: 6)
        }
        .overlay(bubble.stroke(P.hairlineStrong, lineWidth: 0.75))
        .accessibilityElement(children: .contain)
        .accessibilityLabel(tr("StarDive 微信反馈群二维码", "StarDive WeChat feedback group QR code"))
    }

    private var qrSurface: some View {
        let boxSize = qrInnerSize + quietPadding * 2
        return ZStack {
            if let img = displayedImage {
                // Forced pure-white quiet zone so WeChat scans reliably in dark mode as well.
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(Color.white)
                    .overlay(
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .stroke(colorScheme == .dark ? Color.clear : P.hairline, lineWidth: 0.75)
                    )
                Image(nsImage: img)
                    .interpolation(.high)
                    .resizable()
                    .scaledToFit()
                    .frame(width: qrInnerSize, height: qrInnerSize)
                    .accessibilityLabel(tr("StarDive 反馈群微信二维码", "StarDive feedback group WeChat QR code"))
            } else if store.loadState == .loading {
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(Color.white)
                    .overlay(
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .stroke(Color.black.opacity(0.06), lineWidth: 0.75)
                    )
                VStack(spacing: 8) {
                    if !preview { ProgressView().controlSize(.small) }
                    Text(tr("正在加载群码…", "Loading QR code…"))
                        .font(T.caption)
                        .foregroundStyle(Color(nsColor: NSColor(srgbRed: 0.38, green: 0.42, blue: 0.48, alpha: 1)))
                }
            } else {
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(P.surfaceSunken)
                    .overlay(
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .stroke(P.hairlineStrong, style: StrokeStyle(lineWidth: 0.8, dash: [4, 3]))
                    )
                VStack(spacing: 8) {
                    Image(systemName: "qrcode")
                        .font(.system(size: 26, weight: .regular))
                        .foregroundStyle(P.ink3)
                    Text(tr("暂未获取到群二维码", "QR code unavailable"))
                        .font(T.caption)
                        .foregroundStyle(P.ink2)
                    Button(tr("重试", "Retry"), action: onRetry)
                        .buttonStyle(SeedSecondaryButton())
                        .controlSize(.small)
                }
                .padding(12)
            }
        }
        .frame(width: boxSize, height: boxSize)
    }
}
