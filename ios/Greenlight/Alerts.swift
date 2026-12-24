import Foundation
@preconcurrency import UserNotifications

/// Notifications about questions. A push only names its question (scripts/phone_push.py): the Notify extension fetches the words from
/// the host and adds a button for each answer, and the app does what a button says.
enum Alerts {
    static let remind = "remind", reply = "reply", answer = "answer:"
    private static var center: UNUserNotificationCenter { .current() }

    /// What a notification is about: the host that sent it, by this phone's id there, and the question as it was shown.
    struct About: Sendable {
        let device: String, id: String?, question: Question?
        let chief: Bool  // Chief waits for an OK on this phone: `id` is that message's, not a question's
        let several: Set<String>  // the questions of a push about more than one
        init(_ info: [AnyHashable: Any]) {
            device = info["host"] as? String ?? ""
            chief = info["chief"] is String
            id = (info["question"] ?? info["chief"]) as? String
            several = Set(info["questions"] as? [String] ?? [])
            question = (info["ask"] as? String).flatMap { try? JSONDecoder().decode(Question.self, from: Data($0.utf8)) }
        }
    }

    /// Fills in a push. Left as it came, "Something needs your answer", when its host can't be reached.
    static func fill(_ c: UNMutableNotificationContent, hosts: [Host]?) async {
        let about = About(c.userInfo), (glance, lists, whole) = await Glance.ask(hosts, first: about.device)
        if whole, let n = glance.count { c.badge = n as NSNumber }
        guard let (host, found) = lists.first(where: { $0.host.device == about.device }), let open = found else { return }
        if lists.count > 1 { c.subtitle = host.name }
        if about.chief { return }  // its words are already all there is to say
        guard let id = about.id else {
            let left = open.filter { about.several.contains($0.id) }
            if left.isEmpty { (c.title, c.body, c.sound) = ("Already settled", "These questions were answered while the notification was on its way.", nil) } else { show(left, in: c) }
            return
        }
        guard let q = open.first(where: { $0.id == id }) else {
            (c.title, c.body, c.sound) = ("Already settled", "This question was answered while the notification was on its way.", nil)
            return
        }
        await show(q, in: c)
    }

    private static func show(_ several: [Question], in c: UNMutableNotificationContent) {
        (c.title, c.body) = (Question.count(several.count), several.prefix(2).map(\.question).joined(separator: "\n"))
        c.userInfo["questions"] = several.map(\.id)
    }

    static func show(_ q: Question, in c: UNMutableNotificationContent) async {
        (c.title, c.body) = (q.headline, q.question)
        c.userInfo["ask"] = (try? JSONEncoder().encode(q)).map { String(decoding: $0, as: UTF8.self) }
        let open = q.options.filter { $0.held == nil }
        if open.isEmpty, q.typed_held != nil { c.body += "\n\(q.options.first?.held ?? "Answer it on your Mac.")" }
        // the phone must be unlocked to answer, not to be reminded
        let actions = open.prefix(2).map { UNNotificationAction(identifier: answer + $0.label, title: $0.label, options: .authenticationRequired) }
            + (q.typed_held == nil ? [UNTextInputNotificationAction(identifier: reply, title: "Reply…", options: .authenticationRequired, textInputButtonTitle: "Send", textInputPlaceholder: "Your answer")] : [])
            + [UNNotificationAction(identifier: remind, title: "Remind me in an hour")]
        let id = "question " + q.seen
        // ponytail: two pushes handled at the same moment can drop one's buttons; its notification still opens the question
        let used = Set(await center.deliveredNotifications().map(\.request.content.categoryIdentifier) + center.pendingNotificationRequests().map(\.content.categoryIdentifier))
        let kept = await center.notificationCategories().filter { used.contains($0.identifier) && $0.identifier != id }
        center.setNotificationCategories(kept.union([UNNotificationCategory(
            identifier: id, actions: actions, intentIdentifiers: [], hiddenPreviewsBodyPlaceholder: "Something needs your answer.")]))
        _ = await center.notificationCategories()  // waits until they're saved: the notification shows as soon as this returns
        c.categoryIdentifier = id
    }

