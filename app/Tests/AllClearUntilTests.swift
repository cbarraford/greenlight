import AppKit
import Foundation
import SwiftUI

func runAllClearUntilUnitTests(check: (String, Bool) -> Void) {
    let savedQuiet = ud.bool(forKey: "quiet")
    let savedRounds = ud.object(forKey: "roundTimes")
    let savedBudget = ud.object(forKey: "bannerBudget")
    let savedInterrupt = ud.object(forKey: "alwaysInterrupt")
    let savedAwayEn = ud.object(forKey: AwayHours.enabledKey)
    let savedAwayStart = ud.object(forKey: AwayHours.startKey)
    let savedAwayEnd = ud.object(forKey: AwayHours.endKey)
    defer {
        ud.set(savedQuiet, forKey: "quiet")
        if let v = savedRounds { ud.set(v, forKey: "roundTimes") } else { ud.removeObject(forKey: "roundTimes") }
        if let v = savedBudget { ud.set(v, forKey: "bannerBudget") } else { ud.removeObject(forKey: "bannerBudget") }
        if let v = savedInterrupt { ud.set(v, forKey: "alwaysInterrupt") } else { ud.removeObject(forKey: "alwaysInterrupt") }
        if let v = savedAwayEn { ud.set(v, forKey: AwayHours.enabledKey) } else { ud.removeObject(forKey: AwayHours.enabledKey) }
        if let v = savedAwayStart { ud.set(v, forKey: AwayHours.startKey) } else { ud.removeObject(forKey: AwayHours.startKey) }
        if let v = savedAwayEnd { ud.set(v, forKey: AwayHours.endKey) } else { ud.removeObject(forKey: AwayHours.endKey) }
    }

    var cal = Calendar.current
    cal.timeZone = TimeZone.current
    let today = cal.dateComponents([.year, .month, .day], from: Date())
    func at(_ h: Int, _ m: Int = 0) -> Date {
        cal.date(from: DateComponents(year: today.year, month: today.month, day: today.day, hour: h, minute: m, second: 0))!
    }

    let c = Core(session: 0)
    defer {
        c.resetBannerBudget()
        c.pendingRound = nil
        try? FileManager.default.removeItem(at: c.transcriptFile)
        try? FileManager.default.removeItem(at: c.questionsURL)
    }
    ud.set(false, forKey: "quiet")
    c.awayCalendar = cal
    c.awayHoursEnabled = true
    c.awayStartMinutes = 3 * 60
    c.awayEndMinutes = 8 * 60
    c.roundTimes = ["08:30", "12:30", "16:30", "00:30"]
    c.bannerBudget = 3
    c.alwaysInterrupt = Core.defaultAlwaysInterrupt
    c.resetBannerBudget()
    c.questions = []
    c.pucks = []
    c.pendingRound = nil

    // 1. nextRoundSlot: mid-day, exact-slot rollover, overnight rollover, away-held slot clamping, empty schedule
    check("#650 nextRoundSlot: mid-day, exact slot, overnight, away clamp, and empty",
          c.nextRoundSlot(after: at(14, 0), calendar: cal) == "16:30"
          && c.nextRoundSlot(after: at(12, 30), calendar: cal) == "16:30"
          && c.nextRoundSlot(after: at(17, 0), calendar: cal) == "00:30"
          && c.nextRoundSlot(after: at(4, 0), calendar: cal) == "08:30")
    c.roundTimes = ["04:30", "12:30"]
    check("#650 nextRoundSlot: a round falling inside away hours resolves to away wake time",
          c.nextRoundSlot(after: at(4, 0), calendar: cal) == "08:00")
    c.roundTimes = []
    check("#650 nextRoundSlot: empty schedule returns nil", c.nextRoundSlot(after: at(14, 0), calendar: cal) == nil)
    c.roundTimes = ["08:30", "12:30", "16:30", "00:30"]

    // 2. Clear state: "All clear until 16:30 · 31 working" and rounds-off / away-hours variants
    var clock = at(14, 0)
    c.awayClock = { clock }
    let clearSt = c.currentDeskStatus(workingCount: 31, now: clock, calendar: cal)
    check("#650 clear state: exact copy with working count and budget detail",
          clearSt.state == .clear
          && clearSt.line == "All clear until 16:30 · 31 working"
          && clearSt.detail.contains("3 of 3"))
    let clearIdle = c.currentDeskStatus(workingCount: 0, now: clock, calendar: cal)
    check("#650 clear state: omits working suffix when 0 working",
          clearIdle.state == .clear && clearIdle.line == "All clear until 16:30")

    // 3. Round pending state from Desk-only pings: "2 decisions in the 12:30 round", zero banner waiting
    clock = at(11, 0)
    c.ping(#"{"ts": 1797505000, "text": "ws-d1: review verdict?\nOptions: Approve | Hold", "key": "d1", "ping_kind": "review-verdict", "delivery": "desk"}"#)
    c.ping(#"{"ts": 1797505010, "text": "ws-d2: merge ready?\nOptions: Merge | Wait", "key": "d2", "ping_kind": "merge-held", "delivery": "desk"}"#)
    let roundSt = c.currentDeskStatus(workingCount: 4, now: clock, calendar: cal)
    check("#650 round pending: Desk items produce '2 decisions in the 12:30 round' with zero bannerWaiting",
          roundSt.state == .roundPending
          && roundSt.line == "2 decisions in the 12:30 round"
          && roundSt.bannerWaiting == 0
          && c.appScopedBannerWaiting.isEmpty)

    // 4. Banner waiting + promise-breaker reasons (budget interrupt vs always-interrupt vs budget-deferred 4th)
    c.questions = []; c.resetBannerBudget(); c.bannerBudget = 2; c.lastBanner = nil
    clock = at(14, 15)
    c.budgeted(#"{"ts": 1797516900, "text": "ws-b1: stuck on test?\nOptions: Retry | Skip", "key": "b1", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    let b1Sub = c.lastBanner?["subtitle"] as? String ?? ""
    let b1St = c.currentDeskStatus(workingCount: 5, now: clock, calendar: cal)
    check("#650 banner waiting: within-budget banner explains why it couldn't wait and shows in DeskStatus",
          b1Sub.contains("16:30") && b1Sub.contains("agent stuck") && b1Sub.contains("1/2 today")
          && b1St.state == .bannerWaiting
          && b1St.line == "Needs you · agent stuck"
          && b1St.detail.contains("1/2 today")
          && c.appScopedBannerWaiting.count == 1)

    // Spend 2nd slot, then 3rd is deferred to next round (NOT bannerWaiting!)
    c.lastBanner = nil
    c.budgeted(#"{"ts": 1797516910, "text": "ws-b2: watch check?\nOptions: Go | Stop", "key": "b2", "ping_kind": "watch", "delivery": "banner"}"#)
    c.questions = []  // answer both so only the 3rd (over-budget) remains
    c.lastBanner = nil
    c.budgeted(#"{"ts": 1797516920, "text": "ws-b3: third check?\nOptions: Yes | No", "key": "b3", "ping_kind": "watch", "delivery": "banner"}"#)
    let b3St = c.currentDeskStatus(workingCount: 5, now: clock, calendar: cal)
    check("#650 budget exhaustion: 3rd banner is deferred to 16:30 round and does not trigger bannerWaiting",
          c.lastBanner == nil
          && c.waiting.count == 1 && c.waiting[0].deferredToRound == true && !c.waiting[0].isBannerWaiting
          && c.appScopedBannerWaiting.isEmpty
          && b3St.state == .roundPending
          && b3St.line == "1 decision in the 16:30 round"
          && b3St.detail.contains("2/2"))

    // Always-interrupt breaks through exhausted budget and states why
    c.lastBanner = nil
    c.budgeted(#"{"ts": 1797516930, "text": "CI outage on main?\nOptions: Pause | Retry", "key": "ci1", "ping_kind": "ci-outage", "delivery": "banner"}"#)
    let ciSub = c.lastBanner?["subtitle"] as? String ?? ""
    let ciSt = c.currentDeskStatus(workingCount: 5, now: clock, calendar: cal)
    check("#650 always-interrupt: breaks through exhausted budget with explicit reason",
          ciSub == "Couldn’t wait: CI outage (always interrupts)"
          && ciSt.state == .bannerWaiting
          && ciSt.line == "Needs you · CI outage"
          && ciSt.detail == "Couldn’t wait: CI outage (always interrupts)"
          && c.appScopedBannerWaiting.count == 1)

    // Scheduled round banner does NOT get a "Couldn't wait" subtitle
    c.lastBanner = nil
    c.notify(title: "Greenlight", body: "Round: 2 decisions, 1 settled without you", subtitle: nil, reply: false,
             id: "round:2026-12-17 16:30", pingKind: "round", roundMeta: ["slot": "2026-12-17 16:30", "settled": 1],
             now: at(16, 30), calendar: cal)
    check("#650 round banner: scheduled round carries no promise-breaker subtitle",
          c.lastBanner?["subtitle"] == nil && c.lastBanner?["bannerReason"] == nil)

    // 5. Menu bar mark semantics: lit == working, needs == bannerWaiting > 0 only
    check("#650 menu bar mark: one meaning per state (idle, lit, needs)",
          menuBarMarkState(agentsWorking: false, bannerWaiting: 0) == .idle
          && menuBarMarkState(agentsWorking: true, bannerWaiting: 0) == .lit
          && menuBarMarkState(agentsWorking: false, bannerWaiting: 1) == .needs(working: false)
          && menuBarMarkState(agentsWorking: true, bannerWaiting: 2) == .needs(working: true)
          && menuBarTitle(devName: nil, chiefElapsed: nil, bannerWaiting: 0) == ""
          && menuBarTitle(devName: nil, chiefElapsed: nil, bannerWaiting: 2) == " 2"
          && menuBarTitle(devName: nil, chiefElapsed: "0:12", bannerWaiting: 0) == " 0:12"
          && menuBarTitle(devName: nil, chiefElapsed: "0:12", bannerWaiting: 2) == " 0:12 · 2")
    check("menu bar mark: a lost machine wins over lit and needs",
          menuBarMarkState(agentsWorking: true, bannerWaiting: 0, lost: true) == .lost
          && menuBarMarkState(agentsWorking: false, bannerWaiting: 2, lost: true) == .lost && MenuBarMarkState.lost.token == "lost")
    check("menu bar status key: flips when badgeCount crosses 0 while a host is lost and Chief runs",
          menuBarStatusKey(markState: .lost, chiefRunning: true, badgeCount: 0)
          != menuBarStatusKey(markState: .lost, chiefRunning: true, badgeCount: 1)
          && menuBarStatusKey(markState: .lost, chiefRunning: true, badgeCount: 1)
          == menuBarStatusKey(markState: .lost, chiefRunning: true, badgeCount: 2))
    let lostImg = GreenlightMark.menuBarImage(working: false, needs: false, lost: true)
    let lostWorkingImg = GreenlightMark.menuBarImage(working: true, needs: false, lost: true)
    check("menu bar image: the lost mark is a template of its own and always uses the resting mark",
          lostImg.isTemplate && lostImg.size == NSSize(width: 16, height: 16)
          && lostImg.tiffRepresentation == lostWorkingImg.tiffRepresentation
          && lostImg.tiffRepresentation != GreenlightMark.menuBarImage(working: false, needs: false).tiffRepresentation
          && lostImg.tiffRepresentation != GreenlightMark.menuBarImage(working: false, needs: true).tiffRepresentation)
    // Verify the lost × has an opaque center/arms and a >= 1px transparent cutout around its inner-diagonal arm (no blade collision, §9.2)
    let lostHi = GreenlightMark.menuBarImage(working: false, needs: false, lost: true, size: 32)
    let lostClearOk: Bool = {
        guard let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 32, pixelsHigh: 32, bitsPerSample: 8, samplesPerPixel: 4,
                                         hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0),
              let ctx = NSGraphicsContext(bitmapImageRep: rep) else { return false }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = ctx
        lostHi.draw(in: NSRect(x: 0, y: 0, width: 32, height: 32), from: .zero, operation: .copy, fraction: 1)
        NSGraphicsContext.restoreGraphicsState()
        func alphaAt(_ x: Int, _ yAppKit: Int) -> CGFloat {
            let yTop = rep.pixelsHigh - 1 - yAppKit
            return rep.colorAt(x: x, y: yTop)?.alphaComponent ?? -1
        }
        // At size 32 (scale = 2), center is (26, 26), arm reaches (22.2, 22.2) with half-stroke 1.4px (tip at ~21.2, 21.2);
        // halo extends 2.2px past the stroke to ~(19.7, 19.7), so (20, 20) sits inside the cutout ring over Blade 6.
        return alphaAt(26, 26) > 0.8 && alphaAt(22, 22) > 0.5 && alphaAt(20, 20) < 0.05
    }()
    check("menu bar image: lost × cutout separates the × arms from the underlying mark blades", lostClearOk)
    let needsImg = GreenlightMark.menuBarImage(working: true, needs: true)
    check("#650 menu bar image: template monochrome mark composes cleanly for needs state",
          needsImg.isTemplate && needsImg.size == NSSize(width: 16, height: 16))

    // 6. CheckInTracker: glance no-action, glance acted, app activation deduped under glance, duration rounding
    var tracker = CheckInTracker()
    let t0 = at(14, 0)
    _ = tracker.begin(via: "glance", state: .clear, at: t0)
    let dupApp = tracker.begin(via: "app", state: .clear, at: t0.addingTimeInterval(0.1))
    let gClose = tracker.end(via: "glance", at: t0.addingTimeInterval(8.46))
    _ = tracker.begin(via: "app", state: .bannerWaiting, at: t0.addingTimeInterval(60))
    tracker.noteAction()
    let appClose = tracker.end(via: "app", at: t0.addingTimeInterval(95.2))
    check("#650 CheckInTracker: dedupes glance-triggered activation and tracks acted vs no-action duration",
          dupApp == nil
          && gClose == CheckInRecord(via: "glance", state: "clear", secs: 8.5, acted: false)
          && appClose == CheckInRecord(via: "app", state: "banner", secs: 35.2, acted: true))

    // 7. decisions() includes desk metadata + per-ping bannerReason / deferredToRound
    let dec = c.decisions(pingsFrom: nil, scope: .all)
    let deskDict = dec["desk"] as? [String: Any]
    let pingsArr = dec["pings"] as? [[String: Any]] ?? []
    check("#650 decisions payload: exports desk schedule/budget and per-ping bannerReason/deferredToRound",
          (deskDict?["nextRound"] as? String) == "16:30"
          && (deskDict?["budgetTotal"] as? Int) == 2
          && (deskDict?["budgetLeft"] as? Int) == 0
          && pingsArr.contains { ($0["deferredToRound"] as? Bool) == true }
          && pingsArr.contains { ($0["bannerReason"] as? String) == "Couldn’t wait: CI outage (always interrupts)" })

    // 8. GlanceView renders cleanly in all three states without crashing
    let g = Glance()
    for st in [clearSt, roundSt, ciSt] {
        g.update(pucks: [], asked: [], desk: st)
        let hostView = NSHostingView(rootView: GlanceView(c: c, v: c.voice, g: g) { _ in })
        let sz = hostView.fittingSize
        check("#650 GlanceView renders state \(st.state.rawValue) with non-zero size", sz.width == 352 && sz.height > 100)
    }

    // 9. Review fixes: pendingRound uses live decisions (never stale pendingRound.n), Quiet/away/project/reopen/flushAwayHeld deferral,
    //    auto-answer receipt subtitle, onActive -> CheckInTracker, and Question Codable round-trip
    c.questions = []; c.pucks = []; c.bannerBudget = 3; c.resetBannerBudget(); ud.set(false, forKey: "quiet")
    clock = at(14, 0)
    c.pendingRound = Core.RoundState(slot: "2026-12-17 12:30", n: 4, settled: 3)
    let settledOnly = c.currentDeskStatus(workingCount: 2, now: clock, calendar: cal)
    c.pendingRound = Core.RoundState(slot: "2026-12-17 12:30", n: 4, settled: 0)
    let clearedRound = c.currentDeskStatus(workingCount: 2, now: clock, calendar: cal)
    c.pendingRound = nil
    check("#650 pendingRound: never falls back to stale historical n once live decisions clear",
          settledOnly.state == .roundPending && settledOnly.line == "12:30 round · 3 settled without you"
          && clearedRound.state == .clear && clearedRound.line == "All clear until 16:30 · 2 working")

    // Quiet mode: defers during away hours and under Rounds-only; keeps always-interrupt with reason outside away
    ud.set(true, forKey: "quiet")
    clock = at(4, 0); c.bannerBudget = 3; c.resetBannerBudget(); c.questions = []
    c.budgeted(#"{"ts": 1797500000, "text": "q-away: stuck?\nOptions: Yes | No", "key": "q-away", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    let quietAwayDeferred = c.waiting.first?.deferredToRound == true && c.appScopedBannerWaiting.isEmpty
    clock = at(14, 0); c.bannerBudget = 0; c.questions = []
    c.budgeted(#"{"ts": 1797516000, "text": "q-ro: watch?\nOptions: Yes | No", "key": "q-ro", "ping_kind": "watch", "delivery": "banner"}"#)
    c.budgeted(#"{"ts": 1797516010, "text": "q-ci: CI outage?\nOptions: Pause | Retry", "key": "q-ci", "ping_kind": "ci-outage", "delivery": "banner"}"#)
    let quietRoDeferred = c.waiting.first(where: { $0.key == "q-ro" })?.deferredToRound == true
    let quietCiBanner = c.waiting.first(where: { $0.key == "q-ci" }).map { $0.isBannerWaiting && ($0.bannerReason?.contains("CI outage") == true) } == true
    ud.set(false, forKey: "quiet")
    check("#650 Quiet mode: defers during away hours and Rounds-only while keeping always-interrupt banner-level",
          quietAwayDeferred && quietRoDeferred && quietCiBanner)

    // Silent reopen clears stale bannerReason and defers (no new banner posted)
    c.bannerBudget = 3; c.resetBannerBudget(); c.questions = []; clock = at(14, 0)
    c.budgeted(#"{"ts": 1797516100, "text": "q-reopen: CI down?\nOptions: Pause | Retry", "key": "q-reopen", "ping_kind": "ci-outage", "delivery": "banner"}"#)
    c.ping(#"{"resolve": "q-reopen", "why": "green"}"#)
    c.ping(#"{"reopen": "q-reopen", "key": "q-reopen", "ping_kind": "ci-outage", "delivery": "banner"}"#)
    let reopened = c.waiting.first(where: { $0.key == "q-reopen" })
    check("#650 silent reopen: clears stale bannerReason and marks deferredToRound",
          reopened?.deferredToRound == true && reopened?.bannerReason == nil && c.appScopedBannerWaiting.isEmpty)

    // Multi-question flushAwayHeld under Rounds-only defers non-exempt woken items
    let prevGrace = Core.outboxGrace
    defer { Core.outboxGrace = prevGrace }
    Core.outboxGrace = 0
    c.bannerBudget = 0; c.resetBannerBudget(); c.questions = []; c.ping("#start 0")
    clock = at(4, 0)
    c.budgeted(#"{"ts": 1797501000, "text": "aw-1: stuck?\nOptions: ok | no", "key": "aw-1", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    c.budgeted(#"{"ts": 1797501010, "text": "aw-2: watch?\nOptions: ok | no", "key": "aw-2", "ping_kind": "watch", "delivery": "banner"}"#)
    clock = at(8, 30)
    let flushedMulti = c.flushAwayHeld()
    check("#650 multi-item flushAwayHeld under Rounds-only: defers non-exempt woken items to next round",
          flushedMulti == 2 && c.appScopedBannerWaiting.isEmpty && c.waiting.allSatisfy { $0.deferredToRound == true })

    // Auto-answered and deadline receipts are news: silent
    c.bannerBudget = 3; c.resetBannerBudget(); c.questions = []; c.lastBanner = nil; clock = at(14, 0)
    c.ping(#"{"ts": 1797516200, "text": "auto-1: approve?\nOptions: Yes | No", "key": "auto-1", "ping_kind": "agent-stuck", "delivery": "banner", "auto": {"id": "a1", "choice": "Yes"}}"#)
    c.ping(#"{"ts": 1797516210, "text": "auto-2: merge?\nOptions: Merge | Hold", "key": "auto-2", "ping_kind": "merge-held", "auto": {"id": "a2", "choice": "Merge", "via": "deadline"}}"#)
    check("receipts: what was answered for you, or carried out at its deadline, sits in Answered with its Undo and no banner",
          c.lastBanner == nil && c.waiting.isEmpty && c.questions.map(\.answer) == ["Auto: Yes", "Deadline: Merge"] && c.questions.map(\.auto) == ["a1", "a2"]
          && c.questions.map(\.text) == ["auto-1: approve?", "auto-2: merge?"] && c.questions.allSatisfy { $0.bannerReason == nil })

    // Core.active() triggers onActive -> CheckInTracker.noteAction()
    var activeTracked = CheckInTracker()
    _ = activeTracked.begin(via: "app", state: .clear, at: t0)
    c.onActive = { activeTracked.noteAction() }
    c.active()
    let activeRec = activeTracked.end(via: "app", at: t0.addingTimeInterval(12))
    check("#650 Core.active() wires onActive so Chat/Inbox/Basement actions mark check-in acted=true",
          activeRec?.acted == true)

    // Question Codable persistence for new fields + legacy JSON without them
    var persistQ = Question(text: "persist?", options: ["ok"], ping: true, key: "p1")
    persistQ.deferredToRound = true; persistQ.bannerReason = "reason"; persistQ.bannerShortReason = "short"
    let encodedQ = try? JSONEncoder().encode(persistQ)
    let decodedQ = encodedQ.flatMap { try? JSONDecoder().decode(Question.self, from: $0) }
    let legacyJSON = #"{"id":"00000000-0000-0000-0000-000000000001","text":"old?","options":["ok"],"ping":true,"ts":1700000000}"#
    let legacyQ = try? JSONDecoder().decode(Question.self, from: Data(legacyJSON.utf8))
    check("#650 Question Codable: round-trips new fields and decodes legacy questions.json",
          decodedQ?.deferredToRound == true && decodedQ?.bannerReason == "reason" && decodedQ?.bannerShortReason == "short"
          && legacyQ?.deferredToRound == nil && legacyQ?.isBannerWaiting == true)

    // 10. Round-2 fixes: unified project/quiet out-of-scope deferral, flushAwayHeld !allowsBanner budget filter,
    //     Core.finish popoverShown/stopping deferral, and pendingApprovalCount
    let prevScopes = c.visibleScopes
    let prevPopoverShown = c.popoverShown
    defer {
        c.visibleScopes = prevScopes
        c.popoverShown = prevPopoverShown
        c.pucks = []
        ud.set(false, forKey: "quiet")
    }
    let authSc = ProjectScope(paths: ["/wt/auth/fix-auth"], repos: ["auth"], dirs: ["/wt/auth"])
    let billSc = ProjectScope(paths: ["/wt/bill/fix-bill"], repos: ["bill"], dirs: ["/wt/bill"])
    c.pucks = [
        ["name": "fix-auth", "path": "/wt/auth/fix-auth", "repo": "auth", "_runHost": c.chatHost],
        ["name": "fix-bill", "path": "/wt/bill/fix-bill", "repo": "bill", "_runHost": c.chatHost],
    ]
    var activeScopes = [authSc]
    c.visibleScopes = { activeScopes }

    // why == "project": defers during away hours even when budget remains; defers over-budget; preserves always-interrupt with reason
    c.questions = []; c.bannerBudget = 3; c.resetBannerBudget(); c.awayHoursEnabled = true; ud.set(false, forKey: "quiet")
    clock = at(4, 0)
    c.budgeted(#"{"ts": 1797502000, "text": "bill-away: stuck?\nOptions: ok | no", "key": "bill-away", "ws": ["fix-bill"], "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    let projAwayDeferred = c.waiting.first { $0.key == "bill-away" }?.deferredToRound == true

    clock = at(14, 0); c.bannerBudget = 0; c.questions = []
    c.budgeted(#"{"ts": 1797517000, "text": "bill-ro: stuck?\nOptions: ok | no", "key": "bill-ro", "ws": ["fix-bill"], "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    c.budgeted(#"{"ts": 1797517010, "text": "bill-ci: CI down?\nOptions: Pause | Retry", "key": "bill-ci", "ws": ["fix-bill"], "ping_kind": "ci-outage", "delivery": "banner"}"#)
    let projRoDeferred = c.waiting.first { $0.key == "bill-ro" }?.deferredToRound == true
    let projCiHiddenWhileOut = c.appScopedBannerWaiting.isEmpty
    activeScopes = [authSc, billSc]
    let projCiVisibleInScope = c.appScopedBannerWaiting.contains { $0.key == "bill-ci" && $0.bannerReason == "Couldn’t wait: CI outage (always interrupts)" }
    activeScopes = [authSc]

    // why == "quiet" out-of-scope behaves identically to why == "project" (preserves always-interrupt for when project opens)
    ud.set(true, forKey: "quiet"); c.questions = []
    c.budgeted(#"{"ts": 1797517100, "text": "qbill-ci: CI down?\nOptions: Pause | Retry", "key": "qbill-ci", "ws": ["fix-bill"], "ping_kind": "ci-outage", "delivery": "banner"}"#)
    let quietOutHidden = c.appScopedBannerWaiting.isEmpty
    activeScopes = [authSc, billSc]
    let quietOutCiPreserved = c.appScopedBannerWaiting.contains { $0.key == "qbill-ci" && $0.bannerReason == "Couldn’t wait: CI outage (always interrupts)" }
    ud.set(false, forKey: "quiet")
    check("#650 project & quiet out-of-scope: defer away/over-budget while preserving always-interrupt with reason when project opens",
          projAwayDeferred && projRoDeferred && projCiHiddenWhileOut && projCiVisibleInScope && quietOutHidden && quietOutCiPreserved)

    // flushAwayHeld !allowsBanner under spent budget: defers budgeted ping, does NOT wrongly defer non-budgeted chat reply
    c.questions = []; c.bannerBudget = 0; c.resetBannerBudget(); activeScopes = [authSc, billSc]
    clock = at(4, 0)
    c.budgeted(#"{"ts": 1797503000, "text": "bill-aw-ping: stuck?\nOptions: ok | no", "key": "bill-aw-ping", "ws": ["fix-bill"], "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    var chatHeld = Question(text: "bill chat reply?", options: ["ok"], ping: false, key: "bill-aw-chat")
    chatHeld.kind = "chat"; chatHeld.rows = ["fix-bill"]; chatHeld.host = c.chatHost; chatHeld.awayHeldAt = clock
    c.questions.append(chatHeld)
    activeScopes = [authSc]  // close billing window before morning flush
    clock = at(8, 30)
    let flushedOut = c.flushAwayHeld()
    let outPingDeferred = c.waiting.first { $0.key == "bill-aw-ping" }?.deferredToRound == true
    let outChatNotDeferred = c.waiting.first { $0.key == "bill-aw-chat" }?.deferredToRound == nil
    check("#650 flushAwayHeld !allowsBanner: defers budgeted ping under spent budget without deferring non-budgeted chat reply",
          flushedOut == 0 && outPingDeferred && outChatNotDeferred)

    // Core.finish() marks chat question deferredToRound when popoverShown() or r.stopping
    c.visibleScopes = { [.all] }; c.questions = []; c.bannerBudget = 3; c.resetBannerBudget(); c.lastBanner = nil
    clock = at(14, 0)
    c.popoverShown = { true }
    c.finish(Run("chat-open"), ok: true, text: "Choose one?\nOptions: Alpha | Beta")
    let openPopQ = c.waiting.last
    let openPopDeferred = openPopQ?.deferredToRound == true && c.appScopedBannerWaiting.isEmpty && c.lastBanner == nil
    c.popoverShown = { false }
    let stoppingRun = Run("chat-stop"); stoppingRun.stopping = true
    c.finish(stoppingRun, ok: true, text: "Stopped?\nOptions: Retry | Drop")
    let stopQ = c.waiting.last
    let stopDeferred = stopQ?.deferredToRound == true && c.appScopedBannerWaiting.isEmpty && c.lastBanner == nil
    check("#650 Core.finish(): defers chat questions when popoverShown or r.stopping without posting banner or lighting needs-you",
          openPopDeferred && stopDeferred)
    let stopPlainRun = Run("chat-stop-plain"); stopPlainRun.stopping = true
    c.finish(stopPlainRun, ok: true, text: "Want me to look?", questionStatus: "saved")
    let stopPlainClean = c.msgs.last?.asksPlainly == false && c.lastBanner == nil
    check("quiet: a turn you stopped isn't marked as asking and posts no banner", stopPlainClean)

    // Silence is the promise: a finished reply and an idle check-in are news Center holds; only a turn that can't go on without you banners
    func ended(_ r: Run, ok: Bool = true, _ text: String, questionStatus: String? = nil) -> (title: String?, banner: String?, missed: Int) {
        c.questions = []; c.msgs = []; c.lastBanner = nil; c.missed = 0
        c.finish(r, ok: ok, text: text, questionStatus: questionStatus)
        return (c.lastBanner?["title"] as? String, c.lastBanner?["text"] as? String, c.missed)
    }
    let plainEnd = ended(Run("sort it"), "Sorted.")
    let idle = Run("What to work on next"); idle.checkIn = true
    let idleEnd = ended(idle, "Next?\nOptions: ws-a | ws-b")
    let idleQuiet = c.appScopedBannerWaiting.isEmpty && c.waiting.count == 1
    let idlePlainAsk = Run("What to work on next"); idlePlainAsk.checkIn = true
    let idlePlainAskEnd = ended(idlePlainAsk, "Where should I start?", questionStatus: "saved")
    let idleFail = Run("What to work on next"); idleFail.checkIn = true
    let idleFailEnd = ended(idleFail, ok: false, "The host went away.")
    check("quiet: a finished reply and an idle check-in (even plain-asking or failed) wait in Center with no banner",
          plainEnd.banner == nil && plainEnd.missed == 1 && idleEnd.banner == nil && idleEnd.missed == 1 && idleQuiet
          && idlePlainAskEnd.banner == nil && idleFailEnd.banner == nil)
    let askEnd = ended(Run("pick"), "Which one?\nOptions: Alpha | Beta")
    let plainAskEnd = ended(Run("gate"), "Want me to look at the gate?", questionStatus: "saved")
    let plainAskFreeform = c.lastBanner?["freeform"] as? Bool == true
    let failEnd = ended(Run("ship it"), ok: false, "The host went away.")
    let failSavedEnd = ended(Run("ship that"), ok: false, "The host went away.", questionStatus: "saved")
    let failSavedPlain = c.msgs.last?.asksPlainly
    let stuck = Run("list hosts"); stuck.approvals = [Approval(id: "0123456789ad", tool: "Bash", what: "orca host list")]
    let approveEnd = ended(stuck, "I need to run a command.")
    let idleApprove = Run("What to work on next"); idleApprove.checkIn = true
    idleApprove.approvals = [Approval(id: "0123456789ae", tool: "Bash", what: "orca host list")]
    let idleApproveEnd = ended(idleApprove, "I need to run a command.")
    check("quiet: a reply that asks (with or without options), failed, or waits for approval (including on a check-in) still banners with accurate titles",
          askEnd.banner?.hasPrefix("Which one?") == true && askEnd.title == "\(c.name) asks: pick"
          && plainAskEnd.banner == "Want me to look at the gate?" && plainAskEnd.title == "\(c.name) asks: gate" && plainAskFreeform
          && failEnd.banner != nil && failEnd.title == "Didn't finish: ship it"
          && failSavedEnd.banner != nil && failSavedEnd.title == "Didn't finish: ship that" && failSavedPlain == false  // a failed turn isn't a question
          && approveEnd.banner != nil && approveEnd.title == "Needs your approval: list hosts"
          && idleApproveEnd.banner != nil && idleApproveEnd.title == "Needs your approval: What to work on next")
    let watchFresh = Run("watch"); watchFresh.watch = true
    let watchFreshEnd = ended(watchFresh, "Should I merge #123?")
    let watchFreshKept = c.msgs.last?.text.hasPrefix("Should I merge #123?") == true
    let watchOptions = Run("watch"); watchOptions.watch = true
    let watchOptionsEnd = ended(watchOptions, "Merge #123?\nOptions: Yes | No")
    let watchOptionsKept = c.waiting.map(\.text) == ["Merge #123?"] && c.waiting[0].options == ["Yes", "No"]
    let ownEnd = ended(Run("merge it"), "Should I merge #123?", questionStatus: "saved")
    let watchPlain = Run("watch"); watchPlain.watch = true
    let watchPlainEnd = ended(watchPlain, "Should I merge #123?", questionStatus: "saved")
    let watchApprove = Run("watch"); watchApprove.watch = true
    watchApprove.approvals = [Approval(id: "0123456789af", tool: "Bash", what: "orca host list")]
    let watchApproveEnd = ended(watchApprove, "I need to run a command.")
    let watchExpired = Run("watch"); watchExpired.watch = true
    let watchExpiredEnd = ended(watchExpired, "Old?\nOptions: Yes | No", questionStatus: "expired")
    let watchExpiredClosed = c.waiting.isEmpty
    let watchAnswered = Run("watch"); watchAnswered.watch = true
    let watchAnsweredEnd = ended(watchAnswered, "Done?\nOptions: Yes | No", questionStatus: "already_answered")
    let watchAnsweredClosed = c.waiting.isEmpty
    // The same repeats in a turn you started, whose fresh question does banner (askEnd): only their status silences them
    let expiredEnd = ended(Run("old"), "Old?\nOptions: Yes | No", questionStatus: "expired")
    let expiredClosed = c.waiting.isEmpty
    let answeredEnd = ended(Run("done"), "Done?\nOptions: Yes | No", questionStatus: "already_answered")
    let answeredClosed = c.waiting.isEmpty
    let freshEnd = ended(Run("done"), "Done?\nOptions: Yes | No")
    check("quiet: an expired or already-answered repeat posts no banner in a turn you started; the same question fresh does",
          expiredEnd.banner == nil && expiredClosed && answeredEnd.banner == nil && answeredClosed && freshEnd.banner?.hasPrefix("Done?") == true)
    check("quiet: the question a background check keeps to itself banners when a turn you started asks it",
          ownEnd.banner?.hasPrefix("Should I merge #123?") == true && ownEnd.title == "\(c.name) asks: merge it" && ownEnd.missed == 1)
    check("quiet: a background check's question posts no banner, fresh or repeated, and is kept in Center; its approval does",
          watchFreshEnd.banner == nil && watchFreshEnd.missed == 1 && watchFreshKept
          && watchOptionsEnd.banner == nil && watchOptionsEnd.missed == 1 && watchOptionsKept
          && watchPlainEnd.banner == nil && watchPlainEnd.missed == 1
          && watchApproveEnd.banner != nil && watchApproveEnd.title == "Needs your approval: watch"
          && watchExpiredEnd.banner == nil && watchAnsweredEnd.banner == nil)
    check("quiet: a background check's expired or already-answered repeat isn't queued again, as its fresh question is",
          watchOptionsKept && watchExpiredClosed && watchAnsweredClosed)
    c.questions = []; c.msgs = []; c.lastBanner = nil; c.missed = 0

    // Dock badge matches the menu bar count through MenuBarCoordinator.updateStatusItem
    let prevDockBadge = NSApp.dockTile.badgeLabel
    defer { NSApp.dockTile.badgeLabel = prevDockBadge }
    let mbc = MenuBarCoordinator()
    mbc.updateStatusItem(chiefRunning: false, runStart: nil, markState: menuBarMarkState(agentsWorking: false, bannerWaiting: 2), badgeCount: 2)
    let dockShowsTwo = NSApp.dockTile.badgeLabel == "2"
    mbc.updateStatusItem(chiefRunning: false, runStart: nil, markState: menuBarMarkState(agentsWorking: false, bannerWaiting: 0), badgeCount: 0)
    let dockCleared = NSApp.dockTile.badgeLabel == nil
    check("quiet: MenuBarCoordinator.updateStatusItem syncs Dock badge to badgeCount and clears at zero",
          dockShowsTwo && dockCleared)

    // pendingApprovalCount counts live approvals and skips decided / expired approvals
    c.msgs = []
    let liveApp = Msg(.greenlight, "live"); liveApp.approvals = [Approval(id: "a1", tool: "Bash", what: "echo ok")]; liveApp.approvalsAt = Date()
    let expApp = Msg(.greenlight, "exp"); expApp.approvals = [Approval(id: "a2", tool: "Bash", what: "echo old")]; expApp.approvalsAt = Date().addingTimeInterval(-Core.approvalTTL - 10)
    let decApp = Msg(.greenlight, "dec"); decApp.approvals = [Approval(id: "a3", tool: "Bash", what: "echo done")]; decApp.approvalsAt = Date(); decApp.decided = "approved"
    c.msgs = [liveApp, expApp, decApp]
    check("#650 pendingApprovalCount: counts only live undecided approvals within TTL",
          c.pendingApprovalCount() == 1 && c.hasPendingApproval)

    // #762 self-clearing notifications: banner retraction, held-banner rollback, pane/chat scoping, and reopenResolved
    c.questions = []; c.retractedBannerIDs = []; c.bannerBudget = 10; c.resetBannerBudget(); c.awayHoursEnabled = false; ud.set(false, forKey: "quiet")
    clock = at(14, 0)
    // 1) resolve & resolve_record retract banners and mark questions resolved
    c.ping(#"{"ts": 1797520000, "text": "Merge PR?\nOptions: Merge | Hold", "key": "ws-ret-1", "ping_kind": "merge", "delivery": "banner"}"#)
    c.ping(#"{"ts": 1797520005, "text": "Keyless check?\nOptions: Ok | Skip", "record": "dec-keyless-1", "ping_kind": "other", "delivery": "banner"}"#)
    c.ping(#"{"resolve": "ws-ret-1", "why": "MR/PR merged"}"#)
    c.ping(#"{"resolve_record": "dec-keyless-1", "reason": "workspace finished"}"#)
    let resolvedKeyed = c.questions.first { $0.key == "ws-ret-1" }
    let resolvedKeyless = c.questions.first { $0.record == "dec-keyless-1" }
    check("#762 resolve & resolve_record retract banners and mark questions resolved",
          resolvedKeyed?.answer == "(resolved: MR/PR merged)"
          && resolvedKeyless?.answer == "(resolved: workspace finished)"
          && c.retractedBannerIDs.contains("ws-ret-1")
          && c.retractedBannerIDs.contains("question:Keyless check?"))

    // 2) reopenResolved: waits for host decisions.py reopen before clearing local state (no answer race), deduplicates in-flight, and preserves prevAnswer on failure
    if let rk = resolvedKeyed {
        let savedSsh = sshOverride
        defer { sshOverride = savedSsh }
        var reopenCalls = 0
        var lastCmd = "", lastStdin = ""
        var pendingExit: ((Int32) -> Void)?
        var pendingLine: ((String) -> Void)?
        sshOverride = { cmd, _, stdin, onLine, onExit in
            reopenCalls += 1; lastCmd = cmd; lastStdin = stdin
            pendingLine = onLine; pendingExit = onExit
            return Process()
        }
        // Failure path: stays resolved while in-flight, deduplicates second click, keeps prevAnswer on ok:false
        c.inboxPick = nil
        c.reopenResolved(rk)
        c.reopenResolved(rk)  // in-flight duplicate ignored
        let stayedResolvedInFlight = c.questions.first { $0.key == "ws-ret-1" }?.answer == "(resolved: MR/PR merged)"
        pendingLine?("{\"ok\": false, \"why\": \"not found\"}")
        pendingExit?(0)
        let stayedResolvedOnFail = c.questions.first { $0.key == "ws-ret-1" }?.answer == "(resolved: MR/PR merged)" && c.inboxPick == nil
        // Success path: clears answer and focuses only after host confirms ok:true
        c.reopenResolved(rk)
        let payload = lastStdin.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        let payloadOK = lastCmd.contains("decisions.py reopen")
            && (payload?["key"] as? String) == "ws-ret-1"
            && (payload?["ping"] as? Bool) == true
            && (payload?["text"] as? String)?.contains("Merge PR?") == true
        pendingLine?("{\"ok\": true}")
        pendingExit?(0)
        let afterReopen = c.questions.first { $0.key == "ws-ret-1" }
        check("#762 reopenResolved syncs host decisions.py reopen before clearing local state",
              reopenCalls == 2 && stayedResolvedInFlight && stayedResolvedOnFail && payloadOK
              && afterReopen?.answer == nil && afterReopen?.deferredToRound == true && c.inboxPick == afterReopen?.id)
    } else {
        check("#762 reopenResolved syncs host decisions.py reopen before clearing local state", false)
    }

    // 3) Core.answer snapshots away-held banner BEFORE retractBanners removes it, so answerBack restores it for morning flush
    c.questions = []; c.retractedBannerIDs = []; c.awayHoursEnabled = true
    clock = at(4, 0)
    c.asks(#"{"ts": 1797521000, "text": "Away q?\nOptions: Yes | No", "key": "ws-away-rb", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    if let awayQ = c.questions.first(where: { $0.key == "ws-away-rb" }) {
        // its own subtitle: without the snapshot the morning rebuilds a banner from the question, which counts as 1 too but lacks it
        c.notify(title: "Greenlight", body: "Away q?", subtitle: "OwnSub", reply: true, id: "ws-away-rb",
                 questionID: awayQ.id, delivery: "banner", pingKind: "agent-stuck", ts: clock)
        c.retractedBannerIDs = []; c.lastBanner = nil
        c.answer(awayQ, "Yes", send: false)
        let retractedOnAnswer = c.retractedBannerIDs.contains("ws-away-rb")
        c.answerBack(awayQ, "Yes", "failed", "network")
        clock = at(8, 30)
        let flushedAfterRollback = c.flushAwayHeld()
        check("#762 Core.answer preserves held banner for rollback on failure",
              retractedOnAnswer && flushedAfterRollback == 1 && c.lastBanner?["subtitle"] as? String == "OwnSub")
    } else {
        check("#762 Core.answer preserves held banner for rollback on failure", false)
    }

    // 4) Pane banner retraction: pane-specific vs workspace-wide scoping
    c.awayHoursEnabled = false; clock = at(14, 0); c.retractedBannerIDs = []
    c.notify(title: "Pane 1", body: "Needs input", subtitle: nil, reply: false, id: "pane-b1", pane: ["wid": 1, "pane": 10, "ws": "/w/ws1"], delivery: "banner", pingKind: "agent-asking")
    c.notify(title: "Pane 2", body: "Needs input", subtitle: nil, reply: false, id: "pane-b2", pane: ["wid": 1, "pane": 20, "ws": "/w/ws1"], delivery: "banner", pingKind: "agent-asking")
    c.retractPaneBanners(wid: 1, pane: 10, ws: nil)
    let onlyPane1 = c.retractedBannerIDs.contains("pane-b1") && !c.retractedBannerIDs.contains("pane-b2")
    c.retractPaneBanners(wid: nil, pane: nil, ws: "/w/ws1")
    let thenPane2 = c.retractedBannerIDs.contains("pane-b2")
    check("#762 retractPaneBanners scopes pane-only vs workspace-wide retraction",
          onlyPane1 && thenPane2)

    // 5) Chat banner retraction via Core.send: answering a question preserves chat/freeform banners; direct chat send retracts them
    do {
        let savedSsh = sshOverride
        defer { sshOverride = savedSsh; c.run = nil; c.queue = [] }
        sshOverride = { _, _, _, _, onExit in onExit(0); return Process() }
        c.retractedBannerIDs = []; c.run = nil; c.queue = []
        c.notify(title: "Brief", body: "Morning brief", subtitle: nil, reply: false, id: "brief-1", freeform: true, delivery: "banner", pingKind: "other", openChat: true)
        let dummyQ = Question(text: "Ship?\nOptions: Yes | No", options: ["Yes", "No"], ping: true, key: "ws-chat-send")
        c.send("Yes", answering: Answering(q: dummyQ, text: "Yes", owner: c))
        let keptWhenAnswering = !c.retractedBannerIDs.contains("brief-1")
        c.run = nil; c.queue = []
        c.send("Direct chat message")
        let retractedOnDirectSend = c.retractedBannerIDs.contains("brief-1")
        check("#762 Core.send retracts chat banners only for direct sends (answering == nil)",
              keptWhenAnswering && retractedOnDirectSend)
    }
}
