import AppKit
import Combine
import OpenSkydiveClient
import OpenSkydiveCore
import SwiftUI

struct AppReadinessView: View {
    enum Mark: String {
        case ready = "Ready"
        case attention = "Needs attention"
        case checking = "Checking"
        case optional = "Optional"

        var color: Color {
            switch self {
            case .ready: return P.landed
            case .attention: return P.hold
            case .checking, .optional: return P.ink3
            }
        }

        var symbol: String {
            switch self {
            case .ready: return "checkmark.circle.fill"
            case .attention: return "exclamationmark.circle.fill"
            case .checking: return "hourglass"
            case .optional: return "minus.circle"
            }
        }
    }

    struct Check: Identifiable {
        let id: String
        let title: String
        let detail: String
        let mark: Mark
        var required = true
    }

    @ObservedObject var state: AppState
    var openModels: () -> Void
    var openPrivacy: () -> Void
    var openShortcuts: () -> Void
    @StateObject private var mic = MicrophonePermission()
    @State private var screenGranted = CGPreflightScreenCaptureAccess()
    @State private var accessibilityGranted = AXIsProcessTrusted()
    @State private var reportCopied = false
    @State private var readinessClock = Date()

    private var selected: BrainLaunch.Provider { BrainLaunch.provider(named: state.provider) }

    private var checks: [Check] {
        [brainCheck, disclosureCheck, modelCheck, screenCheck, frameCheck, shortcutCheck,
         permissionCheck("Accessibility", granted: accessibilityGranted,
                         detail: "Needed to read app controls and operate them."),
         microphoneCheck, privateTargetCheck]
    }

    private var screenCheck: Check {
        if state.hasRecentScreenFrame(at: readinessClock) {
            return Check(id: "Screen Recording", title: "Screen Recording",
                         detail: "A recent real screen frame confirms capture is working.", mark: .ready)
        }
        return permissionCheck("Screen Recording", granted: screenGranted,
                               detail: "Needed to share your screen with the selected model.")
    }

    private var frameCheck: Check {
        if state.hasRecentScreenFrame(at: readinessClock) {
            return Check(id: "screen-frames", title: "Screen capture stream",
                         detail: "A real frame arrived recently.", mark: .ready)
        }
        if state.status == .connected {
            return Check(id: "screen-frames", title: "Screen capture stream",
                         detail: "No recent screen frame arrived from the connected session.", mark: .attention)
        }
        return Check(id: "screen-frames", title: "Screen capture stream",
                     detail: "Checked while the brain is connected.", mark: .optional, required: false)
    }

    private var shortcutCheck: Check {
        switch state.talkShortcutRegistered {
        case .some(true):
            return Check(id: "talk-shortcut", title: "Talk shortcut", detail: "Registered and ready.", mark: .ready)
        case .some(false):
            return Check(id: "talk-shortcut", title: "Talk shortcut", detail: state.shortcutNote ?? "The shortcut is already in use. Choose another in Settings > Shortcuts.", mark: .attention)
        case .none:
            return Check(id: "talk-shortcut", title: "Talk shortcut", detail: "Checking shortcut registration.", mark: .checking)
        }
    }

    private var brainCheck: Check {
        switch state.status {
        case .connected:
            return Check(id: "brain", title: "Brain connection", detail: "Connected.", mark: .ready)
        case .connecting:
            return Check(id: "brain", title: "Brain connection", detail: "Connection is in progress.", mark: .checking)
        case .unreachable(_):
            return Check(id: "brain", title: "Brain connection", detail: "The configured brain is not reachable.", mark: .attention)
        case .off:
            return Check(id: "brain", title: "Brain connection", detail: "OpenSkydive is not connected.", mark: .attention)
        }
    }

    private var disclosureCheck: Check {
        Check(id: "disclosure", title: "Data sharing disclosure",
              detail: state.disclosureAccepted ? "Accepted for the current recipients." : "Review and accept the current disclosure before connecting.",
              mark: state.disclosureAccepted ? .ready : .attention)
    }

    private var modelCheck: Check {
        if let account = selected.keyAccount {
            let saved = KeychainStore.has(account: account)
            return Check(id: "model", title: "Provider key",
                         detail: saved ? "A key is saved in Keychain; its value is not read or shown here." : "Add a key in Settings > Models.",
                         mark: saved ? .ready : .attention)
        }
        switch selected.vendor {
        case "chatgpt":
            return planCheck(id: "model", title: "ChatGPT sign-in", detail: state.chatgptSignIn.summary,
                             usable: state.chatgptSignIn.usable, unchecked: state.chatgptSignIn == .unchecked)
        case "claudecode":
            return planCheck(id: "model", title: "Claude sign-in", detail: state.claudeSignIn.summary,
                             usable: state.claudeSignIn.usable, unchecked: state.claudeSignIn == .unchecked)
        case "fake":
            return Check(id: "model", title: "Selected model", detail: "Demo is a scripted preview and cannot do real tasks.", mark: .attention)
        default:
            return Check(id: "model", title: "Provider setup", detail: "No API key is required for this provider.", mark: .ready)
        }
    }

    private func planCheck(id: String, title: String, detail: String, usable: Bool, unchecked: Bool) -> Check {
        Check(id: id, title: title, detail: detail, mark: usable ? .ready : (unchecked ? .checking : .attention))
    }

    private func permissionCheck(_ title: String, granted: Bool, detail: String) -> Check {
        Check(id: title, title: title, detail: granted ? "Allowed." : detail,
              mark: granted ? .ready : .attention)
    }

