import OpenSkydiveClient
import OpenSkydiveCore
import SwiftUI

/// Checks provider authentication in a short-lived brain process before the
/// app writes a submitted key to Keychain.
@MainActor
final class APIKeyCheck: ObservableObject {
    @Published private(set) var checking = false
    @Published private(set) var message: String?
    @Published private(set) var verified = false
    private var process: Process?

    func cancel() {
        process?.terminate()
        process = nil
        checking = false
        verified = false
        message = nil
    }

    func saved() {
        verified = true
        message = "Verified and saved to Keychain."
    }

    func check(vendor: String, account: String, key: String, completion: @escaping (Bool) -> Void) {
        guard process == nil, !key.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        checking = true
        verified = false
        message = "Checking with \(BrainLaunch.provider(named: vendor).name)…"

        let command: BrainLaunch.Command
        do {
            command = try BrainLaunch.pythonCommand(
                ["-m", "openskydive.cli", "key-check", "--vendor", BrainLaunch.provider(named: vendor).vendor,
                 "--key-env", "\(BrainLaunch.provider(named: vendor).vendor)=\(account)"],
                install: BrainProcess.readInstall(), bundlePath: Bundle.main.bundlePath,
                uvCandidates: BrainProcess.uvCandidates,
                exists: { FileManager.default.fileExists(atPath: $0) })
        } catch {
            checking = false
            message = BrainLaunch.notInstalledMessage
            completion(false)
            return
        }

        let child = Process()
        let pipe = Pipe()
        child.executableURL = URL(fileURLWithPath: command.executable)
        child.arguments = command.arguments
        child.standardOutput = pipe
        child.standardError = pipe
        child.standardInput = FileHandle.nullDevice
        var environment = ProcessInfo.processInfo.environment
        environment[account] = key
        child.environment = environment
        process = child

        DispatchQueue.global(qos: .utility).async { [weak self] in
            var output = Data()
            var succeeded = false
            do {
                try child.run()
                output = pipe.fileHandleForReading.readDataToEndOfFile()
                child.waitUntilExit()
                succeeded = child.terminationStatus == 0
            } catch {
                output = Data("Could not start the key checker.".utf8)
            }
            let result = String(decoding: output, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
            DispatchQueue.main.async {
                guard let self, self.process === child else { return }
                self.process = nil
                self.checking = false
                self.verified = succeeded
                self.message = succeeded ? "Key verified. Saving to Keychain…" : result
                completion(succeeded)
            }
        }
    }
}