    /// The same question again in an hour, unless it's settled by then (`clear`).
    static func remindLater(_ about: About, after: TimeInterval = 3600) async {
        guard let q = about.question else { return }
        let c = UNMutableNotificationContent()
        c.userInfo = ["host": about.device, "question": q.id]
        c.sound = .default
        await show(q, in: c)
        c.subtitle = "Your reminder from an hour ago"
        try? await center.add(UNNotificationRequest(identifier: "remind \(about.device) \(q.id)", content: c, trigger: UNTimeIntervalNotificationTrigger(timeInterval: after, repeats: false)))
    }

    /// An answer given on a notification that didn't count.
    static func notSent(_ about: About, why: String) async { await tell(about, "Your answer wasn't recorded", why) }

    /// One that's held because its host can't be reached.
    static func waiting(_ about: About, host: String) async {
        await tell(about, "Your answer isn't sent yet", "Greenlight can't reach \(host). Open it when you're back, and the answer goes if the question is still open.")
    }

    private static func tell(_ about: About, _ title: String, _ body: String) async {
        let c = UNMutableNotificationContent()
        c.userInfo = ["host": about.device, "question": about.id ?? ""]
        (c.title, c.body, c.sound) = (title, body, .default)
        try? await center.add(UNNotificationRequest(identifier: "not sent \(about.device) \(about.id ?? "")", content: c, trigger: nil))
    }

    /// What a notification is about that still needs you, by its host's list, or by what it said has `closed` when that can't be had. None once its host isn't `paired`.
    static func left(_ a: About, open: [String: [Question]], closed: [String: Set<String>], paired: Set<String>, chief: Bool = false) -> Set<String> {
        guard paired.contains(a.device) else { return [] }
        let ids = a.id.map { [$0] } ?? a.several
        if a.chief { return chief ? [] : ids.subtracting(closed[a.device] ?? []) }  // what it waits for is on no list
        return open[a.device].map { ids.intersection($0.map(\.id)) } ?? ids.subtracting(closed[a.device] ?? [])
    }

    /// A notification about several questions, now that only `left` are: without a sound, and without the badge it came with. nil: it's right as it is.
    static func trimmed(_ was: UNNotificationContent, to left: Set<String>, open: [Question]?) -> UNNotificationContent? {
        let about = About(was.userInfo)
        guard about.id == nil, !left.isEmpty, left.count < about.several.count, let c = was.mutableCopy() as? UNMutableNotificationContent else { return nil }
        if let open {
            show(open.filter { left.contains($0.id) }, in: c)
        } else {
            (c.title, c.body) = (Question.count(left.count), "Open Greenlight to see what's left.")
            c.userInfo["questions"] = left.sorted()
        }
        (c.sound, c.badge, c.interruptionLevel) = (nil, nil, .passive)
        return c
    }

    /// Takes down what's settled. `open`: the questions still open on each host that answered, by this phone's id there.
    /// `chief`: you're looking at Chief, so what it waits for is on the screen.
    static func clear(open: [String: [Question]], closed: [String: Set<String>] = [:], paired: Set<String>, chief: Bool = false) async {
        func left(_ about: About) -> Set<String> { Self.left(about, open: open, closed: closed, paired: paired, chief: chief) }
        for r in await center.deliveredNotifications().map(\.request) {
            let about = About(r.content.userInfo), left = left(about)
            if left.isEmpty {
                center.removeDeliveredNotifications(withIdentifiers: [r.identifier])
            } else if let c = trimmed(r.content, to: left, open: open[about.device]) { try? await center.add(UNNotificationRequest(identifier: r.identifier, content: c, trigger: nil)) }
        }
        center.removePendingNotificationRequests(withIdentifiers: await center.pendingNotificationRequests().filter { left(About($0.content.userInfo)).isEmpty }.map(\.identifier))
    }
}
