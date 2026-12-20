import Foundation

/// Local memory of recent tasks, stated preferences, and app-scoped notes.
///
/// Stored only in `~/.openskydive/memory.json` (folder 0700, file 0600). It
/// leaves the Mac only inside the planner prompt sent to the model the user
/// chose (`memory.set`, protocol/README.md). Viewable and clearable in Settings.
public final class MemoryStore {
    public struct Entry: Codable, Equatable, Sendable, Identifiable {
        public var text: String
        public var at: Date
        public var id: String { "\(at.timeIntervalSince1970)|\(text)" }
        public init(text: String, at: Date) {
            self.text = text
            self.at = at
        }
    }

    public struct AppNote: Codable, Equatable, Sendable, Identifiable {
        public var app: String
        public var text: String
        public var at: Date
        public var id: String { app.lowercased() }
        public init(app: String, text: String, at: Date = Date()) {
            self.app = app
            self.text = text
            self.at = at
        }
    }

    public struct Contents: Codable, Equatable, Sendable {
        public var version = 2
        public var tasks: [Entry] = []
        public var preferences: [Entry] = []
        public var appNotes: [AppNote] = []
        public init() {}
        public var isEmpty: Bool { tasks.isEmpty && preferences.isEmpty && appNotes.isEmpty }

        enum CodingKeys: String, CodingKey { case version, tasks, preferences, appNotes }

