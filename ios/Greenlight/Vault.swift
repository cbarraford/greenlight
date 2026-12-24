import Foundation
import Security

/// Persistence contract for paired hosts, backed by Keychain in `Vault`.
protocol HostVault: Sendable {
    func load() -> Result<[Host], Vault.LoadError>
    func save(_ hosts: [Host]) -> Bool
}

/// The paired hosts and their tokens: one Keychain item, on this phone only, never in a backup or iCloud.
struct Vault: HostVault {
    enum LoadError: Error, Equatable, Sendable {
        case unavailable  // Keychain couldn't be read right now (e.g., locked before first unlock)
        case corrupt      // stored bytes aren't a valid host list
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
        let new: [CFString: Any] = [kSecValueData: data, kSecAttrAccessible: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
        let code = SecItemUpdate(item as CFDictionary, new as CFDictionary)
        return code == errSecSuccess || code == errSecItemNotFound && SecItemAdd(item.merging(new) { $1 } as CFDictionary, nil) == errSecSuccess
    }
}
