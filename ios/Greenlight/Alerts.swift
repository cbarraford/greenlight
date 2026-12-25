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
        init(_ info: [AnyHashable: Any]) {
            device = info["host"] as? String ?? ""
            chief = info["chief"] is String
            id = (info["question"] ?? info["chief"]) as? String
            question = (info["ask"] as? String).flatMap { try? JSONDecoder().decode(Question.self, from: Data($0.utf8)) }
        }

        /// Whether there's nothing left to do about it (`clear`).
        func settled(open: [String: Set<String>], closed: Set<String>, paired: Set<String>, chief at: String?) -> Bool {
            guard paired.contains(device) else { return true }
            guard let id else { return open[device]?.isEmpty ?? false }
            if chief { return at == device || closed.contains(id) }
            return closed.contains(id) || !(open[device]?.contains(id) ?? true)
        }
    }

    /// Fills in a push. Left as it came, "Something needs your answer", when its host can't be reached.
    static func fill(_ c: UNMutableNotificationContent, hosts: [Host]?) async {
        let about = About(c.userInfo), lists = await API.questions(hosts ?? [], first: about.device)
        guard let (host, found) = lists.first(where: { $0.host.device == about.device }), let open = found else { return }
        if lists.allSatisfy({ $0.questions != nil }) { c.badge = lists.reduce(0) { $0 + ($1.questions?.count ?? 0) } as NSNumber }  // not a count that leaves a host out
        if lists.count > 1 { c.subtitle = host.name }
        if about.chief { return }  // its words are already all there is to say
        guard let id = about.id else {
            if !open.isEmpty { (c.title, c.body) = (Question.count(open.count), open.prefix(2).map(\.question).joined(separator: "\n")) }
            return
        }
        guard let q = open.first(where: { $0.id == id }) else {
            (c.title, c.body, c.sound) = ("Already settled", "This question was answered while the notification was on its way.", nil)
            return
        }
        await show(q, in: c)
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

    /// Takes down what's settled, or from a host no longer `paired`. `open`: the ids still open on each host that answered, by this phone's id there.
    /// `chief`: the host whose Chief you're looking at, so what that one waits for is on the screen.
    static func clear(open: [String: Set<String>], closed: Set<String> = [], paired: Set<String>, chief: String? = nil) async {
        func settled(_ r: UNNotificationRequest) -> Bool { About(r.content.userInfo).settled(open: open, closed: closed, paired: paired, chief: chief) }
        center.removeDeliveredNotifications(withIdentifiers: await center.deliveredNotifications().map(\.request).filter(settled).map(\.identifier))
        center.removePendingNotificationRequests(withIdentifiers: await center.pendingNotificationRequests().filter(settled).map(\.identifier))
    }
}
