import AppKit
import OpenSkydiveClient
import OpenSkydiveCore
import SwiftUI

/// Settings: 700 x 520, sidebar + grouped forms.
struct SettingsView: View {
    enum Pane: String, CaseIterable, Identifiable {
        case general = "General", readiness = "Readiness", voice = "Voice", models = "Models", safety = "Safety", shortcuts = "Shortcuts", privacy = "Privacy", about = "About"
        var id: String { rawValue }
        var icon: (String, Color) {
            switch self {
            case .general: return ("gearshape.fill", .gray)
            case .readiness: return ("checkmark.seal.fill", P.landed)
            case .voice: return ("mic.fill", P.canopy)
            case .models: return ("cpu", P.sky)
            case .safety: return ("shield.fill", P.hold)
            case .shortcuts: return ("command", .gray)
            case .privacy: return ("lock.fill", P.landed)
            case .about: return ("info", .gray)
            }
        }
    }

    @ObservedObject var state: AppState
    @State var pane: Pane? = .general
    @StateObject var mic = MicrophonePermission()

    var body: some View {
        NavigationSplitView {
            List(Pane.allCases, selection: $pane) { p in
                Label {
                    Text(p.rawValue).font(T.body)
                } icon: {
                    Image(systemName: p.icon.0).font(.system(size: 10, weight: .semibold)).foregroundStyle(.white)
                        .frame(width: 20, height: 20)
                        .background(RoundedRectangle(cornerRadius: 5).fill(p.icon.1.opacity(0.85)))
                }
                .tag(p)
            }
            .navigationSplitViewColumnWidth(170)
        } detail: {
            Group {
                switch pane ?? .general {
                case .general: general
                case .readiness:
                    AppReadinessView(state: state,
                                     openModels: { pane = .models },
                                     openPrivacy: { pane = .privacy },
                                     openShortcuts: { pane = .shortcuts })
                case .models: models
                case .safety: safety
                case .privacy: privacy
                case .shortcuts: shortcuts
                case .voice: voice
                case .about: about
                }
            }
            .formStyle(.grouped)
            .toggleStyle(CanopySwitch())
            .safeAreaInset(edge: .top, spacing: 0) {
                Text((pane ?? .general).rawValue).font(T.title).foregroundStyle(P.ink)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 20).padding(.top, 14)
            }
        }
        .tint(P.canopy)
        .frame(width: 700, height: 520)
    }

    var general: some View {
        Form {
            Section(header: FormHeader("Behaviour")) {
                LabeledContent("Input mode") {
                    ModeSegments(mode: $state.mode, driveAllowed: state.driveConsent).frame(width: 320)
                }
                VStack(alignment: .leading, spacing: 2) {
                    HStack {
                        Text("Speed")
                        Spacer()
                        Text("Careful").font(T.caption).foregroundStyle(P.ink3)
                        Slider(value: $state.speed, in: 0...1, step: 0.5).frame(width: 150)
                        Text("Fast").font(T.caption).foregroundStyle(P.ink3)
                    }
                    Text("Careful waits for the screen to settle after every step.").font(T.callout).foregroundStyle(P.ink2)
                }
                Toggle("Show the buddy", isOn: $state.showBuddy)
                Toggle("Follow my cursor when idle", isOn: $state.followCursor)
            }
            Section(header: FormHeader("Drawing on screen")) {
                Toggle(isOn: $state.drawingOn) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Let OpenSkydive draw on my screen")
                        Text("Boxes, arrows, numbered steps, notes and written answers. Esc clears them; click one to dismiss it.")
                            .font(T.callout).foregroundStyle(P.ink2)
                    }
                }
                Toggle(isOn: $state.drawingsVisible) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Let the model see its drawings")
                        Text("On: the drawings are in the screenshots, so the model can check where it drew. Private mode never includes them.")
                            .font(T.callout).foregroundStyle(P.ink2)
                    }
                }
                Picker("Pointer speed", selection: $state.cursorSpeed) {
                    Text("Slow").tag(Theme.Buddy.Speed.slow)
                    Text("Normal").tag(Theme.Buddy.Speed.normal)
                    Text("Fast").tag(Theme.Buddy.Speed.fast)
                }
                .pickerStyle(.segmented)
            }
            startupSection
            safetySection
            brainSection
            Section(header: FormHeader("Setup")) {
                LabeledContent("Onboarding") {
                    Button("Run onboarding again") { state.runOnboarding() }
                        .accessibilityHint("Opens the first-run setup from the start. Your settings and consent stay.")
                }
            }
        }
    }

    var safetySection: some View {
        Section(header: FormHeader("Safety")) {
            Toggle(isOn: $state.confirmRisky) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Ask before sending, deleting, paying or entering a password")
                    Text("Turn this off to skip these risk-based prompts. Confirm every action overrides it.").font(T.callout).foregroundStyle(P.ink2)
                }
            }
            Toggle(isOn: $state.confirmEveryAction) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Confirm every action")
                    Text("Ask before each click, key, typing, scroll, app change or drawing. Dry-run only reports the prompt.")
                        .font(T.callout).foregroundStyle(P.ink2)
                }
            }
            Stepper(value: $state.countdown, in: 1...10) {
                VStack(alignment: .leading, spacing: 2) {
                    HStack { Text("Countdown"); Spacer(); Text("\(state.countdown) s").font(T.mono.monospacedDigit()).foregroundStyle(P.ink2) }
                    Text("How long a confirmation waits. If you don't choose Now, OpenSkydive does not do it.").font(T.callout).foregroundStyle(P.ink2)
                }
            }
            Toggle(isOn: $state.driveConsent) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Allow Drive mode")
                    Text("Drive uses your real mouse and keyboard. Press Esc twice to stop.").font(T.callout).foregroundStyle(P.ink2)
                }
            }
            LabeledContent("Stop") { Text("Esc twice, always on").foregroundStyle(P.ink2) }
            VStack(alignment: .leading, spacing: 4) {
                Picker("Pointer tolerance", selection: $state.pointerTolerance) {
                    ForEach(PointerTolerance.allCases, id: \.self) { Text($0.title).tag($0) }
                }
                .pickerStyle(.segmented)
                Text(state.pointerTolerance.note + " Used in Drive and Dry-run.").font(T.callout).foregroundStyle(P.ink2)
            }
        }
    }

    var brainSection: some View {
        Section(header: FormHeader("Brain")) {
            LabeledContent("Brain") {
                HStack(spacing: 8) {
                    statusDot
                    TextField("", text: $state.brainURL).font(T.mono).textFieldStyle(.roundedBorder).frame(width: 230)
                    if case .unreachable = state.status { Button("Retry") { state.connect() } }
                }
            }
            if let note = state.brainNote {
                Text(note).font(T.callout).foregroundStyle(P.ink2).textSelection(.enabled)
            }
            if let recommendation = ModelBenchmarks.best(), let name = recommendation.appProviderName {
                LabeledContent("Best benchmarked model") {
                    Button("Use \(recommendation.vendor):\(recommendation.model)") {
                        state.provider = name
                        state.model = recommendation.model
                        state.brainSettingsChanged()
                    }
                }
                Text("\(recommendation.resultLine). Ranked by task success first, then latency and cost.")
                    .font(T.callout).foregroundStyle(P.ink2)
            } else {
                Text("Run `openskydive bench live --modes planner --planner vendor:model --runs 3` once per model. The fixture task and its screenshots go to that model; results stay on this Mac.")
                    .font(T.callout).foregroundStyle(P.ink2).textSelection(.enabled)
            }
            Toggle(isOn: $state.checkPlanSteps) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Check each step in a multi-step task")
                    Text("After each click, drag, key, text entry, scroll or app change, verify the screen before continuing. If unclear, stop and re-check. Dry-run only previews.")
                        .font(T.callout).foregroundStyle(P.ink2)
                }
            }
            Toggle(isOn: $state.autoStartBrain) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Start the brain automatically")
                    Text("When nothing answers at a local brain URL, OpenSkydive starts one with your model and keys.")
                        .font(T.callout).foregroundStyle(P.ink2)
                }
            }
            LabeledContent("Provider and model") {
                HStack {
                    Picker("", selection: Binding(get: { state.provider }, set: { name in
                        state.provider = name
                        state.model = state.defaultModel(for: name)
                        state.brainSettingsChanged()
                    })) {
                        ForEach(BrainLaunch.providers, id: \.name) { Text($0.name).tag($0.name) }
                    }.labelsHidden().frame(width: 110)
                    TextField("", text: $state.model).font(T.mono).textFieldStyle(.roundedBorder).frame(width: 130)
                        .onSubmit { state.brainSettingsChanged() }
                }
            }
            ChatGPTPlanRow(state: state)
            ClaudePlanRow(state: state)
        }
    }

    var statusDot: some View {
        let (text, color): (String, Color) = {
            switch state.status {
            case .connected: return ("Connected", P.landed)
            case .connecting: return ("Connecting", P.hold)
            case .unreachable: return ("Not reachable", P.cutaway)
            case .off: return ("Not connected", P.ink3)
            }
        }()
        return HStack(spacing: 5) {
            Circle().fill(color).frame(width: 6, height: 6)
            Text(text).font(T.caption).foregroundStyle(P.ink2)
        }
    }

    @State var keyDraft = KeychainDraft()
    @State var keyAccount = "OPENAI_API_KEY"
    @StateObject var keyCheck = APIKeyCheck()

    var models: some View {
        Form {
            brainSection
            Section(header: FormHeader("API keys")) {
                Picker("Key", selection: $keyAccount) {
                    ForEach(BrainLaunch.keyAccounts, id: \.self) { Text($0).font(T.mono) }
                }
                .onChange(of: keyAccount) { _, _ in
                    keyDraft = KeychainDraft()
                    keyCheck.cancel()
                }
                if KeychainStore.has(account: keyAccount) && !keyDraft.replacing {
                    LabeledContent("Saved in Keychain") {
                        Button("Replace") {
                            keyCheck.cancel()
                            keyDraft.beginReplacement()
                        }
                    }
                } else {
                    HStack(spacing: 8) {
                        SecureField("", text: $keyDraft.value, prompt: Text("Paste the key"))
                            .labelsHidden()
                            .textFieldStyle(.roundedBorder)
                            .frame(maxWidth: .infinity)
                            .id(keyAccount)
                            .disabled(keyCheck.checking)
                            .onChange(of: keyDraft.value) { _, _ in keyCheck.cancel() }
                            .onSubmit(checkAndSaveKey)
                        Button("Paste") {
                            guard let text = NSPasteboard.general.string(forType: .string) else { return }
                            keyDraft.value = text
                        }
                        .disabled(keyCheck.checking)
                        Button(keyCheck.checking ? "Checking…" : "Check & Save", action: checkAndSaveKey)
                            .disabled(!keyDraft.canSave || keyCheck.checking)
                    }
                }
                if let message = keyCheck.message {
                    Text(message).font(T.callout)
                        .foregroundStyle(keyCheck.verified ? P.landed : P.ink2)
                        .textSelection(.enabled)
                }
                if keyDraft.saveFailed { Text("Could not save to Keychain. Try again.").foregroundStyle(.red) }
                Text("Check & Save contacts the selected provider to verify the key. It does not send a model prompt. The key is saved only after verification succeeds.")
                    .font(T.callout).foregroundStyle(P.ink2)
                Text("Keys stay in your login Keychain. OpenSkydive hands the selected model's key (and the OpenAI key, for voice) only to the brain it starts on this Mac, as that process's environment: never over the network, never to files or logs. Saving a key or changing the model restarts that brain. A brain you start yourself, or a remote one, uses its own environment.")
                    .font(T.callout).foregroundStyle(P.ink2)
            }
        }
    }

    private func checkAndSaveKey() {
        guard keyDraft.canSave, !keyCheck.checking,
              let provider = BrainLaunch.providers.first(where: { $0.keyAccount == keyAccount }) else { return }
        let submitted = keyDraft.value.trimmingCharacters(in: .whitespacesAndNewlines)
        let account = keyAccount
        keyCheck.check(vendor: provider.name, account: account, key: submitted) { valid in
            guard valid, keyAccount == account,
                  keyDraft.value.trimmingCharacters(in: .whitespacesAndNewlines) == submitted else { return }
            if keyDraft.save(using: { KeychainStore.save($0, account: account) }) {
                state.keySaved(account: account)
                keyCheck.saved()
            }
        }
    }

    var safety: some View { Form { safetySection } }

    var privacy: some View {
        Form {
            Section(header: FormHeader("What leaves your Mac")) {
                Picker("Share", selection: $state.captureMode) {
                    Text("Whole screen").tag(CaptureMode.screen)
                    Text("Private mode: one app").tag(CaptureMode.app)
                }
                if state.captureMode == .app {
                    Picker("App to share", selection: $state.privateApp) {
                        Text("Pick an app").tag("")
                        ForEach(Self.appChoices(state.privateApp), id: \.self) { Text($0).tag($0) }
                    }
                }
                Text(state.sendingText + ".").font(T.callout).foregroundStyle(P.ink2)
                Text(state.captureMode == .screen
                     ? "Every window on the display you are using streams to the model while OpenSkydive runs, plus your voice and the text of the app you are using."
                     : "Only that app's windows are sent; everything else is blacked out, and OpenSkydive reads and acts in that app only.")
                    .font(T.callout).foregroundStyle(P.ink2)
                if state.companion.memoryEnabled {
                    Text(state.shownRecipients.isEmpty ? Disclosure.memoryLocal : Disclosure.memorySent)
                        .font(T.callout).foregroundStyle(P.ink2)
                }
            }
            Section(header: FormHeader("What the model sees")) {
                Toggle("Let the model see OpenSkydive", isOn: $state.letModelSeeOpenSkydive)
                Text("Off: the buddy, pills and popover are hidden from screen capture.").font(T.callout).foregroundStyle(P.ink2)
            }
            memorySection
            Section(header: FormHeader("Permissions")) {
                permissionRow("Screen Recording", CGPreflightScreenCaptureAccess()) {
                    PermissionsModel.open("Privacy_ScreenCapture")
                }
                permissionRow("Accessibility", AXIsProcessTrusted()) {
                    PermissionsModel.open("Privacy_Accessibility")
                }
                permissionRow("Microphone", mic.status == .authorized,
                              button: mic.status == .notDetermined ? "Allow" : "Open") {
                    Task { await mic.resolve { PermissionsModel.open("Privacy_Microphone") } }
                }
                .disabled(mic.requesting)
                .onAppear { mic.refresh() }
                .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
                    mic.refresh()
                }
            }
        }
    }

    /// Running apps for the Private mode picker, keeping the saved one listed.
    static func appChoices(_ saved: String) -> [String] {
        var apps = AppState.shareableApps()
        if !saved.isEmpty, !apps.contains(saved) { apps.insert(saved, at: 0) }
        return apps
    }

    func permissionRow(_ name: String, _ ok: Bool, button: String = "Open", action: @escaping () -> Void) -> some View {
        LabeledContent(name) {
            HStack {
                Image(systemName: ok ? "checkmark.circle.fill" : "circle").foregroundStyle(ok ? P.landed : P.ink3)
                Button(button, action: action)
            }
        }
    }

    var shortcuts: some View {
        Form {
            Section(header: FormHeader("Keys")) {
                LabeledContent("Push to talk (hold)") {
                    ShortcutRecorder(current: state.companion.talk, others: [state.companion.stop, state.companion.open],
                                     clearable: false) { s in
                        if let s { state.companion.talk = s }
                    }
                }
                LabeledContent("Open the command box") {
                    ShortcutRecorder(current: state.companion.open, others: [state.companion.talk, state.companion.stop],
                                     clearable: true) { s in
                        state.companion.open = s
                    }
                }
                if let note = state.openShortcutNote { Text(note).font(T.callout).foregroundStyle(P.cutaway) }
                LabeledContent("Stop everything") { Keycap(text: "Esc Esc") }
                LabeledContent("Also stop with") {
                    ShortcutRecorder(current: state.companion.stop, others: [state.companion.talk, state.companion.open],
                                     clearable: true) { s in
                        state.companion.stop = s
                    }
                }
                LabeledContent("Confirm / cancel") { HStack { Keycap(text: "Return"); Keycap(text: "Esc") } }
                if let note = state.shortcutNote { Text(note).font(T.callout).foregroundStyle(P.cutaway) }
                Text("Esc twice always stops everything and cannot be changed. Shortcuts macOS already uses (Spotlight, screenshots, app switching and others) are refused.")
                    .font(T.callout).foregroundStyle(P.ink2)
                if state.companion.talk != .defaultTalk {
                    Button("Restore ⌃Space") { state.companion.talk = .defaultTalk }.buttonStyle(LinkButton())
                }
            }
        }
    }

    @State var microphoneList: [AudioInputDevice] = []

    var voice: some View {
        Form {
            Section(header: FormHeader("Voice")) {
                Picker("Microphone", selection: Binding(get: { state.companion.microphoneUID ?? "" },
                                                        set: { state.companion.microphoneUID = $0.isEmpty ? nil : $0 })) {
                    Text("System default").tag("")
                    ForEach(microphoneList) { Text($0.name).tag($0.uid) }
                    if let uid = state.companion.microphoneUID, MicrophoneChoice.resolve(uid: uid, in: microphoneList) == nil {
                        Text("Not connected (system default)").tag(uid)
                    }
                }
                LabeledContent("Format") { Text("24 kHz mono, 40 ms chunks").font(T.mono).foregroundStyle(P.ink2) }
                Text("The microphone opens while you hold the talk keys, and stays open while Live is on. A chosen microphone that is unplugged falls back to the system default.")
                    .font(T.callout).foregroundStyle(P.ink2)
            }
            SpeechRecognitionSection(state: state)
            Section(header: FormHeader("Spoken replies")) {
                Toggle(isOn: $state.voiceOn) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Speak replies")
                        Text("Off by default. Answers are always written on screen; this reads them out loud too.")
                            .font(T.callout).foregroundStyle(P.ink2)
                    }
                }
                Picker("Voice engine", selection: $state.voiceEngine) {
                    Text("On this Mac").tag(SpeechSettings.Engine.system)
                    Text("OpenAI (cloud)").tag(SpeechSettings.Engine.openai)
                }
                .disabled(!state.voiceOn)
                .onChange(of: state.voiceEngine) { _, _ in state.voiceName = "" }
                Picker("Voice", selection: $state.voiceName) {
                    Text("Default").tag("")
                    if state.voiceEngine == .system {
                        ForEach(SystemSpeech.voices, id: \.id) { v in Text(v.name).tag(v.id) }
                    } else {
                        ForEach(SpeechSettings.cloudVoices, id: \.self) { Text($0.capitalized).tag($0) }
                    }
                }
                .disabled(!state.voiceOn)
                HStack {
                    Text("Rate")
                    Spacer()
                    Text("Slow").font(T.caption).foregroundStyle(P.ink3)
                    Slider(value: $state.voiceRate, in: 0...1).frame(width: 150)
                    Text("Fast").font(T.caption).foregroundStyle(P.ink3)
                }
                .disabled(!state.voiceOn)
                LabeledContent("Test") {
                    Button("Play a test reply") { state.playTestReply() }
                        .accessibilityHint("Speaks one sample line in the chosen voice. No microphone needed.")
                }
                .disabled(!state.voiceOn)
                Text(state.voiceEngine == .system
                     ? "Spoken on this Mac: no key, nothing leaves your computer. The talk keys or Esc stop it at once."
                     : (KeychainStore.has(account: "OPENAI_API_KEY")
                        ? "Each reply's text goes to OpenAI with your OpenAI key and plays as it streams. The talk keys or Esc stop it at once."
                        : "Needs an OpenAI key (Settings > Models). Until then replies are spoken on this Mac."))
                    .font(T.callout).foregroundStyle(P.ink2)
            }
        }
        .onAppear { microphoneList = state.microphones.inputDevices() }
    }

    @State var launchAtLogin = false
    @State var launchNote: String?

    var startupSection: some View {
        Section(header: FormHeader("Startup")) {
            Toggle("Open OpenSkydive at login", isOn: Binding(get: { launchAtLogin }, set: { on in
                state.loginItem.set(on)
                launchAtLogin = state.loginItem.isOn
                launchNote = state.loginItem.note
            }))
            if let launchNote { Text(launchNote).font(T.callout).foregroundStyle(P.ink2) }
            Toggle(isOn: $state.updateDaily) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Check for updates once a day")
                    Text("Asks GitHub for a newer signed release and only tells you; nothing downloads without your OK. Off: OpenSkydive checks only when you pick Check for Updates in the menu-bar icon's right-click menu.")
                        .font(T.callout).foregroundStyle(P.ink2)
                }
            }
        }
        .onAppear {
            launchAtLogin = state.loginItem.isOn
            launchNote = state.loginItem.note
        }
    }

    @State var memoryContents = MemoryStore.Contents()
    @State var appNoteApp = ""
    @State var appNoteDraft = ""
    @State var appNoteError: String?

    var noteAppChoices: [String] {
        let savedApps = memoryContents.appNotes.map(\.app)
        let selectedApp = state.privateApp.isEmpty ? [] : [state.privateApp]
        return Array(Set(Self.appChoices(appNoteApp) + savedApps + selectedApp))
            .sorted { $0.localizedCaseInsensitiveCompare($1) == .orderedAscending }
    }

    var memorySection: some View {
        Section(header: FormHeader("Memory")) {
            Toggle(isOn: $state.companion.memoryEnabled) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Remember my recent tasks and preferences")
                    Text("Kept only on this Mac in ~/.openskydive/memory.json (readable by you alone). A short summary goes to the model you picked with each request. App-only notes are included only when Private mode targets that app.")
                        .font(T.callout).foregroundStyle(P.ink2)
                }
            }
            VStack(alignment: .leading, spacing: 6) {
                Picker("Note applies only in", selection: $appNoteApp) {
                    Text("Choose an app").tag("")
                    ForEach(noteAppChoices, id: \.self) { Text($0).tag($0) }
                }
                .onChange(of: appNoteApp) { _, app in
                    appNoteDraft = state.memory.appNote(for: app)?.text ?? ""
                    appNoteError = nil
                }
                TextField("A note for this app", text: $appNoteDraft, axis: .vertical)
                    .lineLimit(2...4)
                    .textFieldStyle(.roundedBorder)
                    .disabled(appNoteApp.isEmpty)
                HStack {
                    Button("Save app note") {
                        if let error = state.saveAppNote(appNoteDraft, for: appNoteApp) {
                            appNoteError = error
                        } else {
                            memoryContents = state.memory.load()
                            appNoteDraft = state.memory.appNote(for: appNoteApp)?.text ?? ""
                            appNoteError = nil
                        }
                    }
                    .disabled(appNoteApp.isEmpty || appNoteDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    Button("Remove note") {
                        if let error = state.removeAppNote(for: appNoteApp) {
                            appNoteError = error
                        } else {
                            memoryContents = state.memory.load()
                            appNoteDraft = ""
                            appNoteError = nil
                        }
                    }
                    .disabled(appNoteApp.isEmpty || state.memory.appNote(for: appNoteApp) == nil)
                    if let appNoteError { Text(appNoteError).font(T.caption).foregroundStyle(.red) }
                }
                Text("App notes stay on this Mac and are limited to 500 characters. They are sent only in Private mode when this app is the selected target; whole-screen mode does not include them.")
                    .font(T.callout).foregroundStyle(P.ink2)
            }
            if !memoryContents.appNotes.isEmpty {
                ForEach(memoryContents.appNotes) { note in
                    LabeledContent("\(note.app) only") {
                        Text(note.text).font(T.callout).lineLimit(2).textSelection(.enabled)
                    }
                }
            }
            if memoryContents.isEmpty {
                Text("Nothing remembered yet.").font(T.callout).foregroundStyle(P.ink3)
            } else {
                ForEach(memoryContents.preferences) { e in
                    LabeledContent("Preference") { Text(e.text).font(T.callout).lineLimit(2).textSelection(.enabled) }
                }
                ForEach(memoryContents.tasks) { e in
                    LabeledContent("Task") { Text(e.text).font(T.callout).lineLimit(1).truncationMode(.middle).textSelection(.enabled) }
                }
            }
            Button("Clear memory") {
                state.clearMemory()
                memoryContents = state.memory.load()
                appNoteDraft = ""
                appNoteError = nil
            }
            .disabled(memoryContents.isEmpty)
        }
        .onAppear {
            memoryContents = state.memory.load()
            if appNoteApp.isEmpty {
                appNoteApp = !state.privateApp.isEmpty ? state.privateApp : (memoryContents.appNotes.first?.app ?? "")
            }
            appNoteDraft = state.memory.appNote(for: appNoteApp)?.text ?? ""
        }
    }

    var about: some View {
        Form {
            Section {
                HStack(spacing: 12) {
                    DropMark(size: 36)
                    VStack(alignment: .leading) {
                        Text("OpenSkydive").font(T.title)
                        Text("Version \(OpenSkydive.version). Open source, model-agnostic.").font(T.callout).foregroundStyle(P.ink2)
                    }
                }
            }
        }
    }
}
