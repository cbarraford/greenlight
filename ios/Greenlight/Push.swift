import SwiftUI
import UIKit
@preconcurrency import UserNotifications
import WidgetKit

/// The app's side of notifications: asks to send them, tells each host where to, and answers from their buttons.
@MainActor final class Push: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate {
    static var on = true  // off in UI tests that aren't about notifications
    @AppStorage(Chief.chosenKey) private var chief = ""  // read as it is now: the tab's own copy updates only once it's drawn
    private var store: Store { GreenlightApp.store }
    /// The host whose Chief is on the screen, by this phone's id there.
    func shown(_ store: Store) -> String? { store.floor == .chief ? store.chiefHost(chief)?.host.device : nil }

    func application(_: UIApplication, didFinishLaunchingWithOptions _: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        UNUserNotificationCenter.current().delegate = self
        store.watched = { UIApplication.shared.applicationState == .active }
        #if DEBUG && targetEnvironment(simulator)
        if let from = GreenlightApp.argument("pushes").flatMap(URL.init) { Task { await collect(from) } }
        #endif
        return true
    }

    /// Off in UI tests that need the real vault for widgets without prompting for notification permission.
    static func wantsRegistration(enabled: Bool = on, argument: String? = GreenlightApp.argument("notifications")) -> Bool {
        enabled && argument != "off"
    }

