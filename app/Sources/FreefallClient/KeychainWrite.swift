import Foundation
import FreefallCore
import Security

public enum KeychainWrite {
    public struct SaveResult: Equatable, Sendable {
        public let ok: Bool
        public let operation: String
        public let status: OSStatus

        public init(ok: Bool, operation: String, status: OSStatus) {
            self.ok = ok
            self.operation = operation
            self.status = status
        }
    }

    /// Error codes from `SecItemUpdate` where a legacy file-based login Keychain entry
    /// (e.g. different code-signing ACL or `kSecAttrAccessible` migration to
    /// `ThisDeviceOnly`) cannot be updated in place and must fall back to delete + add.
    public static let updateFallbackStatuses: Set<OSStatus> = [
        errSecItemNotFound,
        errSecAuthFailed,
        errSecInteractionNotAllowed,
        errSecParam,
    ]

    /// Prefers in-place `SecItemUpdate`. Falls back to `SecItemAdd` directly on
    /// `errSecItemNotFound`, or `SecItemDelete` + `SecItemAdd` (when `delete` is
    /// provided) on legacy ACL / accessibility-migration errors (`errSecAuthFailed`,
    /// `errSecInteractionNotAllowed`, `errSecParam`). Other errors fail without
    /// deleting the existing entry.
    public static func saveWithStatus(
        update: () -> OSStatus,
        delete: (() -> OSStatus)? = nil,
        insert: () -> OSStatus
    ) -> SaveResult {
        let status = update()
        if status == errSecSuccess {
            return SaveResult(ok: true, operation: "SecItemUpdate", status: status)
        }
        if status == errSecItemNotFound {
            let addStatus = insert()
            return SaveResult(ok: addStatus == errSecSuccess, operation: "SecItemAdd", status: addStatus)
        }
        if let delete, updateFallbackStatuses.contains(status) {
            let delStatus = delete()
            guard delStatus == errSecSuccess || delStatus == errSecItemNotFound else {
                return SaveResult(ok: false, operation: "SecItemDeleteFallback", status: delStatus)
            }
            let addStatus = insert()
            return SaveResult(ok: addStatus == errSecSuccess, operation: "SecItemAddFallback", status: addStatus)
        }
        return SaveResult(ok: false, operation: "SecItemUpdate", status: status)
    }

    public static func save(
        update: () -> OSStatus,
        delete: (() -> OSStatus)? = nil,
        insert: () -> OSStatus
    ) -> Bool {
        saveWithStatus(update: update, delete: delete, insert: insert).ok
    }

    /// Legacy helper retained for callers/tests checking delete-then-insert behavior.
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
    private static let statusLock = NSLock()
    private static var _lastStatus: OSStatus = errSecSuccess
    public static var lastStatus: OSStatus { statusLock.withLock { _lastStatus } }
    static var logger: ClientLogStore = .shared

    static func recordStatus(_ status: OSStatus, operation: String, ignoreNotFound: Bool = false) {
        statusLock.withLock { _lastStatus = status }
        guard status != errSecSuccess else { return }
        if ignoreNotFound && status == errSecItemNotFound { return }
        // Log ONLY operation name and numeric OSStatus — never keys, values, or account secrets.
        logger.log(.keychain, level: .error, "keychain op=\(operation) status=\(status)")
    }

    @discardableResult
    public static func saveWithStatus(_ value: String, account: String, replaceExisting: Bool = true) -> OSStatus {
        let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                                    kSecAttrService as String: service, kSecAttrAccount as String: account]
        let attributes: [String: Any] = [kSecValueData as String: Data(value.utf8),
                                         kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly]
        if !replaceExisting {
            // Atomic insert. Even a concurrent GUI save cannot be overwritten.
            let status = SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil)
            recordStatus(status, operation: "SecItemAdd")
            return status
        }
        let result = KeychainWrite.saveWithStatus(
            update: {
                let s = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
                if s != errSecSuccess && s != errSecItemNotFound && KeychainWrite.updateFallbackStatuses.contains(s) {
                    recordStatus(s, operation: "SecItemUpdateFallbackTrigger")
                }
                return s
            },
            delete: { SecItemDelete(query as CFDictionary) },
            insert: { SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil) }
        )
        recordStatus(result.status, operation: result.operation)
        return result.status
    }

    @discardableResult
    public static func save(_ value: String, account: String, replaceExisting: Bool = true) -> Bool {
        saveWithStatus(value, account: account, replaceExisting: replaceExisting) == errSecSuccess
    }

    /// Only for handing the key to the brain process the app starts; never shown in the UI.
    public static func read(account: String) -> String? {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecAttrAccount as String: account, kSecReturnData as String: true,
                                kSecMatchLimit as String: kSecMatchLimitOne]
        var out: CFTypeRef?
        let status = SecItemCopyMatching(q as CFDictionary, &out)
        recordStatus(status, operation: "SecItemCopyMatching", ignoreNotFound: true)
        guard status == errSecSuccess, let d = out as? Data else { return nil }
        return String(data: d, encoding: .utf8)
    }

    public static func has(account: String) -> Bool {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecAttrAccount as String: account, kSecReturnAttributes as String: true]
        let status = SecItemCopyMatching(q as CFDictionary, nil)
        recordStatus(status, operation: "SecItemCopyMatching", ignoreNotFound: true)
        return status == errSecSuccess
    }

    @discardableResult
    public static func delete(account: String) -> Bool {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecAttrAccount as String: account]
        let status = SecItemDelete(q as CFDictionary)
        recordStatus(status, operation: "SecItemDelete", ignoreNotFound: true)
        return status == errSecSuccess
    }

    /// The account names saved under this app's service (never the values).
    public static func accounts() -> [String] {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecReturnAttributes as String: true, kSecMatchLimit as String: kSecMatchLimitAll]
        var out: CFTypeRef?
        let status = SecItemCopyMatching(q as CFDictionary, &out)
        recordStatus(status, operation: "SecItemCopyMatching", ignoreNotFound: true)
        guard status == errSecSuccess, let items = out as? [[String: Any]] else { return [] }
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
