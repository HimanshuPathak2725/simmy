import OpenSkydiveClient
import OpenSkydiveCore
import SwiftUI

/// Drives the brain's hash-checked speech-model installer and reads its progress.
@MainActor
final class SpeechModels: ObservableObject {
    @Published private(set) var flow = SpeechInstall()
    @Published var available = true
    @Published var needsRuntime = false
    @Published private(set) var removing: String?
    @Published private(set) var removalErrors: [String: String] = [:]
    private var process: Process?

    func state(_ id: String) -> SpeechModelState { flow.state(id) }
    var working: String? { flow.working ?? removing }

    func refresh() {
        needsRuntime = false
        run(["status"]) { [weak self] line in
            guard let self else { return }
            if line == "unavailable" {
                available = false
                flow.unavailable()
            }
            if line == "needs-runtime" {
                needsRuntime = true
                flow.unavailable()
            }
            if LocalSpeechModel.status(line: line) != nil {
                available = true
                flow.status(line: line)
            }
        } end: { [weak self] ok in
            if !ok {
                self?.available = false
                self?.flow.unavailable()
            }
        }
    }

    func install(_ id: String, then done: @escaping () -> Void) {
        guard process == nil, flow.begin(id) else { return }
        removalErrors[id] = nil
        run(["install", id]) { [weak self] line in self?.flow.install(line: line) } end: { [weak self] _ in
            if self?.flow.ended() == id { done() }
        }
    }

    func remove(_ id: String) {
        guard process == nil, working == nil else { return }
        removing = id
        removalErrors[id] = nil
        var output: [String] = []
        run(["remove", id]) { output.append($0) } end: { [weak self] ok in
            guard let self else { return }
            removing = nil
            if !ok {
                removalErrors[id] = output.reversed().first(where: { $0.hasPrefix("error ") })
                    .map { String($0.dropFirst(6)) } ?? "The speech model could not be removed."
                refresh()
            } else {
                flow.removed(id)
            }
        }
    }

    func cancel() {
        process?.terminate()
        process = nil
        removing = nil
        flow.cancel()
    }

    private func command(_ action: [String]) throws -> BrainLaunch.Command {
        try BrainLaunch.pythonCommand(["-m", "openskydive.cli", "speech-model"] + action,
                                      install: BrainProcess.readInstall(), bundlePath: Bundle.main.bundlePath,
                                      uvCandidates: BrainProcess.uvCandidates,
                                      exists: { FileManager.default.fileExists(atPath: $0) })
    }

    private func run(_ action: [String], line: @escaping (String) -> Void, end: @escaping (Bool) -> Void) {
        guard process == nil else { return }
        guard let cmd = try? command(action) else {
            available = false
            end(false)
            return
        }
        let p = Process()
        let pipe = Pipe()
        p.executableURL = URL(fileURLWithPath: cmd.executable)
        p.arguments = cmd.arguments
        p.standardOutput = pipe
        p.standardError = pipe
        p.standardInput = FileHandle.nullDevice
        process = p

        func onMain(_ work: @escaping () -> Void) {
            DispatchQueue.main.async { [weak self] in
                guard self?.process === p else { return }
                work()
            }
        }
        DispatchQueue.global(qos: .utility).async {
            var succeeded = false
            if (try? p.run()) != nil {
                var buffer = Data()
                while case let data = pipe.fileHandleForReading.availableData, !data.isEmpty {
                    buffer.append(data)
                    while let newline = buffer.firstIndex(of: 10) {
                        let text = String(decoding: buffer[..<newline], as: UTF8.self)
                            .trimmingCharacters(in: .whitespacesAndNewlines)
                        buffer.removeSubrange(...newline)
                        if !text.isEmpty { onMain { line(text) } }
                    }
                }
                p.waitUntilExit()
                succeeded = p.terminationStatus == 0
            }
            onMain { [weak self] in
                self?.process = nil
                end(succeeded)
            }
        }
    }
}

/// Settings > Voice: pick cloud STT or manage checked on-device model files.
struct SpeechRecognitionSection: View {
    @ObservedObject var state: AppState
    @StateObject private var models = SpeechModels()

