import Foundation
import LocalAuthentication
import Security

@main
enum KeychainVaultChecks {
    static func main() throws {
        if let fixturePath = CommandLine.arguments.dropFirst().first {
            let data = try Data(contentsOf: URL(fileURLWithPath: fixturePath))
            try checkResetPurge(JSONDecoder().decode(PurgeFixture.self, from: data))
        } else {
            try checkBiometricPasswordStore()
        }
    }

    private struct PurgeFixture: Decodable {
        let removed: [Item]
        let preserved: [Item]

        struct Item: Decodable, Hashable {
            let service: String
            let account: String
            var group: String?
            var dataProtection: Bool?
            var synchronizable: Bool?

            func matches(_ query: [String: Any], privateGroup: String) -> Bool {
                precondition(query[kSecClass as String] as? String == kSecClassGenericPassword as String)
                let attributes: [String: NSObject] = [
                    kSecClass as String: kSecClassGenericPassword as String as NSString,
                    kSecAttrService as String: service as NSString,
                    kSecAttrAccount as String: account as NSString,
                    kSecAttrAccessGroup as String: (group ?? privateGroup) as NSString,
                    kSecUseDataProtectionKeychain as String: NSNumber(value: dataProtection ?? true),
                    kSecAttrSynchronizable as String: NSNumber(value: synchronizable ?? false),
                ]
                return query.allSatisfy { key, value in
                    attributes[key]?.isEqual(value) == true
                }
            }
        }
    }

    private static func checkResetPurge(_ fixture: PurgeFixture) throws {
        let privateGroup = "TESTTEAM.com.hearth.app"
        let credential = "synthetic-reset-credential"
        let baseline = Dictionary(uniqueKeysWithValues: (fixture.removed + fixture.preserved).map {
            ($0, Data(credential.utf8))
        })
        let preserved = baseline.filter { fixture.preserved.contains($0.key) }
        var items = baseline
        var settingsDeleteFailure: OSStatus?
        var system = KeychainVault.System()
        system.appIdentifier = { privateGroup }
        system.hasTouchID = { _ in preconditionFailure("Reset must not request Touch ID in the vault") }
        system.add = { _ in preconditionFailure("Reset must not write credentials") }
        system.copy = { _ in preconditionFailure("Reset must not read credentials") }
        system.delete = { query in
            if let settingsDeleteFailure,
               query[kSecAttrService as String] as? String == "com.hearth.app.settings-passwords" {
                return settingsDeleteFailure
            }
            let matching = items.keys.filter { $0.matches(query, privateGroup: privateGroup) }
            for item in matching { items.removeValue(forKey: item) }
            return matching.isEmpty ? errSecItemNotFound : errSecSuccess
        }

        let vault = KeychainVault(system: system)
        try vault.purgeForReset()
        precondition(items == preserved, "Reset must delete only the owned entries")
        try KeychainVault(system: system).purgeForReset()
        precondition(items == preserved, "Retry must preserve unrelated entries")

        // Let the local-password deletion succeed before Security rejects the next deletion.
        items = baseline
        let afterPartialPurge = baseline.filter {
            $0.key.service != "com.hearth.app.local-passwords" || fixture.preserved.contains($0.key)
        }
        settingsDeleteFailure = errSecNotAvailable
        do {
            try vault.purgeForReset()
            preconditionFailure("Reset must report a Keychain deletion error")
        } catch {
            precondition(error as? KeychainVault.Failure == .storageFailed)
            precondition(!String(reflecting: error).contains(credential))
            precondition(!error.localizedDescription.contains(credential))
            precondition(items == afterPartialPurge, "Reset must stop at the rejected deletion")
        }
        // The now-absent local-password service must not prevent the remaining deletions.
        settingsDeleteFailure = nil
        try vault.purgeForReset()
        precondition(items == preserved, "Retry must erase remaining owned entries")
    }

