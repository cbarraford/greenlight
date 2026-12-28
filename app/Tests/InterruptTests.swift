import Foundation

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
    sshOverride = priorSSH

    // Asked again under a new record: the new one takes the old notification's place without popping up; its host won't say it twice
    reset(); ask("ws-d", "r4"); interrupt("r4", "blocking", 2); c.lastBanner = nil
    ask("ws-d", "r5", text: "Use the old API, now that main moved?")
    let heir = open("ws-d")
    check("interrupt: a question asked anew inherits the interrupt quietly",
          heir.count == 1 && heir[0].record == "r5" && heir[0].interrupt?.stuck == 2 && shown() == heir[0].id.uuidString && c.lastBanner?["passive"] as? Bool == true)

    // Away hours hold it; the morning shows it whatever the old daily budget says
    reset(); c.bannerBudget = 0; clock = at(4); ask("ws-e", "r6"); interrupt("r6", "stopped", 0)
    let night = c.lastBanner == nil && open("ws-e").first?.awayHeldAt != nil
    clock = at(9); let flushed = c.flushAwayHeld()
    check("interrupt: held in away hours, shown after them even with the daily budget spent",
          night && flushed == 1 && shown() == open("ws-e").first?.id.uuidString && open("ws-e").first?.bannerReason == "All full-send work has stopped")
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