    var body: some View {
        Section(header: FormHeader("Speech to text")) {
            Toggle(isOn: Binding(get: { state.voiceLocal }, set: state.setVoiceLocal)) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Use local Whisper server")
                    Text("For an already-installed server at \(BrainLaunch.Voice.localURL). Audio stays on this Mac.")
                        .font(T.callout).foregroundStyle(P.ink2)
                }
            }
            Picker("Transcribe voice with", selection: Binding(get: { state.speechModel }, set: state.setSpeechModel)) {
                Text("Cloud").tag("")
                ForEach(LocalSpeechModel.all.filter { models.state($0.id) == .ready || $0.id == state.speechModel }) {
                    Text("\($0.name) (on this Mac)").tag($0.id)
                }
            }
            Text(speechNote).font(T.callout).foregroundStyle(P.ink2)
            Picker("Language", selection: Binding(get: { state.voiceLanguage }, set: { code in
                state.voiceLanguage = code
                state.brainSettingsChanged()
            })) {
                ForEach(BrainLaunch.Voice.languages, id: \.code) { Text($0.name).tag($0.code) }
            }
            Text("Applies to the brain OpenSkydive starts. Cloud speech sends audio to the speech provider; the transcript goes to your selected model either way.")
                .font(T.callout).foregroundStyle(P.ink2)
        }
        Section(header: FormHeader("On-device speech models")) {
            if !models.available {
                Text("The OpenSkydive brain could not be started. Run make app from the project folder, then reopen Settings.")
                    .font(T.callout).foregroundStyle(P.ink2)
            } else if models.needsRuntime {
                Text("On-device speech support is missing from this brain. Reinstall from source with Python 3.12 or 3.13, or install the OpenSkydive DMG that includes it.")
                    .font(T.callout).foregroundStyle(P.ink2)
            }
            ForEach(LocalSpeechModel.all) { model in modelRow(model) }
            Text("Models download from Hugging Face and are checked against pinned SHA-256 hashes before use. Transcription runs offline on this Mac after download.")
                .font(T.callout).foregroundStyle(P.ink2)
        }
        .onAppear { models.refresh() }
    }

    @ViewBuilder private func modelRow(_ model: LocalSpeechModel) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 8) {
                Text(model.name).font(.system(.body, weight: .medium))
                Text(model.isDefault ? "Recommended · \(model.size)" : model.size)
                    .font(T.caption).foregroundStyle(P.ink3)
                Spacer()
                switch models.state(model.id) {
                case .checking:
                    ProgressView().controlSize(.small)
                case .unavailable:
                    Text("Unavailable").font(T.caption).foregroundStyle(P.ink3)
                case .missing:
                    Button("Download") { models.install(model.id) { state.setSpeechModel(model.id) } }
                        .disabled(models.working != nil || models.needsRuntime || !models.available)
                case .downloading(let progress):
                    ProgressView(value: progress).frame(width: 90)
                    Text("\(Int(progress * 100))%").font(T.mono).foregroundStyle(P.ink2)
                    Button("Cancel") { models.cancel() }
                case .failed(let why):
                    Button("Try again") { models.install(model.id) { state.setSpeechModel(model.id) } }
                        .disabled(models.working != nil || models.needsRuntime || !models.available)
                    Text(why).font(T.caption).foregroundStyle(.red)
                case .ready:
                    if state.speechModel == model.id { Text("In use").font(T.caption).foregroundStyle(P.landed) }
                    Button("Use") { state.setSpeechModel(model.id) }
                    Button("Remove") {
                        if state.speechModel == model.id { state.setSpeechModel("") }
                        models.remove(model.id)
                    }
                    .disabled(models.working != nil)
                }
            }
            Text(model.note).font(T.callout).foregroundStyle(P.ink2)
            if let error = models.removalErrors[model.id] { Text(error).font(T.caption).foregroundStyle(.red) }
        }
        .padding(.vertical, 3)
    }

    private var speechNote: String {
        if state.voiceLocal {
            return "Uses the local Whisper server. Live mode stays off while speech is processed locally."
        }
        if !state.speechModel.isEmpty {
            return "Your voice stays on this Mac. Only the transcript is sent to your selected model. Live mode stays off."
        }
        return "Cloud speech is selected. Download a model below to transcribe on this Mac instead."
    }
}
