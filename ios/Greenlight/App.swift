import SwiftUI

@main struct GreenlightApp: App {
    static let store = makeStore()  // a push can start the app with no screen to own one
    /// What @AppStorage keeps. The app's own, or a UI test's: the last test's project and List aren't this one's.
    private static let kept = UserDefaults(suiteName: argument("vault").map { "test-" + $0 }) ?? UserDefaults()
    @UIApplicationDelegateAdaptor private var push: Push

    init() {  // the count on Loft is of things that need you, so it isn't the system's red
        let bar = UITabBarAppearance()
        for item in [bar.stackedLayoutAppearance, bar.inlineLayoutAppearance, bar.compactInlineLayoutAppearance] {
            for state in [item.normal, item.selected] {
                state.badgeBackgroundColor = UIColor(Color(DS.Palette.statusNeedsSolid))
                state.badgeTextAttributes = [.foregroundColor: UIColor(Color(DS.Palette.statusNeedsOnSolid))]
            }
        }
        (UITabBar.appearance().standardAppearance, UITabBar.appearance().scrollEdgeAppearance) = (bar, bar)
    }

    var body: some Scene {
        WindowGroup {
            Root(push: push).environment(GreenlightApp.store).defaultAppStorage(GreenlightApp.kept).preferredColorScheme(GreenlightApp.look)
        }
    }

    /// A UI test's launch argument: `-poll 600` is "600". Nothing in a release build.
    nonisolated static func argument(_ name: String) -> String? {
        #if DEBUG
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "-" + name), args.count > i + 1 { return args[i + 1] }
        #endif
        return nil
    }

    static var look: ColorScheme? { argument("look").map { $0 == "dark" ? .dark : .light } }

    private static func makeStore() -> Store {
        #if DEBUG && targetEnvironment(simulator)
        if argument("fresh") != nil {  // the notification tests need the one the widget and Notify read
            _ = Vault().save([])
            try? FileManager.default.removeItem(at: Known().root)
        }
        #endif
        guard let vault = argument("vault") else { return Store() }
        Push.on = false
        let account = "test-" + vault
        let storeVault = Vault(account: account)
        #if DEBUG
        if argument("corrupt") == "1" { _ = storeVault.write(Data("not-valid-json{".utf8)) }
        #endif
        return Store(vault: storeVault, known: Known(name: account), every: .seconds(argument("poll").flatMap(Int.init) ?? 4))  // never the real pairings
    }
}

enum Screen: Hashable {
    case answer(String)  // Store.Asked.id
    case hosts
    case space(Place), terminal(Place)
}

enum Floor: Hashable { case loft, center, chief }

/// A pairing to confirm: from a link, or empty to type one in.
struct PairRequest: Identifiable {
    let id = UUID()
    var link: PairLink?
}

struct Root: View {
    @Environment(Store.self) private var store
    @Environment(\.scenePhase) private var phase
    let push: Push
    @State private var loft: [Screen] = []
    @State private var center: [Screen] = []
    @State private var pairing: PairRequest?

    var body: some View {
        @Bindable var store = store
        TabView(selection: $store.floor) {
            Tab(value: Floor.loft) { stack($loft) { Loft(path: $loft) { pairing = PairRequest() } } } label: { name("Loft", "bolt") }
                .badge(store.asked.count)
            Tab(value: Floor.center) { stack($center) { Center(path: $center) { pairing = PairRequest() } } } label: { name("Center", "hex") }
            Tab(value: Floor.chief) { NavigationStack { Chief { pairing = PairRequest() }.endAtTabBar() } } label: { name("Chief", "chat") }
        }
        .tint(.goInk)
        .sheet(item: $pairing) { Pair(link: $0.link) }
        .task(id: phase) { if phase == .active { await store.follow() } }
        .task(id: "\(phase) \(store.reached)") {  // again for a host just paired, or back after it couldn't be told
            guard phase == .active, !store.reached.isEmpty else { return }
            await push.register()
            await store.syncAway()
        }
        .onChange(of: store.shown) { Task { await push.tidy() } }
        .onChange(of: store.floor) { Task { await push.tidy() } }
        .onChange(of: store.opened, initial: true) {
            guard let id = store.opened else { return }
            (store.floor, loft, store.opened) = (.loft, [.answer(id)], nil)
        }
        .onOpenURL { url in if !store.pairing, let link = PairLink(url) { pairing = PairRequest(link: link) } }  // never pairs by itself: any web page can open a link
    }

    private func name(_ words: String, _ icon: String) -> some View { Label { Text(words) } icon: { Image(ds: icon, size: 24) } }

    private func stack(_ path: Binding<[Screen]>, @ViewBuilder _ home: () -> some View) -> some View {
        NavigationStack(path: path) {
            home().endAtTabBar().navigationDestination(for: Screen.self) { screen in
                switch screen {
                case .answer(let id): Answer(id: id, path: path).id(id).endAtTabBar()  // each question starts with no words of its own
                case .hosts: Hosts { pairing = PairRequest() }.endAtTabBar()
                case .space(let place): Workspace(place: place, path: path) { pairing = PairRequest() }.endAtTabBar()
                case .terminal(let place): Terminal(place: place).endAtTabBar(.sunken)
                }
            }
        }
    }
}

private extension View {
    /// Stops each page above the floating tab bar so nothing scrolls behind its glass, while keeping `fill` behind and beside the bar.
    func endAtTabBar(_ fill: Color = .canvas) -> some View {
        scrollEdgeEffectHidden(true, for: .bottom)
            .clipped()
            .padding(.bottom, 1)
            .background(fill)
    }
}
