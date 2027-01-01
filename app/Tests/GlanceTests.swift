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
    check("glance question button: with answers it opens the workspace (or the inbox focused on it if none); with none, the inbox focused on it",
          rShort.title == "Open" && rShort.action == .open("ws-1")
          && rMany.title == "Open" && rMany.action == .open("ws-1")
          && rFree.title == "Answer…" && rFree.action == .inbox(qFree.id)
          && rGen.title == "Open" && rGen.action == .inbox(qGeneral.id)
          && rFree.action != GlanceAction.inbox(qGeneral.id))
    check("glance actions: keepsGlanceOpen matches quiet, answer and retry alone",
          GlanceAction.quiet.keepsGlanceOpen && GlanceAction.answer(qShort.id, "Yes").keepsGlanceOpen
          && GlanceAction.retry.keepsGlanceOpen
          && !GlanceAction.inbox(qFree.id).keepsGlanceOpen && !GlanceAction.open("ws-1").keepsGlanceOpen)
    let attBlocked = glanceAttentionLine(counts: GlanceCounts(blocked: 1))
    let attNeeds = glanceAttentionLine(counts: GlanceCounts(needs: 2))
    let attBoth = glanceAttentionLine(counts: GlanceCounts(needs: 1, blocked: 2))
    check("glance attention line: replaces 'All clear' with grammatical blocked/needs wording when Desk is clear",
          glanceAttentionLine(counts: GlanceCounts(working: 3)) == nil
          && attBlocked?.line == "1 workspace is blocked" && attBlocked?.crashed == true
          && attNeeds?.line == "2 workspaces need you" && attNeeds?.crashed == false
          && attBoth?.line == "1 needs you · 2 blocked" && attBoth?.crashed == true)
    let waitingPrompt = GlancePrompt(name: "w", mr: nil, text: "?", idleHours: nil)
    let roundDesk = DeskStatus(state: .roundPending, line: "1 decision", detail: "", nextRound: "14:00", awayUntil: nil,
                               workingCount: 0, roundDecisions: 1, bannerWaiting: 0, budgetLeft: nil, budgetTotal: -1)
    check("glance header state: quiet only when clear with no needs/blocked/prompt; prompt or needs/blocked on clear desk routes to attention, never deskLine",
          glanceHeaderState(desk: .empty, prompt: nil, counts: GlanceCounts(working: 2)) == .quiet
          && glanceHeaderState(desk: roundDesk, prompt: nil, counts: GlanceCounts()) == .desk
          && glanceHeaderState(desk: .empty, prompt: nil, counts: GlanceCounts(blocked: 1)) == .attention(attBlocked!)
          && glanceHeaderState(desk: .empty, prompt: waitingPrompt, counts: GlanceCounts(needs: 1)) != .desk
          && glanceHeaderState(desk: .empty, prompt: waitingPrompt, counts: GlanceCounts()) != .desk
          && glanceHeaderState(desk: .empty, prompt: waitingPrompt, counts: GlanceCounts()) != .quiet)
    let qNormal = glanceQuietCopy(quiet: false, awayUntil: nil, connecting: [])
    let qQuiet = glanceQuietCopy(quiet: true, awayUntil: nil, connecting: [])
    let qAway = glanceQuietCopy(quiet: false, awayUntil: "09:00", connecting: [])
    let qConn = glanceQuietCopy(quiet: false, awayUntil: nil, connecting: ["mini"])
    let qConnQuiet = glanceQuietCopy(quiet: true, awayUntil: nil, connecting: ["mini"])
    check("glance quiet copy: never says 'Nothing needs you' while connecting and never promises alerts under Quiet/away",
          qNormal.title == "Nothing needs you" && qNormal.subtitle == "You’ll hear from me if that changes."
          && qQuiet.title == "Nothing needs you" && qQuiet.subtitle.contains("Quiet is on") && !qQuiet.subtitle.contains("You’ll hear")
          && qAway.title == "Nothing needs you" && qAway.subtitle.contains("09:00") && qAway.subtitle.contains("always-interrupt")
          && qConn.title == "Still connecting" && qConn.subtitle.contains("mini")
          && qConnQuiet.title == "Still connecting" && qConnQuiet.subtitle.contains("mini") && qConnQuiet.subtitle.contains("Quiet is on"))
    let qScrollOpts = Question(text: "Pick one", options: (1...8).map { "Option \($0)" }, ping: true, key: "ws-1")
    let qScrollText = Question(text: String(repeating: "Long context line. ", count: 30), options: ["Yes", "No"], ping: true, key: "ws-1")
    let qScrollLines = Question(text: (1...14).map { "L\($0)" }.joined(separator: "\n"), options: ["Yes", "No"], ping: true, key: "ws-1")
    let qScrollWrap = Question(text: (1...9).map { "L\($0)" }.joined(separator: "\n") + "\n" + String(repeating: "wrap ", count: 55),
                               options: ["Yes", "No"], ping: true, key: "ws-1")
    check("glance question scrolling: flat for <=4 short options, bounded scroll for >4 options, long text, or wrapped >12 visual lines",
          !glanceQuestionScrolls(qShort) && !glanceQuestionScrolls(qMany)
          && glanceQuestionScrolls(qScrollOpts) && glanceQuestionScrolls(qScrollText)
          && glanceQuestionScrolls(qScrollLines) && glanceQuestionScrolls(qScrollWrap))

    let t1 = Date(timeIntervalSince1970: 1_000_000)
    func gone(_ name: String, _ n: Int) -> LostHost { LostHost(key: name, name: name, since: t1, working: n) }
    check("glance lost: names the machines, and says what may be waiting there",
          glanceLostSays([gone("mini", 0)]) == "mini stopped answering, so I won’t hear from it. I can’t tell whether anything there needs you."
          && glanceLostSays([gone("mini", 1)]).hasSuffix("An agent was working there, and it may need you.")
          && glanceLostSays([gone("mini", 1), gone("attic", 2)]) == "mini and attic stopped answering, so I won’t hear from them. 3 agents were working there, and one of them may need you."
          && glanceNames(["a", "b", "c"]) == "a, b and c")
    check("glance lost: how long it's been gone",
          [30.0, 360, 7300, 200_000].map { glanceGone(t1, now: t1.addingTimeInterval($0)) } == ["under a minute", "6m", "2h", "2d"])
    let t2 = t1.addingTimeInterval(45)
    check("glance heard: multi-host picks the quietest machine's frame and returns nil if any host hasn't reported",
          glanceHeard(hosts: ["mini"], primaryHost: "mini", serverFrameAt: t2, localFrameAt: .distantPast) == t2
          && glanceHeard(hosts: ["mini", "local"], primaryHost: "mini", serverFrameAt: t2, localFrameAt: t1) == t1
          && glanceHeard(hosts: ["mini", "local"], primaryHost: "mini", serverFrameAt: t1, localFrameAt: t2) == t1
          && glanceHeard(hosts: ["mini", "local"], primaryHost: "mini", serverFrameAt: t2, localFrameAt: .distantPast) == nil
          && glanceHeard(hosts: ["mini"], primaryHost: "mini", serverFrameAt: .distantPast, localFrameAt: t2) == nil)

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
}

