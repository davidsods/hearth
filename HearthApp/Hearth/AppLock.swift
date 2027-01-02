import LocalAuthentication
import SwiftUI

enum AppLock {
    static let flag = "hearth.macWorkspace.appLock.enabled"
    static let defaultEnabled = true
    static let preference = "hearth.macWorkspace.lockOnLaunch"

    enum Outcome {
        case unlocked, failed, cancelled, unavailable
    }

    typealias Authenticate = @MainActor () async -> Outcome

    static var requiredAtLaunch: Bool {
        let defaults = UserDefaults.standard
        let enabled = defaults.object(forKey: flag) == nil ? defaultEnabled : defaults.bool(forKey: flag)
        return enabled && defaults.bool(forKey: preference)
    }

    @MainActor static func authenticate(reason: String) async -> Outcome {
        let context = LAContext()
        let policy = LAPolicy.deviceOwnerAuthentication
        guard context.canEvaluatePolicy(policy, error: nil) else { return .unavailable }
        do {
            let accepted = try await context.evaluatePolicy(policy, localizedReason: reason)
            return accepted ? .unlocked : .failed
        } catch let error as LAError {
            switch error.code {
            case .userCancel, .systemCancel, .appCancel: return .cancelled
            case .notInteractive, .passcodeNotSet: return .unavailable
            default: return .failed
            }
        } catch {
            return .failed
        }
    }
}

struct WorkspaceUnlockScreen: View {
    let authenticate: AppLock.Authenticate
    let unlock: () -> Void
    @State private var authenticating = false
    @State private var notice: String?

    var body: some View {
        VStack(spacing: 12) {
            Image(systemName: "lock")
                .font(.title)
                .accessibilityHidden(true)
            Text("Hearth is locked")
                .font(.title2)
                .accessibilityAddTraits(.isHeader)
            Text(notice ?? "Unlock with Touch ID or your Mac password.")
                .foregroundStyle(.secondary)
                .accessibilityAddTraits(.updatesFrequently)
            Button("Unlock") {
                guard !authenticating else { return }
                authenticating = true
                notice = "Waiting for authentication…"
                Task { await attemptUnlock() }
            }
            .buttonStyle(.borderedProminent)
            .keyboardShortcut(.defaultAction)
            .disabled(authenticating)
        }
        .frame(minWidth: 660, maxWidth: .infinity, minHeight: 420, maxHeight: .infinity)
        .background(WorkspacePalette.salt)
        .foregroundStyle(WorkspacePalette.ink)
        .tint(WorkspacePalette.cobalt)
        .preferredColorScheme(.light)
    }

    private func attemptUnlock() async {
        defer { authenticating = false }
        switch await authenticate() {
        case .unlocked: unlock()
        case .failed: notice = "Couldn’t unlock Hearth. Try again."
        case .cancelled: notice = "Unlock cancelled. Try again when you’re ready."
        case .unavailable: notice = "Mac authentication is unavailable. Try again."
        }
    }
}
