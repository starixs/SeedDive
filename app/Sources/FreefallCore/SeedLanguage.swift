import Foundation

/// Interface language is separate from the speech recognizer and the model's
/// reply. Never translate user input, target names, snippets, or replay text.
public enum SeedLanguage {
    public enum Choice: String, CaseIterable, Identifiable {
        case system, chinese = "zh-Hans", english = "en"
        public var id: String { rawValue }
        public var title: String {
            switch self {
            case .system: return tr("跟随系统", "System")
            case .chinese: return "简体中文"
            case .english: return "English"
            }
        }
    }
    public static let preferenceKey = "starDiveInterfaceLanguage"
    public static func preference(in defaults: UserDefaults) -> Choice {
        defaults.string(forKey: preferenceKey).flatMap(Choice.init(rawValue:)) ?? .system
    }
    public static func set(_ language: Choice, in defaults: UserDefaults) {
        if language == .system { defaults.removeObject(forKey: preferenceKey) }
        else { defaults.set(language.rawValue, forKey: preferenceKey) }
    }
    public static func resolve(_ stored: Choice, override: String?, system: String) -> Choice {
        if let value = override?.lowercased() {
            if value == "zh" || value.hasPrefix("zh-") { return .chinese }
            if value == "en" || value.hasPrefix("en-") { return .english }
        }
        if stored != .system { return stored }
        return system.lowercased().hasPrefix("zh") ? .chinese : .english
    }
    /// Resolve once so a running task or an approval cannot change language
    /// halfway through. The menu explains that a new choice takes effect at launch.
    public static let current = resolve(preference(in: .standard),
                                        override: ProcessInfo.processInfo.environment["STARDIVE_LANGUAGE"]
                                            ?? ProcessInfo.processInfo.environment["SEEDDIVE_LANGUAGE"],
                                        system: Locale.preferredLanguages.first ?? "zh-Hans")
    public static var chinese: Bool { current == .chinese }
}

public func tr(_ zh: String, _ en: String) -> String {
    SeedLanguage.chinese ? zh : en
}

extension LocalSpeechModel {
    public var displayNote: String {
        guard SeedLanguage.chinese else { return note }
        switch id {
        case "parakeet:v3": return "适合 25 种欧洲语言（不支持中文）。"
        case "canary:180m-flash": return "仅支持英、法、德、西语（不支持中文）。"
        case "whisper:small": return "包体较小，支持中文等 99 种语言。"
        case "whisper:turbo": return "支持中文等 99 种语言，最多使用 4 GB 内存。"
        default: return note
        }
    }
}