/// The open glance re-inks when light/dark flips under it: drawn after a flip, it matches a glance opened fresh in that appearance,
/// plan-meter rows (name, mark, %) included. They kept the old ink once (#282's verify: near-white names on white).
func runGlanceRenderUnitTests(_ c: Core, check: (String, Bool) -> Void) {
    let keep = ud.string(forKey: "appearance"), keepApp = NSApp.appearance
    defer { c.restyle { ud.set(keep, forKey: "appearance") }; NSApp.appearance = keepApp }
    let g = Glance()
    g.update(usage: [["id": "claude", "name": "Claude", "state": "ok", "windows": [["label": "5h", "pct": 42], ["label": "Week", "pct": 81]]],
                     ["id": "codex", "name": "Codex", "state": "failed", "windows": [["label": "5h", "pct": 100]]]],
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

    // Blocked-only AND parked-waiting-agent workspaces with .clear desk both render glance:attention (never "All clear" or "Nothing needs you")
    let savedQuestions = c.questions
    defer { c.questions = savedQuestions; g.picked = nil; g.update(pucks: [], asked: []) }
    g.picked = nil
    c.questions = []
    func renderTagCheck(_ puck: [String: Any]) -> (att: Bool, quiet: Bool) {
        g.desk = .empty
        g.update(pucks: [puck], asked: [])
        let host = NSHostingView(rootView: GlanceView(c: c, v: c.voice, g: g) { _ in })
        let win = NSWindow(contentRect: NSRect(origin: .zero, size: host.fittingSize), styleMask: [.borderless], backing: .buffered, defer: false)
        win.contentView = host
        host.layoutSubtreeIfNeeded(); RunLoop.main.run(until: Date() + 0.1)
        let att = UITestServer.firstView(in: win, where: { $0.identifier?.rawValue == "glance:attention" }) != nil
        let quiet = UITestServer.firstView(in: win, where: { $0.identifier?.rawValue == "glance:quiet" }) != nil
        win.contentView = nil
        return (att, quiet)
    }
    let blockedTags = renderTagCheck(["name": "ws-boom", "state": "crashed"])
    let parkedWaitTags = renderTagCheck(["name": "ws-wait", "state": "needs", "owner": "parked",
                                         "agent": ["state": "waiting", "last": "Approve migration?"]])
    check("glance render: blocked and parked-waiting workspaces with clear desk render glance:attention instead of quiet/All clear",
          blockedTags.att && !blockedTags.quiet && parkedWaitTags.att && !parkedWaitTags.quiet)

    // Large option set + long question stays bounded so answers and bottom controls remain reachable on small displays
    g.update(pucks: [], asked: [])
    let bigQ = Question(text: String(repeating: "Should we migrate this service right now?\n", count: 16),
                        options: (1...20).map { "Choice \($0)" }, ping: true, key: "ws-big")
    c.questions = [bigQ]
    g.picked = bigQ.id
    let bigHost = NSHostingView(rootView: GlanceView(c: c, v: c.voice, g: g) { _ in })
    let bigHeight = bigHost.fittingSize.height
    check("glance render: 20-option long question stays bounded in height (\(Int(bigHeight))pt)", bigHeight >= 300 && bigHeight <= 680)

    // Glance askedAbout expansion (>4 asks, >6 scroll viewport) stays bounded, and MenuBarCoordinator handles untell dedupe/scoping/pruning
    c.questions = []; g.picked = nil
    let eightAsks = (1...8).compactMap { i in
        AskedTell(["id": "t\(i)", "text": "Tell me when ws-\(i) merges", "note": "Note \(i)", "path": "/w/ws-\(i)"], host: "host-a")
    }
    g.asked = eightAsks
    g.showAllAsked = false
    let collapsedAskedH = NSHostingView(rootView: GlanceView(c: c, v: c.voice, g: g) { _ in }).fittingSize.height
    g.showAllAsked = true
    let expandedAskedH = NSHostingView(rootView: GlanceView(c: c, v: c.voice, g: g) { _ in }).fittingSize.height
    check("glance render: 8 asks expand past 4 rows and stay bounded in scroll viewport (\(Int(collapsedAskedH)) -> \(Int(expandedAskedH))pt)",
          expandedAskedH > collapsedAskedH && expandedAskedH <= 680)
    g.asked = []; g.showAllAsked = false

    final class UntellDeferredExecutor: RemoteExecutor {
        var calls = [(remote: String, host: String, stdin: String, finish: (RPCResult) -> Void)]()
        @discardableResult
        func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
            calls.append((remote, h, stdin, onFinish)); return Process()
        }
        @discardableResult
        func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                    onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                    onFinish: @escaping (RPCResult) -> Void) -> Process { Process() }
    }
    let savedExec = defaultExecutor
    defer { defaultExecutor = savedExec }
    let deferred = UntellDeferredExecutor()
    defaultExecutor = deferred
    let testApp = App()
    let mbc = testApp.menuBar
    let rawAsks: [[String: Any]] = [
        ["id": "same1", "text": "Tell me when a merges", "note": "nA", "path": "", "_runHost": "host-a"],
        ["id": "same1", "text": "Tell me when a merges", "note": "nB", "path": "/w/a", "_runHost": "host-b"],
        ["id": "t2", "text": "Tell me when b merges", "note": "", "path": "/w/b", "_runHost": "host-a"],
        ["id": "t3", "text": "Tell me when c merges", "note": "", "path": "/w/c", "_runHost": "host-a"],
        ["id": "t4", "text": "Tell me when d merges", "note": "", "path": "/w/d", "_runHost": "host-a"],
    ]
    testApp.dashStream.dashSnapObj = ["asked": rawAsks]
    mbc.syncGlance(refreshPucks: false)
    mbc.glance.showAllAsked = true
    let askA = mbc.glance.asked[0], askB = mbc.glance.asked[1]
    // Duplicate in-flight Cancel on host-a is deduped, and uses /cancel even for a pathless ask
    mbc.glanceDid(.untell(askA))
    mbc.glanceDid(.untell(askA))
    let dedupedCall = deferred.calls.count == 1
        && deferred.calls[0].host == "host-a"
        && deferred.calls[0].remote.contains("dash.py tree tell /cancel")
    // Cancel failure on host-b records error under host-b's key without bleeding onto host-a's same-ID ask
    mbc.glanceDid(.untell(askB))
    deferred.calls[1].finish(RPCResult(stdout: #"{"ok": false, "error": "already gone"}"#, exitCode: 1))
    let hostScopedErr = mbc.glance.uncancelled[askB.key] == "already gone" && mbc.glance.uncancelled[askA.key] == nil
    // Completing host-a cancel hides only host-a's ask (keeps host-b's same-ID ask) and auto-collapses showAllAsked at <=4
    deferred.calls[0].finish(RPCResult(stdout: #"{"ok": true, "cancelled": true}"#, exitCode: 0))
    let keptHostBAndCollapsed = mbc.glance.asked.count == 4
        && mbc.glance.asked.contains(askB) && !mbc.glance.asked.contains(askA)
        && !mbc.glance.showAllAsked
    // Snapshot dropping both asks prunes untold and uncancelled; reappearing askA is then visible again
    testApp.dashStream.dashSnapObj = ["asked": Array(rawAsks.dropFirst(2))]
    mbc.syncGlance(refreshPucks: false)
    let errPruned = mbc.glance.uncancelled.isEmpty
    testApp.dashStream.dashSnapObj = ["asked": [rawAsks[0]]]
    mbc.syncGlance(refreshPucks: false)
    let untoldPruned = mbc.glance.asked == [askA]
    check("glance untell: /cancel dedupes in-flight, isolates hosts, auto-collapses at <=4, and prunes untold/uncancelled",
          dedupedCall && hostScopedErr && keptHostBAndCollapsed && errPruned && untoldPruned)

    let reuseAsks = [
        AskedTell(["id": "r7", "text": "Tell me when CI finishes on reuse", "path": "/w/reuse", "mr": "acme/widgets#7", "mr_host": "github.com"], host: "h")!,
        AskedTell(["id": "r8", "text": "Tell me when CI finishes on reuse", "path": "/w/reuse", "mr": "acme/widgets#8", "mr_host": "github.com"], host: "h")!,
        AskedTell(["id": "u1", "text": "Tell me when other merges", "path": "/w/other", "mr": "acme/widgets#9", "mr_host": "github.com"], host: "h")!,
        AskedTell(["id": "h1", "text": "Tell me when mirror merges", "path": "/w/m1", "mr": "acme/widgets#7", "mr_host": "github.com"], host: "h")!,
        AskedTell(["id": "h2", "text": "Tell me when mirror merges", "path": "/w/m2", "mr": "acme/widgets#7", "mr_host": "git.corp.test"], host: "h")!,
    ]
    let reuseLabels = AskedTell.displayLabels(for: reuseAsks)
    check("glance asked: disambiguates duplicate same-workspace PR asks and forge hosts while keeping unique rows clean",
          reuseLabels[reuseAsks[0].key] == "CI finishes on reuse (#7)"
          && reuseLabels[reuseAsks[1].key] == "CI finishes on reuse (#8)"
          && reuseLabels[reuseAsks[2].key] == "other merges"
          && reuseLabels[reuseAsks[3].key] == "mirror merges (acme/widgets#7 · github.com)"
          && reuseLabels[reuseAsks[4].key] == "mirror merges (acme/widgets#7 · git.corp.test)")
}

