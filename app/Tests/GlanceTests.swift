import AppKit
import Carbon
import Foundation
import Security
import SwiftUI
import WebKit

// MARK: core, config, inbox, and keychain unit tests

/// The menu bar glance (MenuBarPopover.swift): its counts, plan meters and what a click on the icon opens.
func runGlanceOfflineUnitTests(check: (String, Bool) -> Void) {
    let pucks: [[String: Any]] = [
        ["name": "a", "state": "needs", "step": "freeform"], ["name": "b", "state": "raised", "step": "merge"],
        ["name": "c", "state": "working", "step": "ci_green"], ["name": "d", "state": "crashed", "step": "merge"],
        ["name": "e", "state": "quiet", "step": "approved"], ["name": "f", "state": "needs", "hidden": true],
        ["name": "g", "state": "done", "step": "merge"], ["name": "h", "state": "working", "step": "merge"],
    ]
    let n = glanceCounts(pucks)
    check("glance: needs you counts needs and your move, not parked; working; to merge skips done and crashed; blocked is crashed: \(n)",
          n == GlanceCounts(needs: 2, working: 2, merge: 2, blocked: 1))
    let lifted = glanceCounts(pucks, asked: ["c", "e"])
    check("glance: a workspace a waiting ping names needs you, as the dashboard lifts it: \(lifted)",
          lifted == GlanceCounts(needs: 4, working: 1, merge: 2, blocked: 1))
    check("glance: no snapshot yet counts nothing", glanceCounts([]) == GlanceCounts())
    let other = isLocalHost(host) ? "other-host" : "local"  // the host the run isn't on
    let twins: [[String: Any]] = [["name": "t", "state": "working", "_runHost": host], ["name": "t", "state": "working", "_runHost": other]]
    let mine = glanceCounts(twins, asked: [askedKey("t", other)]), primary = glanceCounts(twins, asked: [askedKey("t", nil)])
    check("glance: a ping lifts its own host's workspace, never a same-named twin on the other: \(mine) \(primary)",
          mine == GlanceCounts(needs: 1, working: 1) && primary == GlanceCounts(needs: 1, working: 1)
          && glanceCounts([["name": "t", "state": "working"]], asked: [askedKey("t", other)]) == GlanceCounts(working: 1))

    let now: TimeInterval = 1_000_000
    let usage: [[String: Any]] = [
        ["id": "claude", "name": "Claude", "state": "ok", "windows": [["label": "5h", "pct": 42.4, "resets": now + 600], ["label": "Week", "pct": 81, "resets": now + 9000],
                                                                        ["label": "Opus", "pct": 99, "resets": now + 9000]]],
        ["id": "codex", "name": "Codex", "state": "failed", "windows": [["label": "5h", "pct": 120], ["label": "Week", "pct": 10, "resets": now - 5]]],
        ["id": "agy", "name": "", "state": "ok", "windows": [["label": "Gemini 5h", "pct": 7], ["label": "Day", "pct": 50]]],
        ["id": "pi", "name": "Pi", "state": "na", "windows": [["label": "5h", "pct": 1]]],
        ["id": "opencode", "name": "OpenCode", "state": "ok", "windows": [["label": "Day", "pct": 3]]],
        ["id": "gemini", "state": "ok", "windows": []],
    ]
    let m = glanceMeters(usage, now: now)
    check("glance meters: one per agent with a 5h or weekly window, in order; n/a, day-only and windowless ones are left out: \(m.map(\.id))",
          m.map(\.id) == ["claude", "codex", "agy"])
    check("glance meters: the exact 5h and Week windows, not a model pool", m.first?.short == GlanceBar(pct: 42.4) && m.first?.week == GlanceBar(pct: 81))
    check("glance meters: clamped to 100, a reset-since window reads —, a failed refresh is flagged",
          m.count > 1 && m[1].short == GlanceBar(pct: 100) && m[1].week == GlanceBar(pct: nil) && m[1].failed && !m[0].failed)
    check("glance meters: a labelled 5h (Gemini 5h) counts, no weekly is nil, an empty name falls back to the id",
          m.count > 2 && m[2].short == GlanceBar(pct: 7) && m[2].week == nil && m[2].name == "agy")
    check("glance meters: no usage yet is none", glanceMeters(nil).isEmpty)
    let grouped: [[String: Any]] = [["id": "codex", "name": "Codex", "state": "ok", "subscriptions": [
        ["state": "ok", "windows": [["label": "5h", "pct": 100, "resets": now + 600]]],
        ["state": "ok", "windows": [["label": "Week", "pct": 20, "resets": now + 3600]]],
    ]]]
    check("glance meters: grouped subscriptions keep one provider with both windows",
          glanceMeters(grouped, now: now).first?.short == GlanceBar(pct: 100)
          && glanceMeters(grouped, now: now).first?.week == GlanceBar(pct: 20))
    let twoFiveHour: [[String: Any]] = [["id": "claude", "name": "Claude", "state": "ok", "subscriptions": [
        ["state": "ok", "windows": [["label": "5h", "pct": 20, "resets": now + 600]]],
        ["state": "ok", "windows": [["label": "5h", "pct": 100, "resets": now + 600]]],
    ]]]
    check("glance meters: grouped subscriptions show the tightest 5h quota",
          glanceMeters(twoFiveHour, now: now).first?.short == GlanceBar(pct: 100))
    let signedOutPrimary: [String: Any] = ["usage": [["id": "claude", "state": "out", "subscriptions": [["state": "out"]]]]]
    let healthySecondary: [String: Any] = ["usage": [["id": "claude", "state": "ok", "windows": [["label": "5h", "pct": 24]]]]]
    check("host usage: healthy secondary wins when primary subscriptions are all signed out",
          usageOf(signedOutPrimary, healthySecondary)?.first?["state"] as? String == "ok")
    let taggedUsage = usageOf(signedOutPrimary, healthySecondary, primaryHost: "devbox", secondaryHost: "local")
    check("host usage: usageOf tags winning host onto provider and subscriptions for reset routing",
          taggedUsage?.first?["_host"] as? String == "local"
          && usageOf(["usage": [["id": "codex", "state": "ok", "subscriptions": [["id": "work", "state": "ok"]]]]], nil, primaryHost: "devbox", secondaryHost: "local")?
              .first.flatMap { ($0["subscriptions"] as? [[String: Any]])?.first?["_host"] as? String } == "devbox")
    check("host usage: resolveUsageHost prefers explicit valid host, else healthy owning host, rejecting unknown hosts",
          resolveUsageHost(provider: "codex", explicit: "local", serverUsage: [["id": "codex", "state": "ok"]], localUsage: nil, primaryHost: "devbox", fallbackHost: "devbox") == "local"
          && resolveUsageHost(provider: "codex", explicit: "evil", serverUsage: [["id": "codex", "state": "out"]], localUsage: [["id": "codex", "state": "ok"]], primaryHost: "devbox", fallbackHost: "devbox") == "local"
          && resolveUsageHost(provider: "codex", explicit: nil, serverUsage: [["id": "codex", "state": "failed"]], localUsage: [["id": "codex", "state": "failed", "windows": [["label": "5h", "pct": 90]]]], primaryHost: "devbox", fallbackHost: "devbox") == "local"
          && resolveUsageHost(provider: "codex", explicit: nil, serverUsage: [["id": "codex", "state": "ok"]], localUsage: [["id": "codex", "state": "ok"]], primaryHost: "devbox", fallbackHost: "local") == "devbox")
    var resetGate = UsageResetGate()
    let kWork = resetGate.begin(host: "devbox", provider: "codex", subscription: "work")
    let kLocal = resetGate.begin(host: "", provider: "codex", subscription: "work")
    check("usage reset gate: blocks concurrent reset for same (host, provider, subscription), normalizes local aliases, allows siblings",
          kWork != nil && kLocal != nil
          && resetGate.begin(host: "devbox", provider: "codex", subscription: "work") == nil
          && resetGate.begin(host: "local", provider: "codex", subscription: "work") == nil
          && resetGate.begin(host: "devbox", provider: "codex", subscription: "personal") != nil)
    if let kWork { resetGate.end(kWork) }
    if let kLocal { resetGate.end(kLocal) }
    check("usage reset gate: releases key on end",
          resetGate.begin(host: "devbox", provider: "codex", subscription: "work") != nil
          && resetGate.begin(host: "local", provider: "codex", subscription: "work") != nil)
    check("usage reset validation: accepts safe provider/subscription/reset tokens and rejects shell metacharacters",
          isValidUsageToken("codex") && isValidUsageToken("work_1-a") && !isValidUsageToken("../bad") && !isValidUsageToken("")
          && isValidResetToken("cred_123:abc-456.7") && !isValidResetToken("bad;rm -rf /") && !isValidResetToken(""))
    check("glance: says a bar for VoiceOver", glanceSays(GlanceBar(pct: 42.4)) == "42% used" && glanceSays(GlanceBar(pct: nil)) == "reset since" && glanceSays(nil) == "not reported")
    check("glance: agents' marks", glanceMark("codex") == "openai" && glanceMark("claude") == "claude" && glanceMark("gemini") == "agy" && glanceMark("pi") == "terminal")

    check("menu bar click: Glance (default) opens the glance on a left click and the menu on a right click",
          menuClickTarget(right: false, pref: "glance") == .glance && menuClickTarget(right: true, pref: "glance") == .menu
          && menuClickTarget(right: false, pref: "anything else") == .glance)
    check("menu bar click: Window toggles the window on a left click and opens the glance on a right click",
          menuClickTarget(right: false, pref: "window") == .window && menuClickTarget(right: true, pref: "window") == .glance)

    let t0 = Date(timeIntervalSince1970: now)
    check("glance reopen guard: suppresses immediate mouse-up after icon-click close, allows later clicks",
          shouldSuppressGlanceReopen(closedOnIconAt: t0, now: t0.addingTimeInterval(0.08))
          && !shouldSuppressGlanceReopen(closedOnIconAt: t0, now: t0.addingTimeInterval(0.6))
          && !shouldSuppressGlanceReopen(closedOnIconAt: .distantPast, now: t0))

    let qShort = Question(text: "Ship it?", options: ["Yes", "No"], ping: true, key: "ws-1")
    let qMany = Question(text: "Pick one", options: ["A", "B", "C", "D"], ping: true, key: "ws-1")
    let qFree = Question(text: "What next?", options: [], ping: true, key: "ws-1")
    let qGeneral = Question(text: "General ping", options: ["OK"], ping: true)
    let rShort = glanceQuestionOpen(qShort), rMany = glanceQuestionOpen(qMany), rFree = glanceQuestionOpen(qFree), rGen = glanceQuestionOpen(qGeneral)
    check("glance question button: 1-3 options opens workspace (or inbox if none); >3 or 0 options opens inbox to answer",
          rShort.title == "Open" && rShort.action == .open("ws-1")
          && rMany.title == "Answer…" && rMany.action == .inbox
          && rFree.title == "Answer…" && rFree.action == .inbox
          && rGen.title == "Open" && rGen.action == .inbox)

    let waitPucks: [[String: Any]] = [
        ["name": "hidden-w", "state": "needs", "hidden": true, "agent": ["state": "waiting", "last": "Hidden?", "idle_h": 9.0]],
        ["name": "w-new", "state": "needs", "agent": ["state": "waiting", "last": "Pick A or B?", "idle_h": 0.5], "mr": ["ref": "!42"]],
        ["name": "w-old", "state": "needs", "why": "Fallback why", "agent": ["state": "waiting", "last": "   ", "idle_h": 3.0], "mr": ["iid": 99]],
        ["name": "w-work", "state": "working", "agent": ["state": "working", "last": "Busy", "idle_h": 5.0]],
    ]
    let pr = glancePrompt(waitPucks)
    check("glance prompt: picks longest-idle visible waiting agent, falls back to why, formats MR ref, counts more",
          pr.top == GlancePrompt(name: "w-old", mr: "!99", text: "Fallback why", idleHours: 3.0) && pr.more == 1)
    check("glance prompt: none when no agent is waiting", glancePrompt(pucks).top == nil && glancePrompt(pucks).more == 0)

    let g = Glance()
    g.update(pucks: waitPucks, usage: usage, asked: [])
    check("Glance: updates prompt and more alongside counts and meters", g.prompt?.name == "w-old" && g.promptMore == 1 && !g.meters.isEmpty)
    g.update(pucks: pucks, usage: usage, asked: [])
    let before = g.counts
    g.update(asked: ["c"])
    check("Glance: a question change recounts from the last pucks, keeping the meters and clearing stale prompt",
          g.counts.needs == before.needs + 1 && !g.meters.isEmpty && g.prompt == nil && g.promptMore == 0)

    // Chief's task ledger in Glance (#646): open count, stalled count, earliest due task, due formatting, host routing, and mergeSnapshots.
    let taskRows: [[String: Any]] = [
        ["id": "t-1111aaaa", "status": "open", "stalled": false, "text": "Cut release notes", "due_ts": now + 7200],
        ["id": "t-2222bbbb", "status": "waiting", "stalled": true, "text": "Unstick CI", "due_ts": now - 1800],
        ["id": "t-3333cccc", "status": "blocked", "stalled": false, "text": "Wait on token", "due_ts": true],
        ["id": "t-4444dddd", "status": "done", "stalled": false, "text": "Already done", "due_ts": now - 9000],
        ["id": "t-5555eeee", "status": "dropped", "stalled": false, "text": "Dropped", "due_ts": now - 9000],
    ]
    let gt = glanceTasks(taskRows)
    check("glance tasks: counts active tasks only, ignores boolean due_ts, counts stalled/blocked, picks earliest active due_ts: \(gt)",
          gt.open == 3 && gt.stalled == 2 && gt.nextDue == GlanceTaskDue(title: "Unstick CI", dueTs: now - 1800))
    check("glance tasks: nil or done-only tasks yield zero open and nil nextDue",
          glanceTasks(nil) == GlanceTasks() && glanceTasks([["id": "t-done0001", "status": "done", "text": "Done"]]) == GlanceTasks())
    check("glance due text: formats due now, upcoming, overdue, and non-finite/extreme values safely",
          glanceDueText(GlanceTaskDue(title: "A", dueTs: now + 20), now: now) == "due now"
          && glanceDueText(GlanceTaskDue(title: "B", dueTs: now + 7200), now: now) == "in 2h"
          && glanceDueText(GlanceTaskDue(title: "C", dueTs: now - 1800), now: now) == "overdue 30m"
          && glanceDueText(GlanceTaskDue(title: "D", dueTs: now + 3 * 86400), now: now) == "in 3d"
          && glanceDueText(GlanceTaskDue(title: "NaN", dueTs: .nan), now: now) == "due now"
          && glanceDueText(GlanceTaskDue(title: "Inf", dueTs: .infinity), now: now) == "due now"
          && glanceDueText(GlanceTaskDue(title: "Huge", dueTs: 1e20), now: now) == "in 36500d")
    check("isValidTaskID: accepts t-<hex> and rejects shell metacharacters or short prefixes",
          isValidTaskID("t-deadbeef") && !isValidTaskID("t-ab") && !isValidTaskID("t-dead;rm") && !isValidTaskID("../t-deadbeef"))
    check("resolveTaskHost: routes single-snapshot server tasks to primaryHost even from a local-scoped window",
          resolveTaskHost(id: "t-1111aaaa", explicit: nil, serverTasks: [["id": "t-1111aaaa"]], localTasks: nil, primaryHost: "srv", fallbackHost: "local") == "srv"
          && resolveTaskHost(id: "t-2222bbbb", explicit: nil, serverTasks: nil, localTasks: [["id": "t-2222bbbb"]], primaryHost: "srv", fallbackHost: "srv") == "local"
          && resolveTaskHost(id: "t-1111aaaa", explicit: "local", serverTasks: [["id": "t-1111aaaa"]], localTasks: nil, primaryHost: "srv", fallbackHost: "srv") == "local")
    g.update(tasks: taskRows, asked: [])
    check("Glance.update(tasks:): refreshes published open task count and nextDue",
          g.tasks.open == 3 && g.tasks.stalled == 2 && g.tasks.nextDue?.title == "Unstick CI")

    let merged = mergeSnapshots(
        ["ts": 2, "scanned": 2, "pucks": [], "trees": [], "tasks": [["id": "t-1111aaaa", "text": "Primary"]]],
        ["ts": 1, "scanned": 1, "pucks": [], "trees": [], "tasks": [["id": "t-1111aaaa", "text": "Dup"], ["id": "t-2222bbbb", "text": "Local"]]],
        primaryHost: "srv", secondaryHost: "local"
    )
    let mergedTasks = merged?["tasks"] as? [[String: Any]] ?? []
    check("mergeSnapshots: merges and deduplicates tasks with _runHost tags",
          mergedTasks.count == 2
          && mergedTasks[0]["id"] as? String == "t-1111aaaa" && mergedTasks[0]["_runHost"] as? String == "srv"
          && mergedTasks[1]["id"] as? String == "t-2222bbbb" && mergedTasks[1]["_runHost"] as? String == "local")

    // DashStreamState.delta applies updated `tasks` from delta frames instead of leaving stale initial tasks.
    var streamState = DashStreamState()
    _ = streamState.apply(["kind": "full", "seq": 1, "rev": "s:1", "ts": 100, "scanned": 100, "pucks": [], "trees": [],
                           "tasks": [["id": "t-1111aaaa", "status": "open", "text": "Initial"]]])
    let deltaAction = streamState.apply(["kind": "delta", "seq": 2, "base_seq": 1, "rev": "s:2", "ts": 105,
                                         "tasks": [["id": "t-1111aaaa", "status": "done", "text": "Initial"],
                                                   ["id": "t-2222bbbb", "status": "open", "text": "Added"]]])
    var deltaTaskCount = 0, deltaFirstStatus = ""
    if case .update(let snap, _, let snapChanged, _, _, _) = deltaAction, snapChanged,
       let ts = snap?["tasks"] as? [[String: Any]] {
        deltaTaskCount = ts.count
        deltaFirstStatus = ts.first?["status"] as? String ?? ""
    }
    check("DashStreamState.delta: carries updated tasks on delta frames (\(deltaTaskCount), \(deltaFirstStatus))",
          deltaTaskCount == 2 && deltaFirstStatus == "done")
}

