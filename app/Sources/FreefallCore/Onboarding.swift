import Foundation

/// The last three identifiers remain readable for saved progress and offline
/// fixtures. The sharing page now presents both gates together.
public enum OnboardingStep: Int, CaseIterable, Sendable, Comparable {
    case agent, share, permissions, voice, practice

    public static func < (a: Self, b: Self) -> Bool { a.rawValue < b.rawValue }

    /// The short name of the page.
    public var name: String {
        switch self {
        case .agent: return "Agent"
        case .share: return "What is sent"
        case .permissions: return "Permissions"
        case .voice: return "Voice"
        case .practice: return "Practice"
        }
    }

    public var tab: OnboardingTab? { self == .agent ? .agent : .permissions }

    /// Saved between launches (`OnboardingFlow.resume`). Stable words, not raw values.
    public var key: String {
        switch self {
        case .agent: return "agent"
        case .share: return "share"
        case .permissions: return "permissions"
        case .voice: return "voice"
        case .practice: return "practice"
        }
    }

    public init?(key: String) {
        guard let s = Self.allCases.first(where: { $0.key == key }) else { return nil }
        self = s
    }

    /// Skip never moves past a gate.
    public var isGate: Bool { self == .share || self == .permissions }
}

public enum OnboardingTab: Int, CaseIterable, Sendable {
    case agent, permissions

    @available(*, deprecated, renamed: "permissions")
    public static var voice: Self { .permissions }

    public var name: String { self == .agent ? "Model & connection" : "Permissions & sharing" }

    public var number: Int { rawValue + 1 }
}

public struct OnboardingFlow: Equatable, Sendable {
    /// What the app knows right now. Read fresh on every move.
    public struct Facts: Equatable, Sendable {
        /// The accepted consent covers everyone who would receive data now
        /// (`AppState.disclosureAccepted`).
        public var consentCovered: Bool
        /// Accessibility, Screen Recording and Microphone are all allowed now.
        public var permissionsGranted: Bool
        public init(consentCovered: Bool, permissionsGranted: Bool = false) {
            self.consentCovered = consentCovered
            self.permissionsGranted = permissionsGranted
        }
    }

    public private(set) var step: OnboardingStep
    /// Pages shown at least once (or passed over because they were already done).
    public private(set) var seen: Set<OnboardingStep>
    public private(set) var finished = false

    public init(step: OnboardingStep = .agent) {
        self.step = step
        seen = step == .share ? [.share, .permissions] : [step]
    }

    public static let tabCount = OnboardingTab.allCases.count

    public var position: String {
        "Step \(step == .agent ? 1 : 2) of \(Self.tabCount)"
    }

    public var canGoBack: Bool { step != .agent && !finished }
    public var canSkip: Bool { step == .agent && !finished }

    public func canContinue(_ f: Facts) -> Bool {
        !finished && (step == .agent || canFinish(f))
    }

    /// Legacy offline demo only. Never use an existing or remote brain.
    public static func firstLookAllowed(autoStartBrain: Bool, brainURL: String, sessionOpen: Bool) -> Bool {
        autoStartBrain && BrainLaunch.localEndpoint(brainURL) != nil && !sessionOpen
    }

    /// The model the first look's brain runs: scripted, no key, no network.
    public static let firstLookProvider = "Demo"

    /// Setup itself never sends a frame. Consent must still cover the current model.
    public func maySend(_ f: Facts) -> Bool {
        finished && canFinish(f)
    }

    public func canFinish(_ f: Facts) -> Bool {
        step == .share && f.consentCovered && seen.contains(.share) && seen.contains(.permissions)
    }

    public func canEnter(_ s: OnboardingStep, _ f: Facts) -> Bool {
        s <= .share || (f.consentCovered && seen.contains(.share))
    }

    @discardableResult
    public mutating func next(_ f: Facts) -> Bool {
        guard canContinue(f) else { return false }
        if step == .agent {
            step = .share
            seen.formUnion([.share, .permissions])
        } else {
            finished = true
        }
        return true
    }

    @discardableResult
    public mutating func back() -> Bool {
        guard canGoBack else { return false }
        step = .agent
        seen.insert(.agent)
        return true
    }

    public func skipTarget(_ f: Facts) -> OnboardingStep? { canSkip ? .share : nil }

    @discardableResult
    public mutating func skip(_ f: Facts) -> Bool {
        canSkip && next(f)
    }

    public static func walked(to step: OnboardingStep) -> OnboardingFlow {
        resume(saved: step.key, Facts(consentCovered: true))
    }

    /// A restart (including macOS permission changes) never implies agreement.
    public static func resume(saved: String?, _ f: Facts) -> OnboardingFlow {
        var flow = OnboardingFlow()
        if let target = saved.flatMap(OnboardingStep.init(key:)), target != .agent {
            flow.next(f)
        }
        return flow
    }
}

/// The permissions page: allowed ones fold into one line, the first missing
/// one is open with its button, the rest wait below it.
public enum PermissionFocus: Equatable, Sendable {
    case done, current, waiting

    /// One row per permission, in page order (Accessibility, Screen Recording, Microphone).
    public static func rows(_ granted: [Bool]) -> [PermissionFocus] {
        let first = granted.firstIndex(of: false)
        return granted.indices.map { i in granted[i] ? .done : (i == first ? .current : .waiting) }
    }
}
