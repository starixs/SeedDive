import FreefallClient
import FreefallCore
import Foundation

/// Feedback belongs to the current turn. An open microphone is independent
/// of execution and stays visible while the command or approval owns the mark.
enum TurnProgress: Equatable {
    case idle, thinking, working, waiting, question, failedStep, done
}

extension AppState {
    var automaticIslandVoice: Bool {
        guard !voiceKeptLocal, !voiceStaysLocal, provider != "Demo" else { return false }
        if usesSkydive { return hostedSkydive || realtimeOnWake == LiveProviders.qwenDirect }
        return usesSeedModel ? usesDoubaoLive : realtimeOnWake == selectedLiveProvider
    }

    /// Unified Agent Island pill (official edition, Qwen Live / Multi-step, and
    /// continuous voice). Legacy `.ready` / `.invitation` / standalone typing
    /// windows are retired in this mode.
    var usesUnifiedIsland: Bool {
        edition == .official || automaticIslandVoice || (usesSkydive && !voiceKeptLocal && !voiceStaysLocal)
    }

    func progress(_ next: TurnProgress) {
        guard next != turnProgress || next == .failedStep else { return }
        progressTimer?.cancel()
        progressTimer = nil
        turnProgress = next
        guard next == .failedStep || next == .done else { return }
        let timer = DispatchWorkItem { [weak self] in
            guard let self, turnProgress == next else { return }
            progress(next == .failedStep && current != nil ? .thinking : .idle)
        }
        progressTimer = timer
        DispatchQueue.main.asyncAfter(deadline: .now() + (next == .done ? 0.96 : 1.15), execute: timer)
    }
}

extension IslandSession {
    var signal: IslandSignal {
        switch phase {
        case .hidden, .invitation, .ready: return .idle
        case .approval: return .waiting
        case .problem: return .error
        case .typing: return (state.live || state.usesUnifiedIsland) ? microphoneSignal : .idle
        default: break
        }
        if state.waitingForDecision { return .waiting }
        if state.listening { return microphoneSignal }
        switch state.turnProgress {
        case .question, .waiting: return .waiting
        case .failedStep: return .error
        case .done: return .done
        case .working: return .working
        case .thinking: return .thinking
        case .idle: break
        }
        switch phase {
        case .listening: return microphoneSignal
        case .processing: return state.pendingText.isEmpty ? .thinking : .waiting
        case .working: return state.label == .thinking ? .thinking : .working
        case .reply: return state.live ? microphoneSignal : .idle
        case .finished: return completionSignal
        default: return .idle
        }
    }

    private var microphoneSignal: IslandSignal {
        if !state.live && !state.listening && !state.awaitingLiveStart && state.usesUnifiedIsland { return .idle }
        if state.menuBarMicWarning != nil { return .error }
        if state.awaitingLiveStart || (state.live && !state.liveReady) { return .waking }
        return state.micBars == nil ? .waiting : .listening
    }
}

extension TaskRecord {
    var historySignal: IslandSignal {
        switch state {
        case "queued": return .waiting
        case "done": return needsInput == true ? .waiting : .done
        case "active": return .working
        default: return .idle
        }
    }
}