    /// Asks once there's a host to hear from, and tells the hosts whenever the app opens: tokens change, and so do the hosts.
    func register() async {
        guard Push.wantsRegistration(), !store.hosts.isEmpty else { return }
        let ok = (try? await UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge])) ?? false
        store.muted = !ok
        if ok { UIApplication.shared.registerForRemoteNotifications() } else { await tell("") }
    }

    func application(_: UIApplication, didRegisterForRemoteNotificationsWithDeviceToken data: Data) {
        Task { await tell(data.map { String(format: "%02x", $0) }.joined()) }
    }

    private func tell(_ token: String) async {
        let to = API.PushTarget(token: token, topic: Bundle.main.bundleIdentifier ?? "", sandbox: Push.sandbox)
        await withTaskGroup { group in
            for h in store.hosts.map(\.host) { group.addTask { try? await API.push(h, to: to) } }
        }
    }

    /// Which of Apple's two push servers knows this build: a profile for development says so, and TestFlight and the App Store ship none.
    private static let sandbox: Bool = {
        #if targetEnvironment(simulator)
        return true
        #else
        guard let url = Bundle.main.url(forResource: "embedded", withExtension: "mobileprovision"), let data = try? Data(contentsOf: url) else { return false }
        return String(decoding: data, as: UTF8.self).contains(/<key>aps-environment<\/key>\s*<string>development<\/string>/)
        #endif
    }()

    /// The badge, the notifications and the widget, brought in line with what the store knows.
    func tidy(closed: [String: Set<String>] = [:]) async {
        // started by a push before the iPhone's first unlock, it can't read its pairings yet: that isn't having none
        guard Push.on, !store.hosts.isEmpty || UIApplication.shared.isProtectedDataAvailable else { return }
        // Ask WidgetKit before any await: leaving the app right after a question settles can suspend the task before a trailing reload runs.
        WidgetCenter.shared.reloadAllTimelines()
        let known = store.hosts.filter { $0.trouble == nil && $0.fresh }
        await Alerts.clear(open: Dictionary(known.map { ($0.host.device, $0.questions) }) { a, _ in a }, closed: closed, paired: Set(store.hosts.map(\.host.device)),
                           held: Set(store.held.compactMap { h in store.hosts.first { $0.id == h.host }.map { Alerts.waitingID($0.host.device, h.q.id) } }),
                           chief: UIApplication.shared.applicationState == .active ? shown(store) : nil)
        if let n = store.count { try? await UNUserNotificationCenter.current().setBadgeCount(n) }
    }

    // ---- what comes in

    /// A silent push: questions this phone was told about have closed.
    func application(_: UIApplication, didReceiveRemoteNotification info: [AnyHashable: Any]) async -> UIBackgroundFetchResult {
        let closed = [info["host"] as? String ?? "": Set(info["closed"] as? [String] ?? [])]
        await store.refreshQuestions()
        await tidy(closed: closed)
        rest()
        return .newData
    }

    /// What was asked in the background is soon old: until the app has asked again, nothing on it counts as settled.
    private func rest() { if UIApplication.shared.applicationState != .active { store.rest() } }

    #if DEBUG && targetEnvironment(simulator)
    /// Pushes in UI tests: `simctl push` starts no extension and wakes the app only sometimes, so the app collects them from
    /// tests/ios_fixture.py, for as long as iOS lets it run in the background, and does Notify's part too.
    private func collect(_ from: URL) async {
        nonisolated(unsafe) var time = UIBackgroundTaskIdentifier.invalid
        time = UIApplication.shared.beginBackgroundTask { MainActor.assumeIsolated { UIApplication.shared.endBackgroundTask(time) } }
        var r = URLRequest(url: from.appending(path: "collect"))
        (r.httpMethod, r.httpBody) = ("POST", Data("{}".utf8))
        while true {
            if let data = try? await URLSession.shared.data(for: r).0,
               let all = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["pushes"] as? [[String: Any]] {
                for info in all { await take(info) }
            }
            try? await Task.sleep(for: .milliseconds(300))
        }
    }

    private func take(_ info: [String: Any]) async {
        guard let alert = (info["aps"] as? [String: Any])?["alert"] as? [String: String] else {
            _ = await application(.shared, didReceiveRemoteNotification: info)
            return
        }
        let c = UNMutableNotificationContent()
        (c.title, c.body, c.sound) = (alert["title"] ?? "", alert["body"] ?? "", .default)
        c.userInfo = info.filter { $0.key != "aps" }
        await Alerts.fill(c, hosts: store.hosts.map(\.host))
        try? await UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: UUID().uuidString, content: c, trigger: nil))
    }
    #endif

    /// No banner over an app in use: the Loft shows the question. iOS also asks this while the app is on its way out, as the iPhone
    /// locks, and then it has to show. Either way it stays in Notification Center until it's settled (`tidy`).
    nonisolated func userNotificationCenter(_: UNUserNotificationCenter, willPresent _: UNNotification, withCompletionHandler done: @escaping (UNNotificationPresentationOptions) -> Void) {
        nonisolated(unsafe) let done = done
        Task { @MainActor in done(UIApplication.shared.applicationState == .active ? .list : [.banner, .list, .sound]) }
    }

    nonisolated func userNotificationCenter(_: UNUserNotificationCenter, didReceive r: UNNotificationResponse, withCompletionHandler done: @escaping () -> Void) {
        let about = Alerts.About(r.notification.request.content.userInfo), action = r.actionIdentifier, typed = (r as? UNTextInputNotificationResponse)?.userText
        nonisolated(unsafe) let done = done
        Task { @MainActor in
            await act(action, typed, about)
            done()
        }
    }

    private func act(_ action: String, _ typed: String?, _ about: Alerts.About) async {
        guard let host = store.hosts.first(where: { $0.host.device == about.device })?.host else { return }
        if action == Alerts.remind { return await Alerts.remindLater(about, after: GreenlightApp.argument("remind").flatMap(TimeInterval.init) ?? 3600) }
        let words = action == Alerts.reply ? (typed ?? "").trimmingCharacters(in: .whitespacesAndNewlines) : action.hasPrefix(Alerts.answer) ? String(action.dropFirst(Alerts.answer.count)) : ""
        guard !words.isEmpty, let q = about.question else {
            if about.chief { store.lookAtChief(host.id) } else if let id = about.id {
                store.doubt(host.id, unlessKnown: id)
                store.opened = Store.Asked.id(host, id)
            }
            return await store.refreshQuestions(host)
        }
        if let why = Lock.refusal { return await Alerts.notSent(about, why: why) }
        defer { rest() }
        let a = Store.Asked(host: host, q: q)
        if !store.asked.contains(where: { $0.id == a.id }) { await store.refreshQuestions(host) }  // it came while the app was closed or asleep
        let settled = await store.answer(a, words)
        if store.held.contains(where: { $0.id == a.id }) {
            await Alerts.waiting(about, host: host.name)
            return await tidy()
        }
        guard settled else { return await Alerts.notSent(about, why: store.why(a)) }
        await store.refreshQuestions()  // what the app last knew may be hours old, and `tidy` goes by it
        await tidy(closed: [about.device: [q.id]])
    }
}
