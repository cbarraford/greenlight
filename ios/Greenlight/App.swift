import Security
import SwiftUI

@main struct GreenlightApp: App {
    static let store = makeStore()  // a push can start the app with no screen to own one
    @UIApplicationDelegateAdaptor private var push: Push

    var body: some Scene {
        WindowGroup { Root(push: push).environment(GreenlightApp.store).preferredColorScheme(GreenlightApp.look) }
    }

    /// A UI test's launch argument: `-poll 600` is "600". Nothing in a release build.
    static func argument(_ name: String) -> String? {
        #if DEBUG
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "-" + name), args.count > i + 1 { return args[i + 1] }
        #endif
        return nil
    }

    private static var look: ColorScheme? { argument("look").map { $0 == "dark" ? .dark : .light } }

    private static func makeStore() -> Store {
        #if DEBUG && targetEnvironment(simulator)
        if argument("fresh") != nil { _ = Vault().save([]) }  // the notification tests need the one the widget and Notify read
        #endif
        guard let vault = argument("vault") else { return Store() }
        Push.on = false
        let account = "test-" + vault
        #if DEBUG
        if argument("corrupt") == "1" {
            let query: [CFString: Any] = [kSecClass: kSecClassGenericPassword, kSecAttrService: "greenlight", kSecAttrAccount: account]
            let bad: [CFString: Any] = [kSecValueData: Data("not-valid-json{".utf8), kSecAttrAccessible: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
            if SecItemUpdate(query as CFDictionary, bad as CFDictionary) == errSecItemNotFound {
                SecItemAdd(query.merging(bad) { $1 } as CFDictionary, nil)
            }
        }
        #endif
        return Store(vault: Vault(account: account), every: .seconds(argument("poll").flatMap(Int.init) ?? 4))  // never the real pairings
    }
}

enum Screen: Hashable {
    case answer(String)  // Store.Asked.id
    case hosts
}

/// A pairing to confirm: from a link, or empty to type one in.
struct PairRequest: Identifiable {
    let id = UUID()
    var link: PairLink?
}

struct Root: View {
    @Environment(Store.self) private var store
    @Environment(\.scenePhase) private var phase
    let push: Push
    @State private var path: [Screen] = []
    @State private var pairing: PairRequest?

    var body: some View {
        NavigationStack(path: $path) {
            Loft(path: $path) { pairing = PairRequest() }
                .navigationDestination(for: Screen.self) { screen in
                    switch screen {
                    case .answer(let id): Answer(id: id)
                    case .hosts: Hosts { pairing = PairRequest() }
                    }
                }
        }
        .tint(.goInk)
        .sheet(item: $pairing) { Pair(link: $0.link) }
        .task(id: phase) { if phase == .active { await store.follow() } }
        .task(id: "\(phase) \(store.hosts.count)") {
            guard phase == .active else { return }
            await push.register()
            await store.syncAway()
        }
        .onChange(of: store.asked.map(\.id) + (store.loading ? ["loading"] : [])) { Task { await push.tidy() } }
        .onChange(of: store.opened, initial: true) {
            guard let id = store.opened else { return }
            (path, store.opened) = ([.answer(id)], nil)
        }
        .onOpenURL { url in if !store.pairing, let link = PairLink(url) { pairing = PairRequest(link: link) } }  // never pairs by itself: any web page can open a link
    }
}
