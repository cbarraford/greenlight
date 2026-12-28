import Foundation
import UserNotifications

// MARK: the one rule: only a question its host says can't wait notifies

/// The outbox's {"interrupt": record, "why", "stuck"} against real `ping` lines: silence without it, one notification with it.
func runInterruptUnitTests(check: (String, Bool) -> Void) {
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(identifier: "UTC") ?? .current
    func at(_ h: Int) -> Date { cal.date(from: DateComponents(year: 2026, month: 12, day: 15, hour: h)) ?? Date() }
    let keys = ["quiet", "bannerBudget", "alwaysInterrupt", AwayHours.enabledKey, AwayHours.startKey, AwayHours.endKey, AwayHours.interruptKey, AwayHours.migratedKey]
    let saved = keys.map { ($0, ud.object(forKey: $0)) }
    for k in keys { ud.removeObject(forKey: k) }
    let grace = Core.outboxGrace, priorSSH = sshOverride
    Core.outboxGrace = 0
    var clock = at(14)
    let c = Core(session: -9061)
    c.awayCalendar = cal; c.awayClock = { clock }
    defer {
        for (k, v) in saved { if let v { ud.set(v, forKey: k) } else { ud.removeObject(forKey: k) } }
        c.questions = []; c.resetBannerBudget(); Core.outboxGrace = grace; sshOverride = priorSSH
    }
    func reset() { c.questions = []; c.lastBanner = nil; c.retractedBannerIDs = []; c.missed = 0; c.resetBannerBudget() }
    func ask(_ key: String, _ rec: String, text: String = "Use the old API?") {
        c.ping(#"{"text": "\#(text)\nOptions: Yes | No", "key": "\#(key)", "record": "\#(rec)", "ws": ["\#(key)"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
    }
    func interrupt(_ rec: String, _ why: String, _ stuck: Int) { c.ping(#"{"interrupt": "\#(rec)", "why": "\#(why)", "stuck": \#(stuck)}"#) }
    func shown() -> String? { c.lastBanner?["questionID"] as? String }
    func open(_ key: String) -> [Question] { c.waiting.filter { $0.key == key } }

    // A question holding up only its own workspace: no notification, but counted and in the queue
    reset(); c.ping("#start 0"); ask("ws-a", "r1")
    check("interrupt: a question alone is silent, waits in the queue and counts on the menu bar",
          c.lastBanner == nil && open("ws-a").count == 1 && open("ws-a")[0].inQueue && c.appScopedBannerWaiting.count == 1 && c.missed == 1)

    // Its host says two workspaces are stuck behind it: one notification, naming them
    interrupt("r1", "blocking", 2)
    check("interrupt: two stuck workspaces make one notification that says so and opens the question",
          shown() == open("ws-a").first?.id.uuidString && open("ws-a").first?.bannerReason == "2 workspaces are stuck behind this"
          && open("ws-a").first?.bannerShortReason == "2 stuck behind it" && c.lastBanner?["passive"] == nil)

    // The one reminder: back again with the new count, and the question is still listed once
    c.lastBanner = nil; interrupt("r1", "reminder", 3)
    check("interrupt: the reminder comes back with the new count and lists the question once",
          shown() != nil && open("ws-a").count == 1 && open("ws-a")[0].bannerReason == "Still waiting: 3 workspaces are stuck behind this")

    // Wording at the edges, and a reason this app doesn't know
    check("interrupt: wording for one, none and a full stop",
          Interrupt(why: "blocking", stuck: 1)?.reason.banner == "1 workspace is stuck behind this"
          && Interrupt(why: "blocking", stuck: 0)?.reason.banner == "Work is stuck behind this"
          && Interrupt(why: "reminder", stuck: 0)?.reason.banner == "Still waiting: work is stuck behind this"
          && Interrupt(why: "stopped", stuck: 4)?.reason.banner == "All full-send work has stopped")
    reset(); ask("ws-b", "r2"); interrupt("r2", "someday", 2); interrupt("r-unknown", "blocking", 2); c.ping(#"{"interrupt": "r2"}"#)
    check("interrupt: an unknown reason, an unknown question and a missing reason stay silent", c.lastBanner == nil && open("ws-b").first?.interrupt == nil)

    // What the notification says and the answers it offers
    func asked(_ text: String, _ options: [String], pick: String? = nil) -> Question {
        var q = Question(text: text, options: options, ping: true, key: "ws-1")
        q.suggest = pick.map { Suggest(choice: $0, prob: 0.9, count: 7, agree: 6) }
        return q
    }
    let short = bannerWords(asked("Drop the old orders table?", ["Yes", "No"], pick: "No"), name: "Greenlight")
    let long = bannerWords(asked(String(repeating: "Drop it? ", count: 12), ["Yes", "No"], pick: "No"), name: "Greenlight")
    let bare = bannerWords(asked("Drop it?", ["Yes", "No"]), name: "Greenlight")
    check("notification words: a short question is the title and the pick its body; a long one goes under its workspace; no pick changes nothing",
          short.title == "Drop the old orders table?" && short.body == "I’d say “No”."
          && !long.title.hasPrefix("Drop") && long.body.hasPrefix("Drop it?") && long.body.hasSuffix("\nI’d say “No”.")
          && bare.title == "Greenlight" && bare.body == "Drop it?")
    check("notification answers: two at most, the pick first; three or more, or none, get no buttons",
          bannerAnswers(asked("?", ["Yes", "No"], pick: "No")) == ["No", "Yes"] && bannerAnswers(asked("?", ["Yes", "No"])) == ["Yes", "No"]
          && bannerAnswers(asked("?", ["OK"])) == ["OK"] && bannerAnswers(asked("?", ["A", "B", "C"], pick: "A")).isEmpty && bannerAnswers(asked("?", [])).isEmpty)
    let cat = BannerCategory.category(["No", "Yes"])
    check("notification answers: each is a button that leaves the app where it is, then Reply",
          cat.actions.map(\.identifier) == ["answer.0", "answer.1", "reply"] && cat.actions.prefix(2).map(\.title) == ["No", "Yes"]
          && cat.actions.allSatisfy { !$0.options.contains(.foreground) } && cat.identifier != BannerCategory.id(["Yes", "No"]) && BannerCategory.id([]) == BannerCategory.plain)
    let main = Core(session: 0)  // the chat an answer goes to: only its notifications offer any
    main.awayCalendar = cal; main.awayClock = { clock }
    main.ping("#start 0")
    main.ping(#"{"text": "Use it?\nOptions: Yes | No", "key": "ws-n", "record": "r9", "ws": ["ws-n"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
    main.ping(#"{"interrupt": "r9", "why": "blocking", "stuck": 2}"#)
    check("notification answers: the notification carries its question's answers", main.lastBanner?["answers"] as? [String] == ["Yes", "No"])
    main.questions = []

    // A machine that stopped answering
    let realNow = Core.outboxNow, t0 = Date()
    Core.outboxNow = { t0 }; Core.outboxGrace = 30
    c.lastBanner = nil; c.loseHost(secs: 10)
    let brief = c.lostHosts()
    c.loseHost(secs: 360)
    c.pucks = [["name": "a", "state": "working"], ["name": "b", "state": "working"], ["name": "c", "state": "idle"]]
    let lost = c.lostHosts()
    check("lost machine: not while a dropped connection may still come back, then with since when and who was working there; never a notification",
          brief.isEmpty && lost.count == 1 && lost[0].since == t0.addingTimeInterval(-360) && lost[0].working == 2 && c.lastBanner == nil)
    c.ping("#start 0")
    check("lost machine: found again as soon as it answers", c.lostHosts().isEmpty)
    c.pucks = []; Core.outboxNow = realNow; Core.outboxGrace = 0

    // Answered before the interrupt arrives
    interrupt("r2", "blocking", 2); c.lastBanner = nil
    c.ping(#"{"resolve_record": "r2", "answered": true}"#); interrupt("r2", "reminder", 3)
    check("interrupt: a question already answered doesn't notify", c.lastBanner == nil && open("ws-b").isEmpty)
    // …or with your answer still on its way: silent, and it keeps the reason in case that answer fails
    reset(); ask("ws-c", "r3")
    sshOverride = { _, _, _, _, _ in Process() }
    if let q = open("ws-c").first { c.answer(q, "Yes") }
    interrupt("r3", "blocking", 2)
    check("interrupt: one whose answer is being sent doesn't notify and remembers why",
          c.lastBanner == nil && c.questions.first { $0.record == "r3" }?.interrupt?.stuck == 2)
    if let q = c.questions.first(where: { $0.record == "r3" }) {
        var asked = q; asked.interrupt = nil  // as it was when you answered
        c.answerBack(asked, "Yes", "failed", "offline")
        check("interrupt: the answer fails, so the question is back and notifies", open("ws-c").count == 1 && shown() == q.id.uuidString)
        c.lastBanner = nil
        if let i = c.questions.firstIndex(where: { $0.id == q.id }) { c.questions[i].answer = "Yes" }
        c.answerBack(q, "Yes", "failed", "offline")
        check("interrupt: one you had already been told about comes back in silence", open("ws-c").count == 1 && c.lastBanner == nil)
    }
    sshOverride = priorSSH
    // …or Greenlight quit while sending it, and the next launch finds it never landed
    reset(); ask("ws-h", "r9")
    func reopenedAtLaunch() {
        guard let i = c.questions.firstIndex(where: { $0.record == "r9" }) else { return }
        c.questions[i].answer = "Yes"; c.questions[i].sending = PendingAnswer(since: at(13), heldAt: nil)
        if c.questions[i].interrupt == nil { interrupt("r9", "blocking", 2) }
        c.lastBanner = nil
        c.reopenUnsent([c.questions[i].id], open: [["id": "r9"]], on: "")
    }
    reopenedAtLaunch()
    check("interrupt: an answer lost in a quit brings the question back and notifies", open("ws-h").count == 1 && shown() == open("ws-h")[0].id.uuidString)
    reopenedAtLaunch()
    check("interrupt: after a quit, one you had already been told about comes back in silence", open("ws-h").count == 1 && c.lastBanner == nil)

    // Asked again under a new record: the new one takes the old notification's place without popping up; its host won't say it twice
    reset(); ask("ws-d", "r4"); interrupt("r4", "blocking", 2); c.lastBanner = nil
    ask("ws-d", "r5", text: "Use the old API, now that main moved?")
    let heir = open("ws-d")
    check("interrupt: a question asked anew inherits the interrupt quietly",
          heir.count == 1 && heir[0].record == "r5" && heir[0].interrupt?.stuck == 2 && shown() == heir[0].id.uuidString && c.lastBanner?["passive"] as? Bool == true)

    check("interrupt: with Greenlight in front, the quiet one stays in Notification Center and the others pop up",
          App.presentation(.passive) == [.list] && App.presentation(.active) == [.banner, .sound])

    // …at night too, and it isn't held to sound in the morning
    clock = at(4); c.lastBanner = nil; ask("ws-d", "r5b", text: "Use the old API after all?")
    let quietly = c.lastBanner?["passive"] as? Bool == true && open("ws-d").first?.awayHeldAt == nil
    clock = at(9); c.lastBanner = nil
    check("interrupt: one that inherits it in away hours makes no sound after them", quietly && c.flushAwayHeld() == 0 && c.lastBanner == nil)
    clock = at(14)
    // …but another kind of question under the same key is weighed afresh by its host
    c.ping(#"{"text": "CI is down. Wait?\nOptions: Yes | No", "key": "ws-d", "record": "r5c", "ws": ["ws-d"], "ping_kind": "ci-outage", "delivery": "banner"}"#)
    check("interrupt: another kind of question doesn't inherit it", open("ws-d").count == 1 && open("ws-d")[0].interrupt == nil && c.lastBanner == nil)

    // Resolved, then reopened: its host starts over, so the old reason goes until it interrupts again
    reset(); ask("ws-g", "r8"); interrupt("r8", "blocking", 2)
    c.ping(#"{"resolve": "ws-g", "why": "green"}"#); c.lastBanner = nil
    c.ping(#"{"reopen": "ws-g", "key": "ws-g", "record": "r8", "ping_kind": "agent-waiting", "delivery": "board"}"#)
    let again = c.questions.first { $0.key == "ws-g" && $0.answer == nil }  // not `waiting`: a board question is only on its card
    check("interrupt: a reopened question loses the old reason and its place among the urgent",
          again != nil && again?.interrupt == nil && again?.bannerReason == nil && again?.deferredToRound == true && again?.deliveryPolicy == "board" && c.lastBanner == nil)
    interrupt("r8", "blocking", 1)
    check("interrupt: a reopened question notifies when its host says so again", shown() == again?.id.uuidString && open("ws-g").first?.interrupt?.stuck == 1)

    // Away hours hold it; the morning shows it whatever the old daily budget says
    reset(); c.bannerBudget = 0; clock = at(4); ask("ws-e", "r6"); interrupt("r6", "stopped", 0)
    let night = c.lastBanner == nil && open("ws-e").first?.awayHeldAt != nil
    clock = at(9); let flushed = c.flushAwayHeld()
    check("interrupt: held in away hours, shown after them even with the daily budget spent",
          night && flushed == 1 && shown() == open("ws-e").first?.id.uuidString && open("ws-e").first?.bannerReason == "All full-send work has stopped")
    // …several as one notification, and each question still says why
    reset(); clock = at(4)
    for (key, rec, why) in [("ws-i", "r10", "blocking"), ("ws-j", "r11", "stopped")] { ask(key, rec); interrupt(rec, why, 2) }
    clock = at(9); let both = c.flushAwayHeld()
    check("interrupt: two held in away hours each keep their reason after them",
          both == 2 && open("ws-i").first?.bannerShortReason == "2 stuck behind it" && open("ws-j").first?.bannerShortReason == "all work stopped")
    // Quiet drops the notification; the question stays marked, at night too, so it's there once Quiet is off
    reset(); clock = at(4); ud.set(true, forKey: "quiet"); ask("ws-k", "r12"); interrupt("r12", "blocking", 2)
    check("interrupt: Quiet drops the notification and keeps the mark", c.lastBanner == nil && open("ws-k").first?.isBannerWaiting == true)
    ud.removeObject(forKey: "quiet")
    clock = at(14); c.bannerBudget = 3

    // A background check's question is silent; one Chief asks in a turn you started still notifies
    reset(); let w = Run("watch"); w.watch = true
    c.finish(w, ok: true, text: "Drop the flag?\nOptions: Yes | No")
    let watchSilent = c.lastBanner == nil && c.waiting.count == 1
    reset(); c.finish(Run("mine"), ok: true, text: "Which one?\nOptions: A | B")
    check("interrupt: a background check asks in silence, a turn you started doesn't", watchSilent && c.lastBanner != nil)

    // Saved with the question, and an older questions.json still opens
    reset(); ask("ws-f", "r7"); interrupt("r7", "blocking", 2)
    let data = try? JSONEncoder().encode(c.questions)
    let back = data.flatMap { try? JSONDecoder().decode([Question].self, from: $0) }
    let old = try? JSONDecoder().decode([Question].self, from: Data(String(decoding: data ?? Data(), as: UTF8.self)
        .replacingOccurrences(of: #""interrupt":"#, with: #""interruptGone":"#).utf8))
    check("interrupt: kept across a relaunch, absent in an older file",
          back?.first?.interrupt == Interrupt(why: "blocking", stuck: 2) && old?.count == 1 && old?.first?.interrupt == nil)
}
