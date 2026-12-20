import CryptoKit
import Foundation
import FreefallCore
import Testing

@testable import FreefallClient

@Suite struct ScreenTextLeaseTests {
  @Test func cannotReuseRecognizedTextFromAnotherLifetimeOfSameDisplay() throws {
    let panel = ScreenEndpoint(
      id: 4, rect: CGRect(x: 100, y: 100, width: 1920, height: 1080), scale: 1)
    let top = DisplayTopology([panel], main: 4)!
    var a = CaptureEpochs()
    var b = CaptureEpochs()
    a.update(top, grants: [4: "view"])
    b.update(top, grants: [4: "view"])
    let source = a.issue(4)!
    let sample = Data([9, 3, 4])
    let digest = SHA256.hash(data: sample).map { String(format: "%02x", $0) }.joined()
    let old = ScreenTextEvidence(
      source: 4, epoch: source.epoch, issuance: source.issuance,
      sequence: 9, digest: digest, spans: [], revision: 1)
    let data = try JSONEncoder().encode(old)
    let r = try JSONDecoder().decode(ScreenTextEvidence.self, from: data)
    #expect(r.current(in: a, frame: sample, sequence: 9))
    #expect(!r.current(in: a, frame: sample, sequence: 10))
    #expect(!r.current(in: a, frame: Data([4]), sequence: 9))
    #expect(!r.current(in: b, frame: sample, sequence: 9))
    a.update(top, grants: [4: "new"])
    #expect(!r.current(in: a, frame: sample, sequence: 9))
  }
}