    private static func checkBiometricPasswordStore() throws {
        typealias Vault = KeychainVault
        let id = UUID()
        let otherID = UUID()
        let login = Vault.Login(username: "synthetic-user-heA728", password: "synthetic-password-heA728")
        let group = "TESTTEAM.com.hearth.app"
        var signingGroup: String? = group
        var touchIDAvailable = true
        var copyStatus = errSecSuccess
        var items: [String: Data] = [:]
        var contexts: [LAContext] = []

        func account(in query: [String: Any]) -> String {
            precondition(query[kSecClass as String] as? String == kSecClassGenericPassword as String)
            precondition(query[kSecUseDataProtectionKeychain as String] as? Bool == true)
            precondition(query[kSecAttrSynchronizable as String] as? Bool == false)
            precondition(query[kSecAttrAccessGroup as String] as? String == group)
            precondition(query[kSecAttrService as String] as? String == "com.hearth.app.local-passwords")
            guard let account = query[kSecAttrAccount as String] as? String,
                  [id.uuidString, otherID.uuidString].contains(account) else {
                preconditionFailure("Missing exact account selector")
            }
            return account
        }

        var system = Vault.System()
        system.appIdentifier = { signingGroup }
        system.hasTouchID = { _ in touchIDAvailable }
        system.add = { query in
            let key = account(in: query)
            let expectedACL = SecAccessControlCreateWithFlags(
                nil, kSecAttrAccessibleWhenUnlockedThisDeviceOnly, .biometryCurrentSet, nil
            )
            guard let expectedACL, let actualACL = query[kSecAttrAccessControl as String],
                  CFEqual(expectedACL, actualACL as CFTypeRef),
                  let data = query[kSecValueData as String] as? Data else {
                preconditionFailure("Missing device-only biometric policy or payload")
            }
            precondition(query.count == 8, "Only the encrypted value carries the login")
            guard items[key] == nil else { return errSecDuplicateItem }
            items[key] = data
            return errSecSuccess
        }
        system.copy = { query in
            let key = account(in: query)
            guard let context = query[kSecUseAuthenticationContext as String] as? LAContext else {
                preconditionFailure("A read requires a Touch ID context")
            }
            precondition(!contexts.contains { $0 === context } && context.touchIDAuthenticationAllowableReuseDuration == 0)
            precondition(query[kSecReturnData as String] as? Bool == true)
            precondition(query[kSecMatchLimit as String] as? String == kSecMatchLimitOne as String)
            contexts.append(context)
            if copyStatus != errSecSuccess { return (copyStatus, items[key]) }
            guard let data = items[key] else { return (errSecItemNotFound, nil) }
            return (errSecSuccess, data)
        }
        system.delete = { query in
            let key = account(in: query)
            precondition(query.count == 6, "Deletion should send only the item selector")
            return items.removeValue(forKey: key) == nil ? errSecItemNotFound : errSecSuccess
        }

        func expect(_ expected: Vault.Failure, _ operation: () throws -> Void) {
            do {
                try operation()
                preconditionFailure("Expected a vault refusal")
            } catch {
                precondition(error as? Vault.Failure == expected)
                for description in [String(reflecting: error), error.localizedDescription] {
                    precondition(!description.contains(login.username) && !description.contains(login.password))
                }
            }
        }

        let vault = Vault(system: system)
        try vault.add(login, id: id)
        try vault.add(login, id: otherID)
        let saved = items
        let reopened = Vault(system: system)
        let firstRead = try reopened.read(id: id)
        precondition(firstRead == login)
        expect(.alreadyExists) {
            try vault.add(.init(username: login.username, password: "synthetic replacement"), id: id)
        }

        for (status, failure): (OSStatus, Vault.Failure) in [
            (errSecUserCanceled, .cancelled),
            (errSecAuthFailed, .authenticationDenied),
            (errSecMissingEntitlement, .unavailable),
        ] {
            copyStatus = status
            expect(failure) { _ = try reopened.read(id: id) }
            precondition(items == saved)
        }
        copyStatus = errSecSuccess

        let reads = contexts.count
        touchIDAvailable = false
        expect(.touchIDUnavailable) { _ = try reopened.read(id: id) }
        precondition(contexts.count == reads && items == saved)
        touchIDAvailable = true

        signingGroup = nil
        expect(.unavailable) { try vault.add(login, id: UUID()) }
        expect(.unavailable) { _ = try vault.read(id: id) }
        expect(.unavailable) { try vault.delete(id: id) }
        precondition(contexts.count == reads && items == saved)
        signingGroup = group

        try reopened.delete(id: id)
        precondition(contexts.count == reads && items[id.uuidString] == nil && items[otherID.uuidString] == saved[otherID.uuidString])
        expect(.notFound) { _ = try vault.read(id: id) }
        let remaining = try vault.read(id: otherID)
        precondition(remaining == login)
    }
}
