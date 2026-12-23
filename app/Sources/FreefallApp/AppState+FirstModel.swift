import Foundation
import FreefallClient
import FreefallCore
import SwiftUI

/// A fresh install starts on the benchmark's best model for the first
/// provider that works on this Mac (`ModelChoice.firstWorking`, picks from
/// model_picks.json): a saved key whose best model passed every safety check
/// (cheapest first), the ChatGPT plan, another saved key, a pulled Ollama
/// vision model, else the Demo model. An existing install keeps its model.
/// The app's default and the brain's are the same spec
/// (`ModelChoice.defaultSpec`). The disclosure always names the company of
/// the provider picked here before anything is sent: `connect()` waits for
/// consent to the current provider's recipients, and a pick that changes the
/// company asks again.
extension AppState {
    /// At launch, before the first connect: refine the pick made from saved
    /// keys with the slow checks (Codex sign-in, Ollama's list), then call
    /// `done` on the main queue. Does nothing to a provider the user chose,
    /// or to one no check could beat.
    func pickFirstModel(then done: @escaping () -> Void) {
        guard providerPickedForMe else { done(); return }
        let fromKeys = ModelChoice.firstWorking(keySaved: keyIsSaved, chatgpt: .unchecked, ollamaModels: [], edition: edition)
        applyFirstModel(fromKeys)
        guard ModelChoice.mayImprove(provider: provider, edition: edition) else { done(); return }
        let checkChatGPT = edition.supportsChatGPTPlan
        // A saved provider beats Ollama. On editions without ChatGPT there
        // is no remaining check that could improve that pick.
        if !checkChatGPT, !BrainLaunch.provider(named: provider, edition: edition).scripted {
            done()
            return
        }
        // Both callbacks run on the main queue. Only this launch's sign-in
        // check can make the Ollama answer unnecessary.
        var checkedCodex = !checkChatGPT
        var pulled: [String]?
        var finished = false
        let finish = { [weak self] in
            guard !finished, let self, checkedCodex else { return }
            let chatgpt: ChatGPTPlan.SignIn = checkChatGPT ? self.chatgptSignIn : .unchecked
            guard chatgpt.usable || pulled != nil else { return }
            finished = true
            if self.providerPickedForMe {  // the user may have chosen meanwhile
                self.applyFirstModel(ModelChoice.firstWorking(keySaved: self.keyIsSaved, chatgpt: chatgpt,
                                                              ollamaModels: pulled ?? [], edition: self.edition))
            }
            done()
        }
        if checkChatGPT {
            checkCodexSignIn {
                checkedCodex = true
                finish()
            }
        }
        guard !finished else { return }
        listOllamaModels { models in
            pulled = models
            finish()
        }
    }

    /// Settings left by an install from before the first-model pick (which
    /// saved the provider only when it changed). Only a fresh install with
    /// none of them gets the pick.
    static func existingInstall(_ d: UserDefaults) -> Bool {
        d.bool(forKey: "onboarded") || ["model", "disclosureRecipients", "disclosureAccepted"].contains { d.object(forKey: $0) != nil }
    }

    func applyFirstModel(_ pick: (provider: String, model: String)) {
        guard pick.provider != provider || pick.model != model else { return }
        pickingFirstModel = true
        provider = pick.provider
        model = pick.model
        pickingFirstModel = false
        applyBrainSettings()  // before the consent this only stops a brain; never sends
    }

    /// GET <base>/models on Ollama's OpenAI-compatible API, only when it runs
    /// on this Mac, with no proxy and a 1 s limit. Any failure is "none pulled".
    static func pulledOllamaModels(baseURL: String?, done: @escaping ([String]) -> Void) {
        let base = (baseURL ?? "http://127.0.0.1:11434/v1").trimmingCharacters(in: CharacterSet(charactersIn: "/ "))
        guard let url = URL(string: base + "/models"), let host = url.host,
              ["127.0.0.1", "localhost", "::1"].contains(host.lowercased()) else {
            DispatchQueue.main.async { done([]) }
            return
        }
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]
        config.timeoutIntervalForRequest = 1
        config.timeoutIntervalForResource = 1
        let session = URLSession(configuration: config)
        session.dataTask(with: url) { data, _, _ in
            let names = data.flatMap { ollamaModelNames($0) } ?? []
            session.finishTasksAndInvalidate()
            DispatchQueue.main.async { done(names) }
        }.resume()
    }

    /// `{"data": [{"id": "qwen3-vl:4b-instruct"}, ...]}` -> the ids.
    static func ollamaModelNames(_ data: Data) -> [String]? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let rows = obj["data"] as? [[String: Any]] else { return nil }
        return rows.compactMap { $0["id"] as? String }
    }
}

/// Compact link that opens measured planner benchmark numbers in a popover,
/// staying completely hidden when no benchmark data exists for the provider.
struct ModelPicksNote: View {
    let provider: String
    /// The model in use; a provider with no picks shows its measured result.
    var model: String?
    var picks: ModelPicks = .shared
    @Environment(\.onboardingStatic) private var preview
    @ViewState private var showBenchmarks = false

    var lines: [String] {
        let p = BrainLaunch.provider(named: provider)
        guard !p.scripted, picks.providers[p.vendor] != nil else { return [] }
        let displayName = p.name == "Local" ? tr("本地模型", "Local") : p.name
        return picks.lines(vendor: p.vendor, providerName: displayName, model: model ?? p.defaultModel, chinese: SeedLanguage.chinese)
    }

    var body: some View {
        if !lines.isEmpty {
            Button {
                guard !preview else { return }
                showBenchmarks.toggle()
            } label: {
                Label(tr("查看模型评测…", "Model benchmarks…"), systemImage: "chart.bar")
            }
            .buttonStyle(SeedActionLink())
            .popover(isPresented: $showBenchmarks, arrowEdge: .bottom) {
                VStack(alignment: .leading, spacing: 8) {
                    Label(tr("模型评测", "Model benchmarks"), systemImage: "chart.bar")
                        .font(T.headline)
                        .foregroundStyle(P.ink)
                    ForEach(Array(lines.enumerated()), id: \.offset) { _, line in
                        Text(line)
                            .font(T.callout)
                            .foregroundStyle(P.ink2)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .padding(14)
                .frame(width: 360, alignment: .leading)
                .background(P.surface)
            }
        }
    }
}
