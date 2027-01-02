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
    func asked(_ text: String, _ options: [String], pick: String? = nil, key: String? = "ws-1") -> Question {
        var q = Question(text: text, options: options, ping: true, key: key)
        q.suggest = pick.map { Suggest(choice: $0, prob: 0.9, count: 7, agree: 6) }
        return q
    }
    let short = bannerWords(asked("Drop the old orders table?", ["Yes", "No"], pick: "No"), name: "Greenlight")
    let shortMR = bannerWords(asked("auth-fix (!91): Rebase on main?", ["Yes", "No"], pick: "Yes", key: "auth-fix"), name: "Greenlight")
    let shortGlobal = bannerWords(asked("Drop the old orders table?", ["Yes", "No"], pick: "No", key: nil), name: "Greenlight")
    let long = bannerWords(asked("auth-fix (!91): " + String(repeating: "Drop it? ", count: 12), ["Yes", "No"], pick: "No", key: "auth-fix"), name: "Greenlight")
    let crlf = bannerWords(asked("Line one?\r\nLine two?", ["Yes", "No"], pick: "No"), name: "Greenlight")
    let bare = bannerWords(asked("Drop it?", ["Yes", "No"]), name: "Greenlight")
    check("notification words: short suggested leads with the question and keeps workspace/MR scope; long and CRLF go under scope; no pick changes nothing",
          short.title == "Drop the old orders table?" && short.body == "ws-1 · I’d say “No”."
          && shortMR.title == "Rebase on main?" && shortMR.body == "auth-fix !91 · I’d say “Yes”."
          && shortGlobal.title == "Drop the old orders table?" && shortGlobal.body == "I’d say “No”."
          && long.title == "auth-fix !91" && long.body.hasPrefix("Drop it?") && long.body.hasSuffix("\nI’d say “No”.")
          && crlf.title == "ws-1" && crlf.body.contains("\r\n")
          && bare.title == "Greenlight" && bare.body == "Drop it?")
    check("notification answers: two at most, the pick first; three or more, or none, get no buttons",
          bannerAnswers(asked("?", ["Yes", "No"], pick: "No")) == ["No", "Yes"] && bannerAnswers(asked("?", ["Yes", "No"])) == ["Yes", "No"]
          && bannerAnswers(asked("?", ["OK"])) == ["OK"] && bannerAnswers(asked("?", ["A", "B", "C"], pick: "A")).isEmpty && bannerAnswers(asked("?", [])).isEmpty)
    check("notification category plan: single source of truth for canReply and <3 options",
          BannerCategory.plan(for: asked("?", ["Yes", "No"]), canReply: false) == nil
          && BannerCategory.plan(for: asked("?", ["A", "B", "C"]), canReply: true) == nil
          && BannerCategory.plan(for: asked("?", []), canReply: true)?.id == BannerCategory.plain
          && BannerCategory.plan(for: asked("?", ["Yes", "No"], pick: "No"), canReply: true)?.answers == ["No", "Yes"])
    let cat = BannerCategory.category(["No", "Yes"])
    check("notification answers: each is a button that leaves the app where it is, then Reply, with collision-free IDs",
          cat.actions.map(\.identifier) == ["answer.0", "answer.1", "reply"] && cat.actions.prefix(2).map(\.title) == ["No", "Yes"]
          && cat.actions.allSatisfy { !$0.options.contains(.foreground) } && cat.identifier != BannerCategory.id(["Yes", "No"])
          && BannerCategory.id(["A\u{1f}B"]) != BannerCategory.id(["A", "B"]) && BannerCategory.id([]) == BannerCategory.plain)
    // Category coordinator: pre-install queuing, launch serialization, fresh-install plain wait, concurrent options, in-flight/live pruning protection
    do {
        var now = Date(timeIntervalSince1970: 2_000_000)
        var loadDone: ((Set<String>, [UNNotificationCategory]) -> Void)?
        var savedSets: [Set<String>] = []
        var scheduled: [(TimeInterval, () -> Void)] = []
        var posted: [String] = []
        let coord = BannerCategoryCoordinator(
            load: { loadDone = $0 },
            save: { savedSets.append(Set($0.map(\.identifier))) },
            now: { now },
            schedule: { delay, work in scheduled.append((delay, work)) }
        )
        let keptOld = BannerCategory.category(["OldA", "OldB"])
        // Enqueue BEFORE install() is even called (e.g. App.tick -> flushAwayHeld before BannerCategory.install): must queue without wiping macOS categories
        coord.enqueue(answers: []) { posted.append("pre-plain") }
        let noPreInstallSave = savedSets.isEmpty && posted.isEmpty
        coord.install()
        // Enqueue while install() is still reading delivered notifications: must also queue without overwriting
        coord.enqueue(answers: ["Yes", "No"]) { posted.append("q1") }
        let noEarlySave = savedSets.isEmpty && posted.isEmpty
        loadDone?(Set([keptOld.identifier]), [keptOld])  // fresh install: plain wasn't registered yet, keptOld is still shown
        let mergedPreserved = savedSets.count == 1
            && savedSets[0].contains(keptOld.identifier)
            && savedSets[0].contains(BannerCategory.id(["Yes", "No"]))
            && savedSets[0].contains(BannerCategory.plain)
            && scheduled.count == 2 && abs(scheduled[0].0 - BannerCategoryCoordinator.settleDelay) < 0.001
        // Second identical-option question arriving 0.05s later must also wait the remaining 0.25s, never posting early
        now = now.addingTimeInterval(0.05)
        coord.enqueue(answers: ["Yes", "No"]) { posted.append("q2") }
        let secondWaits = posted.isEmpty && scheduled.count == 3 && abs(scheduled[2].0 - 0.25) < 0.001
        // Fresh-install plain notification arriving mid-settle also waits the remaining 0.25s
        coord.enqueue(answers: []) { posted.append("plain-mid") }
        let plainMidWaits = posted.isEmpty && scheduled.count == 4 && abs(scheduled[3].0 - 0.25) < 0.001
        // Once past settleDelay, another identical-option notification posts synchronously
        now = now.addingTimeInterval(0.30)
        coord.enqueue(answers: ["Yes", "No"]) { posted.append("q3") }
        let readyImmediate = posted == ["q3"]
        for (_, work) in scheduled { work() }
        scheduled.removeAll()
        // Pruning protects both live waiting categories AND in-flight scheduled callbacks even after readyAt passes
        let liveID = BannerCategory.id(["LiveA", "LiveB"])
        coord.enqueue(answers: ["LiveA", "LiveB"]) {}
        for (_, work) in scheduled { work() }
        scheduled.removeAll()
        let inFlightID = BannerCategory.id(["InFlightA", "InFlightB"])
        coord.enqueue(answers: ["InFlightA", "InFlightB"]) { posted.append("inflight") }  // scheduled callback held back
        let heldInFlight = scheduled.removeLast().1
        for i in 0..<(BannerCategoryCoordinator.maxCategories + 10) {
            now = now.addingTimeInterval(1.0)
            coord.enqueue(answers: ["Opt\(i)"], live: [liveID]) {}
            for (_, work) in scheduled { work() }
            scheduled.removeAll()
        }
        let liveAndInFlightKept = coord.knownIDs.contains(liveID)
            && coord.knownIDs.contains(inFlightID)
            && coord.knownIDs.contains(BannerCategory.plain)
            && coord.knownIDs.count <= BannerCategoryCoordinator.maxCategories
        heldInFlight()
        check("banner category coordinator: queues before/during install, waits on concurrent options and mid-settle plain, protects live & in-flight categories",
              noPreInstallSave && noEarlySave && mergedPreserved && secondWaits && plainMidWaits && readyImmediate
              && posted == ["q3", "pre-plain", "q1", "q2", "plain-mid", "inflight"] && liveAndInFlightKept)
    }
    // End-to-end Core.notify delivery wiring: answers, supersede cancel, retract cancel (including id == nil), live category retention, and zero token leak
    let main = Core(session: 0)  // the chat an answer goes to: only its notifications offer any
    main.awayCalendar = cal; main.awayClock = { clock }
    main.ping("#start 0")
    do {
        var now = Date(timeIntervalSince1970: 3_000_000)
        var scheduled: [() -> Void] = []
        var delivered: [UNNotificationRequest] = []
        let coord = BannerCategoryCoordinator(
            load: { done in done([], []) },
            save: { _ in },
            now: { now },
            schedule: { _, work in scheduled.append(work) }
        )
        coord.install()
        main.bannerCoordinator = coord
        main.bannerSink = { delivered.append($0) }
        defer { main.bannerCoordinator = nil; main.bannerSink = nil }

        main.ping(#"{"text": "Use it?\nOptions: Yes | No", "key": "ws-n", "record": "r9", "ws": ["ws-n"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
        main.ping(#"{"interrupt": "r9", "why": "blocking", "stuck": 2}"#)
        let firstAnswers = main.lastBanner?["answers"] as? [String]
        let firstCatID = BannerCategory.id(["Yes", "No"])
        // Superseding interrupt on the same workspace key invalidates the first delayed post so only the newer reminder delivers
        main.ping(#"{"interrupt": "r9", "why": "reminder", "stuck": 3}"#)
        let reminderAnswers = main.lastBanner?["answers"] as? [String]
        for work in scheduled { work() }
        scheduled.removeAll()
        let supersededDeliveredOnce = delivered.count == 1
            && delivered[0].content.subtitle == "Still waiting: 3 workspaces are stuck behind this"
            && main.pendingBannerCount == 0
        // Retracting a pending banner before its delayed callback fires cancels delivery even while the question stays waiting
        delivered.removeAll()
        main.ping(#"{"text": "Keep cache?\nOptions: Keep | Clear", "key": "ws-k", "record": "r10", "ws": ["ws-k"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
        main.ping(#"{"interrupt": "r10", "why": "blocking", "stuck": 2}"#)
        main.retractBanners(["ws-k"])
        for work in scheduled { work() }
        scheduled.removeAll()
        let retractedDropped = delivered.isEmpty && main.waiting.contains(where: { $0.key == "ws-k" }) && main.pendingBannerCount == 0
        // Identifier-less notification (id == nil, e.g. failed chat turn): retractChatBanners cancels its delayed post too
        delivered.removeAll()
        main.notify(title: "Greenlight", body: "Turn failed", subtitle: nil, reply: true, id: nil, questionID: nil, freeform: true, pingKind: "chat")
        main.retractChatBanners()
        for work in scheduled { work() }
        scheduled.removeAll()
        let anonRetracted = delivered.isEmpty && main.pendingBannerCount == 0
        // Real Core.notify forwards waiting questions' live category IDs so pruning never evicts ws-n's ["Yes", "No"] category
        for i in 0..<(BannerCategoryCoordinator.maxCategories + 5) {
            now = now.addingTimeInterval(1.0)
            main.ping(#"{"text": "Q\#(i)?\nOptions: A\#(i) | B\#(i)", "key": "ws-burst-\#(i)", "record": "rb\#(i)", "ws": ["ws-burst-\#(i)"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
            main.ping(#"{"interrupt": "rb\#(i)", "why": "blocking", "stuck": 1}"#)
            for work in scheduled { work() }
            scheduled.removeAll()
            main.ping(#"{"resolve_record": "rb\#(i)", "answered": true}"#)
        }
        let liveRetained = coord.knownIDs.contains(firstCatID) && main.pendingBannerCount == 0
        check("notification answers: carries answers and real notify path cancels on supersede/retract (incl. id == nil) and retains live categories",
              firstAnswers == ["Yes", "No"] && reminderAnswers == ["Yes", "No"]
              && supersededDeliveredOnce && retractedDropped && anonRetracted && liveRetained)
    }
    // Core.handledToday counts today's auto-answered questions only (excludes yesterday and user-answered questions)
    let todayOneAM = Calendar.current.startOfDay(for: Date()).addingTimeInterval(3600)
    let yesterday = Calendar.current.date(byAdding: .day, value: -1, to: todayOneAM) ?? todayOneAM.addingTimeInterval(-86400)
    var qAutoToday = Question(text: "Auto today?", options: ["Yes"], ping: true, ts: todayOneAM, key: "h1"); qAutoToday.auto = "Yes"
    var qAutoYest = Question(text: "Auto yesterday?", options: ["Yes"], ping: true, ts: yesterday, key: "h2"); qAutoYest.auto = "Yes"
    var qUserToday = Question(text: "User today?", options: ["Yes"], ping: true, ts: todayOneAM, key: "h3"); qUserToday.answer = "Yes"
    main.questions = [qAutoToday, qAutoYest, qUserToday]
    check("handledToday: counts today's auto-handled questions only", main.handledToday == 1)
    main.questions = []

    // A machine that stopped answering, unconfirmed connecting grace, hidden pucks, and retryLostHosts
    let realNow = Core.outboxNow, t0 = Date().addingTimeInterval(-600)
    Core.outboxNow = { t0 }; Core.outboxGrace = 30
    c.lastBanner = nil; c.loseHost(secs: 10)
    let brief = c.lostHosts(), briefConnecting = c.connectingHosts()
    c.loseHost(secs: 360)
    c.pucks = [
        ["name": "a", "state": "working"],
        ["name": "b", "state": "working"],
        ["name": "parked", "state": "working", "hidden": true],
        ["name": "c", "state": "idle"],
    ]
    let lost = c.lostHosts(), lostConnecting = c.connectingHosts()
    check("lost machine: brief drop stays in connectingHosts, past grace moves to lostHosts ignoring hidden pucks; never a notification",
          brief.isEmpty && briefConnecting.count == 1
          && lost.count == 1 && lostConnecting.isEmpty
          && lost[0].since == t0.addingTimeInterval(-360) && lost[0].working == 2 && c.lastBanner == nil)
    // Wake grace moves a lost host back to connecting (not confirmed answering) until grace passes or #start arrives
    c.outboxWoke()
    let wakeLost = c.lostHosts(), wakeConnecting = c.connectingHosts()
    check("lost machine: wake grace keeps an unconfirmed host in connectingHosts rather than reporting it answering",
          wakeLost.isEmpty && wakeConnecting.count == 1)
    Core.outboxNow = { t0.addingTimeInterval(35) }
    var retriedHosts: [String] = []
    sshOverride = { _, h, _, onLine, _ in
        retriedHosts.append(hostNorm(h))
        onLine("#start 0 0")
        return Process()
    }
    c.retryLostHosts()
    let recoveredAfterRetry = retriedHosts == [hostNorm(host)] && c.lostHosts().isEmpty && c.connectingHosts().isEmpty
    retriedHosts = []
    c.retryLostHosts()  // no lost hosts left: should not re-spawn tailOutbox
    check("retryLostHosts: reconnects lost host via tailOutbox and is a no-op once answering", recoveredAfterRetry && retriedHosts.isEmpty)
    sshOverride = priorSSH
    c.pucks = []; Core.outboxNow = realNow; Core.outboxGrace = 0; c.ping("#start 0")

    // Something you asked to be told about: one notification with your note, never a question
    c.questions = []; let open0 = c.waiting.count
    c.ping(#"{"told": "t1", "title": "billing-export merged", "body": "Your note: Send Priya the new export link.", "ws": ["billing-export"]}"#)
    check("told: the news and your note, once, with nothing left waiting",
          c.lastBanner?["title"] as? String == "billing-export merged" && (c.lastBanner?["body"] as? String)?.contains("Send Priya") == true
          && c.lastBanner?["questionID"] == nil && c.waiting.count == open0)
    c.lastBanner = nil; c.ping(#"{"told": "t2"}"#)
    check("told: a line without a title says nothing", c.lastBanner == nil)
    // Quiet mode holds all told notices and delivers every one immediately when settings.quiet turns off (no 3-alert drop)
    var quietDelivered: [(id: String, title: String, body: String)] = []
    c.bannerSink = { req in quietDelivered.append((req.identifier, req.content.title, req.content.body)) }
    c.settings.quiet = true
    c.lastBanner = nil
    for i in 1...4 {
        c.ping(#"{"told": "t-quiet-\#(i)", "title": "export \#(i) merged", "body": "Your note: note \#(i)", "ws": ["other-project-ws"]}"#)
    }
    let heldDuringQuiet = c.lastBanner == nil && quietDelivered.isEmpty
    c.settings.quiet = false
    c.bannerSink = nil
    check("told: all 4 held during Quiet and delivered immediately when settings.quiet turns off",
          heldDuringQuiet && quietDelivered.map(\.id) == ["told:t-quiet-1", "told:t-quiet-2", "told:t-quiet-3", "told:t-quiet-4"]
          && quietDelivered.first?.body.contains("note 1") == true && quietDelivered.last?.body.contains("note 4") == true)
    let tells = [["id": "t1", "text": "Tell me when a merges", "note": "n", "path": "/w/a"], ["id": "", "text": "x"], ["id": "t2"]].compactMap { AskedTell($0, host: "h") }
    check("asked about: reads a snapshot's rows and drops broken ones", tells.map(\.text) == ["a merges"] && tells.first?.host == "h")
    let two = mergeSnapshots(["pucks": [], "asked": [["id": "t1", "text": "x"]], "asked_rev": 3],
                             ["pucks": [], "asked": [["id": "t2", "text": "y"]], "asked_rev": 7], primaryHost: "h", secondaryHost: "local")
    let twoHalfRevs = (two?["halves"] as? [[String: Any]])?.compactMap { $0["asked_rev"] as? Int }
    check("asked about: both machines' asks and asked_rev, each with its own",
          (two?["asked"] as? [[String: Any]])?.compactMap { $0["_runHost"] as? String } == ["h", "local"] && twoHalfRevs == [3, 7])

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

    // Same text and options moving to a new kind & record at night invalidates the old interrupt, away hold, and banner
    reset(); clock = at(4)
    c.ping(#"{"text": "Needs attention?\nOptions: Yes | No", "key": "@moved", "record": "r-m1", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    interrupt("r-m1", "blocking", 2)
    let heldMoved = open("@moved").first?.awayHeldAt == at(4) && open("@moved").first?.interrupt?.stuck == 2
    c.retractedBannerIDs = []
    c.ping(#"{"text": "Needs attention?\nOptions: Yes | No", "key": "@moved", "record": "r-m2", "ws": ["fix-auth"], "ping_kind": "ci-outage", "delivery": "banner"}"#)
    let moved = open("@moved").first
    clock = at(9); c.lastBanner = nil
    check("interrupt: same-text repeat under a new kind clears old interrupt, hold, and banner (stays silent at 09:00)",
          heldMoved && open("@moved").count == 1 && moved?.record == "r-m2" && moved?.kind == "ci-outage"
          && moved?.ws == ["fix-auth"] && moved?.interrupt == nil && moved?.awayHeldAt == nil && moved?.bannerReason == nil
          && c.retractedBannerIDs.contains("@moved") && c.flushAwayHeld() == 0 && c.lastBanner == nil)
    // The host keeps its record when only the kind changes: the old reason goes, and the one it then sends for that record notifies
    reset(); clock = at(14)
    for kind in ["agent-stalled", "agent-stuck"] {
        c.lastBanner = nil
        c.ping(#"{"text": "Agent stuck?\nOptions: Yes | No", "key": "ws-same", "record": "r-same", "ws": ["ws-same"], "ping_kind": "\#(kind)", "delivery": "banner"}"#)
        let silent = c.lastBanner == nil && open("ws-same").first?.interrupt == nil
        interrupt("r-same", "blocking", 2)
        check("interrupt: on one host record, asked as \(kind): silent until its host interrupts, then it notifies",
              silent && open("ws-same").count == 1 && open("ws-same")[0].interrupt?.stuck == 2 && shown() == open("ws-same")[0].id.uuidString)
    }
    // Daytime active banner + same-text kind change retracts the active banner; adding a deadline invalidates too
    reset(); clock = at(14)
    c.ping(#"{"text": "Retry now?\nOptions: Yes | No", "key": "@moved-day", "record": "r-md1", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    interrupt("r-md1", "blocking", 2); c.lastBanner = nil; c.retractedBannerIDs = []
    c.ping(#"{"text": "Retry now?\nOptions: Yes | No", "key": "@moved-day", "record": "r-md2", "ping_kind": "ci-outage", "delivery": "banner"}"#)
    let dayRetracted = open("@moved-day").first?.interrupt == nil && open("@moved-day").first?.bannerReason == nil && c.retractedBannerIDs.contains("@moved-day") && c.lastBanner == nil
    clock = at(4)
    c.ping(#"{"text": "Auto-merge soon?\nOptions: Yes | No", "key": "@moved-dl", "record": "r-dl1", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    interrupt("r-dl1", "blocking", 2)
    c.ping(#"{"text": "Auto-merge soon?\nOptions: Yes | No", "key": "@moved-dl", "record": "r-dl2", "ping_kind": "agent-stuck", "delivery": "banner", "deadline": {"at": 1798000000, "label": "in 5m", "choice": "Yes"}}"#)
    clock = at(9); c.lastBanner = nil
    check("interrupt: daytime kind change retracts active banner, and adding a deadline on same-text clears the hold",
          dayRetracted && open("@moved-dl").first?.interrupt == nil && open("@moved-dl").first?.awayHeldAt == nil && c.flushAwayHeld() == 0 && c.lastBanner == nil)
    // Same-text, same-kind workspace move invalidates the cached HeldBanner (so project B still notifies at 09:00),
    // and omitting ws on a grouped @ repeat clears stale project membership so it stays projectless.
    let prevScopes = c.visibleScopes, prevOwn = c.ownScope, prevPucks = c.pucks
    let projA = ProjectScope(paths: ["/wt/a/ws-a"], repos: ["a"], dirs: ["/wt/a"])
    let projB = ProjectScope(paths: ["/wt/b/ws-b"], repos: ["b"], dirs: ["/wt/b"])
    c.pucks = [
        ["name": "ws-a", "path": "/wt/a/ws-a", "repo": "a", "_runHost": host],
        ["name": "ws-b", "path": "/wt/b/ws-b", "repo": "b", "_runHost": host],
    ]
    var openScopes = [projA, projB]
    c.visibleScopes = { openScopes }; c.ownScope = { projB }
    reset(); clock = at(4)
    c.ping(#"{"text": "Outage active?\nOptions: Yes | No", "key": "@moved-ws", "record": "r-ws1", "ws": ["ws-a"], "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    interrupt("r-ws1", "blocking", 2)
    c.ping(#"{"text": "Outage active?\nOptions: Yes | No", "key": "@moved-ws", "record": "r-ws2", "ws": ["ws-b"], "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    openScopes = [projB]  // only project B is open in the morning
    clock = at(9); c.lastBanner = nil
    let movedWsFlushed = c.flushAwayHeld() == 1 && shown() == open("@moved-ws").first?.id.uuidString
        && (c.lastBanner?["ws"] as? [String]) == ["ws-b"]
    reset(); clock = at(14); openScopes = [projB]
    c.ping(#"{"text": "Forge down?\nOptions: Yes | No", "key": "@moved-proj", "record": "r-p1", "ws": ["ws-a"], "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    c.ping(#"{"text": "Forge down?\nOptions: Yes | No", "key": "@moved-proj", "record": "r-p2", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    let clearedWs = open("@moved-proj").first?.ws == nil && c.scopedWaiting.contains { $0.key == "@moved-proj" }
    interrupt("r-p2", "stopped", 0)
    let projectlessNotified = shown() == open("@moved-proj").first?.id.uuidString
    c.visibleScopes = prevScopes; c.ownScope = prevOwn; c.pucks = prevPucks
    check("interrupt: same-text workspace move refreshes held banner scope, and omitting ws clears stale project scope",
          movedWsFlushed && clearedWs && projectlessNotified)
    clock = at(14)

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

    // Identical blocking pings carry their exact @record ID through decisions.py answer and chat follow-up; stale and malformed IDs stop before chat
    do {
        reset()
        c.deliverInTests = true
        defer { c.deliverInTests = false }
        ask("ws1", "18f5fc830445ab31-14694c", text: "Deploy now?")
        ask("ws2", "18f5fc8350ee1a30-146b9a", text: "Deploy now?")
        ask("ws3", "bad id", text: "Deploy now?")
        interrupt("18f5fc830445ab31-14694c", "blocking", 1)
        interrupt("18f5fc8350ee1a30-146b9a", "blocking", 1)
        let q1 = open("ws1").first, q2 = open("ws2").first, qBad = open("ws3").first
        var answerStdins: [String] = []
        var chatStdins: [String] = []
        var callCount = 0
        sshOverride = { remote, _, stdin, onLine, onExit in
            if remote.contains("decisions.py answer") {
                answerStdins.append(stdin)
                callCount += 1
                if callCount == 1 { onLine(#"{"did":"chief","id":"18f5fc830445ab31-14694c"}"#) }
                else { onLine(#"{"did":"stale","why":"it was already answered"}"#) }
            } else if remote.contains("chat.py send") {
                chatStdins.append(stdin)
                onLine(#"{"e":"done","ok":true,"text":"ok"}"#)
            }
            onExit(0)
            return Process()
        }
        if let q1 { c.answer(q1, "Yes") }
        _ = spin { c.run == nil && !chatStdins.isEmpty }
        if let q2 { c.answer(q2, "No") }
        _ = spin { answerStdins.count == 2 && c.questions.first { $0.id == q2?.id }?.sending == nil }
        if let qBad { c.answer(qBad, "Yes") }
        let expected1 = "(Replying to your question@18f5fc830445ab31-14694c: \"Deploy now?\")\nYes"
        let expected2 = "(Replying to your question@18f5fc8350ee1a30-146b9a: \"Deploy now?\")\nNo"
        let q2Stale = c.questions.first { $0.id == q2?.id }?.answer == "(resolved: it was already answered)"
        let qBadStale = c.questions.first { $0.id == qBad?.id }?.answer == "(resolved: invalid question id)"
            && c.questions.first { $0.id == qBad?.id }?.sending == nil
        check("interrupt: ping answer carries @record to decisions.py answer and chat.py, and stale/malformed IDs stop before chat",
              answerStdins == [expected1, expected2] && chatStdins == [expected1] && q2Stale && qBadStale)
    }

    // Same key, text, and options moving to a new record/workspace must supersede the old Question UUID so an old banner cannot answer the replacement
    do {
        reset()
        c.deliverInTests = true
        defer { c.deliverInTests = false }
        var deliveredStdins: [String] = []
        sshOverride = { remote, _, stdin, onLine, onExit in
            if remote.contains("decisions.py answer") {
                deliveredStdins.append(stdin)
                onLine(#"{"did":"chief","id":"r-shared-2"}"#)
            } else if remote.contains("chat.py send") {
                onLine(#"{"e":"done","ok":true,"text":"ok"}"#)
            }
            onExit(0)
            return Process()
        }
        c.ping(#"{"text": "Proceed now?\nOptions: Yes | No", "key": "@shared", "record": "r-shared-1", "ws": ["fix-auth"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
        interrupt("r-shared-1", "blocking", 2)
        let firstQ = open("@shared").first
        let firstBannerID = c.lastBanner?["questionID"] as? String
        c.ping(#"{"text": "Proceed now?\nOptions: Yes | No", "key": "@shared", "record": "r-shared-2", "ws": ["add-metrics"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
        let replacementQ = open("@shared").first
        let secondBannerID = c.lastBanner?["questionID"] as? String
        let oldSuperseded = firstQ.flatMap { fq in c.questions.first { $0.id == fq.id }?.answer } == "(superseded)"
        let newUUID = firstQ != nil && replacementQ != nil && firstQ?.id != replacementQ?.id
            && firstBannerID == firstQ?.id.uuidString && secondBannerID == replacementQ?.id.uuidString
            && (c.lastBanner?["ws"] as? [String]) == ["add-metrics"]
        if let fq = firstQ {
            c.reply(to: fq.text, "Yes", questionID: fq.id, freeform: false)
        }
        let replacementUntouched = open("@shared").count == 1 && open("@shared").first?.id == replacementQ?.id
            && open("@shared").first?.record == "r-shared-2" && open("@shared").first?.answer == nil
            && deliveredStdins.isEmpty
        if let rq = replacementQ { c.answer(rq, "No") }
        _ = spin { c.run == nil && !deliveredStdins.isEmpty }
        let settledReplacement = open("@shared").isEmpty && deliveredStdins == ["(Replying to your question@r-shared-2: \"Proceed now?\")\nNo"]

        // Same workspace, different record also supersedes the old UUID and rejects stale banner replies
        reset(); deliveredStdins = []
        c.ping(#"{"text": "Proceed now?\nOptions: Yes | No", "key": "@shared-samews", "record": "r-sw-1", "ws": ["fix-auth"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
        interrupt("r-sw-1", "blocking", 2)
        let sameWsFirst = open("@shared-samews").first
        c.ping(#"{"text": "Proceed now?\nOptions: Yes | No", "key": "@shared-samews", "record": "r-sw-2", "ws": ["fix-auth"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
        let sameWsSecond = open("@shared-samews").first
        if let fq = sameWsFirst { c.reply(to: fq.text, "Yes", questionID: fq.id, freeform: false) }
        let sameWsFresh = sameWsFirst != nil && sameWsSecond != nil && sameWsFirst?.id != sameWsSecond?.id
            && c.questions.first { $0.id == sameWsFirst?.id }?.answer == "(superseded)"
            && open("@shared-samews").count == 1 && open("@shared-samews").first?.record == "r-sw-2"
            && open("@shared-samews").first?.answer == nil && deliveredStdins.isEmpty

        // Recordless same-key workspace move also gets a fresh UUID
        reset()
        c.ping(#"{"text": "Proceed now?\nOptions: Yes | No", "key": "@shared-norec", "ws": ["fix-auth"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
        let noRecFirst = open("@shared-norec").first
        c.ping(#"{"text": "Proceed now?\nOptions: Yes | No", "key": "@shared-norec", "ws": ["add-metrics"], "ping_kind": "agent-waiting", "delivery": "banner"}"#)
        let noRecSecond = open("@shared-norec").first
        let noRecFresh = noRecFirst != nil && noRecSecond != nil && noRecFirst?.id != noRecSecond?.id
            && c.questions.first { $0.id == noRecFirst?.id }?.answer == "(superseded)"

        check("interrupt: same-key repeat on a new record or workspace supersedes the old UUID and blocks stale banner answers",
              oldSuperseded && newUUID && replacementUntouched && settledReplacement && sameWsFresh && noRecFresh)
    }

    // Trailing LF, CRLF, and whitespace-only lines must normalize identically to decisions.split_options so tagged answers match
    do {
        let lf = splitOptions("Deploy?\nOptions: Yes | No\n")
        let wsLines = splitOptions("Deploy?\n   \nOptions: Yes | No\n   \n\t\n")
        let crlf = splitOptions("Deploy?\r\nOptions: Yes | No\r\n")
        let backtick = splitOptions("Deploy?\n`Options: Yes | No | `\n")
        let plainLF = splitOptions("Deploy?\n  \n")
        let onlyWS = splitOptions("  \n\t\n ")
        let splitOK = lf.0 == "Deploy?" && lf.1 == ["Yes", "No"]
            && wsLines.0 == "Deploy?" && wsLines.1 == ["Yes", "No"]
            && crlf.0 == "Deploy?" && crlf.1 == ["Yes", "No"]
            && backtick.0 == "Deploy?" && backtick.1 == ["Yes", "No"]
            && plainLF.0 == "Deploy?" && plainLF.1.isEmpty
            && onlyWS.0.isEmpty && onlyWS.1.isEmpty

        reset()
        c.deliverInTests = true
        defer { c.deliverInTests = false }
        var deliveredStdins: [String] = []
        sshOverride = { remote, _, stdin, onLine, onExit in
            if remote.contains("decisions.py answer") {
                deliveredStdins.append(stdin)
                let id = stdin.contains("@r-lf-2:") ? "r-lf-2" : "r-lf-1"
                onLine("{\"did\":\"chief\",\"id\":\"\(id)\"}")
            } else if remote.contains("chat.py send") {
                onLine(#"{"e":"done","ok":true,"text":"ok"}"#)
            }
            onExit(0)
            return Process()
        }
        c.ping(#"{"text": "Deploy?\nOptions: Yes | No\n", "key": "@test-lf", "record": "r-lf-1", "ping_kind": "goal", "delivery": "banner"}"#)
        c.ping(#"{"text": "Deploy?\nOptions: Yes | No\n   \n", "key": "@test-ws", "record": "r-lf-2", "ping_kind": "goal", "delivery": "banner"}"#)
        let q1 = open("@test-lf").first
        let q2 = open("@test-ws").first
        let parsedOK = q1?.text == "Deploy?" && q1?.options == ["Yes", "No"]
            && q2?.text == "Deploy?" && q2?.options == ["Yes", "No"]
        if let q1 { c.answer(q1, "Yes") }
        _ = spin { c.run == nil && deliveredStdins.count == 1 }
        if let q2 { c.answer(q2, "No") }
        _ = spin { c.run == nil && deliveredStdins.count == 2 }
        let expectedStdins = [
            "(Replying to your question@r-lf-1: \"Deploy?\")\nYes",
            "(Replying to your question@r-lf-2: \"Deploy?\")\nNo",
        ]
        check("interrupt: splitOptions trims trailing LF and whitespace-only lines so Core.answer quotes match decisions.py",
              splitOK && parsedOK && deliveredStdins == expectedStdins && open("@test-lf").isEmpty && open("@test-ws").isEmpty)
    }
}
