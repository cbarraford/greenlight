import SwiftUI

@main struct GreenlightApp: App {
    @State private var store = GreenlightApp.makeStore()

    init() { Lock.shared.start() }

    var body: some Scene {
        WindowGroup { Root().environment(store).preferredColorScheme(GreenlightApp.look) }
    }

    /// A UI test's launch argument: `-poll 600` is "600". Nothing in a release build.
    static func argument(_ name: String) -> String? {
        #if DEBUG
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "-" + name), args.count > i + 1 { return args[i + 1] }
        #endif
        return nil
    }

    static var look: ColorScheme? { argument("look").map { $0 == "dark" ? .dark : .light } }

    private static func makeStore() -> Store {
        guard let vault = argument("vault") else { return Store() }
        let storeVault = Vault(account: "test-" + vault)
        #if DEBUG
        if argument("corrupt") == "1" { _ = storeVault.write(Data("not-valid-json{".utf8)) }
        #endif
        return Store(vault: storeVault, every: .seconds(argument("poll").flatMap(Int.init) ?? 4))  // never the real pairings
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
        .onOpenURL { url in if !store.pairing, let link = PairLink(url) { pairing = PairRequest(link: link) } }  // never pairs by itself: any web page can open a link
    }
}
