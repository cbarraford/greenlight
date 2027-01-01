import AppKit
import Carbon
import Foundation
import Security
import SwiftUI
import WebKit

// MARK: core, config, inbox, and keychain unit tests

/// Away hours (#643): the app holds banners 03:00–08:00 local (why: away) except always-interrupt kinds; held questions wait in the
/// Decision Queue and are presented when away hours end (one: its own banner; several: one round-up that opens the queue).
func runAwayHoursUnitTests(check: (String, Bool) -> Void) {
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(identifier: "UTC") ?? .current
    func at(_ h: Int, _ m: Int = 0) -> Date { cal.date(from: DateComponents(year: 2026, month: 12, day: 14, hour: h, minute: m)) ?? Date() }
    let keys = [AwayHours.enabledKey, AwayHours.startKey, AwayHours.endKey, AwayHours.interruptKey, AwayHours.migratedKey]
    for k in keys { ud.removeObject(forKey: k) }

    // The window: defaults, end exclusive, wrapping past midnight, off and start == end never hold
    let def = AwayHours.load(from: ud)
    check("away: defaults are on, 03:00–08:00, only crashed automation interrupts (no release-branch notion for outages)",
          def == AwayHours(enabled: true, startMinutes: 180, endMinutes: 480, interruptKinds: ["automation-failed"]))
    ud.removeObject(forKey: AwayHours.migratedKey)
    ud.set(["forge-outage", "automation-failed", "ci-outage"], forKey: AwayHours.interruptKey)
    let legacyKinds = AwayHours.load(from: ud).interruptKinds, legacyCleared = ud.stringArray(forKey: AwayHours.interruptKey) == nil
    ud.set(["ci-outage", "forge-outage", "automation-failed"], forKey: AwayHours.interruptKey)  // chosen again after the migration
    let chosen = AwayHours.load(from: ud).interruptKinds
    ud.removeObject(forKey: AwayHours.migratedKey)
    ud.set(["ci-outage", "forge-outage", "automation-failed", "agent-stuck"], forKey: AwayHours.interruptKey)
    let custom = AwayHours.load(from: ud).interruptKinds
    ud.set([String](), forKey: AwayHours.interruptKey)
    let emptied = AwayHours.load(from: ud).interruptKinds
    ud.removeObject(forKey: AwayHours.interruptKey)
    check("away: an earlier build's untouched default becomes the new one, once; choosing those three again, any other list, or none is kept",
          legacyKinds == ["automation-failed"] && legacyCleared && chosen == ["ci-outage", "forge-outage", "automation-failed"]
          && custom == ["ci-outage", "forge-outage", "automation-failed", "agent-stuck"] && emptied == [])
    check("away: 03:00 holds, 07:59 holds, 02:59 and 08:00 don't",
          !def.isAway(at: at(2, 59), calendar: cal) && def.isAway(at: at(3), calendar: cal)
          && def.isAway(at: at(7, 59), calendar: cal) && !def.isAway(at: at(8), calendar: cal))
    // Shared with the hosts and the iPhone (AwaySync.swift): the newest edit wins, and only an edit counts as one
    do {
        let never = SharedAway.mine(def, saved: nil, now: 500)
        let edited = SharedAway.mine(AwayHours(enabled: true, startMinutes: 180, endMinutes: 540, interruptKinds: ["automation-failed"]), saved: never, now: 500)
        check("away sharing: hours never shared count as older than any edit; unchanged ones keep their time; an edit is stamped now",
              never.at == 1 && SharedAway.mine(def, saved: never, now: 900) == never && edited.at == 500 && edited.end == 540)
        let ahead = SharedAway(def, at: 600)
        check("away sharing: an edit is later than what it changes, though a host with a fast clock made that",
              SharedAway.mine(AwayHours(enabled: false, startMinutes: 180, endMinutes: 480, interruptKinds: []), saved: ahead, now: 500).at > 600)
        let wire = #"{"enabled": false, "start": 60, "end": 120, "tz": "Europe/Berlin", "interrupt": ["agent-stuck"], "at": 700.5}"#
        ud.removeObject(forKey: SharedAway.key)
        let mac = Core(session: -9051), theirs = try? JSONDecoder().decode(SharedAway.self, from: Data(wire.utf8))
        mac.ping(#"{"ts": 1, "away": \#(wire)}"#)
        let took = mac.settings.awayHoursConfig == AwayHours(enabled: false, startMinutes: 60, endMinutes: 120, interruptKinds: ["agent-stuck"]) && SharedAway.saved() == theirs
        mac.shareAway()  // what the change above triggers a second later
        let quiet = SharedAway.saved() == theirs
        mac.ping(#"{"ts": 2, "away": {"enabled": true, "start": 0, "end": 1, "tz": "", "interrupt": [], "at": 600}}"#)
        let older = mac.settings.awayHoursConfig.startMinutes == 60
        mac.settings.awayEndMinutes = 180
        mac.shareAway()
        check("away sharing: a host's newer hours are taken and not sent back as an edit; older ones change nothing; an edit here is newer",
              took && quiet && older && (SharedAway.saved()?.at ?? 0) > 700.5 && SharedAway.saved()?.end == 180 && mac.questions.isEmpty)
        mac.settings.awayEndMinutes = 200  // not shared yet when an older edit comes in
        let late = (SharedAway.saved()?.at ?? 0) + 0.005
        usleep(20_000)
        mac.meetAway(SharedAway(AwayHours(enabled: true, startMinutes: 5, endMinutes: 6, interruptKinds: []), at: late), from: "local")
        check("away sharing: an edit made here a moment ago isn't undone by an older one coming in", mac.settings.awayHoursConfig.endMinutes == 200 && SharedAway.saved()?.end == 200)
        if let sent = SharedAway.saved() {
            var kept = sent
            kept.at -= 60
            var other = kept
            other.end = 7
            mac.awayKept(other, sent: sent, on: "local")
            let same = SharedAway.saved() == sent
            mac.awayKept(kept, sent: sent, on: "local")
            check("away sharing: a host's earlier time for this Mac's edit is taken, other hours aren't", same && SharedAway.saved() == kept)
            other.at = sent.at + 60
            mac.awayKept(other, sent: sent, on: "local")
            check("away sharing: a host that answers an edit with a later one is believed", mac.settings.awayHoursConfig.endMinutes == 7 && SharedAway.saved() == other)
        }
        // Desktop projects sync: shareProjects, syncProjects, timestamped --at, and per-host coalescing
        final class DeferredProjectsExec: RemoteExecutor {
            var calls: [(remote: String, host: String, stdin: String)] = []
            var pendingFinish: [() -> Void] = []
            @discardableResult func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
                calls.append((remote, h, stdin))
                pendingFinish.append { onFinish(RPCResult(stdout: "[]", exitCode: 0)) }
                return Process()
            }
            @discardableResult func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool, onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void, onFinish: @escaping (RPCResult) -> Void) -> Process { Process() }
            func finishNext() { if !pendingFinish.isEmpty { pendingFinish.removeFirst()() } }
        }
        let projExec = DeferredProjectsExec()
        let projCore = Core(session: -9052, executor: projExec)
        let p1 = Data(#"[{"id":"p1","name":"Com","repos":["shop"],"dirs":[]}]"#.utf8)
        let p2 = Data(#"[{"id":"p1","name":"Commerc","repos":["shop"],"dirs":[]}]"#.utf8)
        let p3 = Data(#"[{"id":"p1","name":"Commerce","repos":["shop","billing"],"dirs":[]}]"#.utf8)
        projCore.sendProjects(p1, at: 100.0, to: "devbox")
        projCore.sendProjects(p2, at: 101.0, to: "devbox")  // coalesced while p1 is in flight
        projCore.sendProjects(p3, at: 102.0, to: "devbox")  // replaces p2
        projCore.sendProjects(p2, at: 101.5, to: "devbox")  // older delayed reconnect must not overwrite newer pending p3
        let coalescedWhileInFlight = projExec.calls.count == 1
        projExec.finishNext()
        projExec.finishNext()
        check("projects sharing: sendProjects serializes per host, coalesces intermediate edits, keeps newest pending --at",
              coalescedWhileInFlight && projExec.calls.count == 2
              && projExec.calls[0].remote.contains("/projects.py set --at 100.000")
              && projExec.calls[0].stdin == String(decoding: p1, as: UTF8.self)
              && projExec.calls[1].remote.contains("/projects.py set --at 102.000")
              && projExec.calls[1].stdin == String(decoding: p3, as: UTF8.self))

        // shareProjects debounces rapid edits, cancels earlier timers, and bumps --at monotonically
        let debMock = MockExecutor { _, _, _ in RPCResult(stdout: "[]", exitCode: 0) }
        let debCore = Core(session: -9054, executor: debMock)
        debCore.shareProjects(p1, debounce: 0.04, now: 600.0, force: true)
        debCore.shareProjects(p3, debounce: 0.04, now: 600.0, force: true)
        let beforeFire = debMock.calls.isEmpty
        let fired = spin(until: { !debMock.calls.isEmpty })
        check("projects sharing: shareProjects debounces rapid edits and bumps --at monotonically",
              beforeFire && fired && !debMock.calls.isEmpty
              && debMock.calls.allSatisfy {
                  $0.remote.contains("/projects.py set --at 600.001") && $0.stdin == String(decoding: p3, as: UTF8.self)
              })
        try? FileManager.default.removeItem(at: debCore.transcriptFile)
        try? FileManager.default.removeItem(at: debCore.questionsURL)

        // shareProjects routes to awayHosts with monotonic --at; syncProjects reads projects.json + mtime
        let syncMock = MockExecutor { _, _, _ in RPCResult(stdout: "[]", exitCode: 0) }
        let syncCore = Core(session: -9053, executor: syncMock)
        syncCore.shareProjects(p3, debounce: 0, now: 500.0, force: true)
        let tmpProj = FileManager.default.temporaryDirectory.appendingPathComponent("gl-proj-\(UUID().uuidString).json")
        try? p3.write(to: tmpProj)
        try? FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSince1970: 450.0)], ofItemAtPath: tmpProj.path)
        syncCore.syncProjects(with: "devbox", file: tmpProj, force: true)
        try? FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSince1970: 0.0)], ofItemAtPath: tmpProj.path)
        syncCore.syncProjects(with: "devbox", file: tmpProj, force: true)
        try? FileManager.default.removeItem(at: tmpProj)
        check("projects sharing: shareProjects routes to hosts and syncProjects preserves mtime (including epoch 0)",
              syncMock.calls.count >= 3
              && syncMock.calls.first?.remote.contains("/projects.py set --at 500.000") == true
              && syncMock.calls[syncMock.calls.count - 2].host == "devbox"
              && syncMock.calls[syncMock.calls.count - 2].remote.contains("/projects.py set --at 450.000") == true
              && syncMock.calls.last?.host == "devbox"
              && syncMock.calls.last?.remote.contains("/projects.py set --at 0.000") == true
              && syncMock.calls.last?.stdin == String(decoding: p3, as: UTF8.self))
        check("projects sharing: missing-script classification suppresses absent projects.py only",
              Core.isMissingProjectsScript(RPCResult(stdout: "", stderrTail: "command not found", exitCode: 127))
              && Core.isMissingProjectsScript(RPCResult(stdout: "", stderrTail: "python3: can't open file '/x/projects.py': [Errno 2] No such file or directory", exitCode: 2))
              && !Core.isMissingProjectsScript(RPCResult(stdout: "", stderrTail: "projects: [Errno 2] No such file or directory: '/bad/path'", exitCode: 2))
              && !Core.isMissingProjectsScript(RPCResult(stdout: "", stderrTail: "projects.py: No such file", exitCode: 1)))
        try? FileManager.default.removeItem(at: projCore.transcriptFile)
        try? FileManager.default.removeItem(at: projCore.questionsURL)
        try? FileManager.default.removeItem(at: syncCore.transcriptFile)
        try? FileManager.default.removeItem(at: syncCore.questionsURL)
        for k in keys + [SharedAway.key] { ud.removeObject(forKey: k) }
    }
    let wrap = AwayHours(enabled: true, startMinutes: 23 * 60, endMinutes: 7 * 60, interruptKinds: [])
    check("away: a window past midnight wraps",
          wrap.isAway(at: at(23, 30), calendar: cal) && wrap.isAway(at: at(1), calendar: cal) && !wrap.isAway(at: at(12), calendar: cal))
    var off = def; off.enabled = false
    let same = AwayHours(enabled: true, startMinutes: 300, endMinutes: 300, interruptKinds: [])
    check("away: turned off, or start == end, never holds", !off.isAway(at: at(4), calendar: cal) && !same.isAway(at: at(5), calendar: cal))
    check("away: an always-interrupt kind bypasses; others hold only inside the window",
          !def.shouldHold(pingKind: "automation-failed", at: at(4), calendar: cal) && def.shouldHold(pingKind: "ci-outage", at: at(4), calendar: cal)
          && def.shouldHold(pingKind: "forge-outage", at: at(4), calendar: cal) && def.shouldHold(pingKind: "review-verdict", at: at(4), calendar: cal)
          && !def.shouldHold(pingKind: "review-verdict", at: at(9), calendar: cal))
    check("away: minutes wrap into a day; kinds normalize, dedupe and drop free text",
          AwayHours.clampMinutes(-30) == 1410 && AwayHours.clampMinutes(1500) == 60
          && AwayHours.normalizeKinds(["CI-Outage", "ci-outage", "", "two words"]) == ["ci-outage"])

    // Settings bind through Core to the same defaults notify reads
    func diagNotify(since n: Int) -> [String] {
        Diag.q.sync {}
        let raw = (try? String(contentsOf: Diag.url, encoding: .utf8)) ?? ""
        return raw.split(separator: "\n").dropFirst(n).compactMap { (try? JSONSerialization.jsonObject(with: Data($0.utf8))) as? [String: Any] }
            .filter { $0["kind"] as? String == "notify" }.map { $0["why"] as? String ?? "" }
    }
    func diagCount() -> Int { Diag.q.sync {}; return ((try? String(contentsOf: Diag.url, encoding: .utf8)) ?? "").split(separator: "\n").count }
    let grace = Core.outboxGrace, giveUp = Core.outboxGiveUp, outboxNow = Core.outboxNow
    var tnow = Date()
    Core.outboxNow = { tnow }  // before the Cores: their launch time is on the test clock too
    let savedBudget = ud.object(forKey: "bannerBudget")
    let savedBudgetVal = AppSettings.shared.bannerBudget
    ud.set(-1, forKey: "bannerBudget")  // before the Cores: the morning's replays here are about away hours; runAwayBudgetTests spends the budget
    AppSettings.shared.bannerBudget = -1
    let c = Core(session: 0), side = Core(session: -9021), fresh = Core(session: -9022)
    defer {
        AppSettings.shared.bannerBudget = savedBudgetVal
        if let savedBudget { ud.set(savedBudget, forKey: "bannerBudget") } else { ud.removeObject(forKey: "bannerBudget") }
        for k in keys { ud.removeObject(forKey: k) }
        for x in [c, side, fresh] { x.questions = [] }
        ud.removeObject(forKey: "quiet"); Core.outboxGrace = grace; Core.outboxGiveUp = giveUp; Core.outboxNow = outboxNow
    }
    Core.outboxGrace = 0
    ud.set(false, forKey: "quiet")
    var clock = at(4)
    for x in [c, side, fresh] { x.awayCalendar = cal; x.awayClock = { clock } }
    c.ping("#start 0"); side.ping("#start 0")  // their outboxes caught up (fresh's hasn't: a restart)
    c.awayStartMinutes = 1500  // a bad value clamps
    check("away: Settings values persist (clamped) and reach the config notify reads",
          c.awayStartMinutes == 60 && ud.integer(forKey: AwayHours.startKey) == 60 && AwayHours.load(from: ud).startMinutes == 60)
    c.awayStartMinutes = AwayHours.defaultStartMinutes
    c.awayInterruptKinds = ["agent-stuck", "Agent-Stuck", "ci-outage"]
    check("away: the always-interrupt list saves normalized", AwayHours.load(from: ud).interruptKinds == ["agent-stuck", "ci-outage"])
    c.awayInterruptKinds = ["ci-outage", "forge-outage", "automation-failed"]  // all three switched on in Settings: kept, not migrated away
    check("away: switching on both outages beside crashed automation makes all three interrupt",
          c.awayHoursConfig.interrupts("ci-outage") && c.awayHoursConfig.interrupts("forge-outage") && c.awayInterruptKinds.count == 3)
    c.awayInterruptKinds = AwayHours.defaultInterruptKinds

    // A ping at 04:00 makes no banner, logs why: away, and waits in the queue; an always-interrupt kind still banners
    c.questions = []; c.unread = 0; c.lastBanner = nil
    var mark = diagCount()
    c.asks(#"{"text": "ws-a: merge held?\nOptions: merge | hold", "key": "ws-a", "ws": ["ws-a"], "ping_kind": "merge-held"}"#)
    check("away: a ping at 04:00 makes no banner, logs why: away, and waits in the queue marked held",
          c.lastBanner == nil && diagNotify(since: mark) == ["silent", "away"] && c.waiting.count == 1 && c.waiting[0].awayHeldAt == at(4) && c.unread == 1)
    mark = diagCount()
    c.ping(#"{"text": "ws-a: merge held?\nOptions: merge | hold", "key": "ws-a", "ws": ["ws-a"], "ping_kind": "merge-held"}"#)
    check("away: its repeat logs away (not replaced) and stays one question", c.lastBanner == nil && diagNotify(since: mark) == ["away"] && c.waiting.count == 1)
    check("away: and it's still held", c.waiting.first?.awayHeldAt == at(4))
    c.asks(#"{"text": "nightly crashed?\nOptions: retry | wait", "key": "@automation-failed", "ping_kind": "automation-failed"}"#)
    check("away: an always-interrupt kind (crashed automation) still banners at 04:00",
          c.lastBanner?["text"] as? String == "nightly crashed?" && c.lastBanner?["pingKind"] as? String == "automation-failed")
    c.ping(#"{"resolve": "@automation-failed"}"#)
    c.lastBanner = nil; mark = diagCount()
    c.asks(#"{"text": "CI is down on fix-auth?\nOptions: retry | wait", "key": "@ci-outage", "ws": ["fix-auth"], "ping_kind": "ci-outage"}"#)
    check("away: a CI outage is held by default at 04:00 (why: away)", c.lastBanner == nil && diagNotify(since: mark) == ["silent", "away"])
    c.ping(#"{"resolve": "@ci-outage"}"#)
    c.lastBanner = nil
    check("away: nothing is presented while still away", c.flushAwayHeld() == 0 && c.lastBanner == nil)
    let heldID = c.waiting.first { $0.key == "ws-a" }?.id
    if let heldID { c.recordPingOpen(id: heldID, via: "queue", now: at(5)) }  // a background queue's selection opens it

    // After 08:00 the one held question banners as it was asked, once, even though the queue opened it overnight
    clock = at(8, 30)
    check("away: after 08:00 the one held ping is shown as its own banner (opened overnight or not)",
          c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-a: merge held?"
          && c.lastBanner?["questionID"] as? String == heldID?.uuidString && c.lastBanner?["openQueue"] == nil
          && !c.questions.contains { $0.awayHeldAt != nil })
    c.lastBanner = nil
    check("away: presented once, not every tick", c.flushAwayHeld() == 0 && c.lastBanner == nil)

    // Several held: one round-up that opens the main window's Decision Queue; a resolved one isn't counted
    clock = at(5)
    c.asks(#"{"text": "ws-b: review?\nOptions: ok | no", "key": "ws-b", "ping_kind": "review-verdict"}"#)
    c.asks(#"{"text": "ws-c: goal?\nOptions: ok | no", "key": "ws-c", "ping_kind": "goal"}"#)
    c.asks(#"{"text": "ws-d: cleanup?\nOptions: ok | no", "key": "ws-d", "ping_kind": "cleanup"}"#)
    c.ping(#"{"resolve": "ws-d", "why": "done"}"#)
    clock = at(8)
    let n = c.flushAwayHeld()
    check("away: at 08:00 several held questions become one round-up that opens the Decision Queue: \(n)",
          n == 2 && (c.lastBanner?["openQueue"] as? Bool) == true && (c.lastBanner?["bannerID"] as? String)?.hasPrefix("away-summary:0:") == true
          && (c.lastBanner?["text"] as? String)?.contains("ws-b: review?") == true && c.waiting.filter { ["ws-b", "ws-c"].contains($0.key) }.count == 2)

    // Two round-ups in one morning (two hosts caught up at different times) don't share an id, so neither replaces the other
    let firstID = c.lastBanner?["bannerID"] as? String
    clock = at(5)
    c.asks(#"{"text": "ws-b2: second?\nOptions: ok | no", "key": "ws-b2", "ping_kind": "goal"}"#)
    c.asks(#"{"text": "ws-c2: second?\nOptions: ok | no", "key": "ws-c2", "ping_kind": "goal"}"#)
    clock = at(8, 5)
    check("away: a second round-up the same morning has its own id",
          c.flushAwayHeld() == 2 && (c.lastBanner?["bannerID"] as? String).map { $0 != firstID && $0.hasPrefix("away-summary:0:") } == true)

    // A terminal alert held overnight keeps its own banner and its pane, beside a question in the same flush
    clock = at(5); c.lastBanner = nil
    c.asks(#"{"text": "ws-t: beside?\nOptions: ok | no", "key": "ws-t", "ping_kind": "goal"}"#)
    let pane: [String: Any] = ["wid": 1, "windowNumber": 7, "pane": 2, "ws": "ws-t"]
    c.notify(title: "Agent finished", body: "pane done", subtitle: nil, reply: false, id: "term-7", pane: pane, pingKind: "agent-finished")
    check("away: a terminal banner at 05:00 is held too", c.lastBanner == nil)
    clock = at(8); mark = diagCount()
    check("away: at 08:00 a held question and a held terminal alert each get their banner, the alert's pane kept",
          c.flushAwayHeld() == 2 && diagNotify(since: mark) == ["shown", "shown"] && c.lastBanner?["text"] as? String == "pane done"
          && (c.lastBanner?["pane"] as? [String: Any])?["windowNumber"] as? Int == 7 && !c.questions.contains { $0.awayHeldAt != nil })
    clock = at(5)
    side.asks(#"{"text": "ws-s1: one?\nOptions: ok | no", "key": "ws-s1", "ping_kind": "goal"}"#)
    side.asks(#"{"text": "ws-s2: two?\nOptions: ok | no", "key": "ws-s2", "ping_kind": "goal"}"#)
    clock = at(8)
    check("away: a second window's round-up has its own id (each round-up does: two hosts' don't replace each other) and doesn't open the main window's queue",
          side.flushAwayHeld() == 2 && (side.lastBanner?["bannerID"] as? String)?.hasPrefix("away-summary:-9021:") == true && side.lastBanner?["openQueue"] == nil)

    // A chat turn's held banner comes back as it was: its "Done:" body, freeform, its question
    clock = at(4); c.lastBanner = nil
    var chatQ = Question(text: "Which first?", options: ["a", "b"], ping: false, kind: "chat"); chatQ.host = host
    c.questions.append(chatQ)
    c.notify(title: "Done: plan the week", body: "Here is the plan. Which first?", subtitle: "3s", questionID: chatQ.id, freeform: true, pingKind: "chat")
    clock = at(8)
    check("away: a held chat turn is replayed with its own body and reply, not rebuilt from the question",
          c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "Here is the plan. Which first?"
          && c.lastBanner?["freeform"] as? Bool == true && c.lastBanner?["questionID"] as? String == chatQ.id.uuidString)

    // Adding a kind to Always interrupt lets its held ones go at once
    clock = at(4); c.lastBanner = nil
    c.asks(#"{"text": "ws-f: stuck?\nOptions: retry | stop", "key": "ws-f", "ping_kind": "agent-stuck"}"#)
    check("away: an agent-stuck ping at 04:00 is held", c.lastBanner == nil)
    c.awayInterruptKinds = AwayHours.defaultInterruptKinds + ["agent-stuck"]
    check("away: adding agent-stuck to Always interrupt shows the held one at once (still 04:00)", c.lastBanner?["text"] as? String == "ws-f: stuck?")
    c.awayInterruptKinds = AwayHours.defaultInterruptKinds

    // An answer that didn't send (decisions.answer exit 255 → answerBack) keeps its hold: both held questions come back at 08:00;
    // a retry that lands is never presented; one resolved while its answer was sending stays closed
    clock = at(4); c.lastBanner = nil
    c.asks(#"{"text": "ws-fail: keep them?\nOptions: Keep them | Drop", "key": "ws-fail", "ping_kind": "agent-stuck"}"#)
    c.asks(#"{"text": "ws-ctl: control?\nOptions: ok | no", "key": "ws-ctl", "ping_kind": "agent-stuck"}"#)
    let fq = c.waiting.first { $0.key == "ws-fail" }
    check("away: the held question to answer was asked", fq?.awayHeldAt == at(4))
    if let fq {
        c.answer(fq, "Keep them", send: false)  // what deliver() records before decisions.answer; its exit 255 → answerBack
        let mid = c.questions.first { $0.id == fq.id }
        c.answerBack(fq, "Keep them", "failed", "the server didn't answer (exit 255)")
        let back = c.questions.first { $0.id == fq.id }
        check("away: a failed answer reopens the held question with its hold",
              mid?.answer == "Keep them" && mid?.awayHeldAt == nil && back?.answer == nil && back?.awayHeldAt == at(4) && c.lastBanner == nil)
        let again = c.questions.first { $0.id == fq.id }
        if let again { c.answer(again, "Keep them", send: false); c.answerBack(again, "Keep them", "failed", "exit 255") }  // the retry fails too
        check("away: a failed retry keeps the hold too", again != nil && c.questions.first { $0.id == fq.id }?.awayHeldAt == at(4))
    }
    clock = at(8)
    let both = c.flushAwayHeld()
    check("away: at 08:00 the twice-failed answer's question and its control come back together in one round-up: \(both)",
          both == 2 && (c.lastBanner?["text"] as? String)?.contains("ws-fail: keep them?") == true
          && (c.lastBanner?["text"] as? String)?.contains("ws-ctl: control?") == true)
    for k in ["ws-fail", "ws-ctl"] { c.ping("{\"resolve\": \"\(k)\"}") }
    clock = at(4).addingTimeInterval(24 * 3600); c.lastBanner = nil
    c.asks(#"{"text": "ws-retry: retry lands?\nOptions: ok | no", "key": "ws-retry", "ping_kind": "agent-stuck"}"#)
    c.asks(#"{"text": "ws-gone: resolved meanwhile?\nOptions: ok | no", "key": "ws-gone", "ping_kind": "agent-stuck"}"#)
    var retried = false, closedStays = false
    if let rq = c.waiting.first(where: { $0.key == "ws-retry" }) {
        c.answer(rq, "ok", send: false); c.answerBack(rq, "ok", "failed", "exit 255")
        if let again = c.questions.first(where: { $0.id == rq.id && $0.answer == nil }) {
            var states: [String] = []
            let priorOnAnswer = c.onAnswer
            c.onAnswer = { _, _, state, _ in states.append(state) }
            c.answer(again, "ok", send: false); c.answerLanded(again, "ok", "done")  // the retry lands (decisions.py tick)
            c.onAnswer = priorOnAnswer
            let landed = c.questions.first { $0.id == rq.id }
            retried = landed?.answer == "ok" && landed?.awayHeldAt == nil && states == ["done"]
        }
    }
    c.ping(#"{"text": "ws-out: still on its way?\nOptions: ok | no", "key": "ws-out", "ping_kind": "agent-stuck"}"#)
    if let oq = c.waiting.first(where: { $0.key == "ws-out" }) {
        let id = oq.id.uuidString, words = { c.sendingWord(id) }
        c.answer(oq, "ok", send: false); let out = words()
        c.answerRecorded(oq, "ok"); let recorded = words()
        c.answerLanded(oq, "ok", "done")
        check("answers: a page that opens while one is on its way hears of it, and not once its host has it",
              out?["state"] as? String == "sending" && out?["text"] as? String == "ok" && out?["id"] as? String == id && recorded == nil && words() == nil)
    } else { check("answers: a page that opens while one is on its way hears of it", false) }
    if let gq = c.waiting.first(where: { $0.key == "ws-gone" }) {
        c.answer(gq, "ok", send: false)
        c.ping(#"{"resolve": "ws-gone", "why": "merged"}"#)  // the resolve lands while the answer is still sending
        c.answerBack(gq, "ok", "failed", "exit 255")
        let after = c.questions.first { $0.id == gq.id }
        closedStays = after?.answer == "(resolved: merged)" && after?.awayHeldAt == nil && !c.waiting.contains { $0.id == gq.id }
    }
    check("away: a failed answer to a question resolved meanwhile stays closed, with no hold", closedStays)
    // Cleared chat answers that never settle (40: the cap then holds only them) don't crowd out the next answers' records
    let priorSSHCap = sshOverride
    sshOverride = { _, _, _, _, onExit in onExit(0); return Process() }  // chat.py new
    for n in 0..<40 {
        var cq = Question(text: "cap chat \(n)?", options: ["a"], ping: false, kind: "chat"); cq.host = host
        c.questions.append(cq); c.answer(cq, "a", send: false)
    }
    c.clear(keepQueue: true)
    sshOverride = priorSSHCap
    c.asks(#"{"text": "ws-cap: still tracked?\nOptions: ok | no", "key": "ws-cap", "ping_kind": "agent-stuck"}"#)
    c.asks(#"{"text": "ws-cap2: newer?\nOptions: ok | no", "key": "ws-cap2", "ping_kind": "agent-stuck"}"#)
    var capStays = false, overlapped = false
    if let cq = c.waiting.first(where: { $0.key == "ws-cap" }) {
        c.answer(cq, "ok", send: false)
        if let newer = c.waiting.first(where: { $0.key == "ws-cap2" }) { c.answer(newer, "ok", send: false); overlapped = true }  // two sends overlap
        c.ping(#"{"resolve": "ws-cap", "why": "merged"}"#)
        c.answerBack(cq, "ok", "failed", "exit 255")
        capStays = overlapped && c.questions.first { $0.id == cq.id }?.answer == "(resolved: merged)" && !c.waiting.contains { $0.key == "ws-cap" }
    }
    check("away: with 20 cleared answers recorded, an answer is still tracked with a newer one overlapping (resolved mid-send stays closed)", capStays)
    c.questions.removeAll { $0.text.hasPrefix("cap chat ") || $0.key == "ws-cap2" }
    // Not only held ones: a Desk ping superseded while its answer is sending, then resolved in its successor's name, stays superseded
    c.asks(#"{"text": "ws-desk: old ask?\nOptions: ok | no", "key": "ws-desk", "ping_kind": "goal", "delivery": "desk"}"#)
    var deskStays = false
    if let dq = c.waiting.first(where: { $0.key == "ws-desk" }) {
        c.answer(dq, "ok", send: false)
        c.asks(#"{"text": "ws-desk: new ask?\nOptions: ok | no", "key": "ws-desk", "ping_kind": "goal", "delivery": "desk"}"#)
        c.ping(#"{"resolve": "ws-desk", "why": "done"}"#)
        c.answerBack(dq, "ok", "failed", "exit 255")
        deskStays = c.questions.first { $0.id == dq.id }?.answer == "(superseded)" && !c.waiting.contains { $0.key == "ws-desk" }
    }
    check("away: a Desk ping superseded while its answer was sending stays superseded after a failure (not the successor's resolve)", deskStays)
    clock = at(8).addingTimeInterval(24 * 3600)
    check("away: a retry that lands (and a question resolved while sending) is never presented when away hours end",
          retried && c.flushAwayHeld() == 0 && c.lastBanner == nil)

    // A held chat turn whose answer fails comes back with its own "Done:" banner, though a tick ran while it was sending
    clock = at(4).addingTimeInterval(2 * 24 * 3600); c.lastBanner = nil
    var failQ = Question(text: "Which one?", options: ["a", "b"], ping: false, kind: "chat"); failQ.host = host
    c.questions.append(failQ)
    c.notify(title: "Done: sort the list", body: "Sorted. Which one?", subtitle: "2s", questionID: failQ.id, freeform: true, pingKind: "chat")
    let heldChat = c.questions.first { $0.id == failQ.id }
    if let heldChat { c.answer(heldChat, "a", send: false) }
    clock = at(4, 30).addingTimeInterval(2 * 24 * 3600)
    _ = c.flushAwayHeld()  // a tick while the turn runs: the question isn't held then, so its banner copy goes
    if let heldChat { c.answerBack(heldChat, "a", "failed", "the turn failed") }
    clock = at(8).addingTimeInterval(2 * 24 * 3600)
    check("away: a held chat turn whose answer failed comes back with its own body and reply",
          heldChat?.awayHeldAt != nil && c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "Sorted. Which one?"
          && c.lastBanner?["freeform"] as? Bool == true)
    c.questions.removeAll { $0.id == failQ.id }
    clock = at(4)
    // ...unless the chat was cleared meanwhile ([chat: reset] with the answer still queued): it stays closed, with no banner
    clock = at(4).addingTimeInterval(3 * 24 * 3600); c.lastBanner = nil
    var oldQ = Question(text: "Which old one?", options: ["a", "b"], ping: false, kind: "chat"); oldQ.host = host
    c.questions.append(oldQ)
    c.notify(title: "Done: old turn", body: "Old. Which old one?", subtitle: nil, questionID: oldQ.id, freeform: true, pingKind: "chat")
    let heldOld = c.questions.first { $0.id == oldQ.id }
    let priorSSH = sshOverride, priorChatHost = c.chatHost
    var resetLine: ((String) -> Void)?, turns = 0
    sshOverride = { remote, _, _, onLine, onExit in  // the first turn waits; the queued answer's turn fails; chat.py new is fine
        if remote.contains("chat.py send") {
            turns += 1
            if turns == 1 { resetLine = onLine } else { onLine(#"{"e":"done","ok":false,"text":"The turn failed."}"#) }
        } else { onExit(0) }
        return Process()
    }
    c.chatHost = host
    c.send("Start over")
    if let heldOld { c.answer(heldOld, "a") }  // a real reply, queued behind the running turn
    let queuedOne = c.queue.count == 1 && c.queue.first?.answering?.q.id == oldQ.id
    resetLine?(#"{"e":"done","ok":true,"text":"Fresh.\n[chat: reset]"}"#)  // Clear(keepQueue: true), then the queued reply's turn fails
    let failedTurn = spin { turns == 2 && c.run == nil && c.questions.first { $0.id == oldQ.id }?.answer != "a" }
    sshOverride = priorSSH; c.chatHost = priorChatHost
    clock = at(8).addingTimeInterval(3 * 24 * 3600)
    let cleared = c.questions.first { $0.id == oldQ.id }
    let replayed = c.flushAwayHeld()  // the stub turns' own "Done:" alerts were held too: they may replay, the cleared question mustn't
    check("away: a failed answer from a cleared chat stays closed and comes back with no banner: \(queuedOne),\(failedTurn),\(turns),\(cleared?.answer ?? "nil")",
          queuedOne && failedTurn && heldOld?.awayHeldAt != nil && cleared?.answer == "(cleared)" && cleared?.awayHeldAt == nil
          && (replayed == 0 || (c.lastBanner?["questionID"] as? String != oldQ.id.uuidString && c.lastBanner?["text"] as? String != "Old. Which old one?"
              && c.lastBanner?["openQueue"] == nil)))
    c.questions.removeAll { $0.id == oldQ.id }
    clock = at(4)

    // A Mac asleep from before 08:00 into the next window still presents what the last window held
    c.lastBanner = nil
    c.asks(#"{"text": "ws-g: overnight?\nOptions: ok | no", "key": "ws-g", "ping_kind": "goal"}"#)
    clock = at(4).addingTimeInterval(24 * 3600 + 30 * 60)  // 04:30 the next day: away again
    check("away: held at 04:00, woken at 04:30 the next day: presented, not held another day",
          c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-g: overnight?")

    // A held notice doesn't come back over a newer banner with its id. An auto-answer posts none any more, so this one is held directly
    clock = at(4); c.lastBanner = nil
    func notice(_ id: String) {
        c.notify(title: "Greenlight", body: "\(id): answered for you", subtitle: nil, reply: false, id: id, pingKind: "keep-draft")
    }
    mark = diagCount(); notice("ws-h0")
    let noticeHeld = c.lastBanner == nil && diagNotify(since: mark) == ["away"]
    clock = at(8)
    check("away: (control: a held notice nothing replaced shows at 08:00)",
          noticeHeld && c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-h0: answered for you")
    clock = at(4); c.lastBanner = nil; mark = diagCount()
    c.ping(#"{"text": "ws-h: keep draft?\nOptions: keep | ready", "key": "ws-h", "ping_kind": "keep-draft", "auto": {"id": "a1", "choice": "keep"}}"#)
    notice("ws-h")
    check("away: an auto-answer at 04:00 is silent, a notice under its id is held", c.lastBanner == nil && diagNotify(since: mark) == ["silent", "away"])
    c.asks(#"{"text": "ws-h: nightly crashed?\nOptions: retry | wait", "key": "ws-h", "ping_kind": "automation-failed"}"#)
    check("away: an interrupting banner under the same id drops the held notice", c.lastBanner?["text"] as? String == "ws-h: nightly crashed?")
    clock = at(8); c.lastBanner = nil
    check("away: so nothing replaces it at 08:00", c.flushAwayHeld() == 0 && c.lastBanner == nil)

    // After a restart, held pings wait `outboxGrace` past their outbox's #start, so a resolve sent meanwhile lands first
    var saved = Question(text: "ws-r: restart?", options: ["ok"], ping: true, ts: at(4), key: "ws-r", kind: "goal")
    var gone = Question(text: "ws-x: resolved meanwhile?", options: ["ok"], ping: true, ts: at(4), key: "ws-x", kind: "goal")
    saved.host = host; saved.awayHeldAt = at(4); gone.host = host; gone.awayHeldAt = at(4)
    fresh.questions = [saved, gone]; clock = at(9)
    check("away: after a restart, held pings wait for the outbox", fresh.flushAwayHeld() == 0 && fresh.lastBanner == nil)
    Core.outboxGrace = 60
    fresh.ping("#start 0")
    check("away: and for the grace after its #start", fresh.flushAwayHeld() == 0 && fresh.lastBanner == nil)
    fresh.ping(#"{"resolve": "ws-x", "why": "done"}"#)
    Core.outboxGrace = 0
    check("away: once caught up only the unresolved one is shown, rebuilt from the question",
          fresh.flushAwayHeld() == 1 && fresh.lastBanner?["text"] as? String == "ws-r: restart?"
          && fresh.lastBanner?["questionID"] as? String == saved.id.uuidString)

    // A wake restarts the wait; a tail that exits waits for its next #start; each host's outbox is its own
    clock = at(4); c.lastBanner = nil
    c.asks(#"{"text": "ws-w: woke?\nOptions: ok | no", "key": "ws-w", "ping_kind": "goal"}"#)
    clock = at(9); Core.outboxGrace = 60; tnow += 120  // its outbox started long ago: only the wake makes it wait
    c.outboxWoke()
    check("away: right after a wake held pings wait", c.flushAwayHeld() == 0 && c.lastBanner == nil)
    tnow += 61
    check("away: then show", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-w: woke?")
    Core.outboxGrace = 0
    clock = at(4)
    c.asks(#"{"text": "ws-x2: dropped?\nOptions: ok | no", "key": "ws-x2", "ping_kind": "goal"}"#)
    clock = at(9); tnow += 400; c.outboxExited(host)  // launch and the last wake are long past: only the exit holds them
    check("away: a tail that exited holds its pings back until it starts again", c.flushAwayHeld() == 0)
    c.ping("#start 0")
    check("away: and its #start lets them go", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-x2: dropped?")
    clock = at(4)
    c.asks(#"{"text": "ws-x3: unreachable?\nOptions: ok | no", "key": "ws-x3", "ping_kind": "goal"}"#)
    clock = at(9); c.outboxExited(host); tnow += Core.outboxGiveUp - 100
    c.outboxExited(host)  // a failed retry later: the wait still counts from the first exit
    check("away: a host still down after retries holds its pings back until outboxGiveUp", c.flushAwayHeld() == 0)
    tnow += 150
    check("away: then shows them (outboxGiveUp since it went down, not since the last retry)",
          c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-x3: unreachable?")
    c.ping("#start 0"); tnow += 400  // a real session
    clock = at(4)
    c.asks(#"{"text": "ws-x5: flapping?\nOptions: ok | no", "key": "ws-x5", "ping_kind": "goal"}"#)
    clock = at(9); c.outboxExited(host)  // after a real session: down from now
    check("away: a tail that drops after a real session holds its pings back afresh", c.flushAwayHeld() == 0)
    tnow += Core.outboxGiveUp - 100; Core.outboxGrace = 60
    c.ping("#start 0"); tnow += 1; c.outboxExited(host)  // a retry whose tail starts and dies a second later: still down since the drop
    Core.outboxGrace = 0; tnow += 150
    check("away: a tail that starts and dies on each retry still gives up outboxGiveUp after the drop",
          c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-x5: flapping?")
    c.ping("#start 0"); tnow += 400
    clock = at(4)
    c.asks(#"{"text": "ws-x4: slept?\nOptions: ok | no", "key": "ws-x4", "ping_kind": "goal"}"#)
    clock = at(9); c.outboxExited(host); tnow += 3600; Core.outboxGrace = 30  // the tail died, then the Mac slept an hour
    c.outboxWoke()
    check("away: a tail that died before a sleep still holds its pings right after the wake", c.flushAwayHeld() == 0)
    c.ping("#start 0"); Core.outboxGrace = 0
    check("away: until it caught up again", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-x4: slept?")
    tnow += 400
    clock = at(4)
    c.asks(#"{"text": "ws-x6: lid?\nOptions: ok | no", "key": "ws-x6", "ping_kind": "goal"}"#)
    clock = at(9); c.outboxExited(host); tnow += 3600; Core.outboxGrace = 30
    c.outboxWoke(); tnow += 20; c.outboxWoke()  // the lid opened, closed, opened again
    check("away: frequent wakes hold a down host's pings only one grace past the last wake", c.flushAwayHeld() == 0)
    tnow += 11
    check("away: (the last wake's grace, not the first's)", c.flushAwayHeld() == 0)
    tnow += 20
    check("away: not for good", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-x6: lid?")
    Core.outboxGrace = 0; c.ping("#start 0")
    let mac = isLocalHost(host) ? "other-host" : "local"
    var local = Question(text: "mac-ws: local?", options: ["ok"], ping: true, ts: at(4), key: "mac-ws", kind: "goal")
    var remote = Question(text: "srv-ws: server?", options: ["ok"], ping: true, ts: at(4), key: "srv-ws", kind: "goal")
    local.host = mac; local.awayHeldAt = at(4); remote.host = host; remote.awayHeldAt = at(4)
    let lone = Core(session: -9024)  // launched now, on the test clock
    lone.awayCalendar = cal; lone.awayClock = { clock }
    defer { lone.questions = [] }
    lone.questions = [local, remote]
    check("away: held pings wait for their own outbox", lone.flushAwayHeld() == 0)
    lone.ping("#start 0", from: mac)
    check("away: the Mac's outbox started, the server's not: only the Mac's ping shows",
          lone.flushAwayHeld() == 1 && lone.lastBanner?["text"] as? String == "mac-ws: local?" && lone.questions.contains { $0.key == "srv-ws" && $0.awayHeldAt != nil })
    tnow += Core.outboxGiveUp + 1
    check("away: a host whose tail never starts (unreachable, or not configured any more) stops holding them back after outboxGiveUp",
          lone.flushAwayHeld() == 1 && lone.lastBanner?["text"] as? String == "srv-ws: server?")

    // A tail up for hours that dies just after a wake starts a fresh give-up, even with an old outage on record; its
    // reconnect's #start still waits its grace
    c.outboxExited(host); tnow += 60; c.ping("#start 0"); tnow += 3600  // the old outage, then a long session
    clock = at(4)
    c.asks(#"{"text": "ws-x7: morning?\nOptions: ok | no", "key": "ws-x7", "ping_kind": "goal"}"#)
    clock = at(9); tnow += 3600; Core.outboxGrace = 30  // asleep all night
    c.outboxWoke(); tnow += 3; c.outboxExited(host)  // the tail notices the dead connection
    tnow += 15; c.outboxExited(host)  // a retry before the Wi-Fi is back
    tnow += 13
    check("away: a tail that ended a long session just after a wake holds its pings past the wake's grace", c.flushAwayHeld() == 0)
    c.ping("#start 0")
    check("away: its reconnect waits its grace", c.flushAwayHeld() == 0)
    tnow += 31
    check("away: then shows them", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-x7: morning?")
    Core.outboxGrace = 0

    // A wake gives a host that never started a tail (since launch) one grace too
    var never = Question(text: "ws-n: never?", options: ["ok"], ping: true, ts: at(4), key: "ws-n", kind: "goal")
    never.host = host; never.awayHeldAt = at(4)
    let late = Core(session: -9025)
    late.awayCalendar = cal; late.awayClock = { clock }
    defer { late.questions = [] }
    late.questions = [never]; tnow += 3600; Core.outboxGrace = 30
    late.outboxWoke()
    check("away: a wake an hour after launch, no tail yet: its pings wait a grace", late.flushAwayHeld() == 0)
    tnow += 31; Core.outboxGrace = 0
    check("away: then show", late.flushAwayHeld() == 1 && late.lastBanner?["text"] as? String == "ws-n: never?")

    // Quiet: held items wait while it's on, and show when it's off
    clock = at(4); c.lastBanner = nil
    c.asks(#"{"text": "ws-q2: quiet?\nOptions: ok | no", "key": "ws-q2", "ping_kind": "goal"}"#)
    clock = at(9); ud.set(true, forKey: "quiet")
    check("away: with Quiet on at 09:00 the held one keeps waiting", c.flushAwayHeld() == 0 && c.questions.contains { $0.key == "ws-q2" && $0.awayHeldAt != nil })
    ud.set(false, forKey: "quiet")
    check("away: Quiet off: it shows", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-q2: quiet?")

    // A repeat the backend re-classified updates the held question's kind in place (no second banner); its new kind can release it
    clock = at(4); c.lastBanner = nil
    c.asks(#"{"text": "ws-k: kind?\nOptions: ok | no", "key": "ws-k", "ping_kind": "agent-stuck"}"#)
    let kq = c.waiting.first { $0.key == "ws-k" }?.id
    c.asks(#"{"text": "ws-k: kind?\nOptions: ok | no", "key": "ws-k", "ping_kind": "trust-prompt"}"#)
    check("away: a re-classified repeat keeps the one held question and takes the new kind, no banner",
          c.lastBanner == nil && c.waiting.filter { $0.key == "ws-k" }.map { "\($0.id == kq),\($0.kind ?? ""),\($0.awayHeldAt != nil)" } == ["true,trust-prompt,true"])
    c.awayInterruptKinds = AwayHours.defaultInterruptKinds + ["trust-prompt"]
    check("away: its new kind interrupting lets it go, its banner saying the new kind",
          c.lastBanner?["text"] as? String == "ws-k: kind?" && c.lastBanner?["pingKind"] as? String == "trust-prompt")
    c.awayInterruptKinds = AwayHours.defaultInterruptKinds

    // The cap of 50 counts held alerts only: 51 held questions don't push out the one alert
    clock = at(4); c.lastBanner = nil
    c.notify(title: "Agent finished", body: "only alert", subtitle: nil, reply: false, id: "term-9", pingKind: "agent-finished")
    for k in 0...50 {
        var q = Question(text: "cap-\(k)?", options: ["ok"], ping: false, kind: "chat"); q.host = host
        c.questions.append(q)
        c.notify(title: "t", body: "b\(k)", subtitle: nil, questionID: q.id, freeform: true, pingKind: "chat")
    }
    clock = at(8)
    check("away: 51 held questions and one alert: the alert still shows", c.flushAwayHeld() == 52 && c.lastBanner?["text"] as? String == "only alert")

    // Held flags survive a restart (questions.json) and old saved questions decode without one
    let legacy = #"{"id":"11111111-2222-3333-4444-555555555556","text":"old?","options":[],"ping":true,"ts":0}"#
    var q = Question(text: "kept?", options: [], ping: true); q.awayHeldAt = at(4)
    let round = (try? JSONEncoder().encode(q)).flatMap { try? JSONDecoder().decode(Question.self, from: $0) }
    let old = try? JSONDecoder().decode(Question.self, from: Data(legacy.utf8))
    check("away: awayHeldAt round-trips and legacy questions decode with none",
          round?.awayHeldAt == at(4) && old != nil && old?.text == "old?" && old?.awayHeldAt == nil)

    // #688: a scheduled Desk round banner held during away hours keeps its roundMeta (slot + settled) on morning replay
    let savedRoundTimes = c.roundTimes, savedLastSlot = c.lastRoundSlot, savedEmptySlot = c.emptySlot
    let savedPendingRound = c.pendingRound, savedRecordedSlots = c.recordedRoundSlots, savedDeskReady = c.deskReady
    defer {
        c.roundTimes = savedRoundTimes; c.lastRoundSlot = savedLastSlot; c.emptySlot = savedEmptySlot
        c.pendingRound = savedPendingRound; c.recordedRoundSlots = savedRecordedSlots; c.deskReady = savedDeskReady
        c.deskSettledSinceLastRound = 0
    }
    clock = at(4, 5); c.lastBanner = nil; c.deskReady = true
    c.roundTimes = ["04:00"]; c.lastRoundSlot = ""; c.emptySlot = ""; c.pendingRound = nil; c.recordedRoundSlots = []
    c.deskSettledSinceLastRound = 3
    let heldRound = c.checkRound(now: clock, calendar: cal)
    check("away: a scheduled round at 04:05 fires with settled=3 and posts no banner during away hours",
          heldRound?.settled == 3 && heldRound?.slot.hasSuffix(" 04:00") == true && c.lastBanner == nil)
    clock = at(8, 5)
    let heldByRound = c.flushAwayHeld()
    check("away: that round left no banner held for the morning either", heldByRound == 0 && c.lastBanner == nil)
    clock = at(4, 5)
    // Rounds post no banner now; a held one from before still replays as it was
    c.notify(title: "Greenlight", body: "Round: 0 decisions, 3 settled without you", subtitle: nil, reply: false, id: "round:\(heldRound?.slot ?? "")",
             delivery: "banner", pingKind: "round", roundMeta: ["slot": heldRound?.slot ?? "", "settled": 3], now: clock, calendar: cal)
    clock = at(8, 5)
    let replayedRound = c.flushAwayHeld()
    let roundInfo = c.lastBanner?["round"] as? [String: Any]
    check("away: at 08:05 the held round banner replays with its slot and settled count intact (#688)",
          replayedRound == 1 && c.lastBanner?["pingKind"] as? String == "round"
          && roundInfo?["slot"] as? String == heldRound?.slot
          && (roundInfo?["settled"] as? NSNumber)?.intValue == 3)

    // Turned off: a ping at 04:00 banners as before
    c.awayHoursEnabled = false; clock = at(4); c.lastBanner = nil
    c.asks(#"{"text": "ws-e: off?\nOptions: ok | no", "key": "ws-e", "ping_kind": "goal"}"#)
    check("away: with away hours off a 04:00 ping banners", c.lastBanner?["text"] as? String == "ws-e: off?")
    check("away: Settings search for away hours finds Autonomy",
          SettingsView.matches(SettingsView.gl, query: "away hours").contains { $0.0 == "Autonomy" })
}

/// #643: an answer the app quit while sending (decisions.answer never returned) is saved as sending; the next launch asks the host
/// which decisions are still open once its outbox starts. Still open: back in the queue with its away hold, so the morning shows it.
/// Delivered, closed, resolved meanwhile or asked again: it stays answered. Unreachable: it stays marked and asks again.
func runAwaySendingReconcileTests(check: (String, Bool) -> Void) {
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(identifier: "UTC") ?? .current
    func at(_ h: Int) -> Date { cal.date(from: DateComponents(year: 2026, month: 12, day: 14, hour: h)) ?? Date() }
    let keys = [AwayHours.enabledKey, AwayHours.startKey, AwayHours.endKey, AwayHours.interruptKey, AwayHours.migratedKey]
    for k in keys { ud.removeObject(forKey: k) }
    ud.set(false, forKey: "quiet")
    let grace = Core.outboxGrace, after = Core.reconcileAfter, priorSSH = sshOverride
    Core.outboxGrace = 0; Core.reconcileAfter = 0
    var clock = at(4)
    func launch() -> Core {  // a new process: the same session reads the questions.json the last one saved
        let x = Core(session: -9031)
        x.awayCalendar = cal; x.awayClock = { clock }
        return x
    }
    // The host's decisions.py list --open --json: `open` and `rc`, now or (defer) when `finish()` runs
    var hosts: [String] = [], rc: Int32 = 0, out = "[]", deferred = false, parked: [() -> Void] = []
    func openRecs(_ recs: [[String: Any]]) { out = (try? JSONSerialization.data(withJSONObject: recs)).map { String(decoding: $0, as: UTF8.self) } ?? "[]" }
    func rec(_ id: String?, _ q: String, _ k: String) -> [String: Any] { ["id": id ?? "x", "via": "ping", "question": q, "key": k, "answer": NSNull(), "closed": NSNull()] }
    sshOverride = { remote, h, _, onLine, onExit in
        guard remote.hasSuffix("decisions.py list --open --json") else { return nil }
        hosts.append(h)
        let (code, body) = (rc, out)
        let reply = { onLine(body); onExit(code) }
        if deferred { parked.append(reply) } else { reply() }
        return Process()
    }
    let first = launch()
    defer {
        sshOverride = priorSSH; Core.outboxGrace = grace; Core.reconcileAfter = after
        for k in keys { ud.removeObject(forKey: k) }
        first.questions = []; try? FileManager.default.removeItem(at: first.questionsURL)
    }
    first.questions = []
    first.ping("#start 0")
    first.asks(#"{"text": "ws-t: keep these tests?\nOptions: Keep them | Leave it", "key": "ws-t", "ping_kind": "agent-stuck", "record": "r-t"}"#)
    first.asks(#"{"text": "ws-c: trust this job?\nOptions: Keep them | Leave it", "key": "ws-c", "ping_kind": "trust-prompt", "record": "r-c"}"#)
    first.ping(#"{"text": "ws-d: next milestone?\nOptions: a | b", "key": "ws-d", "ping_kind": "goal", "delivery": "desk", "record": "r-d"}"#)
    first.asks(#"{"text": "ws-t: keep these tests?\nOptions: Keep them | Leave it", "key": "ws-t", "ping_kind": "agent-stuck", "record": "r-t2"}"#)  // same ask, new record
    guard let tried = first.waiting.first(where: { $0.key == "ws-t" }) else { return check("away sending: the held ping was asked", false) }
    check("away sending: a repeat of an open ping under a new record keeps one question with the newest record",
          first.waiting.filter { $0.key == "ws-t" }.count == 1 && tried.record == "r-t2")
    first.answer(tried, "Keep them", send: false)  // deliver()'s first step; Quit comes before decisions.answer returns
    first.ping("#start 0")  // a reconnect in the same run leaves its own answer on its way alone
    let saved = (try? JSONDecoder().decode([Question].self, from: Data(contentsOf: first.questionsURL)))?.first { $0.id == tried.id }
    check("away sending: an answer on its way is saved as sending, with its record and the hold it cleared; this run doesn't reconcile it",
          saved?.answer == "Keep them" && saved?.awayHeldAt == nil && saved?.sending?.heldAt == at(4) && saved?.record == "r-t2" && hosts.isEmpty)

    // Relaunch at 05:00. Host unreachable (exit 255, even with a valid empty list): it stays marked and answered
    clock = at(5)
    var b = launch()
    let deskHeld = !b.sendsReconciled  // a Desk round waits for that host's word on it (#644)
    rc = 255; openRecs([])
    b.ping("#start 0")
    check("away sending: a failed lookup leaves it marked and answered", hosts.count == 1
          && b.questions.first { $0.id == tried.id }?.sending != nil && !b.waiting.contains { $0.id == tried.id })
    check("desk round: a relaunch's sending answer holds rounds until its host answers once; a failed lookup stops holding them",
          deskHeld && b.sendsReconciled)
    // Reachable, its decision still open (by record id, though its wording changed): it reopens with its 04:00 hold, beside the untouched one
    rc = 0; openRecs([rec("r-t2", "reworded", "ws-t"), rec("r-c", "ws-c: trust this job?", "ws-c")])
    var states: [String] = []
    b.onAnswer = { _, _, state, _ in states.append(state) }
    b.ping("#start 0")
    let back = b.questions.first { $0.id == tried.id }
    check("away sending: still open on the host, it reopens in the queue with its own hold, says why and keeps the reply in chat",
          hosts.count == 2 && back?.answer == nil && back?.awayHeldAt == at(4) && back?.sending == nil
          && Set(b.waiting.map { $0.key ?? "" }) == ["ws-t", "ws-c", "ws-d"] && states == ["failed"]
          && b.msgs.last?.text.contains("Your answer: Keep them") == true)
    b.ping("#start 0")
    check("away sending: once reconciled the next #start asks nothing", hosts.count == 2)
    clock = at(8)
    let text = b.flushAwayHeld() == 2 ? b.lastBanner?["text"] as? String ?? "" : ""
    check("away sending: at 08:00 both held questions come back together: \(text)",
          text.contains("ws-t: keep these tests?") && text.contains("ws-c: trust this job?"))

    // Next night: four held pings answered, then quit. Delivered (not open), asked again meanwhile, resolved during the lookup,
    // and one saved before records (matched by key and wording) on another host, asked only of that host
    clock = at(4).addingTimeInterval(24 * 3600)
    b.asks(#"{"text": "ws-l: landed?\nOptions: ok | no", "key": "ws-l", "ping_kind": "goal", "record": "r-l"}"#)
    b.asks(#"{"text": "ws-a: asked again?\nOptions: ok | no", "key": "ws-a", "ping_kind": "goal", "record": "r-a"}"#)
    b.asks(#"{"text": "ws-r: resolved?\nOptions: ok | no", "key": "ws-r", "ping_kind": "goal", "record": "r-r"}"#)
    b.ping("#start 0", from: "other-host")
    b.ping(#"{"text": "ws-o: other host?\nOptions: ok | no", "key": "ws-o", "ping_kind": "goal"}"#, from: "other-host")
    for i in b.questions.indices where b.questions[i].key == "ws-o" { b.questions[i].awayHeldAt = clock }  // no record, so no interrupt: held by the app before this one
    let night = b.waiting.filter { ["ws-l", "ws-a", "ws-r", "ws-o"].contains($0.key ?? "") }
    for q in night { b.answer(q, "ok", send: false) }
    let marked = b.questions.filter { q in night.contains { $0.id == q.id } && q.sending?.heldAt != nil }.count
    b = launch(); states = []
    b.onAnswer = { _, _, state, _ in states.append(state) }
    b.asks(#"{"text": "ws-a: asked again?\nOptions: ok | no", "key": "ws-a", "ping_kind": "goal", "record": "r-a2"}"#)  // asked again meanwhile
    openRecs([rec("r-a", "ws-a: asked again?", "ws-a"), rec("r-a2", "ws-a: asked again?", "ws-a"), rec("r-r", "ws-r: resolved?", "ws-r"),
              rec("r-l-older", "ws-l: landed?", "ws-l"), rec(nil, "ws-o: other host?", "ws-o")])  // ws-l: same wording and key, another record
    hosts = []; deferred = true
    b.ping("#start 0"); b.ping("#start 0", from: "other-host")
    b.ping(#"{"resolve": "ws-r", "why": "merged"}"#)  // lands while the lookup is out
    if let newer = b.waiting.first(where: { $0.key == "ws-a" }) { b.answer(newer, "(dismissed)", send: false) }  // the newer ask closes too
    b.ping("#start 0")  // a reconnect while it's out asks nothing more
    deferred = false
    for reply in parked { reply() }
    parked = []
    let after1 = Dictionary(b.questions.filter { q in night.contains { $0.id == q.id } }.map { ($0.key ?? "", $0) }, uniquingKeysWith: { a, _ in a })
    check("away sending: four held answers were saved as sending", marked == 4)
    check("away sending: one lookup per host, the other host's asked only of it", hosts.sorted() == [host, "other-host"].sorted())
    check("away sending: delivered (another record's wording), asked again and resolved meanwhile stay answered and unmarked; the other host's reopens by wording",
          ["ws-l", "ws-a", "ws-r"].allSatisfy { after1[$0]?.answer == "ok" && after1[$0]?.sending == nil && after1[$0]?.awayHeldAt == nil }
          && after1["ws-o"]?.answer == nil && after1["ws-o"]?.awayHeldAt != nil && states == ["failed"]
          && !b.waiting.contains { $0.key == "ws-a" })

    // An answer this run evicts from its in-flight cap (21 at once) stays marked: unconfirmed, a relaunch still asks about it
    let many = (0..<21).map { n -> Question in var q = Question(text: "cap \(n)?", options: ["ok"], ping: true, key: "cap-\(n)"); q.host = host; return q }
    b.questions += many
    for q in many { b.answer(q, "ok", send: false) }
    hosts = []; openRecs((0..<21).map { rec(nil, "cap \($0)?", "cap-\($0)") })
    b.ping("#start 0")
    check("away sending: the in-flight cap's eviction keeps the oldest one's mark, and this run never reconciles its own sends",
          b.questions.first { $0.id == many[0].id }?.sending != nil && b.questions.first { $0.id == many[0].id }?.answer == "ok" && hosts.isEmpty)
    // A failed or landed answer in this run settles its mark: nothing for a relaunch to reconcile
    let fresh = many[1]
    b.answerBack(fresh, "ok", "failed", "exit 255")
    let failed = b.questions.first { $0.id == fresh.id }
    b.answer(fresh, "ok", send: false); b.answerLanded(fresh, "ok", "done")
    let done = b.questions.first { $0.id == fresh.id }
    check("away sending: answerBack and answerLanded clear the saved mark",
          failed?.answer == nil && failed?.sending == nil && done?.answer == "ok" && done?.sending == nil)
    // Quit with them still out: questions.json kept every mark past its 20-answer history, and the relaunch reconciles them
    openRecs([rec(nil, "cap 0?", "cap-0")])
    b = launch()
    let marks = b.questions.filter { q in many.contains { $0.id == q.id } && q.sending != nil }.count
    b.ping("#start 0")
    check("away sending: after a relaunch the evicted one (still open) reopens; the other 19 stay answered",
          marks == 20 && hosts.count == 1 && b.waiting.contains { $0.id == many[0].id }
          && b.questions.filter { q in many.contains { $0.id == q.id } && q.answer == "ok" }.count == 20)

    // The settle wait and the retry: a mark younger than reconcileAfter waits; failed lookups retry once per host, with backoff
    Core.reconcileAfter = 30
    b.asks(#"{"text": "ws-s: settle?\nOptions: ok | no", "key": "ws-s", "ping_kind": "goal", "record": "r-s"}"#)
    if let sq = b.waiting.first(where: { $0.key == "ws-s" }) { b.answer(sq, "ok", send: false) }
    b = launch()
    var scheduled: [(secs: TimeInterval, run: () -> Void)] = []
    b.scheduleReconcile = { secs, run in scheduled.append((secs, run)) }
    hosts = []; rc = 0; openRecs([rec("r-s", "ws-s: settle?", "ws-s")])
    b.ping("#start 0"); b.ping("#start 0")
    check("away sending: a mark under 30 s old isn't asked about yet; one retry waits for it, however many #starts",
          hosts.isEmpty && scheduled.count == 1 && (scheduled.first?.secs ?? 0) > 29)
    Core.reconcileAfter = 0; rc = 255
    scheduled.first?.run()
    b.ping("#start 0")  // fails again while the backoff retry waits: still one retry
    check("away sending: a failed lookup schedules one backoff retry",
          hosts.count == 2 && scheduled.count == 2 && scheduled.last?.secs == 60 && b.waiting.allSatisfy { $0.key != "ws-s" })
    rc = 0
    scheduled.last?.run()
    check("away sending: the retry finds it still open and reopens it", hosts.count == 3 && b.waiting.contains { $0.key == "ws-s" }
          && b.msgs.last?.text.contains("back in the Decision Queue") == true)
    if let again = b.waiting.first(where: { $0.key == "ws-s" }) { b.answer(again, "ok", send: false) }  // answered again, still sending
    for n in 0..<21 {  // its in-flight entry evicted by 21 newer sends
        var q = Question(text: "cap2 \(n)?", options: ["ok"], ping: true, key: "cap2-\(n)"); q.host = host
        b.questions.append(q); b.answer(q, "ok", send: false)
    }
    b.ping("#start 0")
    check("away sending: once reconciled, its re-answer is this run's own send: a later #start doesn't reopen it",
          hosts.count == 3 && b.questions.first { $0.key == "ws-s" }?.answer == "ok")
    // A board-only ping's reopen note points at its workspace card, not the queue it isn't in
    b.ping(#"{"text": "ws-b: board?\nOptions: ok | no", "key": "ws-b", "ping_kind": "goal", "delivery": "board", "record": "r-b"}"#)
    if let bq = b.questions.first(where: { $0.key == "ws-b" && $0.answer == nil }) { b.answer(bq, "ok", send: false) }
    b = launch(); openRecs([rec("r-b", "ws-b: board?", "ws-b")])
    b.ping("#start 0")
    check("away sending: a reopened board-only ping's note says its workspace card",
          b.questions.contains { $0.key == "ws-b" && $0.answer == nil } && b.msgs.last?.text.contains("back on its workspace card") == true)

    // Quit: an older snapshot still queued on persistQ doesn't land over the final one with its sending mark
    if let bq = b.questions.first(where: { $0.key == "ws-b" && $0.answer == nil }) { b.answer(bq, "ok", send: false) }  // sending again at Quit
    let url = b.questionsURL
    b.persistQ.async { Thread.sleep(forTimeInterval: 0.2); try? JSONEncoder().encode([Question]()).write(to: url, options: .atomic) }
    b.flushPersistence()
    b.persistQ.sync {}  // nothing still queued may land after it either
    let onDisk = (try? JSONDecoder().decode([Question].self, from: Data(contentsOf: url))) ?? []
    check("away sending: the quit flush lands after queued writes, so the sending marks survive",
          onDisk.contains { $0.key == "ws-b" && $0.answer == "ok" && $0.sending != nil })
    let unreadable = Data("not json".utf8)
    try? unreadable.write(to: url, options: .atomic)
    let untouched = launch()
    untouched.flushPersistence()
    check("away sending: a launch that couldn't read questions.json and changed nothing leaves it as it was, through launch and quit",
          (try? Data(contentsOf: url)) == unreadable && untouched.questions.isEmpty)
    try? FileManager.default.removeItem(at: url)

    // questions.json keeps an answer still sending however many newer answers there are (the newest 20 others only)
    var sending = Question(text: "sending?", options: [], ping: true, ts: at(1)); sending.answer = "a"
    sending.sending = PendingAnswer(since: at(1).addingTimeInterval(-90 * 86400), heldAt: nil)  // however long ago it started
    var settled = Question(text: "settled?", options: [], ping: true, ts: at(1)); settled.answer = "a"
    let newer = (0..<25).map { n -> Question in var q = Question(text: "n\(n)?", options: [], ping: true, ts: at(2)); q.answer = "a"; return q }
    let kept = Core.persisted([sending, settled] + newer)
    check("away sending: questions.json keeps an answer still sending past the 20 newest answers",
          kept.count == 21 && kept.contains { $0.id == sending.id } && !kept.contains { $0.id == settled.id })
}

/// #644 over #643: a decision banner away hours held spends the daily budget when the morning finally shows it, whether
/// replayed live or rebuilt from questions.json after a restart; Always interrupt kinds, the round-up and alerts stay exempt.
func runAwayBudgetTests(check: (String, Bool) -> Void) {
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(identifier: "UTC") ?? .current
    func at(_ h: Int, _ m: Int = 0) -> Date { cal.date(from: DateComponents(year: 2026, month: 12, day: 15, hour: h, minute: m)) ?? Date() }
    func whys(since n: Int) -> [String] {
        Diag.q.sync {}
        let raw = (try? String(contentsOf: Diag.url, encoding: .utf8)) ?? ""
        return raw.split(separator: "\n").dropFirst(n).compactMap { (try? JSONSerialization.jsonObject(with: Data($0.utf8))) as? [String: Any] }
            .filter { $0["kind"] as? String == "notify" }.map { $0["why"] as? String ?? "" }
    }
    func mark() -> Int { Diag.q.sync {}; return ((try? String(contentsOf: Diag.url, encoding: .utf8)) ?? "").split(separator: "\n").count }
    let keys = [AwayHours.enabledKey, AwayHours.startKey, AwayHours.endKey, AwayHours.interruptKey, AwayHours.migratedKey]
    let saved = ["bannerBudget", "alwaysInterrupt", "quiet"].map { ($0, ud.object(forKey: $0)) }
    for k in keys { ud.removeObject(forKey: k) }
    ud.set(false, forKey: "quiet")
    let grace = Core.outboxGrace
    Core.outboxGrace = 0
    var clock = at(4)
    let c = Core(session: -9041), fresh = Core(session: -9042)
    for x in [c, fresh] { x.awayCalendar = cal; x.awayClock = { clock } }
    defer {
        for (k, v) in saved { if let v { ud.set(v, forKey: k) } else { ud.removeObject(forKey: k) } }
        for k in keys { ud.removeObject(forKey: k) }
        c.resetBannerBudget(); c.questions = []; fresh.questions = []; Core.outboxGrace = grace
    }
    c.questions = []; c.alwaysInterrupt = Core.defaultAlwaysInterrupt
    c.ping("#start 0")
    func held(_ key: String, _ kind: String) {
        c.budgeted(#"{"text": "\#(key): stuck?\nOptions: ok | no", "key": "\#(key)", "ping_kind": "\#(kind)"}"#)
    }

    // Rounds only (budget 0): the one question held at 04:00 doesn't banner at 08:00; it waits in the queue for the round
    c.bannerBudget = 0; c.resetBannerBudget(); clock = at(4); c.lastBanner = nil
    held("ws-z", "agent-stuck")
    clock = at(8); var m = mark()
    check("away budget: at budget 0 a lone held decision is kept by the budget at 08:00, not shown",
          c.flushAwayHeld() == 1 && c.lastBanner == nil && whys(since: m) == ["budget"] && c.waiting.contains { $0.key == "ws-z" && $0.awayHeldAt == nil })

    // An Always interrupt kind held overnight (CI outage: held by away hours, exempt from the budget) still banners
    clock = at(4); held("ws-ci", "ci-outage")
    clock = at(8, 1); m = mark()
    check("away budget: at budget 0 a held Always interrupt kind still banners at 08:00",
          c.flushAwayHeld() == 1 && c.lastBanner?["pingKind"] as? String == "ci-outage" && whys(since: m) == ["shown"])

    // Several held: the round-up that opens the Decision Queue isn't a decision banner of its own
    clock = at(4); c.lastBanner = nil; held("ws-r1", "agent-stuck"); held("ws-r2", "goal")
    clock = at(8, 2)
    check("away budget: at budget 0 several held questions still get their one round-up",
          c.flushAwayHeld() == 2 && (c.lastBanner?["bannerID"] as? String)?.hasPrefix("away-summary:") == true)

    // A held alert (no decision) keeps its banner
    clock = at(4); c.lastBanner = nil
    c.notify(title: "Agent finished", body: "pane done", subtitle: nil, reply: false, id: "term-b", pingKind: "agent-finished")
    clock = at(8, 3)
    check("away budget: at budget 0 a held terminal alert still banners", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "pane done")

    // After a restart the question's banner is rebuilt from questions.json: the budget still applies, the exemption too
    var q = Question(text: "ws-q: restart?", options: ["ok"], ping: true, ts: at(4), key: "ws-q", kind: "agent-stuck")
    var ex = Question(text: "ws-e: forge down?", options: ["ok"], ping: true, ts: at(4), key: "ws-e", kind: "forge-outage")
    q.host = host; q.awayHeldAt = at(4); ex.host = host; ex.awayHeldAt = at(4)
    fresh.bannerBudget = 0; fresh.questions = [q]; fresh.lastBanner = nil; fresh.ping("#start 0"); clock = at(9); m = mark()
    check("away budget: after a restart a lone held decision rebuilt at budget 0 is kept by the budget",
          fresh.flushAwayHeld() == 1 && fresh.lastBanner == nil && whys(since: m) == ["budget"])
    fresh.questions = [ex]; m = mark()
    check("away budget: after a restart a held Always interrupt kind rebuilt at budget 0 still banners",
          fresh.flushAwayHeld() == 1 && fresh.lastBanner?["text"] as? String == "ws-e: forge down?" && whys(since: m) == ["shown"])

    // Rebuilt Chief questions: a check-in or a watch is a decision (budget), a chat turn's reply you're waiting on isn't
    for (kind, kept) in [("check-in", true), ("watch", true), ("chat", false)] {
        var cq = Question(text: "Which \(kind)?", options: ["a", "b"], ping: false, ts: at(4), kind: kind)
        cq.host = host; cq.awayHeldAt = at(4); fresh.questions = [cq]; fresh.lastBanner = nil; m = mark()
        check("away budget: after a restart a held \(kind) question rebuilt at budget 0 is \(kept ? "kept by the budget" : "shown")",
              fresh.flushAwayHeld() == 1 && (fresh.lastBanner == nil) == kept && whys(since: m) == [kept ? "budget" : "shown"])
    }

    // A custom kind in Always interrupt (its ping_kind is "custom") keeps its exemption across a restart
    c.alwaysInterrupt = Core.defaultAlwaysInterrupt + ["release-window"]; fresh.alwaysInterrupt = c.alwaysInterrupt
    clock = at(4)
    c.asks(#"{"text": "ws-rw: ship the window?\nOptions: ok | no", "key": "ws-rw", "ping_kind": "custom", "kind": "release-window"}"#)
    guard var rw = c.waiting.first(where: { $0.key == "ws-rw" }) else { return check("away budget: the custom-kind ping was asked", false) }
    c.ping(#"{"resolve": "ws-rw", "why": "done"}"#)  // c's copy: only the relaunched one's matters here
    guard let data = try? JSONEncoder().encode(rw), let back = try? JSONDecoder().decode(Question.self, from: data) else {
        return check("away budget: the custom-kind ping round-trips through questions.json's encoding", false)
    }
    rw = back  // as questions.json saves it
    clock = at(9); rw.id = UUID(); fresh.questions = [rw]; fresh.lastBanner = nil; m = mark()
    check("away budget: after a restart a held custom Always interrupt kind (saved as custom) still banners at budget 0",
          rw.budgetExempt == true && rw.awayHeldAt == at(4) && fresh.flushAwayHeld() == 1 && fresh.lastBanner?["text"] as? String == "ws-rw: ship the window?"
          && whys(since: m) == ["shown"])
    var plain = Question(text: "ws-rw2: ship it?", options: ["ok"], ping: true, ts: at(4), key: "ws-rw2", kind: "custom")
    plain.host = host; plain.awayHeldAt = at(4); fresh.questions = [plain]; fresh.lastBanner = nil
    check("away budget: (control: the same custom ping without the exemption is kept by the budget)", fresh.flushAwayHeld() == 1 && fresh.lastBanner == nil)

    // A held ping asked again under another kind takes that kind's exemption (and loses the old one), custom kinds included
    for (n, from, to, shows) in [(1, #""ping_kind": "custom", "kind": "release-window""#, #""ping_kind": "agent-stuck""#, false),
                                 (2, #""ping_kind": "agent-stuck""#, #""ping_kind": "custom", "kind": "release-window""#, true),
                                 (3, #""ping_kind": "custom", "kind": "night-job""#, #""ping_kind": "custom", "kind": "release-window""#, true),
                                 (4, #""ping_kind": "custom", "kind": "release-window""#, #""ping_kind": "custom", "kind": "night-job""#, false)] {
        clock = at(4); c.lastBanner = nil
        c.budgeted(#"{"text": "ws-k\#(n): again?\nOptions: ok | no", "key": "ws-k\#(n)", \#(from)}"#)
        c.ping(#"{"text": "ws-k\#(n): again?\nOptions: ok | no", "key": "ws-k\#(n)", \#(to)}"#)
        clock = at(8, 20 + n); m = mark()
        check("away budget: a held ping re-asked as \(to) at budget 0 is \(shows ? "shown" : "kept by the budget") at 08:00",
              c.flushAwayHeld() == 1 && (c.lastBanner != nil) == shows && whys(since: m) == [shows ? "shown" : "budget"])
    }
    c.alwaysInterrupt = Core.defaultAlwaysInterrupt; fresh.alwaysInterrupt = Core.defaultAlwaysInterrupt

    // Budget 3: the morning's held decision is the first of the three; two fresh ones banner, the third waits for the round
    c.bannerBudget = 3; c.resetBannerBudget(); clock = at(4); c.lastBanner = nil
    held("ws-h3", "agent-stuck")
    clock = at(8, 10); m = mark()
    let shown = c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-h3: stuck?"
    for i in 0..<3 { held("ws-f\(i)", "agent-stuck") }
    check("away budget: at budget 3 the held decision spends one, so only two of three fresh ones banner",
          shown && whys(since: m) == ["shown", "silent", "shown", "silent", "shown", "silent", "budget"] && c.bannerBudgetUsed() == 3)

    // Rebuilt after a restart at budget 3: it spends one too
    fresh.bannerBudget = 3; c.resetBannerBudget(); var q3 = q; q3.id = UUID(); q3.awayHeldAt = at(4); fresh.questions = [q3]; m = mark()
    check("away budget: after a restart a rebuilt held decision spends one of the day's three",
          fresh.flushAwayHeld() == 1 && whys(since: m) == ["shown"] && fresh.bannerBudgetUsed() == 1)
}

