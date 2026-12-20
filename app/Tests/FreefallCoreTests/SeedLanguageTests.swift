import Foundation
import Testing
@testable import FreefallCore

@Test func interfaceLanguageFollowsTheSystemUntilTheUserChooses() {
    #expect(SeedLanguage.resolve(.system, override: nil, system: "zh-Hans-CN") == .chinese)
    #expect(SeedLanguage.resolve(.system, override: nil, system: "en-GB") == .english)
    #expect(SeedLanguage.resolve(.english, override: "zh", system: "en-US") == .chinese)
    #expect(SeedLanguage.resolve(.chinese, override: "invalid", system: "en-US") == .chinese)
    #expect(SeedLanguage.resolve(.system, override: "en", system: "zh-Hans") == .english)
}

@Test func displayLanguageIsIndependentOfVoiceAndCredentials() throws {
    let key = "com.starixs.StarDive.language-test." + UUID().uuidString
    let suite = try #require(UserDefaults(suiteName: key))
    defer { suite.removePersistentDomain(forName: key) }
    suite.set("zh", forKey: "voiceLanguage")
    suite.set("Doubao", forKey: "provider")
    #expect(SeedLanguage.preference(in: suite) == .system)
    for language in [SeedLanguage.Choice.english, .chinese, .system] {
        SeedLanguage.set(language, in: suite)
        #expect(SeedLanguage.preference(in: suite) == language)
        #expect(suite.string(forKey: "voiceLanguage") == "zh")
        #expect(suite.string(forKey: "provider") == "Doubao")
    }
    #expect(suite.string(forKey: SeedLanguage.preferenceKey) == nil)
}

@Test func localSpeechModelChineseMismatchDetectsEuropeanModels() {
    #expect(LocalSpeechModel.named("parakeet:v3")?.supportsChinese == false)
    #expect(LocalSpeechModel.named("canary:180m-flash")?.supportsChinese == false)
    #expect(LocalSpeechModel.named("whisper:small")?.supportsChinese == true)
    #expect(LocalSpeechModel.named("whisper:turbo")?.supportsChinese == true)
    #expect(LocalSpeechModel.chineseMismatch(modelID: "parakeet:v3", voiceLanguage: "", chineseUI: true)?.id == "parakeet:v3")
    #expect(LocalSpeechModel.chineseMismatch(modelID: "canary:180m-flash", voiceLanguage: "zh", chineseUI: false)?.id == "canary:180m-flash")
    #expect(LocalSpeechModel.chineseMismatch(modelID: "parakeet:v3", voiceLanguage: "en", chineseUI: true) == nil)
    #expect(LocalSpeechModel.chineseMismatch(modelID: "whisper:small", voiceLanguage: "zh", chineseUI: true) == nil)
}
