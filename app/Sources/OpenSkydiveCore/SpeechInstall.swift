import Foundation

/// On-device speech models offered by the brain. Sizes are approximate download sizes.
public struct LocalSpeechModel: Equatable, Sendable, Identifiable {
    public let id: String
    public let name: String
    public let size: String
    public let note: String

    public static let defaultID = "parakeet:v3"
    public static let all: [LocalSpeechModel] = [
        .init(id: "parakeet:v3", name: "Parakeet v3", size: "670 MB",
              note: "Recommended. Accurate and quick, 25 European languages."),
        .init(id: "canary:180m-flash", name: "Canary 180M Flash", size: "580 MB",
              note: "English, French, German or Spanish. Uses your Mac language by default."),
        .init(id: "whisper:small", name: "Whisper Small", size: "250 MB",
              note: "Smallest, 99 languages. Weaker on single words."),
        .init(id: "whisper:turbo", name: "Whisper Turbo", size: "1.1 GB",
              note: "Accurate, 99 languages. Uses more memory and can be slow on older Macs."),
    ]

    public var isDefault: Bool { id == Self.defaultID }
    public static func named(_ id: String?) -> LocalSpeechModel? { all.first { $0.id == id } }

    /// `speech-model status` output: `<spec> ready|missing`.
    public static func status(line: String) -> (id: String, state: SpeechModelState)? {
        let parts = line.split(separator: " ").map(String.init)
        guard parts.count == 2, named(parts[0]) != nil, let state = SpeechModelState(line: parts[1]) else { return nil }
        return (parts[0], state)
    }
}

public enum SpeechModelState: Equatable, Sendable {
    case checking, unavailable, missing, ready
    case downloading(Double)
    case failed(String)

    public init?(line: String) {
        let parts = line.split(separator: " ", maxSplits: 1).map(String.init)
        switch parts.first {
        case "unavailable": self = .unavailable
        case "needs-runtime": self = .failed("On-device speech support is missing from this brain.")
        case "missing": self = .missing
        case "ready": self = .ready
        case "progress":
            guard parts.count == 2, let p = Double(parts[1]) else { return nil }
            self = .downloading(min(1, max(0, p)))
        case "error": self = .failed(parts.count == 2 ? parts[1] : "The speech model could not be installed.")
        default: return nil
        }
    }
}

/// State machine for model downloads launched by the Mac app.
public struct SpeechInstall: Equatable, Sendable {
    public private(set) var states: [String: SpeechModelState] = [:]
    public private(set) var working: String?

    public init() {}
    public func state(_ id: String) -> SpeechModelState { states[id] ?? .checking }
    public var installed: [String] { LocalSpeechModel.all.map(\.id).filter { states[$0] == .ready } }

    public mutating func status(line: String) {
        guard let status = LocalSpeechModel.status(line: line), status.id != working else { return }
        states[status.id] = status.state
    }

    public mutating func unavailable() {
        for model in LocalSpeechModel.all where model.id != working { states[model.id] = .unavailable }
    }

    @discardableResult
    public mutating func begin(_ id: String) -> Bool {
        guard working == nil, LocalSpeechModel.named(id) != nil, states[id] != .ready else { return false }
        working = id
        states[id] = .downloading(0)
        return true
    }

    public mutating func install(line: String) {
        guard let id = working, let next = SpeechModelState(line: line) else { return }
        if case .downloading(let p) = next, case .downloading(let before)? = states[id], p < before { return }
        states[id] = next
    }

    @discardableResult
    public mutating func ended() -> String? {
        guard let id = working else { return nil }
        working = nil
        switch states[id] {
        case .ready?: return id
        case .failed?: return nil
        default: states[id] = .failed("The download stopped. Try again."); return nil
        }
    }

    public mutating func cancel() {
        guard let id = working else { return }
        working = nil
        states[id] = .missing
    }

    public mutating func removed(_ id: String) { if id != working { states[id] = .missing } }
}