/// The open glance re-inks when light/dark flips under it: drawn after a flip, it matches a glance opened fresh in that appearance,
/// plan-meter rows (name, mark, %) included. They kept the old ink once (#282's verify: near-white names on white).
func runGlanceRenderUnitTests(_ c: Core, check: (String, Bool) -> Void) {
    let keep = ud.string(forKey: "appearance"), keepApp = NSApp.appearance
    defer { c.restyle { ud.set(keep, forKey: "appearance") }; NSApp.appearance = keepApp }
    let g = Glance()
    let now = Date().timeIntervalSince1970
    g.update(usage: [["id": "claude", "name": "Claude", "state": "ok", "windows": [["label": "5h", "pct": 42], ["label": "Week", "pct": 81]]],
                     ["id": "codex", "name": "Codex", "state": "failed", "windows": [["label": "5h", "pct": 100]]]],
             tasks: [["id": "t-1111aaaa", "status": "open", "stalled": false, "text": "Ship release notes", "due_ts": now + 7200]],
             asked: [])
    func flip(_ mode: String) { c.restyle { ud.set(mode, forKey: "appearance") }; NSApp.appearance = appAppearance }  // as Settings › Appearance does
    func open() -> (NSWindow, NSHostingView<GlanceView>) {
        let h = NSHostingView(rootView: GlanceView(c: c, v: c.voice, g: g) { _ in })
        let w = NSWindow(contentRect: NSRect(origin: .zero, size: h.fittingSize), styleMask: [.borderless], backing: .buffered, defer: false)
        w.contentView = h
        return (w, h)
    }
    func draw(_ h: NSHostingView<GlanceView>) -> NSBitmapImageRep? {
        h.layoutSubtreeIfNeeded(); RunLoop.main.run(until: Date() + 0.4)
        guard let rep = h.bitmapImageRepForCachingDisplay(in: h.bounds) else { return nil }
        h.cacheDisplay(in: h.bounds, to: rep)
        return rep
    }
    /// Pixels whose colour differs by more than antialiasing noise (any channel off by > 40 of 255).
    func differ(_ a: NSBitmapImageRep?, _ b: NSBitmapImageRep?) -> Int {
        guard let a, let b, a.pixelsWide == b.pixelsWide, a.pixelsHigh == b.pixelsHigh else { return -1 }
        var n = 0
        for y in 0..<a.pixelsHigh { for x in 0..<a.pixelsWide {
            guard let p = a.colorAt(x: x, y: y)?.usingColorSpace(.deviceRGB), let q = b.colorAt(x: x, y: y)?.usingColorSpace(.deviceRGB) else { continue }
            if max(abs(p.redComponent - q.redComponent), abs(p.greenComponent - q.greenComponent), abs(p.blueComponent - q.blueComponent)) > 40.0 / 255 { n += 1 }
        } }
        return n
    }
    check("glance render: the test has plan meters to draw", g.meters.count == 2)
    for (from, to) in [("dark", "light"), ("light", "dark")] {
        flip(from)
        let (w, h) = open()
        _ = draw(h)
        flip(to)
        let flipped = draw(h)
        w.contentView = nil
        let (w2, h2) = open()
        let fresh = draw(h2)
        w2.contentView = nil
        let n = differ(flipped, fresh)
        check("glance render: open in \(from), flipped to \(to), it draws as one opened in \(to) (\(n) pixels differ)", n == 0)
    }
}

