import CryptoKit
import Foundation
import LocalAuthentication
import Security

/// Internal storage for one login per opaque ID.
struct KeychainVault {
    struct SavedLogin: Identifiable {
        let id: UUID
        let site: String
        let username: String
    }

    private static let localPasswordsService = "com.hearth.app.local-passwords"
    // Settings items carry list metadata and use a different ACL from biometric-only items.
    private static let settingsService = "com.hearth.app.settings-passwords"
    private static let chatHistoryService = "com.hearth.app.chat-history"
    private static let chatHistoryAccount = "aes-gcm-v1"

    struct Login: Codable, Equatable {
        let username: String
        let password: String
    }

    enum Failure: LocalizedError {
        case unavailable, touchIDUnavailable, cancelled, authenticationDenied
        case notFound, alreadyExists, storageFailed

        var errorDescription: String? {
            switch self {
            case .unavailable: "The local password store is unavailable."
            case .touchIDUnavailable: "Touch ID is unavailable."
            case .cancelled: "Touch ID was cancelled."
            case .authenticationDenied: "Touch ID did not authorize access."
            case .notFound: "The login was not found."
            case .alreadyExists: "A login already exists for this ID."
            case .storageFailed: "The local password store could not complete the operation."
            }
        }
    }

    // Keep the OS boundary separate so verification can exercise the vault without
    // using the signed-in user's Keychain or prompting for their fingerprint.
    struct System {
        var appIdentifier: () -> String? = {
            guard let bundleID = Bundle.main.bundleIdentifier,
                  let task = SecTaskCreateFromSelf(nil),
                  let identifier = SecTaskCopyValueForEntitlement(
                      task, "com.apple.application-identifier" as CFString, nil
                  ) as? String,
                  identifier.hasSuffix("." + bundleID),
                  identifier.count > bundleID.count + 1 else { return nil }
            return identifier
        }
        var hasTouchID: (LAContext) -> Bool = { context in
            context.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: nil)
                && context.biometryType == .touchID
        }
        var add: ([String: Any]) -> OSStatus = { SecItemAdd($0 as CFDictionary, nil) }
        var copy: ([String: Any]) -> (OSStatus, Any?) = { query in
            var value: CFTypeRef?
            let status = SecItemCopyMatching(query as CFDictionary, &value)
            return (status, value)
        }
        var delete: ([String: Any]) -> OSStatus = { SecItemDelete($0 as CFDictionary) }
    }

    private let system: System

    init(system: System = System()) {
        self.system = system
    }

    func add(_ login: Login, id: UUID) throws {
        var query = try selector(id: id)
        guard system.hasTouchID(LAContext()) else { throw Failure.touchIDUnavailable }
        guard let control = SecAccessControlCreateWithFlags(
            nil, kSecAttrAccessibleWhenUnlockedThisDeviceOnly, .biometryCurrentSet, nil
        ), let payload = try? JSONEncoder().encode(login) else {
            throw Failure.storageFailed
        }
        query[kSecAttrAccessControl as String] = control
        query[kSecValueData as String] = payload
        try requireSuccess(system.add(query))
    }

    func read(id: UUID) throws -> Login {
        var query = try selector(id: id)
        let context = LAContext()
        defer { context.invalidate() }
        context.touchIDAuthenticationAllowableReuseDuration = 0
        context.localizedFallbackTitle = ""
        context.localizedReason = "Unlock a login saved in Hearth."
        guard system.hasTouchID(context) else { throw Failure.touchIDUnavailable }
        query[kSecUseAuthenticationContext as String] = context
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        let (status, value) = system.copy(query)
        try requireSuccess(status)
        guard let payload = value as? Data,
              let login = try? JSONDecoder().decode(Login.self, from: payload) else {
            throw Failure.storageFailed
        }
        return login
    }

    func delete(id: UUID) throws {
        try requireSuccess(system.delete(selector(id: id)))
    }

    /// Call only after the user has confirmed and authorized a full reset.
    func purgeForReset() throws {
        let queries = try [
            selector(service: Self.localPasswordsService),
            selector(service: Self.settingsService),
            selector(service: Self.chatHistoryService, account: Self.chatHistoryAccount),
        ]
        for query in queries {
            let status = system.delete(query)
            if status != errSecItemNotFound {
                try requireSuccess(status)
            }
        }
    }

    func save(site: String, username: String, password: String) throws {
        var item = try selector(service: Self.settingsService, account: UUID().uuidString)
        guard let control = SecAccessControlCreateWithFlags(
            nil, kSecAttrAccessibleWhenUnlockedThisDeviceOnly, .userPresence, nil
        ) else { throw Failure.storageFailed }
        item[kSecAttrAccessControl as String] = control
        item[kSecAttrLabel as String] = site
        item[kSecAttrGeneric as String] = Data(username.utf8)
        item[kSecValueData as String] = Data(password.utf8)
        try requireSuccess(system.add(item))
    }

    func savedLogins() throws -> [SavedLogin] {
        var query = try selector(service: Self.settingsService)
        let context = LAContext()
        defer { context.invalidate() }
        context.interactionNotAllowed = true
        query[kSecUseAuthenticationContext as String] = context
        query[kSecReturnAttributes as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitAll
        let (status, result) = system.copy(query)
        if status == errSecItemNotFound { return [] }
        try requireSuccess(status)
        guard let attributes = result as? [[String: Any]] else { throw Failure.storageFailed }
        return try attributes.map { item in
            guard let account = item[kSecAttrAccount as String] as? String,
                  let id = UUID(uuidString: account),
                  let site = item[kSecAttrLabel as String] as? String,
                  let bytes = item[kSecAttrGeneric as String] as? Data,
                  let username = String(data: bytes, encoding: .utf8) else {
                throw Failure.storageFailed
            }
            return SavedLogin(id: id, site: site, username: username)
        }.sorted { ($0.site, $0.username, $0.id.uuidString) < ($1.site, $1.username, $1.id.uuidString) }
    }

    func revealPassword(for login: SavedLogin) async throws -> String {
        try await authorize(login, reason: "Show the password for \(login.site) in Hearth.") { _, result in
            guard let bytes = result as? Data, let password = String(data: bytes, encoding: .utf8) else {
                throw Failure.storageFailed
            }
            return password
        }
    }

    func deleteSavedLogin(_ login: SavedLogin) async throws {
        // SecItemDelete alone can remove an item without satisfying its read ACL.
        // Authenticate against the selected item before deleting that exact ID.
        try await authorize(login, reason: "Delete the saved login for \(login.site) from Hearth.") { selector, _ in
            try requireSuccess(system.delete(selector))
        }
    }

    private func authorize<Result>(
        _ login: SavedLogin, reason: String, perform: ([String: Any], Any?) throws -> Result
    ) async throws -> Result {
        let context = LAContext()
        defer { context.invalidate() }
        context.touchIDAuthenticationAllowableReuseDuration = 0
        context.localizedReason = reason
        return try await withTaskCancellationHandler {
            try Task.checkCancellation()
            var selector = try selector(service: Self.settingsService, account: login.id.uuidString)
            selector[kSecUseAuthenticationContext as String] = context
            var query = selector
            query[kSecReturnData as String] = true
            query[kSecMatchLimit as String] = kSecMatchLimitOne
            let (status, value) = system.copy(query)
            try Task.checkCancellation()
            try requireSuccess(status)
            return try perform(selector, value)
        } onCancel: {
            context.invalidate()
        }
    }

    func chatHistoryKey(createIfMissing: Bool) throws -> SymmetricKey {
        let selector = try selector(service: Self.chatHistoryService, account: Self.chatHistoryAccount)
        var query = selector
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var (status, value) = system.copy(query)
        if status == errSecItemNotFound, createIfMissing {
            let key = SymmetricKey(size: .bits256)
            var item = selector
            item[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
            item[kSecValueData as String] = key.withUnsafeBytes { Data($0) }
            status = system.add(item)
            if status == errSecSuccess { return key }
            if status != errSecDuplicateItem { try requireSuccess(status) }
            // Another writer stored its key first. Use the stored key for every record.
            (status, value) = system.copy(query)
        }
        try requireSuccess(status)
        guard let data = value as? Data, data.count == 32 else { throw Failure.storageFailed }
        return SymmetricKey(data: data)
    }

    private func selector(id: UUID) throws -> [String: Any] {
        try selector(service: Self.localPasswordsService, account: id.uuidString)
    }

    private func selector(service: String, account: String? = nil) throws -> [String: Any] {
        // The app's own signed identifier selects its private group even if it
        // gains shared Keychain groups later. The OS enforces group membership.
        guard let appIdentifier = system.appIdentifier() else { throw Failure.unavailable }
        var query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccessGroup as String: appIdentifier,
            kSecUseDataProtectionKeychain as String: true,
            kSecAttrSynchronizable as String: false,
        ]
        query[kSecAttrAccount as String] = account
        return query
    }

    private func requireSuccess(_ status: OSStatus) throws {
        switch status {
        case errSecSuccess: return
        case errSecMissingEntitlement: throw Failure.unavailable
        case errSecUserCanceled: throw Failure.cancelled
        case errSecAuthFailed, errSecInteractionNotAllowed: throw Failure.authenticationDenied
        case errSecItemNotFound: throw Failure.notFound
        case errSecDuplicateItem: throw Failure.alreadyExists
        default: throw Failure.storageFailed
        }
    }
}
