import Foundation

/// App-owned, privacy-limited readiness state for the CLI doctor.
/// It contains status categories only: no keys, model ids, URLs, paths, logs,
/// requests, history, target app names, or screen content.
public struct AppReadinessRecord: Codable, Equatable, Sendable {
    public var version = 1
    public var checkedAt: String
    public var appVersion: String
    public var screenRecording: Bool
    public var screenFramesSeen: Bool
    public var screenFrameAt: String?
    public var accessibility: Bool
    public var microphone: String
    public var provider: String
    public var modelSetup: String
    public var brain: String
    public var disclosureAccepted: Bool
    public var talkShortcutRegistered: Bool?
    public var problems: [String]

    enum CodingKeys: String, CodingKey {
        case version
        case checkedAt = "checked_at"
        case appVersion = "app_version"
        case screenRecording = "screen_recording"
        case screenFramesSeen = "screen_frames_seen"
        case screenFrameAt = "screen_frame_at"
        case accessibility, microphone, provider, brain, problems
        case modelSetup = "model_setup"
        case disclosureAccepted = "disclosure_accepted"
        case talkShortcutRegistered = "talk_shortcut_registered"
    }

    public init(checkedAt: Date = Date(), appVersion: String, screenRecording: Bool,
                screenFramesSeen: Bool, screenFrameAt: Date?, accessibility: Bool, microphone: String,
                provider: String, modelSetup: String, brain: String,
                disclosureAccepted: Bool, talkShortcutRegistered: Bool?) {
        self.checkedAt = ISO8601DateFormatter().string(from: checkedAt)
        self.appVersion = appVersion
        self.screenRecording = screenRecording
        self.screenFramesSeen = screenFramesSeen
        self.screenFrameAt = screenFrameAt.map { ISO8601DateFormatter().string(from: $0) }
        self.accessibility = accessibility
        self.microphone = microphone
        self.provider = provider
        self.modelSetup = modelSetup
        self.brain = brain
        self.disclosureAccepted = disclosureAccepted
        self.talkShortcutRegistered = talkShortcutRegistered
        var issues: [String] = []
        if !screenRecording && !screenFramesSeen { issues.append("screen-recording") }
        if brain == "connected" && !screenFramesSeen { issues.append("screen-capture-stream") }
        if !accessibility { issues.append("accessibility") }
        if microphone == "denied" || microphone == "restricted" { issues.append("microphone") }
        if modelSetup == "attention" { issues.append("model-setup") }
        if !disclosureAccepted { issues.append("disclosure") }
        if talkShortcutRegistered == false { issues.append("talk-shortcut") }
        self.problems = issues
    }

    public static func statusURL(home: URL = FileManager.default.homeDirectoryForCurrentUser) -> URL {
        home.appendingPathComponent("Library/Application Support/OpenSkydive/readiness.json")
    }

    /// Writes only the current user's status file with private permissions.
    public static func write(_ record: AppReadinessRecord, to url: URL = statusURL()) {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        guard let data = try? encoder.encode(record) else { return }
        let directory = url.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                                 attributes: [.posixPermissions: 0o700])
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
        guard (try? data.write(to: url, options: .atomic)) != nil else { return }
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }
}
