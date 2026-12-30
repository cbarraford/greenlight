import AppKit
import Carbon
import Foundation
import Security
import SwiftUI
import WebKit

// MARK: core, config, inbox, and keychain unit tests

/// The Desk (issue #644): daily interrupt budget, always-interrupt exemptions, quiet settled counting, scheduled rounds, and `round` diag event.
func runDeskUnitTests(check: (String, Bool) -> Void) {
    func readDiagEvents() -> [[String: Any]] {
        Diag.q.sync {}
        guard let raw = try? String(contentsOf: Diag.url, encoding: .utf8) else { return [] }
        return raw.split(separator: "\n").compactMap { line in
            (try? JSONSerialization.jsonObject(with: Data(line.utf8))) as? [String: Any]
        }
    }
    let c = Core(session: 0)
    let savedQuiet = ud.object(forKey: "quiet")
    let savedBudget = ud.object(forKey: "bannerBudget")
    let savedRounds = ud.object(forKey: "roundTimes")
    let savedAlways = ud.object(forKey: "alwaysInterrupt")
    let savedSettled = ud.object(forKey: "deskSettled"), savedSettledTs = ud.object(forKey: "deskSettledTs"), savedBaseTs = ud.object(forKey: "deskSettledBaseTs")
    let savedSlot = ud.object(forKey: "lastRoundSlot")
    let savedPending = ud.object(forKey: "pendingRound"), savedRecorded = ud.object(forKey: "recordedRoundSlots"), savedEmpty = ud.object(forKey: "deskEmptySlot")
    defer {
        func restore(_ key: String, _ val: Any?) { if let val { ud.set(val, forKey: key) } else { ud.removeObject(forKey: key) } }
        restore("quiet", savedQuiet); restore("bannerBudget", savedBudget); restore("roundTimes", savedRounds)
        restore("alwaysInterrupt", savedAlways); restore("deskSettled", savedSettled); restore("deskSettledTs", savedSettledTs); restore("deskSettledBaseTs", savedBaseTs); restore("lastRoundSlot", savedSlot)
        restore("pendingRound", savedPending); restore("recordedRoundSlots", savedRecorded); restore("deskEmptySlot", savedEmpty)
        c.resetBannerBudget()
        c.questions = []; c.pucks = []; c.pendingRound = nil
    }
    ud.set(false, forKey: "quiet")
    c.questions = []; c.pucks = []; c.lastBanner = nil; c.pendingRound = nil
    c.bannerBudget = Core.defaultBannerBudget
    c.alwaysInterrupt = Core.defaultAlwaysInterrupt
    c.roundTimes = Core.defaultRoundTimes
    c.deskSettledSinceLastRound = 0
    c.lastRoundSlot = ""
    c.recordedRoundSlots = []
    c.emptySlot = ""
    c.deskReady = true  // the board and outboxes are in (App.deskInputsReady); the launch gate has its own checks below
    c.resetBannerBudget()

    // An invalid time in Settings keeps the saved schedule and says why, instead of silently turning rounds off (verify send-back)
    c.roundTimes = ["08:30", "12:30"]; c.roundTimesDraft = "25:00,99:72"; c.commitRoundTimes()
    let keptBad = c.roundTimes == ["08:30", "12:30"] && (c.roundTimesError ?? "").contains("25:00, 99:72") && (c.roundTimesError ?? "").contains("Kept 08:30, 12:30")
    c.syncDeskDrafts()  // the pane reopened: the saved times show again, not marked invalid
    let reopenedClean = c.roundTimesDraft == "08:30, 12:30" && c.roundTimesError == nil
    c.roundTimesDraft = "9:00,\t 08:30"; c.commitRoundTimes()  // a pasted tab is a separator, not a bad time
    let fixedGood = c.roundTimes == ["08:30", "09:00"] && c.roundTimesError == nil
    c.roundTimesDraft = ""; c.commitRoundTimes()
    check("desk settings: an invalid round time keeps the schedule with a warning; a valid edit or a clear commits",
          keptBad && reopenedClean && fixedGood && c.roundTimes == [] && c.roundTimesError == nil)
    c.roundTimes = Core.defaultRoundTimes

    let savedKinds = c.alwaysInterrupt
    c.alwaysInterrupt = ["ci-outage"]; c.alwaysInterruptDraft = "ci-outage, ci outage"; c.commitAlwaysInterrupt()
    let kindKept = c.alwaysInterrupt == ["ci-outage"] && c.alwaysInterruptDraft == "ci-outage, ci outage"
        && (c.alwaysInterruptError ?? "").hasPrefix("ci outage isn’t a ping kind") && (c.alwaysInterruptError ?? "").contains("Kept ci-outage")
    c.syncDeskDrafts(); let kindReopened = c.alwaysInterruptDraft == "ci-outage" && c.alwaysInterruptError == nil
    c.alwaysInterruptDraft = "Goal, ci-outage"; c.commitAlwaysInterrupt()
    check("desk settings: an entry that can't be a ping kind is named and nothing is dropped; a valid edit saves",
          kindKept && kindReopened && c.alwaysInterrupt == ["goal", "ci-outage"] && c.alwaysInterruptError == nil)
    c.alwaysInterrupt = savedKinds
    let speech = [appleSpeechProblem(.denied, made: true, available: true), appleSpeechProblem(.authorized, made: false, available: false),
                  appleSpeechProblem(.authorized, made: true, available: false)]
    check("dictation: only a refused permission sends you to Privacy & Security; an unknown language and a passing outage say so",
          appleSpeechProblem(.authorized, made: true, available: true) == nil && speech.map { $0?.contains("Privacy & Security") } == [true, false, false]
          && speech[1]?.contains("language") == true && speech[1]?.contains("Settings → Chat & voice") == true && speech[2]?.contains("right now") == true)
    let whisperWas = (ud.string(forKey: "whisperBin"), ud.string(forKey: "whisperModel"))
    ud.set("/bin/echo", forKey: "whisperBin"); ud.set("/nonexistent/ggml.bin", forKey: "whisperModel")
    var noModel: String?; transcribe(URL(fileURLWithPath: "/nonexistent/voice.wav"), engine: "whisper") { _, why in noModel = why }
    ud.set(whisperWas.0, forKey: "whisperBin"); ud.set(whisperWas.1, forKey: "whisperModel")
    check("dictation: a missing Whisper model is named, not reported as whisper-cli's exit code", noModel?.contains("no Whisper model at /nonexistent/ggml.bin") == true)

    // 1. Parsing round times and always-interrupt lists
    check("desk: parseRoundTimes sorts, deduplicates, zero-pads, and ignores invalid entries",
          Core.parseRoundTimesCSV("16:30, 8:30, 00:30, 12:30, 8:30, 25:00, bad, 12:99") == ["00:30", "08:30", "12:30", "16:30"]
          && Core.parseRoundTimesCSV("") == []
          && Core.parseAlwaysInterruptCSV("CI-Outage, forge-outage, ci-outage, bad text") == ["ci-outage", "forge-outage"])

    // 2. Daily banner budget holds the 4th banner (why: budget), keeps item in waiting/decisions, and exempts always-interrupt kinds
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(secondsFromGMT: 0)!
    func utc(_ y: Int, _ m: Int, _ d: Int, _ h: Int, _ min: Int, _ sec: Int = 0) -> Date {
        cal.date(from: DateComponents(year: y, month: m, day: d, hour: h, minute: min, second: sec))!
    }
    let day1 = utc(2026, 12, 14, 10, 0)
    let day2 = utc(2026, 12, 15, 10, 0)
    let baseEv = readDiagEvents().count

    // An always-interrupt banner before regular banners does NOT consume a budget slot
    c.notify(title: "Greenlight", body: "CI outage on release", subtitle: nil, reply: true, id: "ci-0", pingKind: "ci-outage", budget: true, now: day1, calendar: cal)
    let afterExempt0 = c.bannerBudgetUsed(on: day1, calendar: cal)

    // 1st, 2nd, 3rd non-exempt banners show and consume the 3 daily slots
    var shownBodies: [String] = []
    for i in 1...3 {
        c.lastBanner = nil
        c.notify(title: "Greenlight", body: "watch \(i)", subtitle: nil, reply: true, id: "b-\(i)", pingKind: "watch", budget: true, now: day1, calendar: cal)
        if let t = c.lastBanner?["text"] as? String { shownBodies.append(t) }
    }
    // Replacing active banner b-1 does NOT consume an extra slot or get blocked
    c.lastBanner = nil
    c.notify(title: "Greenlight", body: "watch 1 updated", subtitle: nil, reply: true, id: "b-1", pingKind: "watch", budget: true, now: day1, calendar: cal)
    let replacedShown = c.lastBanner?["text"] as? String == "watch 1 updated"

    // 4th distinct non-exempt banner is held by budget (logs shown=false, why=budget; lastBanner stays nil)
    c.lastBanner = nil
    c.notify(title: "Greenlight", body: "watch 4 held", subtitle: nil, reply: true, id: "b-4", pingKind: "watch", budget: true, now: day1, calendar: cal)
    let fourthHeld = c.lastBanner == nil

    // Always-interrupt kind still banners even after budget is exhausted
    c.lastBanner = nil
    c.notify(title: "Greenlight", body: "Forge down", subtitle: nil, reply: true, id: "forge-1", pingKind: "forge-outage", budget: true, now: day1, calendar: cal)
    let exemptAfterFull = c.lastBanner?["text"] as? String == "Forge down"

    // A notice that isn't a decision ping (an agent finished, a Chief reply) never waits for a round: it shows past the budget and spends none
    c.lastBanner = nil
    c.notify(title: "Greenlight", body: "agent finished", subtitle: nil, reply: false, pingKind: "agent-finished", now: day1, calendar: cal)
    let noticeShown = c.lastBanner?["text"] as? String == "agent finished" && c.bannerBudgetUsed(on: day1, calendar: cal) == 3

    // Next calendar day resets the budget: non-exempt banner shows again
    c.lastBanner = nil
    c.notify(title: "Greenlight", body: "day 2 watch", subtitle: nil, reply: true, id: "b-day2", pingKind: "watch", budget: true, now: day2, calendar: cal)
    let nextDayShown = c.lastBanner?["text"] as? String == "day 2 watch" && c.bannerBudgetUsed(on: day2, calendar: cal) == 1

    let budgetEvs = Array(readDiagEvents().dropFirst(baseEv)).filter { $0["kind"] as? String == "notify" }
    check("desk budget: holds 4th banner (why=budget), exempts always-interrupt, allows active replacement, resets next day",
          afterExempt0 == 0
          && shownBodies == ["watch 1", "watch 2", "watch 3"]
          && replacedShown && fourthHeld && exemptAfterFull && nextDayShown && noticeShown
          && budgetEvs.count == 9
          && budgetEvs[5]["shown"] as? Bool == false && budgetEvs[5]["why"] as? String == "budget"
          && budgetEvs[6]["shown"] as? Bool == true && budgetEvs[6]["why"] as? String == "shown"
          && budgetEvs[7]["ping_kind"] as? String == "agent-finished" && budgetEvs[7]["shown"] as? Bool == true)

    // Through real Core.ping() alone: a ping neither banners nor spends the budget; once its host says it can't wait it banners, 4th included
    c.resetBannerBudget(); c.questions = []
    var pinged: [String?] = [], interrupted: [String?] = []
    for i in 1...4 {
        c.lastBanner = nil
        c.ping(#"{"text": "ws-p\#(i): watch?\nOptions: Yes | No", "key": "ws-p\#(i)", "record": "r-p\#(i)", "ping_kind": "watch", "delivery": "banner"}"#)
        pinged.append(c.lastBanner?["text"] as? String)
        c.ping(#"{"interrupt": "r-p\#(i)", "why": "blocking", "stuck": 2}"#)
        interrupted.append(c.lastBanner?["text"] as? String)
    }
    check("desk budget: pings via Core.ping() are silent, their interrupts all banner, and none spends the budget",
          pinged == [nil, nil, nil, nil] && interrupted == (1...4).map { "ws-p\($0): watch?" } && c.waiting.count == 4 && c.bannerBudgetUsed() == 0)
    // The budget itself, on questions Core.ping() queued: the 4th stays in waiting/decisions for the next round
    c.resetBannerBudget(); c.questions = []; c.lastBanner = nil
    for i in 1...4 {
        c.lastBanner = nil
        c.budgeted(#"{"text": "ws-\#(i): watch?\nOptions: Yes | No", "key": "ws-\#(i)", "ping_kind": "watch", "delivery": "banner"}"#)
    }
    check("desk budget: 4th budgeted ping suppresses banner but stays queued for the next round",
          c.lastBanner == nil && c.waiting.count == 4 && c.waiting.last?.text == "ws-4: watch?")
    // A custom kind in Always interrupt matches the outbox's raw `kind` (its ping_kind is only "custom")
    c.alwaysInterrupt = ["release-window"]; c.lastBanner = nil
    c.budgeted(#"{"text": "ws-5: release window?\nOptions: Open | Wait", "key": "ws-5", "ping_kind": "custom", "kind": "release-window", "delivery": "banner"}"#)
    let customExempt = (c.lastBanner?["text"] as? String)?.hasPrefix("ws-5") == true
    c.alwaysInterrupt = Core.defaultAlwaysInterrupt
    check("desk budget: a custom always-interrupt kind banners past the budget", customExempt)

    // 3. Between rounds: desk items collect quietly; resolved items increment deskSettledSinceLastRound (board does not)
    c.resetBannerBudget(); c.questions = []; c.pucks = []; c.lastBanner = nil; c.deskSettledSinceLastRound = 0; c.lastRoundSlot = ""
    c.ping(#"{"text": "ws-d1: merge held?\nOptions: Merge | Hold", "key": "ws-d1", "ping_kind": "merge-held", "delivery": "desk"}"#)
    c.ping(#"{"text": "ws-d2: review verdict?\nOptions: Approve | Hold", "key": "ws-d2", "ping_kind": "review-verdict", "delivery": "desk"}"#)
    c.ping(#"{"text": "ws-d3: delete?\nOptions: Delete | Keep", "key": "ws-d3", "ping_kind": "delete-workspace", "delivery": "desk"}"#)
    c.ping(#"{"text": "ws-b1: board note\nOptions: OK", "key": "ws-b1", "ping_kind": "goal", "delivery": "board"}"#)
    let earlyTs = utc(2026, 12, 14, 8, 0).timeIntervalSince1970
    c.ping(#"{"resolve": "ws-d2", "why": "merged", "ts": \#(earlyTs)}"#)
    c.ping(#"{"resolve": "ws-d3", "why": "deleted", "ts": \#(earlyTs)}"#)
    c.ping(#"{"resolve": "ws-b1", "why": "done", "ts": \#(earlyTs)}"#)
    check("desk collect: desk items collect quietly; only queued resolves count as settled without you",
          c.lastBanner == nil && c.waiting.count == 1 && c.deskSettledSinceLastRound == 2)

    // 4. Scheduled rounds: before 08:30 -> nil; at 08:30 -> fires once with N decisions + M settled, exempt from budget
    let beforeRound = c.checkRound(now: utc(2026, 12, 14, 8, 25), calendar: cal)
    // Add one ready-to-merge puck on the board so N = 2 (1 waiting desk ping + 1 raised puck)
    c.pucks = [["name": "land-ws", "path": "/w/land-ws", "state": "raised", "owner": "me", "hidden": false]]
    let atRound = c.checkRound(now: utc(2026, 12, 14, 8, 30), calendar: cal)
    let roundSilent = c.lastBanner == nil && c.pendingRound?.n == 2 && c.pendingRound?.settled == 2
    // One an app from before silent news posted can still sit in Notification Center: it keeps its text, kind and settled count, costs no budget
    c.notify(title: c.name, body: "Round: 2 decisions, 2 settled without you", subtitle: nil, reply: false, id: "round:2026-12-14 08:30",
             delivery: "banner", pingKind: "round", roundMeta: ["slot": "2026-12-14 08:30", "settled": 2], now: utc(2026, 12, 14, 8, 30), calendar: cal)
    let roundBanner = c.lastBanner
    c.lastBanner = nil
    let repeatRound = c.checkRound(now: utc(2026, 12, 14, 8, 35), calendar: cal)
    check("quiet: a round, and a second look at its slot, post no banner; its counts wait in pendingRound", roundSilent && c.lastBanner == nil)
    let dqPings = (c.decisions["pings"] as? [[String: Any]]) ?? []
    let dqRound = c.decisions["round"] as? [String: Any]
    check("desk round: fires at 08:30 with exact count and settled, deduplicates slot, spends no banner budget, exposes kind+round in decisions",
          beforeRound == nil
          && atRound?.n == 2 && atRound?.settled == 2
          && roundBanner?["text"] as? String == "Round: 2 decisions, 2 settled without you"
          && roundBanner?["pingKind"] as? String == "round"
          && ((roundBanner?["round"] as? [String: Any])?["settled"] as? Int == 2)
          && repeatRound == nil
          && c.deskSettledSinceLastRound == 0
          && c.bannerBudgetUsed(on: utc(2026, 12, 14, 8, 30), calendar: cal) == 0
          && dqPings.first?["kind"] as? String == "merge-held"
          && (dqRound?["settled"] as? Int) == 2)

    // Silent when N == 0 and settled == 0 at 12:30
    c.questions = []; c.pucks = []; c.lastBanner = nil
    let emptyRound = c.checkRound(now: utc(2026, 12, 14, 12, 30), calendar: cal)
    check("desk round: silent when 0 decisions and 0 settled", emptyRound == nil && c.lastBanner == nil)
    // A raised workspace a question names is one decision, as the page lifts it to "needs" (verify send-back: 6 announced, 3 shown);
    // a twin of that name on another host, a raised one nobody asked about, and a board-only ping's workspace follow the same rules
    c.pucks = [["name": "rq-1", "state": "raised"], ["name": "rq-2", "state": "raised"], ["name": "rq-3", "state": "raised"],
               ["name": "rq-1", "state": "raised", "_runHost": "elsewhere"], ["name": "rq-free", "state": "raised"]]
    for k in ["rq-1", "rq-2"] { c.ping(#"{"text": "\#(k): audit?\nOptions: Fix | Skip", "key": "\#(k)", "ws": ["\#(k)"], "ping_kind": "audit", "delivery": "desk"}"#) }
    c.ping(#"{"text": "rq-3: note\nOptions: OK", "key": "rq-3", "ws": ["rq-3"], "ping_kind": "goal", "delivery": "board"}"#)
    let liftedCount = c.roundDecisionCount()
    check("desk round: a raised workspace with an open question counts once, as the queue shows it (2 pings + the twin + rq-free)",
          c.waiting.count == 2 && liftedCount == 4)
    c.questions = []; c.pucks = []
    // One Chief is about to answer (yolo.py's `deciding`) isn't the user's, until a question about it did reach them
    c.pucks = [["name": "yq-1", "state": "queued", "deciding": true, "agent": ["state": "waiting"]], ["name": "yq-2", "state": "needs", "agent": ["state": "waiting"]]]
    let decidingCount = c.roundDecisionCount()
    c.ping(#"{"text": "yq-1: which?\nOptions: A | B", "key": "yq-1", "ws": ["yq-1"], "ping_kind": "audit", "delivery": "desk"}"#)
    let askedCount = c.roundDecisionCount()
    c.pucks[0]["deciding"] = nil
    check("desk round: a waiting agent Chief is deciding for isn't counted; once asked it counts as any asked one does",
          decidingCount == 1 && askedCount > decidingCount && askedCount == c.roundDecisionCount())
    c.questions = []; c.pucks = []
    // ...a ping newer than the slot (it had its own banner) doesn't open it again...
    c.ping(#"{"text": "ws-new: new?\nOptions: Yes | No", "key": "ws-new", "ping_kind": "watch", "delivery": "banner", "ts": \#(utc(2026, 12, 14, 12, 35).timeIntervalSince1970)}"#)
    let newerRound = c.checkRound(now: utc(2026, 12, 14, 12, 36), calendar: cal)
    // ...but one from before it, replayed a few minutes late (the outbox after a launch or wake), still gets the 12:30 round
    c.questions = []
    c.ping(#"{"text": "ws-late: late?\nOptions: Yes | No", "key": "ws-late", "ping_kind": "watch", "delivery": "desk", "ts": \#(utc(2026, 12, 14, 12, 10).timeIntervalSince1970)}"#)
    let lateRound = c.checkRound(now: utc(2026, 12, 14, 12, 40), calendar: cal)
    let persisted = Core(session: 9).pendingRound  // kept in ud: a restart still has it
    check("desk round: an empty slot stays open for a ping from before it, not for a newer one; the pending round survives a restart",
          newerRound == nil && lateRound?.slot == "2026-12-14 12:30" && lateRound?.n == 1 && persisted?.slot == "2026-12-14 12:30" && persisted?.n == 1
          && (c.decisions["round"] as? [String: Any])?["slot"] as? String == "2026-12-14 12:30")

    // An empty slot stays shut for desk items that arrive AND settle after it: their settlement waits for the next round (verify send-back)
    c.roundTimes = ["00:37", "00:50"]; c.lastRoundSlot = ""; c.deskSettledSinceLastRound = 0; c.questions = []; c.pucks = []; c.lastBanner = nil
    let emptyAt = c.checkRound(now: utc(2026, 12, 15, 0, 37), calendar: cal)
    let afterSlot = utc(2026, 12, 15, 0, 38).timeIntervalSince1970
    for k in ["late-1", "late-2", "late-3"] {
        c.ping(#"{"text": "\#(k): go?\nOptions: Yes | No", "key": "\#(k)", "ping_kind": "goal", "delivery": "desk", "ts": \#(afterSlot)}"#)
    }
    c.ping(#"{"resolve": "late-1", "why": "done", "ts": \#(afterSlot + 3)}"#)
    let reopened = c.checkRound(now: utc(2026, 12, 15, 0, 38).addingTimeInterval(6), calendar: cal)
    let quietBanner = c.lastBanner == nil
    let nextSlot = c.checkRound(now: utc(2026, 12, 15, 0, 50), calendar: cal)
    check("desk round: a settlement after an empty slot stays quiet until the next slot, then counts there",
          emptyAt == nil && reopened == nil && quietBanner && nextSlot?.slot == "2026-12-15 00:50" && nextSlot?.n == 2 && nextSlot?.settled == 1
          && c.deskSettledSinceLastRound == 0)
    // ...and one settling after a slot that DID fire carries to the next round, not lost or counted early
    c.questions = []; c.lastRoundSlot = ""; c.roundTimes = ["09:00"]
    c.ping(#"{"text": "pre: go?\nOptions: Yes | No", "key": "pre", "ping_kind": "goal", "delivery": "desk", "ts": \#(utc(2026, 12, 15, 8, 50).timeIntervalSince1970)}"#)
    c.ping(#"{"text": "post: go?\nOptions: Yes | No", "key": "post", "ping_kind": "goal", "delivery": "desk", "ts": \#(utc(2026, 12, 15, 8, 50).timeIntervalSince1970)}"#)
    c.ping(#"{"resolve": "post", "why": "done", "ts": \#(utc(2026, 12, 15, 9, 1).timeIntervalSince1970)}"#)
    let fired = c.checkRound(now: utc(2026, 12, 15, 9, 2), calendar: cal)
    check("desk round: a settlement after the slot time is kept for the next round",
          fired?.n == 1 && fired?.settled == 0 && c.deskSettledSinceLastRound == 1)
    // An older build's plain count still counts (before any slot), and past 500 timestamps the oldest fold into it, none lost
    ud.removeObject(forKey: "deskSettledTs"); ud.set(2, forKey: "deskSettled"); c.lastRoundSlot = ""; c.questions = []
    let legacyCount = c.deskSettledSinceLastRound
    let legacyRound = c.checkRound(now: utc(2026, 12, 15, 9, 3), calendar: cal)
    c.deskSettledSinceLastRound = 0; c.roundTimes = ["10:00", "12:30"]; c.lastRoundSlot = ""
    let emptyTen = c.checkRound(now: utc(2026, 12, 15, 10, 0), calendar: cal)
    for i in 0..<501 { c.noteDeskSettled(at: utc(2026, 12, 15, 10, 1).addingTimeInterval(Double(i)), now: utc(2026, 12, 15, 10, 10), calendar: cal) }  // all after the empty 10:00
    let overflowCount = c.deskSettledSinceLastRound, unfolded = c.deskSettledTimes.count == 501  // none folds across the 10:00 slot
    let foldedQuiet = c.checkRound(now: utc(2026, 12, 15, 10, 11), calendar: cal)
    let overflowRound = c.checkRound(now: utc(2026, 12, 15, 12, 31), calendar: cal)
    // Replayed together: one before 10:00 and 501 after, noted at 10:10 and checked at 10:11: the round gets the one, 12:30 the 501
    c.deskSettledSinceLastRound = 0; c.lastRoundSlot = ""
    c.noteDeskSettled(at: utc(2026, 12, 15, 9, 59), now: utc(2026, 12, 15, 10, 10), calendar: cal)
    for i in 0..<501 { c.noteDeskSettled(at: utc(2026, 12, 15, 10, 1).addingTimeInterval(Double(i)), now: utc(2026, 12, 15, 10, 10), calendar: cal) }
    let foldedOne = c.deskSettledBase == 1 && c.deskSettledTimes.count == 501
    let tenRound = c.checkRound(now: utc(2026, 12, 15, 10, 11), calendar: cal)
    let halfRound = c.checkRound(now: utc(2026, 12, 15, 12, 31), calendar: cal)
    check("desk round: a legacy settled count migrates; past 500 only ones before the last slot fold, so none is lost or counted in the wrong round",
          legacyCount == 2 && legacyRound?.settled == 2 && emptyTen == nil && overflowCount == 501 && unfolded && foldedQuiet == nil
          && overflowRound?.settled == 501 && foldedOne && tenRound?.settled == 1 && halfRound?.settled == 501 && c.deskSettledSinceLastRound == 0)
    // A settlement in the slot's own second belongs to the next round (outbox ts are whole seconds)
    c.roundTimes = ["14:00", "16:00"]; c.lastRoundSlot = ""; c.questions = []
    c.ping(#"{"text": "wait: go?\nOptions: Yes | No", "key": "wait", "ping_kind": "goal", "delivery": "desk", "ts": \#(utc(2026, 12, 15, 13, 0).timeIntervalSince1970)}"#)
    c.ping(#"{"text": "edge: go?\nOptions: Yes | No", "key": "edge", "ping_kind": "goal", "delivery": "desk", "ts": \#(utc(2026, 12, 15, 13, 0).timeIntervalSince1970)}"#)
    c.ping(#"{"resolve": "edge", "why": "done", "ts": \#(utc(2026, 12, 15, 14, 0).timeIntervalSince1970)}"#)
    let atEdge = c.checkRound(now: utc(2026, 12, 15, 14, 0), calendar: cal)
    let carried = c.checkRound(now: utc(2026, 12, 15, 16, 0), calendar: cal)
    check("desk round: a settlement at the slot's exact second carries to the next round",
          atEdge?.n == 1 && atEdge?.settled == 0 && carried?.settled == 1)
    c.roundTimes = Core.defaultRoundTimes

    // Midnight-crossing catch-up: 23:50 slot checked at 00:05 next day fires once
    c.roundTimes = ["23:50"]; c.lastRoundSlot = ""; c.deskSettledSinceLastRound = 1
    let midnightRound = c.checkRound(now: utc(2026, 12, 15, 0, 5), calendar: cal)
    check("desk round: midnight-crossing catch-up fires 23:50 slot at 00:05",
          midnightRound?.slot == "2026-12-14 23:50" && midnightRound?.settled == 1)

    // A launch: until the board and outboxes are in, a slot is neither announced short nor marked empty (verify send-back: three
    // raised workspaces skipped on a catch-up, 10 of 12 announced); a host that never answers stops holding it after deskReadyWait
    let pendingBefore = c.pendingRound, slotBefore = c.lastRoundSlot
    c.roundTimes = ["08:30"]; c.lastRoundSlot = ""; c.emptySlot = ""; c.questions = []; c.pucks = []; c.deskSettledSinceLastRound = 0; c.lastBanner = nil
    c.deskReady = false; c.deskSince = utc(2026, 12, 16, 8, 40)
    let early = c.checkRound(now: utc(2026, 12, 16, 8, 41), calendar: cal)
    let untouched = c.lastRoundSlot == "" && c.emptySlot == "" && c.lastBanner == nil
    c.pucks = [["name": "cu-1", "state": "raised"], ["name": "cu-2", "state": "raised"], ["name": "cu-3", "state": "raised"]]
    let stillWaiting = c.checkRound(now: utc(2026, 12, 16, 8, 42), calendar: cal)
    c.deskReady = true
    let caughtUp = c.checkRound(now: utc(2026, 12, 16, 8, 43), calendar: cal)
    c.lastRoundSlot = ""; c.deskReady = false
    let waitedOut = c.checkRound(now: utc(2026, 12, 16, 8, 43).addingTimeInterval(Core.deskReadyWait), calendar: cal)
    check("desk round: a launch waits for the board before announcing or emptying a slot, then catches up with every workspace",
          early == nil && untouched && stillWaiting == nil && caughtUp?.n == 3 && caughtUp?.slot == "2026-12-16 08:30"
          && c.lastBanner == nil && c.pendingRound?.n == 3 && c.pendingRound?.settled == 0 && waitedOut?.n == 3)
    // Past the wait with a host still out, an empty board isn't known empty: the slot stays open for its workspaces (review)
    c.lastRoundSlot = ""; c.emptySlot = ""; c.pucks = []
    let outEmpty = c.checkRound(now: utc(2026, 12, 16, 8, 50), calendar: cal)
    let notMarked = c.emptySlot == ""
    c.pucks = [["name": "cu-1", "state": "raised"]]; c.deskReady = true
    let hostBack = c.checkRound(now: utc(2026, 12, 16, 8, 52), calendar: cal)
    check("desk round: a slot checked past the wait on a missing board isn't marked empty; its workspaces get the round when the host is back",
          outEmpty == nil && notMarked && hostBack?.n == 1 && hostBack?.slot == "2026-12-16 08:30")
    // A launch at 08:59:58 whose inputs land after 09:00 still gets 08:30's round (the window runs from the launch)
    c.lastRoundSlot = ""; c.pucks = []
    let lateCore = Core(session: -9021)
    defer { try? FileManager.default.removeItem(at: lateCore.questionsURL); try? FileManager.default.removeItem(at: lateCore.transcriptFile) }
    lateCore.deskSince = utc(2026, 12, 16, 8, 59, 58); lateCore.pucks = [["name": "cu-1", "state": "raised"]]
    let lateWaiting = lateCore.checkRound(now: utc(2026, 12, 16, 9, 0, 1), calendar: cal)
    lateCore.deskReady = true
    let launchRound = lateCore.checkRound(now: utc(2026, 12, 16, 9, 0, 3), calendar: cal)
    lateCore.lastRoundSlot = ""
    let afterWindow = lateCore.checkRound(now: utc(2026, 12, 16, 9, 0, 5), calendar: cal)
    check("desk round: a slot due at launch stays due until the inputs are in, then the usual 30-minute window applies",
          lateWaiting == nil && launchRound?.slot == "2026-12-16 08:30" && afterWindow == nil)
    // ...through a timed-out check on a missing board too (host out from 08:58 to 09:04)...
    let outCore = Core(session: -9025)
    defer { try? FileManager.default.removeItem(at: outCore.questionsURL); try? FileManager.default.removeItem(at: outCore.transcriptFile) }
    outCore.lastRoundSlot = ""; outCore.deskSince = utc(2026, 12, 16, 8, 58)
    let timedOutEmpty = outCore.checkRound(now: utc(2026, 12, 16, 9, 1), calendar: cal)
    outCore.pucks = [["name": "cu-1", "state": "raised"], ["name": "cu-2", "state": "raised"], ["name": "cu-3", "state": "raised"]]; outCore.deskReady = true
    let backRound = outCore.checkRound(now: utc(2026, 12, 16, 9, 4), calendar: cal)
    // ...but never a slot from before the launch once rounds are turned on later in the day
    let offCore = Core(session: -9026)
    defer { try? FileManager.default.removeItem(at: offCore.questionsURL); try? FileManager.default.removeItem(at: offCore.transcriptFile) }
    offCore.roundTimes = []; offCore.lastRoundSlot = ""; offCore.deskSince = utc(2026, 12, 16, 7, 0); offCore.deskReady = true
    let offFirst = offCore.checkRound(now: utc(2026, 12, 16, 7, 1), calendar: cal)
    offCore.roundTimes = ["06:50"]; offCore.pucks = [["name": "cu-1", "state": "raised"]]
    let turnedOn = offCore.checkRound(now: utc(2026, 12, 16, 12, 0), calendar: cal)
    offCore.roundTimes = Core.defaultRoundTimes
    // ...nor once a round has fired or a later slot has passed: never an old slot after a newer one (re-review)
    c.roundTimes = ["08:30", "12:30"]  // the saved schedule a launch reads (setting it on a running Core ends its launch window)
    let goneCore = Core(session: -9027)
    defer { try? FileManager.default.removeItem(at: goneCore.questionsURL); try? FileManager.default.removeItem(at: goneCore.transcriptFile) }
    goneCore.lastRoundSlot = ""; goneCore.deskSince = utc(2026, 12, 16, 8, 58)
    goneCore.pucks = [["name": "cu-1", "state": "raised"]]  // a host stays out all day: deskReady never true
    let goneFirst = goneCore.checkRound(now: utc(2026, 12, 16, 9, 1), calendar: cal)
    let goneNoon = goneCore.checkRound(now: utc(2026, 12, 16, 12, 30), calendar: cal)
    let goneAfter = goneCore.checkRound(now: utc(2026, 12, 16, 13, 0), calendar: cal)
    let changeCore = Core(session: -9028)
    defer { try? FileManager.default.removeItem(at: changeCore.questionsURL); try? FileManager.default.removeItem(at: changeCore.transcriptFile) }
    changeCore.lastRoundSlot = ""; changeCore.deskSince = utc(2026, 12, 16, 8, 58); changeCore.pucks = [["name": "cu-1", "state": "raised"]]
    changeCore.roundTimes = ["08:30", "12:30"]  // edited after the launch: a schedule change ends the launch window...
    let changedOut = changeCore.checkRound(now: utc(2026, 12, 16, 9, 1), calendar: cal)
    let lateHost2 = Core(session: -9029)
    defer { try? FileManager.default.removeItem(at: lateHost2.questionsURL); try? FileManager.default.removeItem(at: lateHost2.transcriptFile) }
    lateHost2.deskSince = utc(2026, 12, 16, 8, 58); lateHost2.lastRoundSlot = ""
    lateHost2.pucks = [["name": "cu-1", "state": "raised"]]; lateHost2.deskReady = true
    let backAfterNoon = lateHost2.checkRound(now: utc(2026, 12, 16, 13, 5), calendar: cal)  // ...and 12:30 has passed since: 08:30 is not due
    check("desk round: a launch slot ends when a round fires, the schedule changes or a later slot passes",
          goneFirst?.slot == "2026-12-16 08:30" && goneNoon?.slot == "2026-12-16 12:30" && goneAfter == nil && changedOut == nil && backAfterNoon == nil)
    goneCore.roundTimes = Core.defaultRoundTimes
    check("desk round: a launch slot survives a timed-out empty check until the host is back; rounds turned on later never reach back",
          timedOutEmpty == nil && backRound?.slot == "2026-12-16 08:30" && backRound?.n == 3 && offFirst == nil && turnedOn == nil)
    c.lastRoundSlot = ""
    // What the App waits for: every streamed host's board, each outbox's backlog (counted from its #start line), cut-off answers checked
    let ready = { (l: Bool, m: Bool, sb: Bool, lb: Bool, so: Bool, lo: Bool, r: Bool) in
        Core.deskInputsReady(hostLocal: l, macSide: m, serverBoard: sb, localBoard: lb, serverOutbox: so, localOutbox: lo, reconciled: r) }
    check("desk round: inputs are ready only with every host's board and backlog in and cut-off answers reconciled",
          ready(true, false, false, true, true, false, true) && ready(true, false, true, false, true, false, true) && !ready(true, false, false, false, true, true, true)
          && ready(false, false, true, false, true, false, true) && !ready(false, false, false, true, true, true, true)
          && ready(false, true, true, true, true, true, true) && !ready(false, true, true, false, true, true, true) && !ready(false, true, true, true, true, false, true)
          && !ready(false, false, true, false, false, false, true) && !ready(true, false, true, true, true, true, false))
    let ob = Core(session: -9022), obHost = "desk-outbox-test"
    defer { try? FileManager.default.removeItem(at: ob.questionsURL); try? FileManager.default.removeItem(at: ob.transcriptFile); ud.removeObject(forKey: "seen-\(obHost)") }
    let beforeStart = ob.outboxReplayed(obHost)
    ob.ping("#start 5 7", from: obHost)
    let atStart = ob.outboxReplayed(obHost) || ob.seen(obHost) != 5
    ob.ping(#"{"text": "one?\nOptions: Yes | No", "key": "ob-1", "delivery": "desk"}"#, from: obHost)
    let midway = ob.outboxReplayed(obHost)
    ob.ping(#"{"resolve": "ob-1", "why": "done"}"#, from: obHost)
    check("desk round: an outbox's backlog is in once the lines it had at #start are read, not before",
          !beforeStart && !atStart && !midway && ob.outboxReplayed(obHost))
    c.deskReady = true; c.deskSettledSinceLastRound = 0  // ob's resolve counted as settled in the shared defaults
    // An empty slot is remembered across a relaunch: a question asked after it waits for the next slot (verify send-back: 10:49)
    c.roundTimes = ["10:49", "10:57"]; c.lastRoundSlot = ""; c.emptySlot = ""; c.questions = []; c.pucks = []; c.lastBanner = nil
    let emptyChecked = c.checkRound(now: utc(2026, 12, 16, 10, 49), calendar: cal)
    let relaunched = Core(session: -9020)
    defer { try? FileManager.default.removeItem(at: relaunched.questionsURL); try? FileManager.default.removeItem(at: relaunched.transcriptFile) }
    relaunched.deskReady = true
    relaunched.ping(#"{"text": "late: plan?\nOptions: Open | Later", "key": "late", "ping_kind": "goal", "delivery": "desk", "ts": \#(utc(2026, 12, 16, 10, 49).timeIntervalSince1970 + 4)}"#)
    let afterRelaunch = relaunched.checkRound(now: utc(2026, 12, 16, 10, 49).addingTimeInterval(8), calendar: cal)
    let atNext = relaunched.checkRound(now: utc(2026, 12, 16, 10, 57), calendar: cal)
    check("desk round: an empty slot stays empty after a relaunch for a newer question, which gets the next slot",
          emptyChecked == nil && relaunched.emptySlot == "2026-12-16 10:49" && afterRelaunch == nil && atNext?.slot == "2026-12-16 10:57" && atNext?.n == 1)
    c.pendingRound = pendingBefore; c.roundTimes = Core.defaultRoundTimes; c.lastRoundSlot = slotBefore; c.questions = []

    // 5. recordRound logs `round {n, settled, answered, secs}` and clears pendingRound
    let beforeRec = readDiagEvents().count
    c.recordRound(slot: "2026-12-14 12:30", n: 1, settled: 0, answered: 1, secs: 3)  // an older round finishing late
    let keptNewer = c.pendingRound?.slot == "2026-12-14 23:50"
    c.recordRound(slot: "2026-12-14 23:50", n: 5, settled: 2, answered: 4, secs: 37.46)
    c.recordRound(slot: "2026-12-14 23:50", n: 5, settled: 2, answered: 0, secs: 1)  // the same round from a second window
    let roundEvs = Array(readDiagEvents().dropFirst(beforeRec)).filter { $0["kind"] as? String == "round" }
    check("desk diag: recordRound logs round {n, settled, answered, secs} and clears pendingRound",
          keptNewer && c.pendingRound == nil && roundEvs.count == 3 && roundEvs[2]["settled"] as? Int == 0
          && roundEvs[1]["n"] as? Int == 5 && roundEvs[1]["settled"] as? Int == 2
          && roundEvs[1]["answered"] as? Int == 4 && roundEvs[1]["secs"] as? Double == 37.5)
    check("desk round: a banner clicked after its round was logged reopens without counting settled again",
          c.roundBannerSettled(slot: "2026-12-14 23:50", settled: 2) == 0 && c.roundBannerSettled(slot: "2026-12-14 12:30", settled: 2) == 0
          && c.roundBannerSettled(slot: "2026-12-15 08:30", settled: 2) == 2)

    // A second Center's chat shares the main one's budget and exempt list through AppSettings
    let second = Core(session: 9)
    c.bannerBudget = 0; c.alwaysInterrupt = ["ci-outage"]
    check("desk settings: a second Center follows the banner budget and always-interrupt list",
          second.bannerBudget == 0 && second.alwaysInterrupt == ["ci-outage"])
    c.bannerBudget = Core.defaultBannerBudget; c.alwaysInterrupt = Core.defaultAlwaysInterrupt

    // 6. Settings search matches Desk / rounds / budget / deadline
    check("desk settings: search for desk, rounds, budget, and deadline finds Autonomy",
          SettingsView.matches(SettingsView.gl, query: "desk").contains { $0.0 == "Autonomy" }
          && SettingsView.matches(SettingsView.gl, query: "rounds").contains { $0.0 == "Autonomy" }
          && SettingsView.matches(SettingsView.gl, query: "budget").contains { $0.0 == "Autonomy" }
          && SettingsView.matches(SettingsView.gl, query: "deadline").contains { $0.0 == "Autonomy" })

    // 7. Defaults with a deadline (#647): outbox parse, decisions forwarding, settlement, countdown, and report decode
    let dlAt = Date().timeIntervalSince1970 + 7500
    c.questions = []; c.lastBanner = nil
    c.ping(#"{"record": "rec-dl-1", "text": "ws-1: PR #7 is ready.\nOptions: mark ready | keep draft", "key": "ws-1", "ws": ["ws-1"], "ping_kind": "keep-draft", "delivery": "desk", "deadline": {"at": \#(dlAt), "label": "16:00", "choice": "mark ready"}}"#)
    let dlQ = c.waiting.first { $0.key == "ws-1" }
    let dlDec = (c.decisions["pings"] as? [[String: Any]])?.first { ($0["ws"] as? [String]) == ["ws-1"] }?["deadline"] as? [String: Any]
    let dlAsked = c.asked.first { ($0["ws"] as? [String]) == ["ws-1"] }?["deadline"] as? [String: Any]
    let hadOpen = dlQ?.deadline == Deadline(at: dlAt, label: "16:00", choice: "mark ready")
        && dlQ?.deliveryPolicy == "desk" && c.lastBanner == nil
        && dlDec?["label"] as? String == "16:00" && dlDec?["choice"] as? String == "mark ready"
        && dlAsked?["label"] as? String == "16:00"
    // Settlement arrives via outbox with auto.via == "deadline": supersedes open notice and moves to Answered with Undo id
    c.ping(#"{"record": "rec-dl-1", "text": "ws-1: PR #7 is ready.\nOptions: mark ready | keep draft", "key": "ws-1", "ws": ["ws-1"], "ping_kind": "keep-draft", "delivery": "desk", "auto": {"id": "aud-dl-1", "choice": "mark ready", "via": "deadline"}}"#)
    let dlAnswered = c.questions.last { $0.auto == "aud-dl-1" }
    let settledOk = c.waiting.isEmpty && dlAnswered?.answer == "Deadline: mark ready" && dlAnswered?.auto == "aud-dl-1"
    let baseNow = Date(timeIntervalSince1970: 1_700_000_000)
    let cdOk = deadlineCountdown(1_700_000_000, now: baseNow) == "due now"
        && deadlineCountdown(1_700_000_030, now: baseNow) == "in <1m"
        && deadlineCountdown(1_700_000_300, now: baseNow) == "in 5m"
        && deadlineCountdown(1_700_007_200, now: baseNow) == "in 2h"
        && deadlineCountdown(1_700_008_100, now: baseNow) == "in 2h 15m"
    let repJSON = #"{"auto":[],"deadline":["keep-draft"],"deadline_kinds":[{"kind":"keep-draft","eligible":true,"opted":true},{"kind":"signoff","eligible":false,"opted":false}],"round_times":["08:30","16:00"],"round_tz":"UTC","gate":0.35,"kinds":[],"candidates":[],"recent":[{"id":"a1","ts":1700000000,"kind":"keep-draft","choice":"mark ready","act":"deadline","text":"Ready?\nOptions: mark ready | keep draft"}]}"#
    let decoded = try? JSONDecoder().decode(AutonomyReport.self, from: Data(repJSON.utf8))
    let decodeOk = decoded?.deadline == ["keep-draft"] && decoded?.deadlineKinds?.count == 2
        && decoded?.deadlineKinds?[0].eligible == true && decoded?.deadlineKinds?[1].eligible == false
        && decoded?.roundTimes == ["08:30", "16:00"] && decoded?.recent.first?.act == "deadline"
    // Bool / non-finite deadline.at rejected; reopen sets record and updates deadline; resolve_record closes keyless notice
    let badDl = Core.parseDeadline(["at": true, "label": "16:00", "choice": "mark ready"]) == nil
        && Core.parseDeadline(["at": Double.nan, "label": "16:00", "choice": "mark ready"]) == nil
    c.questions = []
    c.ping(#"{"reopen": "ws-r", "key": "ws-r", "record": "rec-r1", "question": "Reopened?", "options": ["keep draft", "mark ready"], "delivery": "desk", "deadline": {"at": \#(dlAt), "label": "16:00", "choice": "keep draft"}}"#)
    let reopenOk = c.waiting.first?.record == "rec-r1" && c.waiting.first?.deadline?.label == "16:00"
    c.questions = []
    c.ping(#"{"record": "rec-keyless", "text": "Keyless?\nOptions: keep draft | mark ready", "delivery": "desk", "deadline": {"at": \#(dlAt), "label": "16:00", "choice": "keep draft"}}"#)
    c.ping(#"{"resolve_record": "rec-keyless", "reason": "stale at deadline"}"#)
    let resolveRecOk = c.waiting.isEmpty && c.questions.first?.answer == "(resolved: stale at deadline)"
    // Keyless reopen matches resolved record by record ID in place (no duplicate appended)
    c.ping(#"{"reopen": "", "record": "rec-keyless", "question": "Keyless?", "options": ["keep draft", "mark ready"], "delivery": "desk", "deadline": {"at": \#(dlAt), "label": "16:00", "choice": "keep draft"}}"#)
    let keylessReopenOk = c.questions.count == 1 && c.waiting.count == 1 && c.waiting.first?.record == "rec-keyless"
    // Round times sync args, drift detection (order-independent against sorted host output), and 24h undo window boundary
    let sortedDefaultJSON = #"{"auto":[],"deadline":["keep-draft"],"round_times":["00:30","08:30","12:30","16:30"],"round_tz":"UTC","gate":0.35,"kinds":[],"candidates":[],"recent":[]}"#
    let sortedDefaultRep = try? JSONDecoder().decode(AutonomyReport.self, from: Data(sortedDefaultJSON.utf8))
    c.roundTimes = Core.defaultRoundTimes
    let orderInsensitiveSyncOk = sortedDefaultRep.map { !c.needsRoundTimesSync($0, tz: "UTC") } == true
    c.roundTimes = ["09:00", "17:00"]
    let syncOk = orderInsensitiveSyncOk
        && c.roundTimesSyncArgs(tz: "America/New_York") == ["--round-times", "09:00,17:00", "--tz", "America/New_York"]
        && c.roundTimesSyncArgs([], tz: "UTC") == ["--round-times", "off", "--tz", "UTC"]
        && (decoded.map { c.needsRoundTimesSync($0, tz: "UTC") } == true)
    let undoWinOk = canUndoDeadline(ts: baseNow.timeIntervalSince1970 - 3600, now: baseNow)
        && !canUndoDeadline(ts: baseNow.timeIntervalSince1970 - 24 * 3600 - 1, now: baseNow)
    check("deadline defaults: desk notice parse/forward, deadline settlement, countdown, report decode, reopen/resolve, sync, and 24h undo",
          hadOpen && settledOk && cdOk && decodeOk && badDl && reopenOk && resolveRecOk && keylessReopenOk && syncOk && undoWinOk)
    c.roundTimes = Core.defaultRoundTimes
    c.questions = []
}

