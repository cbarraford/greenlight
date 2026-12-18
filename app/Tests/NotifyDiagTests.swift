import AppKit
import Carbon
import Foundation
import Security
import SwiftUI
import WebKit

// MARK: core, config, inbox, and keychain unit tests

/// Offline notification & ping_open diagnostic trail tests (`notify` + `ping_open`, privacy, Quiet, replacement, first open).
func runNotifyDiagUnitTests(check: (String, Bool) -> Void) {
    func readDiagEvents() -> [[String: Any]] {
        Diag.q.sync {}
        guard let raw = try? String(contentsOf: Diag.url, encoding: .utf8) else { return [] }
        return raw.split(separator: "\n").compactMap { line in
            (try? JSONSerialization.jsonObject(with: Data(line.utf8))) as? [String: Any]
        }
    }
    let mainC = Core(session: 0)
    defer {
        ud.removeObject(forKey: "quiet")
        mainC.questions = []
    }
    mainC.questions = []
    mainC.resetBannerBudget()
    ud.set(false, forKey: "quiet")

    // Token normalization: safe tokens preserved, @-keys stripped to kind, workspace names, free text and 25+ char IDs become "other"
    check("notify diag: normalizePingKind keeps safe tokens and rejects free text, long IDs, and workspace names",
          Core.normalizePingKind("Agent-Stuck") == "agent-stuck"
          && Core.normalizePingKind("Fix login for ACME users") == "other"
          && Core.normalizePingKind(String(repeating: "a", count: 25)) == "other"
          && Core.normalizePingKind(nil, key: "@no-repo:acme/secret") == "no-repo"
          && Core.normalizePingKind(nil, key: "@held-merges") == "held-merges"
          && Core.normalizePingKind(nil, key: "my-secret-workspace") == "other"
          && Core.normalizePingKind(nil, key: nil) == "other")

    // Quiet banner logs shown: false, why: quiet, with no text or workspace name
    let base = readDiagEvents().count
    ud.set(true, forKey: "quiet")
    mainC.ping(#"{"ts": 1796000000, "text": "secret-ws: approve merge?\nOptions: yes | no", "key": "secret-ws", "ping_kind": "agent-stuck"}"#)
    let quietEvs = Array(readDiagEvents().dropFirst(base)).filter { $0["kind"] as? String == "notify" }
    let quietJSON = (try? JSONSerialization.data(withJSONObject: quietEvs)).flatMap { String(data: $0, encoding: .utf8) } ?? ""
    check("notify diag: Quiet banner logs shown=false, why=quiet, ping_kind=agent-stuck, reply=true with no text/ws leak",
          quietEvs.count == 1
          && quietEvs[0]["ping_kind"] as? String == "agent-stuck"
          && quietEvs[0]["shown"] as? Bool == false
          && quietEvs[0]["why"] as? String == "quiet"
          && quietEvs[0]["reply"] as? Bool == true
          && !quietJSON.contains("secret-ws") && !quietJSON.contains("approve merge"))

    // Quiet off: first shown banner logs why=shown (Quiet one never posted), duplicate logs shown=false/why=replaced,
    // updated ping on active banner logs shown=true/why=replaced
    ud.set(false, forKey: "quiet")
    let afterQuiet = readDiagEvents().count
    mainC.ping(#"{"ts": 1796000010, "text": "secret-ws: approve merge now?\nOptions: yes | no", "key": "secret-ws", "ping_kind": "agent-stuck"}"#)
    mainC.ping(#"{"ts": 1796000015, "text": "secret-ws: approve merge now?\nOptions: yes | no", "key": "secret-ws", "ping_kind": "agent-stuck"}"#)
    mainC.ping(#"{"ts": 1796000020, "text": "secret-ws: updated prompt?\nOptions: go | stop", "key": "secret-ws", "ping_kind": "agent-stuck"}"#)
    let flow = Array(readDiagEvents().dropFirst(afterQuiet)).filter { $0["kind"] as? String == "notify" }
    check("notify diag: shown -> duplicate suppressed (replaced) -> active banner replaced",
          flow.count == 3
          && flow[0]["shown"] as? Bool == true && flow[0]["why"] as? String == "shown"
          && flow[1]["shown"] as? Bool == false && flow[1]["why"] as? String == "replaced"
          && flow[2]["shown"] as? Bool == true && flow[2]["why"] as? String == "replaced")

    // Explicit suppression reasons (policy_desk, policy_board, away, budget)
    let afterFlow = readDiagEvents().count
    for why in ["policy_desk", "policy_board", "away", "budget"] {
        mainC.notify(title: "t", body: "secret body", subtitle: nil, reply: true, id: "sup:\(why)", pingKind: "review-verdict", suppressWhy: why)
    }
    let supEvs = Array(readDiagEvents().dropFirst(afterFlow)).filter { $0["kind"] as? String == "notify" }
    check("notify diag: suppressWhy logs policy_desk, policy_board, away, budget with shown=false",
          supEvs.map { $0["why"] as? String ?? "" } == ["policy_desk", "policy_board", "away", "budget"]
          && supEvs.allSatisfy { $0["shown"] as? Bool == false && $0["ping_kind"] as? String == "review-verdict" })

    // Delivery policy (#636) through a real outbox ping: desk/board log policy_desk/policy_board; the diag kind comes
    // from the outbox's sanitized "ping_kind", never its raw "kind" (a custom step name stays out of the trail)
    let afterSup = readDiagEvents().count
    mainC.ping(#"{"ts": 1796000030, "text": "desk-ws: verdict?\nOptions: ok | hold", "key": "desk-ws", "kind": "deploy_secret_corp", "ping_kind": "custom", "delivery": "desk"}"#)
    mainC.ping(#"{"ts": 1796000031, "text": "board-ws: note?\nOptions: ok | hold", "key": "board-ws", "kind": "review-verdict", "ping_kind": "review-verdict", "delivery": "board"}"#)
    mainC.ping(#"{"ts": 1796000031, "text": "board-ws: note?\nOptions: ok | hold", "key": "board-ws", "kind": "review-verdict", "ping_kind": "review-verdict", "delivery": "board"}"#)  // a repeat: still policy_board, not replaced
    mainC.ping(#"{"ts": 1796000032, "text": "raw-ws: legacy?\nOptions: ok | hold", "key": "raw-ws", "kind": "deploy_secret_corp"}"#)
    let polEvs = Array(readDiagEvents().dropFirst(afterSup)).filter { $0["kind"] as? String == "notify" }
    let polJSON = (try? JSONSerialization.data(withJSONObject: polEvs)).flatMap { String(data: $0, encoding: .utf8) } ?? ""
    check("notify diag: desk/board delivery log policy_desk/policy_board; ping_kind from the outbox's sanitized field only",
          polEvs.map { $0["why"] as? String ?? "" } == ["policy_desk", "policy_board", "policy_board", "shown"]
          && polEvs.map { $0["shown"] as? Bool ?? true } == [false, false, false, true]
          && polEvs.map { $0["ping_kind"] as? String ?? "" } == ["custom", "review-verdict", "review-verdict", "other"]
          && !polJSON.contains("deploy_secret_corp"))

    // ping_open: banner, glance, queue, first-open deduplication, and non-Question terminal banner
    let t0 = Date(timeIntervalSince1970: 1796000000)
    var qBanner = Question(text: "ws-1: check?", options: ["ok"], ping: true, ts: t0, key: "ws-1", kind: "agent-stuck")
    var qGlance = Question(text: "ws-2: ship?", options: ["ship"], ping: true, ts: t0, key: "ws-2", kind: "watch")
    var qQueue = Question(text: "ws-3: merge?", options: ["merge"], ping: true, ts: t0, key: "ws-3", kind: "merge-held")
    qBanner.host = host; qGlance.host = host; qQueue.host = host
    mainC.questions = [qBanner, qGlance, qQueue]
    let beforeOpen = readDiagEvents().count
    mainC.recordPingOpen(info: ["questionID": qBanner.id.uuidString, "bannerID": "ws-1", "pingKind": "agent-stuck", "pingTs": t0.timeIntervalSince1970],
                         via: "banner", now: t0.addingTimeInterval(45.2))
    mainC.recordPingOpen(qBanner, via: "queue", now: t0.addingTimeInterval(300))  // second open: ignored
    mainC.recordPingOpen(qGlance, via: "glance", now: t0.addingTimeInterval(12.5))
    mainC.recordPingOpen(id: qQueue.id, via: "queue", now: t0.addingTimeInterval(90.0))
    let termInfo: [AnyHashable: Any] = ["bannerID": "term-1", "openID": "open-term-1", "pingKind": "agent-finished", "pingTs": t0.timeIntervalSince1970]
    mainC.recordPingOpen(info: termInfo, via: "banner", now: t0.addingTimeInterval(18.0))
    mainC.recordPingOpen(info: termInfo, via: "banner", now: t0.addingTimeInterval(99.0))  // duplicate click: ignored
    let opens = Array(readDiagEvents().dropFirst(beforeOpen)).filter { $0["kind"] as? String == "ping_open" }
    check("notify diag: ping_open records first open across banner/glance/queue and terminal banners without duplicates",
          opens.count == 4
          && opens[0]["via"] as? String == "banner" && opens[0]["ping_kind"] as? String == "agent-stuck" && opens[0]["age_s"] as? Double == 45.2
          && opens[1]["via"] as? String == "glance" && opens[1]["ping_kind"] as? String == "watch" && opens[1]["age_s"] as? Double == 12.5
          && opens[2]["via"] as? String == "queue" && opens[2]["ping_kind"] as? String == "merge-held" && opens[2]["age_s"] as? Double == 90.0
          && opens[3]["via"] as? String == "banner" && opens[3]["ping_kind"] as? String == "agent-finished" && opens[3]["age_s"] as? Double == 18.0)

    // Inbox open & pick didSet records via="inbox", stale question deduplicates, and invalid via is ignored
    let qInbox1 = Question(text: "ws-i1: one?", options: ["ok"], ping: true, ts: t0, key: "ws-i1", kind: "agent-stuck")
    let qInbox2 = Question(text: "ws-i2: two?", options: ["ok"], ping: true, ts: t0, key: "ws-i2", kind: "watch")
    let qStale = Question(text: "ws-stale: gone?", options: ["ok"], ping: true, ts: t0, key: "ws-stale", kind: "merge-held")
    mainC.questions = [qInbox1, qInbox2]
    mainC.inboxOpen = false; mainC.inboxPick = nil
    let beforeInbox = readDiagEvents().count
    mainC.inboxOpen = true  // records qInbox1 via="inbox"
    mainC.inboxPick = qInbox2.id  // records qInbox2 via="inbox"
    mainC.inboxPick = qInbox1.id  // already opened: no duplicate
    mainC.recordPingOpen(qStale, via: "glance", now: t0.addingTimeInterval(5.0))
    mainC.recordPingOpen(qStale, via: "glance", now: t0.addingTimeInterval(20.0))  // stale q deduplicated
    mainC.recordPingOpen(info: ["openID": "bad-via", "pingKind": "watch", "pingTs": t0.timeIntervalSince1970], via: "not a token")
    mainC.inboxOpen = false; mainC.inboxPick = nil
    let inboxOpens = Array(readDiagEvents().dropFirst(beforeInbox)).filter { $0["kind"] as? String == "ping_open" }
    check("notify diag: inboxOpen/inboxPick didSet records once, stale q deduplicates, invalid via ignored",
          inboxOpens.count == 3
          && inboxOpens[0]["via"] as? String == "inbox" && inboxOpens[0]["ping_kind"] as? String == "agent-stuck"
          && inboxOpens[1]["via"] as? String == "inbox" && inboxOpens[1]["ping_kind"] as? String == "watch"
          && inboxOpens[2]["via"] as? String == "glance" && inboxOpens[2]["ping_kind"] as? String == "merge-held")

    // Backward compatibility: decoding legacy Question JSON without kind or openedAt succeeds
    let legacyJSON = #"{"id":"11111111-2222-3333-4444-555555555555","text":"old?","options":[],"ping":true,"ts":0}"#
    let decoded = try? JSONDecoder().decode(Question.self, from: Data(legacyJSON.utf8))
    check("notify diag: legacy Question JSON decodes with nil kind and openedAt",
          decoded?.text == "old?" && decoded?.kind == nil && decoded?.openedAt == nil)
}

/// Issue #664: Scope notifications (banners, inbox, menu bar count, Decision Queue, rounds, away hours, chat replies)
/// to each window's project selector, with two windows selecting different projects and project-less pings showing everywhere.
func runProjectNotificationTests(check: (String, Bool) -> Void) {
    let authScope = ProjectScope(paths: ["/wt/auth/fix-login"], repos: ["auth"], dirs: ["/wt/auth"])
    let metricsScope = ProjectScope(paths: ["/wt/metrics/add-metrics"], repos: ["metrics"], dirs: ["/wt/metrics"])
    let pucks: [[String: Any]] = [
        ["name": "fix-login", "path": "/wt/auth/fix-login", "repo": "auth", "state": "needs", "owner": "me", "hidden": false,
         "agent": ["state": "waiting"]],
        ["name": "add-metrics", "path": "/wt/metrics/add-metrics", "repo": "metrics", "state": "raised", "owner": "me", "hidden": false,
         "agent": ["state": "idle"]],
        ["name": "fix-billing", "path": "/wt/billing/fix-billing", "repo": "billing", "state": "needs", "owner": "me", "hidden": false,
         "agent": ["state": "waiting"]],
        ["name": "twin-ws", "path": "/wt/auth/twin-ws", "repo": "auth", "_runHost": "devbox", "state": "working", "owner": "agent", "hidden": false],
        ["name": "twin-ws", "path": "/wt/metrics/twin-ws", "repo": "metrics", "_runHost": "local", "state": "working", "owner": "agent", "hidden": false],
    ]
    let trees: [[String: Any]] = [
        ["name": "tree-only", "path": "/wt/metrics/tree-only", "project": "metrics", "_runHost": "devbox"],
    ]

    // 1. Pure scope matching: project-bound, multi-ws, tree fallback, host-twin disambiguation, project-less, and All projects
    check("project scope: Auth matches fix-login, rejects add-metrics and fix-billing",
          scopeMatchesPing(ws: ["fix-login"], in: authScope, pucks: pucks, trees: trees)
          && !scopeMatchesPing(ws: ["add-metrics"], in: authScope, pucks: pucks, trees: trees)
          && !scopeMatchesPing(ws: ["fix-billing"], in: authScope, pucks: pucks, trees: trees))
    check("project scope: All projects matches every workspace (behaviour unchanged)",
          scopeMatchesPing(ws: ["fix-login"], in: .all, pucks: pucks, trees: trees)
          && scopeMatchesPing(ws: ["fix-billing"], in: .all, pucks: pucks, trees: trees))
    check("project scope: pings belonging to no project (nil, empty, or unknown ws) show everywhere",
          scopeMatchesPing(ws: nil, in: authScope, pucks: pucks, trees: trees)
          && scopeMatchesPing(ws: [], in: authScope, pucks: pucks, trees: trees)
          && scopeMatchesPing(ws: ["deleted-ws"], in: authScope, pucks: pucks, trees: trees))
    check("project scope: multi-workspace group ping matches any window covering one of its workspaces",
          scopeMatchesPing(ws: ["fix-login", "add-metrics"], in: authScope, pucks: pucks, trees: trees)
          && scopeMatchesPing(ws: ["fix-login", "add-metrics"], in: metricsScope, pucks: pucks, trees: trees)
          && !scopeMatchesPing(ws: ["add-metrics", "fix-billing"], in: authScope, pucks: pucks, trees: trees))
    check("project scope: falls back to trees when a workspace isn't in pucks yet",
          scopeMatchesPing(ws: ["tree-only"], in: metricsScope, pucks: pucks, trees: trees)
          && !scopeMatchesPing(ws: ["tree-only"], in: authScope, pucks: pucks, trees: trees))
    check("project scope: POSIX path matches by path or project dir (terminal alerts)",
          scopeMatchesPing(ws: ["/wt/auth/brand-new"], in: authScope, pucks: pucks, trees: trees)
          && !scopeMatchesPing(ws: ["/wt/billing/brand-new"], in: authScope, pucks: pucks, trees: trees))
    check("project scope: host twins resolve to the asking host's project only",
          scopeMatchesPing(ws: ["twin-ws"], pingHost: "devbox", in: authScope, pucks: pucks, trees: trees, defaultHost: "devbox")
          && !scopeMatchesPing(ws: ["twin-ws"], pingHost: "devbox", in: metricsScope, pucks: pucks, trees: trees, defaultHost: "devbox")
          && scopeMatchesPing(ws: ["twin-ws"], pingHost: "local", in: metricsScope, pucks: pucks, trees: trees, defaultHost: "devbox")
          && !scopeMatchesPing(ws: ["twin-ws"], pingHost: "local", in: authScope, pucks: pucks, trees: trees, defaultHost: "devbox"))

    // 2. Banner click target selection across two windows with different project selections
    let twoWins = [OpenWindowScope(target: .mainCenter, scope: authScope), OpenWindowScope(target: .l1(2), scope: metricsScope)]
    check("banner target: two windows (main=Auth, L1#2=Metrics) route Auth -> main, Metrics -> L1#2, Billing -> nil, project-less -> key/main",
          selectBannerTarget(ws: ["fix-login"], openWindows: twoWins, keyTarget: .l1(2), pucks: pucks) == .mainCenter
          && selectBannerTarget(ws: ["add-metrics"], openWindows: twoWins, keyTarget: .mainCenter, pucks: pucks) == .l1(2)
          && selectBannerTarget(ws: ["fix-billing"], openWindows: twoWins, keyTarget: .mainCenter, pucks: pucks) == nil
          && selectBannerTarget(ws: nil, openWindows: twoWins, keyTarget: .l1(2), pucks: pucks) == .l1(2)
          && selectBannerTarget(ws: nil, openWindows: twoWins, keyTarget: nil, pucks: pucks) == .mainCenter)
    let allAndSpecific = [OpenWindowScope(target: .mainCenter, scope: .all), OpenWindowScope(target: .l1(3), scope: metricsScope)]
    check("banner target: with main=All and L1#3=Metrics, Metrics ping prefers the dedicated L1#3 window; Auth opens main",
          selectBannerTarget(ws: ["add-metrics"], openWindows: allAndSpecific, keyTarget: .mainCenter, pucks: pucks) == .l1(3)
          && selectBannerTarget(ws: ["fix-login"], openWindows: allAndSpecific, keyTarget: .l1(3), pucks: pucks) == .mainCenter)

    // 3. Core.ping + Core.notify with two windows (main=Auth, L1=Metrics): banners, inbox, unread, missed, budget, away hours
    let prevBudget = ud.object(forKey: "bannerBudget")
    let prevAway = ud.object(forKey: AwayHours.enabledKey)
    let prevQuiet = ud.object(forKey: "quiet")
    let prevGrace = Core.outboxGrace
    Core.outboxGrace = 0
    defer {
        if let prevBudget { ud.set(prevBudget, forKey: "bannerBudget") } else { ud.removeObject(forKey: "bannerBudget") }
        if let prevAway { ud.set(prevAway, forKey: AwayHours.enabledKey) } else { ud.removeObject(forKey: AwayHours.enabledKey) }
        if let prevQuiet { ud.set(prevQuiet, forKey: "quiet") } else { ud.removeObject(forKey: "quiet") }
        Core.outboxGrace = prevGrace
    }
    ud.set(false, forKey: "quiet")
    let c = Core(session: -9064)
    let l1 = Core(session: -9065)
    defer {
        for f in [c.transcriptFile, c.questionsURL, l1.transcriptFile, l1.questionsURL] { try? FileManager.default.removeItem(at: f) }
    }
    var cal = Calendar(identifier: .gregorian); cal.timeZone = TimeZone(secondsFromGMT: 0)!
    let at: (Int, Int) -> Date = { h, m in cal.date(from: DateComponents(year: 2026, month: 6, day: 15, hour: h, minute: m))! }
    var clock = at(10, 0)
    c.awayCalendar = cal; c.awayClock = { clock }; c.awayHoursEnabled = false
    c.bannerBudget = 3; c.resetBannerBudget()
    c.pucks = pucks; l1.pucks = pucks
    c.treesProvider = { trees }; l1.treesProvider = { trees }
    c.ownScope = { authScope }; l1.ownScope = { metricsScope }
    var openScopes = [authScope, metricsScope]
    c.visibleScopes = { openScopes }; l1.visibleScopes = { openScopes }
    c.popoverShown = { false }

    func diagWhys(since n: Int) -> [String] {
        Diag.q.sync {}
        guard let txt = try? String(contentsOf: Diag.url, encoding: .utf8) else { return [] }
        return txt.split(separator: "\n").dropFirst(n).compactMap { line in
            guard let d = line.data(using: .utf8), let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
                  o["kind"] as? String == "notify" else { return nil }
            return o["why"] as? String
        }
    }
    func diagCount() -> Int {
        Diag.q.sync {}
        return ((try? String(contentsOf: Diag.url, encoding: .utf8)) ?? "").split(separator: "\n").count
    }

    c.ping("#start 0")
    var m = diagCount(); c.lastBanner = nil
    c.ping(#"{"text": "fix-login: ship it?\nOptions: Yes | No", "key": "fix-login", "ws": ["fix-login"], "ping_kind": "agent-stuck"}"#)
    check("two windows: Auth ping banners, increments unread & main missed, and spends 1 budget",
          c.lastBanner?["text"] as? String == "fix-login: ship it?" && (c.lastBanner?["ws"] as? [String]) == ["fix-login"]
          && c.unread == 1 && c.missed == 1 && c.bannerBudgetUsed(on: Date(), calendar: .current) == 1 && diagWhys(since: m) == ["shown"])

    m = diagCount(); c.lastBanner = nil
    c.ping(#"{"text": "add-metrics: deploy?\nOptions: Yes | No", "key": "add-metrics", "ws": ["add-metrics"], "ping_kind": "agent-stuck"}"#)
    check("two windows: Metrics ping banners (L1 includes it), increments app unread but NOT main missed",
          c.lastBanner?["text"] as? String == "add-metrics: deploy?" && (c.lastBanner?["ws"] as? [String]) == ["add-metrics"]
          && c.unread == 2 && c.missed == 1 && diagWhys(since: m) == ["shown"])

    m = diagCount(); c.lastBanner = nil
    c.ping(#"{"text": "fix-billing: refund?\nOptions: Yes | No", "key": "fix-billing", "ws": ["fix-billing"], "ping_kind": "agent-stuck"}"#)
    check("two windows: Billing ping (no open window) posts NO banner, logs why=project, spends NO budget, does NOT bump unread/missed, and stays in inbox",
          c.lastBanner == nil && diagWhys(since: m) == ["project"] && c.unread == 2 && c.missed == 1
          && c.bannerBudgetUsed(on: Date(), calendar: .current) == 2 && c.waiting.contains { $0.key == "fix-billing" })

    m = diagCount(); c.lastBanner = nil
    c.ping(#"{"text": "GitHub is down\nOptions: Wait | Retry", "key": "@outage:gh", "ping_kind": "forge-outage"}"#)
    check("two windows: project-less ping banners everywhere and increments both unread and missed",
          c.lastBanner?["text"] as? String == "GitHub is down" && c.unread == 3 && c.missed == 2 && diagWhys(since: m) == ["shown"])

    // 4. Scoped inbox, app-scoped menu bar / Glance counts, clearInbox safety, and per-window decisions
    check("two windows: main scopedWaiting has Auth + project-less (2); appScopedWaiting has Auth + Metrics + project-less (3); total waiting has all 4",
          c.scopedWaiting.count == 2 && c.otherProjectWaitingCount == 2 && c.appScopedWaiting.count == 3 && c.waiting.count == 4)
    let mainPings = ((c.decisions(pingsFrom: nil, scope: authScope)["pings"] as? [[String: Any]]) ?? []).compactMap { $0["text"] as? String }
    let l1Pings = ((l1.decisions(pingsFrom: c, scope: metricsScope)["pings"] as? [[String: Any]]) ?? []).compactMap { $0["text"] as? String }
    check("two windows: main Decision Queue has Auth + project-less; L1 Decision Queue has Metrics + project-less",
          Set(mainPings) == Set(["fix-login: ship it?", "GitHub is down"])
          && Set(l1Pings) == Set(["add-metrics: deploy?", "GitHub is down"]))
    // L1's own Chief approval appears in L1's decisions, NOT main's
    let l1AppMsg = Msg(.greenlight, "run metrics deploy"); l1AppMsg.approvals = [Approval(id: "m1", tool: "Bash", what: "deploy-metrics")]; l1AppMsg.approvalsAt = Date()
    l1.msgs.append(l1AppMsg)
    check("two windows: L1 Chief approvals stay in L1's Decision Queue and do not leak to main",
          ((l1.decisions(pingsFrom: c, scope: metricsScope)["approvals"] as? [[String: Any]])?.count == 1)
          && ((c.decisions(pingsFrom: nil, scope: authScope)["approvals"] as? [[String: Any]])?.isEmpty == true))

    // clearInbox with inboxShowAll=false only clears visible (scoped) questions, never silently wiping hidden other-project questions
    c.inboxShowAll = false
    c.clearInbox()
    check("inbox Clear all: dismisses only visible (Auth + project-less) questions, preserving hidden Metrics + Billing questions",
          c.scopedWaiting.isEmpty && Set(c.waiting.compactMap(\.key)) == Set(["add-metrics", "fix-billing"]))

    // 5. Away hours + project scope interaction (preserves daily budget & exemptions)
    c.questions = []; c.bannerBudget = 0; c.resetBannerBudget(); c.awayHoursEnabled = true
    clock = at(4, 0); m = diagCount(); c.lastBanner = nil
    c.ping(#"{"text": "fix-billing: 4am?\nOptions: ok | no", "key": "fix-billing-4am", "ws": ["fix-billing"], "ping_kind": "agent-stuck"}"#)
    check("away + project scope: out-of-scope 04:00 ping logs why=project immediately and is NOT held for morning",
          c.lastBanner == nil && diagWhys(since: m) == ["project"] && c.waiting.first { $0.key == "fix-billing-4am" }?.awayHeldAt == nil)

    // Hold a Metrics ping at 04:00 while Metrics window is open; close Metrics window before 08:00; morning flush logs why=project (not budget or shown)
    c.ping(#"{"text": "add-metrics: 4am?\nOptions: ok | no", "key": "add-metrics-4am", "ws": ["add-metrics"], "ping_kind": "agent-stuck"}"#)
    check("away + project scope: in-scope 04:00 Metrics ping IS held for morning",
          c.waiting.first { $0.key == "add-metrics-4am" }?.awayHeldAt == at(4, 0))
    openScopes = [authScope]  // user closed the Metrics window before morning
    clock = at(8, 30); m = diagCount(); c.lastBanner = nil
    check("away + project scope: morning flush suppresses held Metrics ping with why=project after its window closed",
          c.flushAwayHeld() == 0 && c.lastBanner == nil && diagWhys(since: m) == ["project"]
          && c.waiting.contains { $0.key == "add-metrics-4am" && $0.awayHeldAt == nil })

    // 6. Desk round count, selectRoundTarget, checkRound emptySlot, and Glance pucks scoped to open windows' union
    openScopes = [authScope]
    let authGlancePucks = appScopedPucks(pucks, scopes: openScopes, trees: trees, defaultHost: "devbox")
    check("glance + round scope: with only Auth open, appScopedPucks and roundDecisionCount exclude Metrics & Billing",
          authGlancePucks.compactMap { $0["name"] as? String }.sorted() == ["fix-login", "twin-ws"]
          && c.roundDecisionCount() == 1)  // only fix-login's waiting agent; fix-billing & add-metrics excluded
    let billingScope = ProjectScope(paths: ["/wt/billing/fix-billing"], repos: ["billing"], dirs: ["/wt/billing"])
    let roundWins = [OpenWindowScope(target: .mainCenter, scope: authScope),
                     OpenWindowScope(target: .l1(2), scope: billingScope),
                     OpenWindowScope(target: .l1(3), scope: metricsScope)]
    // Direct single-window roundDecisionCount(pingsFrom:scope:) covering board pucks, outbox pings, L1 own chat question & L1 approval
    c.questions = []; c.msgs = []; l1.questions = []; l1.msgs = []
    var metOutbox = Question(text: "add-metrics: ship?", options: ["Ship"], ping: true, ts: at(9, 0), key: "met-round", ws: ["add-metrics"])
    metOutbox.host = host; c.questions = [metOutbox]
    var l1Chat = Question(text: "L1 Chief asks?", options: ["Ok"], ping: false, ts: at(9, 1))
    l1Chat.host = host; l1.questions = [l1Chat]
    let l1Approval = Msg(.greenlight, "Run tool?")
    l1Approval.approvals = [Approval(id: "r1", tool: "Bash", what: "ls")]; l1Approval.approvalsAt = at(9, 1)
    l1.msgs = [l1Approval]
    check("single-window roundDecisionCount: Main counts Auth board puck; L1 counts Metrics outbox + own chat + approval (excludes Auth)",
          c.roundDecisionCount(pingsFrom: nil, scope: authScope, now: at(9, 2)) == 1
          && l1.roundDecisionCount(pingsFrom: c, scope: metricsScope, now: at(9, 2)) == 3
          && c.roundDecisionCount(pingsFrom: nil, scope: billingScope, now: at(9, 2)) == 1)  // fix-billing waiting agent puck
    check("round target: wired to roundDecisionCount picks window with decisions, never an empty L1",
          selectRoundTarget(openWindows: roundWins, keyTarget: .l1(2)) { w in
              switch w.target {
              case .mainCenter: return c.roundDecisionCount(pingsFrom: nil, scope: w.scope, now: at(9, 2))
              case .l1(3): return l1.roundDecisionCount(pingsFrom: c, scope: w.scope, now: at(9, 2))
              default: return 0  // pretend L1#2 is empty
              }
          } == .mainCenter
          && selectRoundTarget(openWindows: roundWins, keyTarget: .mainCenter) { w in
              w.target == .l1(3) ? l1.roundDecisionCount(pingsFrom: c, scope: w.scope, now: at(9, 2)) : 0
          } == .l1(3))
    l1.questions = []; l1.msgs = []
    // checkRound emptySlot guard: an older out-of-scope Billing ping must NOT defeat emptySlot when a newer Auth ping arrives
    let prevRoundTimes = c.roundTimes
    let prevLastSlot = c.lastRoundSlot, prevEmptySlot = c.emptySlot, prevPending = c.pendingRound
    defer { c.roundTimes = prevRoundTimes; c.lastRoundSlot = prevLastSlot; c.emptySlot = prevEmptySlot; c.pendingRound = prevPending }
    c.questions = []; c.pucks = []; c.awayHoursEnabled = false; c.deskReady = true
    c.roundTimes = ["09:00"]; c.lastRoundSlot = ""; c.emptySlot = ""; c.pendingRound = nil
    c.pucks = [
        ["name": "fix-login", "path": "/wt/auth/fix-login", "repo": "auth", "state": "working", "owner": "agent", "hidden": false],
        ["name": "fix-billing", "path": "/wt/billing/fix-billing", "repo": "billing", "state": "working", "owner": "agent", "hidden": false],
    ]
    var oldBilling = Question(text: "fix-billing: old?", options: ["ok"], ping: true, ts: at(8, 30), key: "old-bill", ws: ["fix-billing"])
    oldBilling.host = host
    c.questions = [oldBilling]
    check("round emptySlot: 09:00 with only out-of-scope Billing ping records emptySlot and fires no round",
          c.checkRound(now: at(9, 0), calendar: cal) == nil && c.emptySlot.hasSuffix(" 09:00"))
    var freshAuth = Question(text: "fix-login: fresh?", options: ["ok"], ping: true, ts: at(9, 5), key: "fresh-auth", ws: ["fix-login"])
    freshAuth.host = host
    c.questions.append(freshAuth)
    check("round emptySlot: newer Auth ping at 09:05 does NOT re-fire 09:00 round due to older out-of-scope Billing ping",
          c.checkRound(now: at(9, 6), calendar: cal) == nil)

    // 7. Mixed-scope away-hours morning summary (visibleDue.count > 1), held terminal alerts, and cold-start scopeReady gating
    c.questions = []; c.pucks = pucks; c.awayHoursEnabled = true; c.bannerBudget = 3; c.resetBannerBudget()
    openScopes = [authScope, metricsScope]
    var isReady = false
    c.scopeReady = { isReady }
    clock = at(4, 0)
    c.ping(#"{"text": "fix-login: q1?\nOptions: a | b", "key": "auth-q1", "ws": ["fix-login"], "ping_kind": "agent-stuck"}"#)
    c.ping(#"{"text": "fix-login: q2?\nOptions: a | b", "key": "auth-q2", "ws": ["fix-login"], "ping_kind": "keep-draft"}"#)
    c.ping(#"{"text": "add-metrics: m1?\nOptions: a | b", "key": "met-m1", "ws": ["add-metrics"], "ping_kind": "agent-stuck"}"#)
    c.notify(title: "Auth term", body: "auth pane done", subtitle: nil, reply: false, id: "term-auth", pane: ["wid": 1], pingKind: "agent-finished", workspaces: ["/wt/auth/fix-login"])
    c.notify(title: "Metrics term", body: "metrics pane done", subtitle: nil, reply: false, id: "term-met", pane: ["wid": 2], pingKind: "agent-finished", workspaces: ["/wt/metrics/add-metrics"])
    openScopes = [authScope]  // Metrics window closed before 08:30
    clock = at(8, 30); c.lastBanner = nil
    check("away cold start: flushAwayHeld waits while scopeReady is false (no leak before projects/pucks load)",
          c.flushAwayHeld() == 0 && c.lastBanner == nil && c.waiting.filter { $0.awayHeldAt != nil }.count == 3)
    isReady = true; m = diagCount(); c.lastBanner = nil
    let mixedFlushed = c.flushAwayHeld()
    let mixedWhys = diagWhys(since: m)
    check("away mixed scope: morning flush posts Auth 2-question summary + Auth alert, suppresses Metrics question & alert with why=project",
          mixedFlushed == 3 && mixedWhys.filter { $0 == "project" }.count == 2 && mixedWhys.filter { $0 == "shown" }.count == 2
          && c.lastBanner?["text"] as? String == "auth pane done")
    c.scopeReady = { true }

    // 8. Cross-Core Answering.owner & replyTo lifecycle: abandonPendingAnswers on L1 close, closed guard, and freeform Main isolation
    c.questions = []; c.msgs = []; l1.msgs = []; l1.closed = false; c.awayHoursEnabled = false
    var metQ = Question(text: "add-metrics: confirm?", options: ["Yes", "No"], ping: true, ts: at(10, 0), key: "met-close", ws: ["add-metrics"])
    metQ.host = host
    c.questions = [metQ]
    // Simulate an in-flight unrecorded turn + a queued recorded turn on l1 owned by c (greenlight)
    c.answer(metQ, "Yes", send: false)
    var recQ = Question(text: "add-metrics: recorded?", options: ["Ok"], ping: true, ts: at(10, 1), key: "met-rec", ws: ["add-metrics"])
    recQ.host = host
    c.questions.append(recQ)
    c.answer(recQ, "Ok", send: false)
    // Mark metQ as answered with its original text so answerBack can reopen it
    for i in c.questions.indices where c.questions[i].id == metQ.id { c.questions[i].answer = "Yes" }
    for i in c.questions.indices where c.questions[i].id == recQ.id { c.questions[i].answer = "Ok" }
    let rInFlight = Run("Yes", on: host); rInFlight.answering = Answering(q: metQ, text: "Yes", recorded: false, owner: c)
    l1.run = rInFlight
    l1.queue = [Core.Queued(text: "Ok", answering: Answering(q: recQ, text: "Ok", recorded: true, owner: c))]
    l1.closed = true
    l1.abandonPendingAnswers(reason: "window closed before sending")
    l1.run = nil; l1.queue = []
    check("cross-Core abandonPendingAnswers: unrecorded L1 reply reopens on owner (greenlight); recorded stays answered",
          c.waiting.contains { $0.id == metQ.id } && !c.waiting.contains { $0.id == recQ.id })
    // Expired inline banner reply routes to target L1 when open, falls back to Main when L1 is closed
    l1.closed = false; let l1Before = l1.msgs.count, cBefore = c.msgs.count
    c.reply(to: "gone ping", "my reply", questionID: UUID(), freeform: false, replyTo: l1)
    check("cross-Core reply: expired non-freeform banner reply lands in target L1 chat when open",
          l1.msgs.count == l1Before + 1 && c.msgs.count == cBefore)
    l1.closed = true; let cBeforeClosed = c.msgs.count
    c.reply(to: "gone ping 2", "my reply 2", questionID: UUID(), freeform: false, replyTo: l1)
    check("cross-Core reply: closed target L1 falls back cleanly to Main chat",
          c.msgs.count == cBeforeClosed + 1)
    // Freeform reply NEVER misroutes to L1 (mock sshOverride so --unittest never spawns real chat.py)
    l1.closed = false; let l1BeforeFree = l1.msgs.count
    var chatQ = Question(text: "Main Chief asks?", options: ["A"], ping: false, ts: at(10, 2))
    chatQ.host = host; c.questions.append(chatQ)
    let prevSsh = sshOverride
    var freeformCalls = 0
    do {
        defer { sshOverride = prevSsh }
        sshOverride = { _, _, _, onLine, onExit in
            freeformCalls += 1
            onLine(#"{"e":"done","ok":true,"text":"Done."}"#)
            onExit(0)
            return Process()
        }
        c.reply(to: "Main Chief asks?", "A", questionID: chatQ.id, freeform: true, replyTo: l1)
    }
    c.run = nil; c.queue = []
    check("cross-Core reply: freeform Main Chief reply stays on Main and never routes to L1",
          l1.msgs.count == l1BeforeFree && freeformCalls == 1 && c.questions.first { $0.id == chatQ.id }?.answer == "A")

    // 9. pucksRev bumps on snapshot update & host-keyed appScopedPucks disambiguates identical paths across hosts
    let rev0 = c.pucksRev
    c.pucks = pucks
    let samePathPucks: [[String: Any]] = [
        ["name": "same-a", "path": "/shared/wt", "_runHost": "devbox"],
        ["name": "same-b", "path": "/shared/wt", "_runHost": "local"],
    ]
    let samePathTrees: [[String: Any]] = [
        ["name": "same-a", "path": "/shared/wt", "project": "auth", "_runHost": "devbox"],
        ["name": "same-b", "path": "/shared/wt", "project": "metrics", "_runHost": "local"],
    ]
    let hostFiltered = appScopedPucks(samePathPucks, scopes: [authScope], trees: samePathTrees, defaultHost: "devbox")
    check("pucksRev & host-keyed treeRepoMap: pucksRev bumps on update and identical paths on two hosts stay distinct",
          c.pucksRev == rev0 + 1 && hostFiltered.compactMap { $0["name"] as? String } == ["same-a"])

    // 10. Cold-start resolveProjectScope (NML fallback, dual-host hostsPending, savedProjects union, dir order) & scopeInputsReady
    let savedP: [[String: Any]] = [
        ["id": "pAuth", "name": "Auth", "repos": ["auth"], "dirs": ["/wt/b", "/wt/a"]],
        ["id": "pServer", "name": "Server", "repos": ["backend"], "dirs": []],
    ]
    let fallbackList: [[String: Any]] = [
        ["id": "pAuth", "repos": ["auth"], "dirs": ["/wt/b", "/wt/a"], "paths": []],
        ["id": "pServer", "repos": ["backend"], "dirs": [], "paths": []],
        ["id": "", "repos": [], "dirs": [], "paths": []],  // No Man's Land appended by buildProjectList even with fallback=true
    ]
    let partialList: [[String: Any]] = [
        ["id": "pAuth", "repos": ["auth"], "dirs": ["/wt/a", "/wt/b"], "paths": ["/wt/a/x"]],
        ["id": "pServer", "repos": [], "dirs": [], "paths": []],  // local trees arrived before server trees
        ["id": "", "repos": [], "dirs": [], "paths": []],
    ]
    let authFallbackScope = resolveProjectScope(only: ["pAuth"], projList: fallbackList, savedProjects: savedP, treesLoaded: false)
    let srvPartialScope = resolveProjectScope(only: ["pServer"], projList: partialList, savedProjects: savedP, treesLoaded: true, hostsPending: true)
    check("resolveProjectScope: post-fallback treesLoaded=false keeps NML open (.all) and saved projects scoped; dirs equality is order-insensitive",
          resolveProjectScope(only: [""], projList: fallbackList, savedProjects: savedP, treesLoaded: false) == .all
          && resolveProjectScope(only: ["pAuth", ""], projList: fallbackList, savedProjects: savedP, treesLoaded: false) == .all
          && !authFallbackScope.isAll && authFallbackScope.matches(path: nil, repo: "auth") && !authFallbackScope.matches(path: nil, repo: "other")
          && resolveProjectScope(only: ["pAuth"], projList: fallbackList, savedProjects: savedP, treesLoaded: true).dirs
             == resolveProjectScope(only: ["pAuth"], projList: partialList, savedProjects: savedP, treesLoaded: true).dirs)
    let dualBrokenServerPending = scopeHostsPending(treesObjPending: false, macSide: true, serverTrees: false, localTrees: true)
    let dualBrokenLocalPending = scopeHostsPending(treesObjPending: false, macSide: true, serverTrees: true, localTrees: false)
    let dualHealthyPending = scopeHostsPending(treesObjPending: false, macSide: true, serverTrees: true, localTrees: true)
    let singleHealthyPending = scopeHostsPending(treesObjPending: false, macSide: false, serverTrees: true, localTrees: false)
    check("resolveProjectScope & scopeHostsPending: dual-host missing trees keeps NML open even after hostsPending clears; saved repos stay scoped",
          !srvPartialScope.isAll && srvPartialScope.matches(path: nil, repo: "backend") && !srvPartialScope.matches(path: nil, repo: "other")
          && dualBrokenServerPending && dualBrokenLocalPending && !dualHealthyPending && !singleHealthyPending
          && resolveProjectScope(only: [""], projList: partialList, savedProjects: savedP, treesLoaded: true, hostsPending: dualBrokenServerPending) == .all
          && resolveProjectScope(only: [""], projList: partialList, savedProjects: savedP, treesLoaded: true, hostsPending: dualBrokenLocalPending) == .all
          && resolveProjectScope(only: [""], projList: partialList, savedProjects: savedP, treesLoaded: true, hostsPending: dualHealthyPending) != .all)
    check("scopeInputsReady: blocks failed-trees-without-snapshot & partial macSide; allows 0-tree payload, broken-trees+snap, and timeout",
          !scopeInputsReady(hasNarrowed: true, projectsLoaded: true, macSide: false, serverBoard: false, serverTrees: false, serverTreesDone: true, localBoard: false, localTrees: false, localTreesDone: true)
          && scopeInputsReady(hasNarrowed: true, projectsLoaded: true, macSide: false, serverBoard: false, serverTrees: true, serverTreesDone: true, localBoard: false, localTrees: false, localTreesDone: true)
          && scopeInputsReady(hasNarrowed: true, projectsLoaded: true, macSide: false, serverBoard: true, serverTrees: false, serverTreesDone: true, localBoard: false, localTrees: false, localTreesDone: true)
          && !scopeInputsReady(hasNarrowed: true, projectsLoaded: true, macSide: true, serverBoard: true, serverTrees: false, serverTreesDone: false, localBoard: true, localTrees: true, localTreesDone: true)
          && scopeInputsReady(hasNarrowed: true, projectsLoaded: true, macSide: true, serverBoard: true, serverTrees: false, serverTreesDone: true, localBoard: true, localTrees: true, localTreesDone: true)
          && scopeInputsReady(hasNarrowed: true, projectsLoaded: false, macSide: true, serverBoard: false, serverTrees: false, serverTreesDone: false, localBoard: false, localTrees: false, localTreesDone: false, timedOut: true))

    // 11. appScopedTasks, Glance task counts across single/multi-window project switches, and selectTasksTarget (#737)
    let taskPucks: [[String: Any]] = [
        ["name": "fix-login", "path": "/wt/auth/fix-login", "repo": "auth", "project": "acme/auth", "_runHost": "devbox"],
        ["name": "add-metrics", "path": "/wt/metrics/add-metrics", "repo": "metrics", "project": "acme/metrics", "_runHost": "devbox"],
        ["name": "metrics", "path": "/wt/metrics/metrics", "repo": "metrics", "project": "acme/metrics", "_runHost": "devbox"],
        ["name": "fix-billing", "path": "/wt/billing/fix-billing", "repo": "billing", "project": "acme/billing", "_runHost": "devbox"],
        ["name": "same-ws", "path": "/shared/wt", "repo": "auth", "project": "acme/auth", "_runHost": "devbox"],
        ["name": "same-ws", "path": "/shared/wt", "repo": "metrics", "project": "acme/metrics", "_runHost": "local"],
        ["name": "shared-idle", "path": "/wt/metrics/shared-idle", "repo": "metrics", "project": "acme/metrics", "_runHost": "devbox"],
    ]
    let taskTrees: [[String: Any]] = [
        ["name": "shared-idle", "path": "/wt/auth/shared-idle", "project": "auth", "branch": "feat/auth-idle", "_runHost": "devbox"],
    ]
    let sampleTasks: [[String: Any]] = [
        ["id": "t-auth-ws", "status": "open", "stalled": true, "text": "Fix auth CI", "due_ts": 1_800_001_000,
         "links": ["workspaces": ["fix-login"]], "projects": ["acme/auth"], "paths": ["/wt/auth/fix-login"], "_runHost": "devbox"],
        ["id": "t-auth-gone", "status": "open", "stalled": false, "text": "Follow up auth cleanup",
         "links": ["workspaces": ["gone-auth"]], "projects": ["acme/auth"], "paths": ["/wt/auth/gone-auth"], "_runHost": "devbox"],
        ["id": "t-auth-slash", "status": "open", "stalled": false, "text": "Slashed branch in auth",
         "links": ["workspaces": ["feat/metrics"]], "projects": ["acme/auth"], "_runHost": "devbox"],
        ["id": "t-auth-idle", "status": "open", "stalled": false, "text": "Auth idle tree task",
         "links": ["workspaces": ["shared-idle"]], "_runHost": "devbox"],
        ["id": "t-auth-tree-branch", "status": "open", "stalled": false, "text": "Auth tree branch task",
         "links": ["workspaces": ["feat/auth-idle"]], "_runHost": "devbox"],
        ["id": "t-bad-url", "status": "open", "stalled": false, "text": "Malformed URL task",
         "links": ["workspaces": [] as [String], "mr": "http://[bad/acme/metrics#1"], "_runHost": "devbox"],
        ["id": "t-met-mr", "status": "open", "stalled": false, "text": "Watch metrics PR", "due_ts": 1_800_000_500,
         "links": ["workspaces": [] as [String], "mr": "https://github.com/acme/metrics/pull/42"], "_runHost": "devbox"],
        ["id": "t-met-issue-url", "status": "waiting", "stalled": false, "text": "Watch self-hosted metrics issue",
         "links": ["workspaces": [] as [String], "issue": "https://git.corp.example/acme/metrics/-/issues/9"], "_runHost": "devbox"],
        ["id": "t-bill-unlinked", "status": "waiting", "stalled": false, "text": "Billing unlinked task",
         "links": ["workspaces": [] as [String]], "projects": ["acme/billing"], "_runHost": "devbox"],
        ["id": "t-other-org", "status": "open", "stalled": false, "text": "Other org auth",
         "links": ["workspaces": [] as [String], "mr": "otherorg/auth#7"], "_runHost": "devbox"],
        ["id": "t-local-same", "status": "open", "stalled": false, "text": "Local metrics twin",
         "links": ["workspaces": ["same-ws"]], "projects": [] as [String], "_runHost": "local"],
        ["id": "t-dir-only", "status": "open", "stalled": false, "text": "Dir-only project task",
         "links": ["workspaces": ["old-dir-ws"]], "paths": ["/wt/dirproj/old-dir-ws"], "_runHost": "devbox"],
        ["id": "t-global", "status": "waiting", "stalled": false, "text": "Global reminder",
         "links": ["workspaces": [] as [String]], "projects": [] as [String], "_runHost": "devbox"],
    ]
    let allTaskIDs = Set(appScopedTasks(sampleTasks, scopes: [.all], pucks: taskPucks, trees: taskTrees, defaultHost: "devbox").compactMap { $0["id"] as? String })
    let authTaskIDs = Set(appScopedTasks(sampleTasks, scopes: [authScope], pucks: taskPucks, trees: taskTrees, defaultHost: "devbox").compactMap { $0["id"] as? String })
    let metTaskIDs = Set(appScopedTasks(sampleTasks, scopes: [metricsScope], pucks: taskPucks, trees: taskTrees, defaultHost: "devbox").compactMap { $0["id"] as? String })
    let unionTaskIDs = Set(appScopedTasks(sampleTasks, scopes: [authScope, metricsScope], pucks: taskPucks, trees: taskTrees, defaultHost: "devbox").compactMap { $0["id"] as? String })
    let dirScope = ProjectScope(paths: [], repos: [], dirs: ["/wt/dirproj"])
    let dirTaskIDs = Set(appScopedTasks(sampleTasks, scopes: [dirScope], pucks: taskPucks, trees: taskTrees, defaultHost: "devbox").compactMap { $0["id"] as? String })
    check("appScopedTasks: single, union, namesake-org exclusion, slashed-branch, idle-tree, tree-branch, URL fallback, dual-host, dir-only & global tasks",
          allTaskIDs.count == sampleTasks.count
          && authTaskIDs == ["t-auth-ws", "t-auth-gone", "t-auth-slash", "t-auth-idle", "t-auth-tree-branch", "t-bad-url", "t-global"]
          && metTaskIDs == ["t-auth-idle", "t-bad-url", "t-met-mr", "t-met-issue-url", "t-local-same", "t-global"]
          && unionTaskIDs == ["t-auth-ws", "t-auth-gone", "t-auth-slash", "t-auth-idle", "t-auth-tree-branch", "t-bad-url", "t-met-mr", "t-met-issue-url", "t-local-same", "t-global"]
          && dirTaskIDs == ["t-dir-only", "t-bad-url", "t-global"])

    // Glance updates open/stalled/nextDue as window scopes switch, and clears to 0 on an empty project.
    let g = Glance()
    g.update(tasks: appScopedTasks(sampleTasks, scopes: [authScope], pucks: taskPucks, trees: taskTrees, defaultHost: "devbox"), asked: [])
    let gAuth = g.tasks
    g.update(tasks: appScopedTasks(sampleTasks, scopes: [metricsScope], pucks: taskPucks, trees: taskTrees, defaultHost: "devbox"), asked: [])
    let gMet = g.tasks
    g.update(tasks: appScopedTasks(sampleTasks, scopes: [authScope, metricsScope], pucks: taskPucks, trees: taskTrees, defaultHost: "devbox"), asked: [])
    let gUnion = g.tasks
    let emptyScope = ProjectScope(paths: [], repos: ["empty-proj"], dirs: [])
    let noGlobalTasks = sampleTasks.filter { !["t-global", "t-bad-url"].contains($0["id"] as? String ?? "") }
    g.update(tasks: appScopedTasks(noGlobalTasks, scopes: [emptyScope], pucks: taskPucks, trees: taskTrees, defaultHost: "devbox"), asked: [])
    let gEmpty = g.tasks
    check("Glance tasks: open/stalled/nextDue update across project switches and multi-window unions",
          gAuth.open == 7 && gAuth.stalled == 1 && gAuth.nextDue?.title == "Fix auth CI"
          && gMet.open == 6 && gMet.stalled == 0 && gMet.nextDue?.title == "Watch metrics PR"
          && gUnion.open == 10 && gUnion.stalled == 1 && gUnion.nextDue?.title == "Watch metrics PR"
          && gEmpty.open == 0 && gEmpty.stalled == 0 && gEmpty.nextDue == nil)

    // selectTasksTarget routes Glance .tasks tap to the window whose scope actually has open tasks.
    let metOnlyTasks = sampleTasks.filter { ($0["id"] as? String) == "t-met-mr" }
    let taskWins = [
        OpenWindowScope(target: .mainCenter, scope: authScope),
        OpenWindowScope(target: .l1(2), scope: metricsScope),
    ]
    let pickedL1 = selectTasksTarget(tasks: metOnlyTasks, openWindows: taskWins, keyTarget: .mainCenter, pucks: taskPucks, trees: taskTrees, defaultHost: "devbox")
    let pickedKeyL1 = selectTasksTarget(tasks: sampleTasks, openWindows: taskWins, keyTarget: .l1(2), pucks: taskPucks, trees: taskTrees, defaultHost: "devbox")
    let pickedMain = selectTasksTarget(tasks: sampleTasks, openWindows: taskWins, keyTarget: nil, pucks: taskPucks, trees: taskTrees, defaultHost: "devbox")
    check("selectTasksTarget: routes to L1 when main window has no open tasks, prefers key window when both have tasks",
          pickedL1 == .l1(2) && pickedKeyL1 == .l1(2) && pickedMain == .mainCenter)

    // Cleanup pings forward kind in Core.asked and do not lift workspaces in App.askedWorkspaces.
    let cClean = Core()
    cClean.ping(#"{"text": "Finished workspaces cleanup.py won't delete", "key": "@cleanup", "ws": ["oss-phase-1"], "ping_kind": "cleanup"}"#)
    cClean.ping(#"{"text": "Need answer", "key": "ws-real", "ws": ["active-ws"], "ping_kind": "goal"}"#)
    let askedKinds = Dictionary(uniqueKeysWithValues: cClean.asked.compactMap { row -> (String, String)? in
        guard let ws = (row["ws"] as? [String])?.first, let k = row["kind"] as? String else { return nil }
        return (ws, k)
    })
    let nonCleanupAsked = Set(cClean.waiting.filter { $0.kind != "cleanup" }.flatMap { q in (q.ws ?? []).map { askedKey($0, q.host) } })
    check("cleanup ping: kind forwarded in Core.asked and excluded from askedWorkspaces",
          askedKinds["oss-phase-1"] == "cleanup" && askedKinds["active-ws"] == "goal"
          && !nonCleanupAsked.contains("oss-phase-1") && nonCleanupAsked.contains("active-ws"))
}
