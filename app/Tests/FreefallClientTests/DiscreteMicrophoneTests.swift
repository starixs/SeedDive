import AudioToolbox
import AVFoundation
import Testing
@testable import FreefallClient

/// Synthetic microphone data. No audio device, tap or permission prompt.
@Suite struct DiscreteMicrophoneTests {
    @Test(arguments: [3, 9])
    func discreteMicKeepsTheFirstInputChannel(_ channels: Int) throws {
        let tag = kAudioChannelLayoutTag_DiscreteInOrder | UInt32(channels)
        let layout = try #require(AVAudioChannelLayout(layoutTag: tag))
        let format = AVAudioFormat(standardFormatWithSampleRate: 48_000, channelLayout: layout)
        let input = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4_800))
        input.frameLength = input.frameCapacity
        let data = try #require(input.floatChannelData)
        for ch in 0..<channels {
            for i in 0..<Int(input.frameLength) {
                data[ch][i] = ch == 0 ? 0.25 * sin(2 * .pi * 440 * Float(i) / 48_000) : 0
            }
        }
        let converter = try #require(PCMConverter(from: format))
        let samples = converter.convert(input)
        #expect(samples.count >= 960)  // at least one 40 ms packet at 24 kHz
        #expect(AudioLevel.rms(samples) > 0.1)

        // The other channels do not contribute to a mono capture.
        for ch in 0..<channels {
            for i in 0..<Int(input.frameLength) { data[ch][i] = ch == 0 ? 0 : 0.25 }
        }
        let silent = try #require(PCMConverter(from: format)).convert(input)
        #expect(!silent.isEmpty && AudioLevel.rms(silent) < 0.001)
    }

    private func makeChannelDescriptionsLayout(channels: Int, label: AudioChannelLabel) -> AVAudioChannelLayout {
        let size = MemoryLayout<AudioChannelLayout>.size
            + max(0, channels - 1) * MemoryLayout<AudioChannelDescription>.size
        let raw = UnsafeMutableRawPointer.allocate(byteCount: size, alignment: MemoryLayout<AudioChannelLayout>.alignment)
        defer { raw.deallocate() }
        raw.initializeMemory(as: UInt8.self, repeating: 0, count: size)
        let ptr = raw.assumingMemoryBound(to: AudioChannelLayout.self)
        ptr.pointee.mChannelLayoutTag = kAudioChannelLayoutTag_UseChannelDescriptions
        ptr.pointee.mNumberChannelDescriptions = UInt32(channels)
        let descBase = UnsafeMutableRawPointer(ptr)
            .advanced(by: MemoryLayout<AudioChannelLayout>.offset(of: \AudioChannelLayout.mChannelDescriptions)!)
            .assumingMemoryBound(to: AudioChannelDescription.self)
        for i in 0..<channels {
            descBase[i].mChannelLabel = label
        }
        return AVAudioChannelLayout(layout: ptr)
    }

    @Test func nonStereoMultichannelLayoutsDoNotOutputSilence() throws {
        let layouts: [AVAudioChannelLayout] = [
            try #require(AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_Unknown | 2)),
            try #require(AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_Unknown | 4)),
            try #require(AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_Quadraphonic)),
            makeChannelDescriptionsLayout(channels: 4, label: kAudioChannelLabel_Unknown),
            makeChannelDescriptionsLayout(channels: 4, label: kAudioChannelLabel_Discrete_0),
        ]
        for layout in layouts {
            let format = AVAudioFormat(standardFormatWithSampleRate: 48_000, channelLayout: layout)
            let input = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4_800))
            input.frameLength = input.frameCapacity
            let data = try #require(input.floatChannelData)
            for ch in 0..<Int(format.channelCount) {
                for i in 0..<Int(input.frameLength) {
                    data[ch][i] = ch == 0 ? 0.25 * sin(2 * .pi * 440 * Float(i) / 48_000) : 0
                }
            }
            let samples = try #require(PCMConverter(from: format)).convert(input)
            #expect(samples.count >= 960)
            #expect(AudioLevel.rms(samples) > 0.1)
        }
    }

    @Test func standardStereoConvertsCleanly() throws {
        let formats: [AVAudioFormat] = [
            try #require(AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 2)),
            AVAudioFormat(standardFormatWithSampleRate: 48_000,
                          channelLayout: try #require(AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_Stereo))),
        ]
        for format in formats {
            let input = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4_800))
            input.frameLength = input.frameCapacity
            let data = try #require(input.floatChannelData)
            for ch in 0..<2 {
                for i in 0..<Int(input.frameLength) {
                    data[ch][i] = 0.25 * sin(2 * .pi * 440 * Float(i) / 48_000)
                }
            }
            let samples = try #require(PCMConverter(from: format)).convert(input)
            #expect(samples.count >= 960)
            #expect(AudioLevel.rms(samples) > 0.1)
        }
    }
}
