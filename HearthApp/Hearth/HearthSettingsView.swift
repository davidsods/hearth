import SwiftUI

/// Shared by the two scenes. Keep a request until the single Workspace
/// window can consume it, including when it has not been created yet.
@MainActor @Observable
final class SettingsNavigation {
    private(set) var request: UUID?
    private(set) var advancedRequest: UUID?

    func openAdvanced() {
        advancedRequest = UUID()
        NotificationCenter.default.post(name: .hearthOpenSettings, object: nil)
    }

    func consumeAdvanced(_ id: UUID?) -> Bool {
        guard let id, id == advancedRequest else { return false }
        advancedRequest = nil
        return true
    }

    func openConnections(available: Bool, presentWorkspace: () -> Void) {
        guard available else { return }
        request = UUID()
        presentWorkspace()
    }

    func consume(_ id: UUID?, selectConnections: () -> Void) {
        guard let id, id == request else { return }
        request = nil
        selectConnections()
    }

    static func guidance(available: Bool, onboarding: Bool) -> String? {
        if available { return nil }
        if onboarding { return "Choose Advanced, then Setup wizard to finish setup." }
        return "Workspace is unavailable. Review Mac permissions in System Settings under Privacy & Security."
    }
}

struct HearthSettingsView: View {
    @EnvironmentObject private var appState: AppState
    let navigation: SettingsNavigation

    var body: some View {
        SettingsContent(available: appState.canOpenWorkspace, onboarding: appState.showOnboarding,
                        openConnections: {
            navigation.openConnections(available: appState.canOpenWorkspace) {
                NotificationCenter.default.post(name: .hearthOpenWorkspace, object: nil)
            }
        }, perform: { StatusMenuModel.perform($0, appState: appState) }, navigation: navigation)
    }
}

struct SettingsContent: View {
    static let deleteAllDataFlag = "hearth.deleteAllData.settings.enabled"

