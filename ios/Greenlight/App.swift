import SwiftUI
import WidgetKit

@main struct GreenlightApp: App {
    static let store = makeStore()  // a push can start the app with no screen to own one
    @UIApplicationDelegateAdaptor private var push: Push

    init() {
        if GreenlightApp.still { UIView.setAnimationsEnabled(false) }
        Lock.shared.start()
        // the count on Loft is of things that need you, so it isn't the system's red
        let bar = UITabBarAppearance()  // the floating bar ignores UITabBarItem's own badge colour
        for item in [bar.stackedLayoutAppearance, bar.inlineLayoutAppearance, bar.compactInlineLayoutAppearance] {
            for state in [item.normal, item.selected, item.focused] {
                state.badgeBackgroundColor = UIColor(Color(DS.Palette.statusNeedsSolid))
                state.badgeTextAttributes = [.foregroundColor: UIColor(Color(DS.Palette.statusNeedsOnSolid))]
            }
        }
        (UITabBar.appearance().standardAppearance, UITabBar.appearance().scrollEdgeAppearance) = (bar, bar)
    }

    var body: some Scene {
        WindowGroup { Root(push: push).environment(GreenlightApp.store).preferredColorScheme(GreenlightApp.look).transaction { if GreenlightApp.still { $0.disablesAnimations = true } } }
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

    static let still = argument("still") != nil  // nothing moves: XCTest waits for each animation to end

    static let runwayDefaults: UserDefaults? = argument("vault").flatMap { UserDefaults(suiteName: "test-runway-" + $0) }

    private static func makeStore() -> Store {
        #if DEBUG && targetEnvironment(simulator)
        if argument("fresh") != nil {  // the notification tests need the one the widget and Notify read
            _ = Vault().save([])
            try? FileManager.default.removeItem(at: Known().root)
        }
        #endif
        guard let vault = argument("vault") else { return Store() }
        Push.on = false
        let storeVault = Vault(account: "test-" + vault)
        #if DEBUG
        if argument("corrupt") == "1" { _ = storeVault.write(Data("not-valid-json{".utf8)) }
        #endif
        return Store(vault: storeVault, known: Known(name: "test-" + vault), every: .seconds(argument("poll").flatMap(Double.init) ?? 4))  // never the real pairings
    }
}

enum Screen: Hashable {
    case answer(String, everyProject: Bool = false)  // Store.Asked.id; whether "Later" goes on past the project filter
    case goal(String)    // Goal.id
    case hosts
    case space(Place), terminal(Place)
}

enum Floor: Hashable { case loft, runway, center, chief }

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
    @State private var runway: [Screen] = []
    @State private var center: [Screen] = []
    @State private var pairing: PairRequest?
    @AppStorage(Chief.chosenKey) private var chiefHost = ""

    var body: some View {
        @Bindable var store = store
        let reachable = store.reachable(active: phase == .active)
        TabView(selection: $store.floor) {
            Tab(value: Floor.loft) { stack($loft) { Loft(path: $loft) { pairing = PairRequest() } } } label: { name("Loft", "bolt") }
                .badge(store.asked.count)
            Tab(value: Floor.runway) { stack($runway) { Runway(path: $runway) { pairing = PairRequest() } } } label: { name("Runway", "ci") }
            Tab(value: Floor.center) { stack($center) { Center(path: $center) { pairing = PairRequest() } } } label: { name("Center", "hex") }
            Tab(value: Floor.chief) { NavigationStack { Chief { pairing = PairRequest() } } } label: { name("Chief", "chat") }
        }
        .tint(.goInk)
        .sheet(item: $pairing) { Pair(link: $0.link) }
        .task(id: phase) {
            if phase == .active { await store.follow() }
        }
        .onChange(of: phase) { was, now in
            if GreenlightApp.argument("vault") == nil,
               LastLooked.shouldRecord(wasActive: was == .active, nowActive: now == .active, locked: Lock.shared.isShut),
               LastLooked().record() {
                WidgetCenter.shared.reloadTimelines(ofKind: "runway")
            }
        }
        .onChange(of: Lock.shared.isShut) { was, now in
            if GreenlightApp.argument("vault") == nil,
               LastLooked.shouldRecordOnUnlock(wasLocked: was, nowLocked: now, existing: LastLooked().load()),
               LastLooked().record() {
                WidgetCenter.shared.reloadTimelines(ofKind: "runway")
            }
        }
        .task(id: Lock.shared.isShut ? [] : reachable) {  // a host just paired, or back after it was away, hears it too
            guard !Lock.shared.isShut, !reachable.isEmpty else { return }  // iOS's question about notifications would come up over the lock
            await push.register()
            await store.syncAway()
        }
        .onChange(of: store.shown) { Task { await push.tidy() } }
        // asked for while the app is open: iOS can suspend it before the `tidy` of going to the background gets that far
        .onChange(of: store.hosts.map(\.boardPage.page)) {
            if GreenlightApp.argument("vault") == nil { WidgetCenter.shared.reloadTimelines(ofKind: CenterGlance.widgetKind) }
        }
        .onChange(of: "\(store.floor) \(chiefHost)") { Task { await push.tidy() } }
        .onChange(of: store.opened, initial: true) {
            guard let id = store.opened else { return }
            (store.floor, loft, store.opened) = (.loft, [.answer(id)], nil)
        }
        .onChange(of: store.route, initial: true) {
            guard let target = store.route else { return }
            store.route = nil
            switch target {
            case .loft: (store.floor, loft) = (.loft, [])
            case .center: (store.floor, center) = (.center, [])
            case .answer(let id): (store.floor, loft) = (.loft, [.answer(id)])
            case .space(let place): (store.floor, center) = (.center, [.space(place)])
            }
        }
        .onOpenURL { url in
            if !store.pairing, let link = PairLink(url) { pairing = PairRequest(link: link) }  // never pairs by itself: any web page can open a link
            else if let link = AppLink(url) {
                if let host = store.open(link) { Task { await store.refreshQuestions(host) } }
            }
        }
    }

    private func name(_ words: String, _ icon: String) -> some View { Label { Text(words) } icon: { Image(ds: icon, size: 24) } }

    private func stack(_ path: Binding<[Screen]>, @ViewBuilder _ home: () -> some View) -> some View {
        NavigationStack(path: path) {
            home().overlay(alignment: .bottom) {  // the page ends at the tab bar: its glass would show the words under it, blurred and unreadable
                Color.canvas.frame(height: 0).background(Color.canvas, ignoresSafeAreaEdges: .bottom).accessibilityHidden(true)
            }
            .navigationDestination(for: Screen.self) { screen in
                Group {
                    switch screen {
                    case .answer(let id, let every): Answer(id: id, everyProject: every, path: path).id(id)  // each question starts with no words of its own
                    case .goal(let id): GoalPage(id: id, path: path)
                    case .hosts: Hosts { pairing = PairRequest() }
                    case .space(let place): Workspace(place: place, path: path) { pairing = PairRequest() }.id(place)  // a widget can swap one for another: no page or words of the last one
                    case .terminal(let place): Terminal(place: place)
                    }
                }
                .toolbar(.hidden, for: .tabBar)  // its own buttons sit at the bottom, and at big text sizes both don't fit
            }
        }
    }
}
