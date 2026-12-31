import CryptoKit
import Foundation
import LocalAuthentication
import Security

/// Internal storage for one login per opaque ID. The login fields belong only in the Keychain value.
struct KeychainVault {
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

    func chatHistoryKey(createIfMissing: Bool) throws -> SymmetricKey {
        let selector = try selector(service: "com.hearth.app.chat-history", account: "aes-gcm-v1")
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
        try selector(service: "com.hearth.app.local-passwords", account: id.uuidString)
    }

    private func selector(service: String, account: String) throws -> [String: Any] {
        // The app's own signed identifier selects its private group even if it
        // gains shared Keychain groups later. The OS enforces group membership.
        guard let appIdentifier = system.appIdentifier() else { throw Failure.unavailable }
        return [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecAttrAccessGroup as String: appIdentifier,
            kSecUseDataProtectionKeychain as String: true,
            kSecAttrSynchronizable as String: false,
        ]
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
