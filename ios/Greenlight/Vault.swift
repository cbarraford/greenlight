import Foundation
import Security

/// The paired hosts and their tokens: one Keychain item, on this phone only, never in a backup or iCloud.
struct Vault {
    var account = "hosts"

    private var item: [CFString: Any] { [kSecClass: kSecClassGenericPassword, kSecAttrService: "greenlight", kSecAttrAccount: account] }

    func load() -> [Host] {
        var out: CFTypeRef?
        guard SecItemCopyMatching(item.merging([kSecReturnData: true]) { $1 } as CFDictionary, &out) == errSecSuccess, let data = out as? Data else { return [] }
        return (try? JSONDecoder().decode([Host].self, from: data)) ?? []
    }

    /// Whether they were kept.
    func save(_ hosts: [Host]) -> Bool {
        guard let data = try? JSONEncoder().encode(hosts) else { return false }
        let new: [CFString: Any] = [kSecValueData: data, kSecAttrAccessible: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
        let code = SecItemUpdate(item as CFDictionary, new as CFDictionary)
        return code == errSecSuccess || code == errSecItemNotFound && SecItemAdd(item.merging(new) { $1 } as CFDictionary, nil) == errSecSuccess
    }
}
