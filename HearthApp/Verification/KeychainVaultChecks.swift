import Foundation
import LocalAuthentication
import Security

@main
enum KeychainVaultChecks {
    static func main() throws {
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