    private var microphoneCheck: Check {
        let granted = mic.status == .authorized
        let detail: String
        switch mic.status {
        case .denied: detail = "Voice input is unavailable; text requests still work. Change this in System Settings."
        case .restricted: detail = "Microphone access is restricted; text requests still work."
        case .authorized: detail = "Allowed."
        case .notDetermined: detail = "Voice input needs microphone access; text requests still work."
        @unknown default: detail = "Voice input status is unknown; text requests still work."
        }
        return Check(id: "microphone", title: "Microphone", detail: detail,
                     mark: granted ? .ready : .optional, required: false)
    }

    private var privateTargetCheck: Check {
        guard state.captureMode == .app else {
            return Check(id: "private-target", title: "Private mode target", detail: "Whole-screen mode is selected.",
                         mark: .optional, required: false)
        }
        let selectedApp = state.sharedApp != nil
        return Check(id: "private-target", title: "Private mode target",
                     detail: selectedApp ? "A target app is selected." : "Choose an app in Settings > Privacy.",
                     mark: selectedApp ? .ready : .attention)
    }

    private var readiness: Mark {
        let requiredChecks = checks.filter(\.required)
        if requiredChecks.contains(where: { $0.mark == .attention }) { return .attention }
        if requiredChecks.contains(where: { $0.mark == .checking }) { return .checking }
        return .ready
    }

    private var report: String {
        let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? OpenSkydive.version
        let os = ProcessInfo.processInfo.operatingSystemVersion
        let osVersion = "macOS \(os.majorVersion).\(os.minorVersion).\(os.patchVersion)"
        let appBrain = state.brain.running ? "yes" : "no"
        let rows = checks.map { "- \($0.title): \($0.mark.rawValue)" }.joined(separator: "\n")
        return """
        OpenSkydive sanitized support report
        App version: \(version)
        Operating system: \(osVersion)
        Readiness: \(readiness.rawValue)
        Selected provider: \(selected.name)
        App-managed brain process: \(appBrain)
        Auto-start brain: \(state.autoStartBrain ? "on" : "off")

        Checks:
        \(rows)

        This report excludes API keys and values, model IDs, brain URLs, file paths, logs, task text/history, and screen content.
        """
    }

    var body: some View {
        Form {
            Section(header: FormHeader("App readiness")) {
                HStack(spacing: 8) {
                    Image(systemName: readiness.symbol).foregroundStyle(readiness.color)
                    Text(readiness == .ready ? "Ready for the selected setup" : readiness == .checking ? "Checking setup" : "Setup needs attention")
                        .font(.system(.body, weight: .semibold))
                    Spacer()
                    Button("Refresh checks", action: refresh)
                }
                ForEach(checks) { check in checkRow(check) }
                Text("Readiness uses local connection, Keychain-presence, disclosure, and permission checks. It does not send a test prompt.")
                    .font(T.callout).foregroundStyle(P.ink2)
            }
            Section(header: FormHeader("Next steps")) {
                if state.status != .connected {
                    Button("Reconnect to the brain") { state.connect() }
                }
                if selected.keyAccount.map({ !KeychainStore.has(account: $0) }) == true {
                    Button("Open API key settings", action: openModels)
                }
                if (!screenGranted && !state.hasRecentScreenFrame) || !accessibilityGranted || (state.captureMode == .app && state.sharedApp == nil) {
                    Button("Open privacy settings", action: openPrivacy)
                }
                if state.talkShortcutRegistered == false {
                    Button("Review talk shortcut", action: openShortcuts)
                }
                if selected.vendor == "chatgpt" {
                    Button("Check ChatGPT sign-in") { state.checkChatGPTPlan() }
                }
                if selected.vendor == "claudecode" {
                    Button("Check Claude sign-in") { state.checkClaudePlan() }
                }
                if readiness == .ready {
                    Text("No required setup steps are currently blocked.").font(T.callout).foregroundStyle(P.ink2)
                }
            }
            Section(header: FormHeader("Sanitized support report")) {
                Button(reportCopied ? "Report copied" : "Copy sanitized report") {
                    NSPasteboard.general.clearContents()
                    reportCopied = NSPasteboard.general.setString(report, forType: .string)
                }
                Text("The report is assembled locally and copied only when you click. Review it before sharing.")
                    .font(T.callout).foregroundStyle(P.ink2)
                DisclosureGroup("Preview report") {
                    ScrollView {
                        Text(report).font(T.mono).textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .frame(maxHeight: 180)
                }
            }
        }
        .onAppear { refresh() }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in refresh() }
        .onReceive(Timer.publish(every: 1, on: .main, in: .common).autoconnect()) { readinessClock = $0 }
    }

    @ViewBuilder private func checkRow(_ check: Check) -> some View {
        HStack(alignment: .top, spacing: 8) {
            VStack(alignment: .leading, spacing: 2) {
                Text(check.title).font(.system(.body, weight: .medium))
                Text(check.detail).font(T.callout).foregroundStyle(P.ink2)
            }
            Spacer(minLength: 8)
            Label(check.mark.rawValue, systemImage: check.mark.symbol)
                .font(T.caption).foregroundStyle(check.mark.color)
                .labelStyle(.titleAndIcon)
        }
    }

    private func refresh() {
        screenGranted = CGPreflightScreenCaptureAccess()
        accessibilityGranted = AXIsProcessTrusted()
        readinessClock = Date()
        mic.refresh()
        state.recordReadiness()
        reportCopied = false
    }
}
