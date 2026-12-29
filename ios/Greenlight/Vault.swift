import Foundation
import Security

/// Persistence contract for paired hosts, backed by Keychain in `Vault`.
protocol HostVault: Sendable {
    func load() -> Result<[Host], Vault.LoadError>
    func save(_ hosts: [Host]) -> Bool
    func clear() -> Bool
}

/// The paired hosts and their tokens: one Keychain item, on this phone only, never in a backup or iCloud.
struct Vault: HostVault {
    enum LoadError: Error, Equatable, Sendable {
        case unavailable  // Keychain couldn't be read right now (e.g., locked before first unlock)
        case corrupt      // stored bytes aren't a valid host list

        var message: String {
            switch self {
            case .corrupt: "Your iPhone's saved pairings couldn't be read, so nothing was overwritten. Reset them to pair again."
            case .unavailable: "Your iPhone couldn't read its saved pairings right now. Unlock it and try again."
            }
        }
    }

    var account = "hosts"

    private var item: [CFString: Any] { [kSecClass: kSecClassGenericPassword, kSecAttrService: "greenlight", kSecAttrAccount: account] }

    func load() -> Result<[Host], LoadError> {
        var out: CFTypeRef?
        let code = SecItemCopyMatching(item.merging([kSecReturnData: true]) { $1 } as CFDictionary, &out)
        if code == errSecItemNotFound { return .success([]) }
        guard code == errSecSuccess, let data = out as? Data else { return .failure(.unavailable) }
        guard let hosts = try? JSONDecoder().decode([Host].self, from: data) else { return .failure(.corrupt) }
        return .success(hosts)
    }

    /// Whether they were kept.
    func save(_ hosts: [Host]) -> Bool {
        guard let data = try? JSONEncoder().encode(hosts) else { return false }
        return write(data)
    }

    /// Writes raw bytes to this vault's Keychain item (also used by Debug test seeding).
    func write(_ data: Data) -> Bool {
        let new: [CFString: Any] = [kSecValueData: data, kSecAttrAccessible: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
        let code = SecItemUpdate(item as CFDictionary, new as CFDictionary)
        return code == errSecSuccess || code == errSecItemNotFound && SecItemAdd(item.merging(new) { $1 } as CFDictionary, nil) == errSecSuccess
    }

    /// Removes the Keychain item so a corrupt item can be explicitly cleared.
    func clear() -> Bool {
        let code = SecItemDelete(item as CFDictionary)
        return code == errSecSuccess || code == errSecItemNotFound
    }
}

/// When you last looked in Greenlight, kept in the Keychain group the app and widget already share so no App Group entitlement is needed.
struct LastLooked: Sendable {
    var account = "last-looked"
    private var item: [CFString: Any] { [kSecClass: kSecClassGenericPassword, kSecAttrService: "greenlight", kSecAttrAccount: account] }

    func load() -> Date? {
        var out: CFTypeRef?
        let code = SecItemCopyMatching(item.merging([kSecReturnData: true]) { $1 } as CFDictionary, &out)
        guard code == errSecSuccess, let data = out as? Data,
              let secs = try? JSONDecoder().decode(Double.self, from: data), secs.isFinite, secs > 0 else { return nil }
        return Date(timeIntervalSince1970: secs)
    }

    @discardableResult func record(at now: Date = .now) -> Bool {
        guard let data = try? JSONEncoder().encode(now.timeIntervalSince1970) else { return false }
        let new: [CFString: Any] = [kSecValueData: data, kSecAttrAccessible: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
        let code = SecItemUpdate(item as CFDictionary, new as CFDictionary)
        return code == errSecSuccess || code == errSecItemNotFound && SecItemAdd(item.merging(new) { $1 } as CFDictionary, nil) == errSecSuccess
    }

    func since(now: Date = .now) -> Date { load() ?? now.addingTimeInterval(-86_400) }

    /// Whether leaving the active app should advance the shared "since you last looked" baseline.
    static func shouldRecord(wasActive: Bool, nowActive: Bool, locked: Bool) -> Bool {
        wasActive && !nowActive && !locked
    }

    /// Whether unlocking the app should initialize the baseline when none has been recorded yet.
    static func shouldRecordOnUnlock(wasLocked: Bool, nowLocked: Bool, existing: @autoclosure () -> Date?) -> Bool {
        wasLocked && !nowLocked && existing() == nil
    }

    @discardableResult func clear() -> Bool {
        let code = SecItemDelete(item as CFDictionary)
        return code == errSecSuccess || code == errSecItemNotFound
    }
}