    let available: Bool
    let onboarding: Bool
    let openConnections: () -> Void
    let perform: (StatusMenuCommand) -> Void
    var navigation: SettingsNavigation? = nil
    var passwordVault = KeychainVault()
    var authenticate: AppLock.Authenticate = {
        await AppLock.authenticate(reason: "Change your Hearth app lock setting")
    }
    var reset: (@MainActor () -> Void)? = nil
    var authenticateReset: AppLock.Authenticate = {
        await AppLock.authenticate(reason: "Delete all Hearth data from this Mac")
    }
    @AppStorage(Self.deleteAllDataFlag) private var deleteAllDataEnabled = false
    @AppStorage(AppLock.flag) private var appLockEnabled = false
    @AppStorage(AppLock.preference) private var lockOnLaunch = false
    @AppStorage("hearth.passwordStore.settings.enabled") private var passwordStoreEnabled = false
    @State private var showDeleteConfirmation = false
    @State private var showPasswords = false
    @State private var page: StatusMenuCommand.Location = .menu
    @State private var authenticating = false
    @State private var lockNotice: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if showDeleteConfirmation, deleteAllDataEnabled, let reset {
                DeleteHearthDataConfirmation(authenticate: authenticateReset, reset: reset) {
                    showDeleteConfirmation = false
                }
            } else if passwordStoreEnabled && showPasswords {
                Button("Back to Settings") { showPasswords = false }
                PasswordSettings(vault: passwordVault)
            } else {
                menu
            }
            Spacer(minLength: 0)
        }
        .padding(24)
        .frame(minWidth: 460, maxWidth: .infinity, minHeight: 370, maxHeight: .infinity,
               alignment: .topLeading)
        .background(WorkspacePalette.salt)
        .foregroundStyle(WorkspacePalette.ink)
        .tint(WorkspacePalette.cobalt)
        .preferredColorScheme(.light)
        .buttonStyle(.bordered)
        .onChange(of: passwordStoreEnabled) { _, _ in showPasswords = false }
        .onChange(of: navigation?.advancedRequest, initial: true) { _, request in
            guard navigation?.consumeAdvanced(request) == true else { return }
            showPasswords = false
            showDeleteConfirmation = false
            page = .advanced
        }
        .onDisappear {
            page = .menu
            showPasswords = false
            showDeleteConfirmation = false
        }
    }

    @ViewBuilder private var menu: some View {
        switch page {
        case .menu:
            Text("Hearth settings")
                .font(.title2.weight(.semibold))
            Text("Manage access to calendars, mail, folders and Mac notifications in Connections.")
                .fixedSize(horizontal: false, vertical: true)
            if let message = SettingsNavigation.guidance(
                available: available, onboarding: onboarding
            ) {
                Text(message)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                Button("Open Connections", action: openConnections)
                    .buttonStyle(.borderedProminent)
            }
            if appLockEnabled {
                Divider()
                Toggle("Lock Hearth with Touch ID", isOn: Binding(
                    get: { lockOnLaunch },
                    set: requestLockChange
                ))
                .toggleStyle(.checkbox)
                .disabled(authenticating)
                if let lockNotice {
                    Text(lockNotice)
                        .foregroundStyle(.secondary)
                        .accessibilityAddTraits(.updatesFrequently)
                }
            }
            Divider()
            Button("Advanced…") { page = .advanced }
            Text("Health check, logs, configuration and setup wizard")
                .foregroundStyle(.secondary)
            Divider()
            Button("Uninstall options…") { page = .uninstall }
            if deleteAllDataEnabled, reset != nil {
                Divider()
                Button("Delete all Hearth data…", role: .destructive) { showDeleteConfirmation = true }
            }
            if passwordStoreEnabled {
                Divider()
                Button("Passwords…") { showPasswords = true }
            }
        case .advanced, .uninstall:
            Button("Back to Settings") { page = .menu }
            Text(page == .advanced ? "Advanced" : "Uninstall")
                .font(.title2.weight(.semibold))
            // Only the menu section has a running-dependent command.
            let items = StatusMenuModel.menuItems(daemonRunning: false)
            ForEach(items.filter { $0.command.location == page }, id: \.command) { item in
                if page == .uninstall {
                    Divider()
                    Text(item.command == .uninstallKeepData
                         ? "Remove the app and background services. Keep your data, settings, Telegram connection and models."
                         : "Remove the app, background services, Hearth data, logs, settings and credentials. Installer-managed software may also be removed. You choose separately whether to delete the installer’s model.")
                        .fixedSize(horizontal: false, vertical: true)
                }
                Button(item.title, role: page == .uninstall ? .destructive : nil) {
                    perform(item.command)
                }
                .disabled(!item.isEnabled)
            }
        }
    }

    private func requestLockChange(_ enabled: Bool) {
        guard !authenticating, enabled != lockOnLaunch else { return }
        authenticating = true
        lockNotice = "Waiting for authentication…"
        Task {
            defer { authenticating = false }
            switch await authenticate() {
            case .unlocked:
                lockOnLaunch = enabled
                lockNotice = nil
            case .failed:
                lockNotice = "Couldn’t change the app lock. Try again."
            case .cancelled:
                lockNotice = "App lock change cancelled."
            case .unavailable:
                lockNotice = "Mac authentication is unavailable. Try again."
            }
        }
    }
}

private struct DeleteHearthDataConfirmation: View {
    let authenticate: AppLock.Authenticate
    let reset: @MainActor () -> Void
    let dismiss: () -> Void
    @FocusState private var confirmationFocused: Bool
    @State private var confirmation = ""
    @State private var attempt: Task<Void, Never>?
    @State private var notice: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Delete all Hearth data?")
                .font(.title2)
                .accessibilityAddTraits(.isHeader)
            Text("This permanently deletes Hearth’s local chats, memory, checks, logs, settings and stored credentials from this Mac.")
            Text("Connected services themselves are unaffected.")
            Text("Type DELETE, then confirm with Touch ID or your Mac password.")
            TextField("Confirmation", text: $confirmation, prompt: Text("DELETE"))
                .focused($confirmationFocused)
                .disabled(attempt != nil)
            if let notice {
                Text(notice)
                    .foregroundStyle(.secondary)
                    .accessibilityAddTraits(.updatesFrequently)
            }
            HStack {
                Spacer()
                Button("Cancel", role: .cancel) {
                    attempt?.cancel()
                    dismiss()
                }
                .keyboardShortcut(.cancelAction)
                Button("Delete all Hearth data", role: .destructive, action: confirm)
                    .disabled(confirmation != "DELETE" || attempt != nil)
            }
        }
        .onAppear { confirmationFocused = true }
        .onDisappear { attempt?.cancel() }
    }

    private func confirm() {
        guard confirmation == "DELETE", attempt == nil else { return }
        notice = "Waiting for Mac authentication…"
        attempt = Task {
            let outcome = await authenticate()
            guard !Task.isCancelled else { return }
            switch outcome {
            case .unlocked:
                dismiss()
                reset()
                return
            case .failed:
                notice = "Mac authentication failed. Try again."
            case .cancelled:
                notice = "Mac authentication was cancelled."
            case .unavailable:
                notice = "Mac authentication is unavailable. Try again."
            }
            attempt = nil
            confirmationFocused = true
        }
    }
}

