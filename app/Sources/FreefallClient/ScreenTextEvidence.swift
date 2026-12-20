import CryptoKit
import Foundation
import FreefallCore
import ImageIO
import Vision

/// Local recognition for an already authorized, masked screen capture.
/// A text observation never conveys input authority. It is ephemeral and must
/// pass the same lease check in EvidenceQueue at every dispatch boundary.
public struct ScreenTextEvidence: Codable, Sendable {
  public struct Span: Codable, Sendable {
    public let text: String
    public let confidence: Float
    /// Normalized top-left x, y, width and height in this exact source crop.
    public let box: [Double]
    var repeatedInCrop: Bool? = nil
  }
  public let source: UInt32
  public let epoch: UInt64
  public let issuance: UUID
  public let sequence: UInt32
  public let digest: String
  public let spans: [Span]
  public let revision: Int

  public func current(in leases: CaptureEpochs, frame: Data, sequence value: UInt32) -> Bool {
    guard let live = leases.issue(source), live.epoch == epoch, live.issuance == issuance,
      value == sequence
    else {
      return false
    }
    return digest == Self.hash(frame)
  }
  private static func hash(_ bytes: Data) -> String {
    SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
  }
  /// Run on the capture worker. Call only after granting an app/display,
  /// never on a camera buffer. There is no recording or network operation here.
  public static func recognize(
    jpeg bytes: Data, display: UInt32, sequence: UInt32,
    lease: ScreenLease, grants: CaptureEpochs, languages: [String] = ["zh-Hans", "en-US"]
  ) throws -> ScreenTextEvidence? {
    guard lease.source == display, grants.admits(lease), bytes.count <= 16_000_000,
      bytes.starts(with: [0xff, 0xd8]),
      let src = CGImageSourceCreateWithData(bytes as CFData, nil),
      let props = CGImageSourceCopyPropertiesAtIndex(src, 0, nil) as? [String: Any],
      let w = props[kCGImagePropertyPixelWidth as String] as? Int,
      let h = props[kCGImagePropertyPixelHeight as String] as? Int,
      (1...16000).contains(w), (1...16000).contains(h), w * h <= 16_000_000,
      let image = CGImageSourceCreateImageAtIndex(src, 0, nil)
    else { return nil }
    func lines(in region: CGRect) throws -> [Span] {
      let read = VNRecognizeTextRequest()
      read.recognitionLevel = .accurate
      read.usesLanguageCorrection = false
      read.minimumTextHeight = 0.005
      read.recognitionLanguages = languages
      read.regionOfInterest = region
      try VNImageRequestHandler(cgImage: image, orientation: .up).perform([read])
      return (read.results ?? []).prefix(256).compactMap { o -> Span? in
        guard let candidate = o.topCandidates(1).first else { return nil }
        return Span(
          text: candidate.string, confidence: candidate.confidence,
          box: normalizedBox(o.boundingBox, in: region))
      }
    }
    var spans = try lines(in: CGRect(x: 0, y: 0, width: 1, height: 1))
    // Repeated decoration can make Vision interpret an entire desktop
    // upside down. Retry one isolated line on the same masked pixels.
    // A medium-confidence label needs agreement from both reads.
    if let region = retryRegion(spans), let retry = try? lines(in: region) {
      spans += confirmed(retry, against: spans)
    }
    return ScreenTextEvidence(
      source: display, epoch: lease.epoch, issuance: lease.issuance, sequence: sequence,
      digest: hash(bytes), spans: spans,
      revision: VNRecognizeTextRequest.defaultRevision)
  }

  /// Vision returns a bottom-left box relative to the recognition region.
  /// Keep all reported spans in the same top-left, full-image space.
  static func normalizedBox(_ box: CGRect, in region: CGRect) -> [Double] {
    let x = Double(region.minX + region.width * box.minX)
    let y = 1.0 - Double(region.minY + region.height * box.maxY)
    return [x, y, Double(box.width * region.width), Double(box.height * region.height)]
  }

  static func confirmed(_ retry: [Span], against first: [Span]) -> [Span] {
    retry.compactMap { line in
      if line.confidence >= 0.65 { return line }
      guard line.confidence >= 0.5, line.text.count >= 3, line.box.count == 4,
        first.contains(where: { original in
          guard original.text == line.text, original.confidence >= 0.5, original.box.count == 4 else { return false }
          let r = original.box
          return CGRect(x: r[0], y: r[1], width: r[2], height: r[3]).contains(
            CGPoint(x: line.box[0] + line.box[2] / 2, y: line.box[1] + line.box[3] / 2))
      }) else { return nil }
      var checked = line
      checked.repeatedInCrop = true
      return checked
    }
  }

  static func retryRegion(_ spans: [Span]) -> CGRect? {
    guard !spans.contains(where: { $0.confidence >= 0.65 }) else { return nil }
    let rows = spans.compactMap { span -> CGRect? in
      let b = span.box
      guard b.count == 4, b.allSatisfy(\.isFinite), b[2] >= 0.04, b[3] >= 0.012 else { return nil }
      return CGRect(x: b[0], y: 1 - b[1] - b[3], width: b[2], height: b[3])
    }
    func score(_ index: Int) -> Double {
      let r = rows[index]
      var gap: CGFloat = min(0.2, r.minY, 1 - r.maxY)
      for j in rows.indices where j != index {
        let other = rows[j]
        let separation = max(r.minY - other.maxY, other.minY - r.maxY)
        gap = min(gap, max(0, separation))
      }
      return Double(r.height * (0.02 + gap))
    }
    guard let index = rows.indices.max(by: { score($0) < score($1) }) else { return nil }
    let best = rows[index]
    let region = best.insetBy(dx: -0.12, dy: -max(0.06, best.height))
      .intersection(CGRect(x: 0, y: 0, width: 1, height: 1))
    return region.isEmpty ? nil : region
  }
}
