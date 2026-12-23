import Foundation
import FreefallCore

extension ModelSelectorControl {
    // Keep discovery authoritative. Preview presets are suggestions, never verified rows.
    static func plannerOptions(provider: String, discovered: [DiscoveredModel], current: String,
                               edition: AppEdition, picks: ModelPicks = .shared) -> [ModelPickerOption] {
        var rows = ModelCatalog.options(for: provider, discovered: discovered, currentModel: current,
                                        picks: picks, edition: edition)
        guard edition == .openSource, discovered.isEmpty else { return rows }
        let spec = BrainLaunch.provider(named: provider, edition: edition)
        let extras: [String]
        switch spec.vendor {
        case "ark": extras = ["doubao-seed-2-2-turbo-261215"]
        case "bailian": extras = ["qwen3.8-flash", "qwen3.7-plus"]
        case "gemini": extras = ["gemini-4-hydrogen"]
        case "openrouter": extras = ["google/gemini-3.8-flash"]
        default: extras = []
        }
        let measured = picks.models.filter { $0.provider == spec.vendor && $0.safe }.map(\.model)
        let saved = current.trimmingCharacters(in: .whitespacesAndNewlines)
        func eligible(_ id: String) -> Bool {
            let name = id.lowercased()
            return !name.isEmpty && !picks.unsafe(id)
                && !["realtime", "-live", "-asr", "-tts"].contains(where: name.contains)
        }
        rows.removeAll { $0.id != saved && $0.id != spec.defaultModel && !eligible($0.id) }
        var seen = Set(rows.map(\.id))
        for id in measured + extras where eligible(id) && seen.insert(id).inserted {
            rows.append(ModelPickerOption(id: id, title: id))
        }
        return rows
    }
}