        public init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            version = (try? c.decode(Int.self, forKey: .version)) ?? 1
            tasks = (try? c.decode([Entry].self, forKey: .tasks)) ?? []
            preferences = (try? c.decode([Entry].self, forKey: .preferences)) ?? []
            appNotes = (try? c.decode([AppNote].self, forKey: .appNotes)) ?? []
        }
    }

    public static let maxTasks = 12
    public static let maxPreferences = 12
    public static let maxEntryChars = 200
    public static let maxAppNoteChars = 500
    public static let maxContextChars = 1_500

    public let directory: URL
    public var url: URL { directory.appendingPathComponent("memory.json") }
    public private(set) var contents = Contents()

    public static var defaultDirectory: URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".openskydive")
    }

    public init(directory: URL = MemoryStore.defaultDirectory) {
        self.directory = directory
        contents = load()
    }

    public func load() -> Contents {
        guard let d = try? Data(contentsOf: url) else { return Contents() }
        return (try? JSONDecoder.memory.decode(Contents.self, from: d)) ?? Contents()
    }

    /// Record a task the user asked for, plus the preference it states, if any.
    public func record(task: String, at now: Date = Date()) {
        guard let t = Self.clean(task) else { return }
        contents.tasks.removeAll { $0.text.caseInsensitiveCompare(t) == .orderedSame }
        contents.tasks.insert(Entry(text: t, at: now), at: 0)
        contents.tasks = Array(contents.tasks.prefix(Self.maxTasks))
        if let p = Self.statedPreference(in: task).flatMap({ Self.clean($0) }) {
            contents.preferences.removeAll { $0.text.caseInsensitiveCompare(p) == .orderedSame }
            contents.preferences.insert(Entry(text: p, at: now), at: 0)
            contents.preferences = Array(contents.preferences.prefix(Self.maxPreferences))
        }
        try? save()
    }

    public func appNote(for app: String) -> AppNote? {
        contents.appNotes.first { $0.app.caseInsensitiveCompare(app) == .orderedSame }
    }

    /// Add or update a note that is included only for this target app.
    public func setAppNote(_ text: String, for app: String, at now: Date = Date()) throws {
        let name = app.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        guard !name.isEmpty, name.unicodeScalars.count <= 120 else { throw MemoryError.invalidAppNote }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleaned = trimmed.isEmpty ? nil : Self.clean(trimmed, maxChars: Self.maxAppNoteChars)?.prefixScalars(Self.maxAppNoteChars)
        if !trimmed.isEmpty && cleaned == nil { throw MemoryError.invalidAppNote }
        let before = contents
        contents.appNotes.removeAll { $0.app.caseInsensitiveCompare(name) == .orderedSame }
        if let cleaned {
            contents.appNotes.append(AppNote(app: name, text: cleaned, at: now))
        }
        contents.appNotes.sort { $0.app.localizedCaseInsensitiveCompare($1.app) == .orderedAscending }
        do { try save() } catch { contents = before; throw error }
    }

    public func removeAppNote(for app: String) throws {
        let before = contents
        contents.appNotes.removeAll { $0.app.caseInsensitiveCompare(app) == .orderedSame }
        do { try save() } catch { contents = before; throw error }
    }

    public func clear() throws {
        contents = Contents()
        if FileManager.default.fileExists(atPath: url.path) { try FileManager.default.removeItem(at: url) }
    }

    /// Write with 0600 in a 0700 folder; refuses a folder another user owns or can write.
    public func save() throws {
        let fm = FileManager.default
        contents.version = 2
        if !fm.fileExists(atPath: directory.path) {
            try fm.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        }
        let attrs = try fm.attributesOfItem(atPath: directory.path)
        let owner = (attrs[.ownerAccountID] as? NSNumber)?.uint32Value
        let mode = (attrs[.posixPermissions] as? NSNumber)?.intValue ?? 0
        guard owner == getuid(), mode & 0o022 == 0 else { throw MemoryError.folderNotPrivate }
        let data = try JSONEncoder.memory.encode(contents)
        let tmp = directory.appendingPathComponent(".memory.json.tmp")
        try? fm.removeItem(at: tmp)
        guard fm.createFile(atPath: tmp.path, contents: data, attributes: [.posixPermissions: 0o600]) else {
            throw MemoryError.writeFailed
        }
        if fm.fileExists(atPath: url.path) {
            _ = try fm.replaceItemAt(url, withItemAt: tmp)
        } else {
            try fm.moveItem(at: tmp, to: url)
        }
        try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }

    /// The short context the planner gets. An app note is added only when the
    /// client has selected that app in Private mode.
    public func context(forApp app: String? = nil) -> String { Self.context(contents, forApp: app) }

    public static func context(_ c: Contents, forApp app: String? = nil) -> String {
        var lines: [String] = []
        if !c.preferences.isEmpty { lines.append("Stated preferences: " + c.preferences.map(\.text).joined(separator: " | ")) }
        if !c.tasks.isEmpty { lines.append("Recent tasks (newest first): " + c.tasks.map(\.text).joined(separator: " | ")) }
        let note = app.flatMap { name in c.appNotes.first { $0.app.caseInsensitiveCompare(name) == .orderedSame } }
        let global = lines.joined(separator: "\n")
        guard let note else { return global.prefixScalars(maxContextChars) }
        let globalBudget = WireLimits.memoryChars - maxAppNoteChars - 160
        let base = global.prefixScalars(globalBudget)
        return (base.isEmpty ? "" : base + "\n") + "App-only note for \(note.app): \(note.text)"
    }

    /// "Remember that I use Arc", "I prefer dark mode", "always reply in French".
    public static func statedPreference(in text: String) -> String? {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let lower = t.lowercased()
        for p in ["remember that ", "remember: ", "remember "] where lower.hasPrefix(p) {
            return String(t.dropFirst(p.count))
        }
        for p in ["i prefer ", "i always ", "i never ", "i like ", "i use ", "call me ", "always ", "never ", "my name is "]
        where lower.hasPrefix(p) {
            return t
        }
        return nil
    }

    /// One line, capped, with anything that looks like a key or password dropped.
    static func clean(_ text: String, maxChars: Int = maxEntryChars) -> String? {
        let words = text.split(whereSeparator: \.isWhitespace).map(String.init).filter { !looksSecret($0) }
        let lower = text.lowercased()
        if ["password", "passcode", "api key", "secret", "token"].contains(where: lower.contains) { return nil }
        let t = words.joined(separator: " ")
        guard !t.isEmpty else { return nil }
        return String(t.prefix(maxChars))
    }

    static func looksSecret(_ w: String) -> Bool {
        let core = w.trimmingCharacters(in: .punctuationCharacters)
        guard core.count >= 20 else { return false }
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_./+="))
        guard core.unicodeScalars.allSatisfy(allowed.contains) else { return false }
        return core.contains(where: \.isNumber) && core.contains(where: \.isLetter)
    }
}

public enum MemoryError: Error, Equatable { case folderNotPrivate, writeFailed, invalidAppNote }

/// Which task updates go into memory: only tasks the user started (typed,
/// spoken or re-activated), when they become active, with memory on and
/// outside the first-run dry run. A task the model added (`task add
/// "Always ..."`) never becomes a stored task or preference.
public enum MemoryPolicy {
    public static func remembers(_ t: TaskUpdated, memoryOn: Bool, firstRun: Bool) -> Bool {
        memoryOn && !firstRun && t.startedByUser && t.state == "active"
    }
}

extension JSONEncoder {
    static var memory: JSONEncoder {
        let e = JSONEncoder()
        e.dateEncodingStrategy = .iso8601
        e.outputFormatting = [.prettyPrinted, .sortedKeys]
        return e
    }
}

extension JSONDecoder {
    static var memory: JSONDecoder {
        let d = JSONDecoder()
        d.dateDecodingStrategy = .iso8601
        return d
    }
}
