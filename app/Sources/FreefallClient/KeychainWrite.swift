import Foundation
import FreefallCore
import Security

public enum KeychainWrite {
    public static func save(update: () -> OSStatus, insert: () -> OSStatus) -> Bool {
        let status = update()
        if status == errSecItemNotFound { return insert() == errSecSuccess }
        return status == errSecSuccess
    }

    /// Deletes and re-adds when replacing an existing item so the login Keychain
    /// binds the item's ACL to the current app signature instead of preserving a
    /// stale ACL from an older build.
    public static func replace(delete: () -> OSStatus, insert: () -> OSStatus) -> Bool {
        let removed = delete()
        guard removed == errSecSuccess || removed == errSecItemNotFound else { return false }
        return insert() == errSecSuccess
    }
}

/// API keys live in the login Keychain as generic passwords (service
/// `com.starixs.StarDive`, account = the env var name). They are never read back
/// into the UI, only "Saved in Keychain", and never written to files.
/// `FREEFALL_KEYCHAIN_SERVICE` points tests at a throwaway service.
public enum KeychainStore {
    public static var service = ProcessInfo.processInfo.environment["FREEFALL_KEYCHAIN_SERVICE"] ?? "com.starixs.StarDive"

    @discardableResult
    public static func save(_ value: String, account: String, replaceExisting: Bool = true) -> Bool {
        let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                                    kSecAttrService as String: service, kSecAttrAccount as String: account]
        let attributes: [String: Any] = [kSecValueData as String: Data(value.utf8),
                                         kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlocked]
        if !replaceExisting {
            // Atomic insert. Even a concurrent GUI save cannot be overwritten.
            return SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil) == errSecSuccess
        }
        return KeychainWrite.replace(
            delete: { SecItemDelete(query as CFDictionary) },
            insert: { SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil) }
        )
    }

    /// Only for handing the key to the brain process the app starts; never shown in the UI.
    public static func read(account: String) -> String? {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecAttrAccount as String: account, kSecReturnData as String: true,
                                kSecMatchLimit as String: kSecMatchLimitOne]
        var out: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let d = out as? Data else { return nil }
        return String(data: d, encoding: .utf8)
    }

    public static func has(account: String) -> Bool {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecAttrAccount as String: account, kSecReturnAttributes as String: true]
        return SecItemCopyMatching(q as CFDictionary, nil) == errSecSuccess
    }

    @discardableResult
    public static func delete(account: String) -> Bool {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecAttrAccount as String: account]
        return SecItemDelete(q as CFDictionary) == errSecSuccess
    }

    /// The account names saved under this app's service (never the values).
    public static func accounts() -> [String] {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecReturnAttributes as String: true, kSecMatchLimit as String: kSecMatchLimitAll]
        var out: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess,
              let items = out as? [[String: Any]] else { return [] }
        return items.compactMap { $0[kSecAttrAccount as String] as? String }.sorted()
    }

    /// The keys for `accounts` that are saved, as env var name -> value.
    public static func keys(for accounts: [String], read: (String) -> String? = KeychainStore.read) -> [String: String] {
        var out: [String: String] = [:]
        for a in accounts { if let v = read(a), !v.isEmpty { out[a] = v } }
        return out
    }
}

/// First install only. No UI, no provider switch and no disclosure acceptance.
public enum BailianKeyImport {
    public static let flag = "--import-bailian-key"
    public static func run(arguments: [String], interactive: Bool, read: () -> String?,
                           exists: () -> Bool = { KeychainStore.has(account: Bailian.key) },
                           insert: (String) -> Bool = { KeychainStore.save($0, account: Bailian.key, replaceExisting: false) }) -> Bool {
        guard arguments == [flag], !interactive, !exists(), let line = read() else { return false }
        let value = line.trimmingCharacters(in: .whitespacesAndNewlines)
        guard (1...4096).contains(value.utf8.count), value.utf8.allSatisfy({ (33...126).contains($0) }) else { return false }
        return insert(value)
    }
}

/// Read only from a pipe on first setup. An existing entry can be replaced
/// only from the app's explicit Replace flow.
public enum ArkKeyImport {
    public static let flag = "--import-ark-key"
    public static func run(arguments: [String], interactive: Bool, read: () -> String?,
                           exists: () -> Bool = { KeychainStore.has(account: Doubao.key) },
                           insert: (String) -> Bool = { KeychainStore.save($0, account: Doubao.key, replaceExisting: false) }) -> Bool {
        guard arguments == [flag] else { return false }
        return BailianKeyImport.run(arguments: [BailianKeyImport.flag], interactive: interactive,
                                    read: read, exists: exists, insert: insert)
    }
}