private struct PasswordSettings: View {
    let vault: KeychainVault
    @State private var logins: [KeychainVault.SavedLogin] = []
    @State private var adding = false
    @State private var site = ""
    @State private var username = ""
    @State private var password = ""
    @State private var revealed: String?
    @State private var operation: Task<Void, Never>?
    @State private var message: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Passwords").font(.title2.weight(.semibold))
            Text("Passwords stay on this Mac. They go only to the site they belong to.")
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            if adding {
                TextField("Site", text: $site, prompt: Text("example.com"))
                TextField("Username", text: $username)
                SecureField("Password", text: $password)
                HStack {
                    Button("Cancel", action: closeForm)
                    Button("Save Login", action: save)
                        .disabled(site.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                                  || username.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                                  || password.isEmpty)
                }
            } else if let revealed {
                Text("Saved password").font(.headline)
                ScrollView { Text(verbatim: revealed) }
                Button("Hide Password") { self.revealed = nil }
            } else {
                Button("Add Login") {
                    message = nil
                    adding = true
                }
                .disabled(operation != nil)
                if logins.isEmpty && message == nil {
                    Text("No saved logins.").foregroundStyle(.secondary)
                } else if !logins.isEmpty {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 12) {
                            ForEach(logins) { login in
                                HStack {
                                    VStack(alignment: .leading) {
                                        Text(verbatim: login.site)
                                        Text(verbatim: login.username).foregroundStyle(.secondary)
                                    }
                                    Spacer()
                                    Button("Reveal") { authorize(login, deleting: false) }
                                        .accessibilityLabel("Reveal password for \(login.username) at \(login.site)")
                                    Button("Delete", role: .destructive) { authorize(login, deleting: true) }
                                        .accessibilityLabel("Delete login for \(login.username) at \(login.site)")
                                }
                            }
                        }
                    }
                    .disabled(operation != nil)
                }
            }
            if let message {
                Text(message).foregroundStyle(.secondary)
            }
        }
        .onAppear(perform: reload)
        .onDisappear {
            operation?.cancel()
            operation = nil
            closeForm()
            revealed = nil
        }
    }

    private func closeForm() {
        password = ""
        site = ""
        username = ""
        adding = false
        message = nil
    }

    private func save() {
        do {
            try vault.save(site: site.trimmingCharacters(in: .whitespacesAndNewlines),
                           username: username, password: password)
            closeForm()
            reload()
        } catch {
            message = "Hearth couldn’t save this login. Try again."
        }
    }

    private func reload() {
        do {
            logins = try vault.savedLogins()
        } catch {
            logins = []
            message = "Hearth couldn’t load saved logins. Reopen Passwords to try again."
        }
    }

    private func authorize(_ login: KeychainVault.SavedLogin, deleting: Bool) {
        guard operation == nil else { return }
        message = nil
        operation = Task {
            do {
                if deleting {
                    try await vault.deleteSavedLogin(login)
                    if !Task.isCancelled { reload() }
                } else {
                    let value = try await vault.revealPassword(for: login)
                    if !Task.isCancelled { revealed = value }
                }
            } catch {
                if !Task.isCancelled {
                    switch error as? KeychainVault.Failure {
                    case .cancelled: message = "Authorization was cancelled."
                    case .authenticationDenied: message = "The Mac didn’t authorize access."
                    default: message = "Hearth couldn’t access this login. Try again."
                    }
                }
            }
            if !Task.isCancelled { operation = nil }
        }
    }
}
