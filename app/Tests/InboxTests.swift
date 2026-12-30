import AppKit
import Carbon
import Foundation
import Security
import SwiftUI
import WebKit

// MARK: core, config, inbox, and keychain unit tests

/// Offline inbox/ping/question triage tests (used by `--unittest` without requiring a live agent).
func runInboxUnitTests(_ c: Core, check: (String, Bool) -> Void) {
    c.questions = []
    let n = c.msgs.count
    c.ping(#"{"ts": 1792700000, "text": "ws-a: merge !1?\nOptions: merge | hold", "key": "ws-a"}"#)
    c.ping(#"{"text": "ws-b: goal for this workspace?"}"#)
    let w = c.waiting
    check("inbox: pings land with options: \(w.map(\.options))", w.count == 2 && w[0].options == ["merge", "hold"] && w[0].text == "ws-a: merge !1?" && w[1].options.isEmpty)
    check("inbox: pings stay out of the chat", c.msgs.count == n)
    c.ping(#"{"text": "ws-a: merge !1?\nOptions: hold | merge", "key": "ws-a"}"#)
    check("inbox: changed options replace old chips", c.waiting.first { $0.text == "ws-a: merge !1?" }?.options == ["hold", "merge"])
    c.answer(c.waiting.first { $0.text == "ws-a: merge !1?" }!, "dismissed", send: false)
    c.answer(w[1], "(dismissed)", send: false)
    check("inbox: dismissing clears waiting without sending", c.waiting.isEmpty && c.run == nil)
    for t in [#"ws-k: one?\nOptions: a | b"#, #"ws-l: two?\nOptions: c | d"#, "ws-m: three?"] { c.ping("{\"text\": \"\(t)\"}") }
    func key(_ code: Int, _ ch: String, _ m: NSEvent.ModifierFlags = []) -> Bool {
        c.inboxKey(NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: m, timestamp: 0, windowNumber: 0, context: nil,
                                    characters: ch, charactersIgnoringModifiers: ch, isARepeat: false, keyCode: UInt16(code))!)
    }
    check("inbox: opens oldest and arrow moves focus", c.inboxFocus?.text == "ws-k: one?" && key(kVK_DownArrow, "") && c.inboxFocus?.text == "ws-l: two?")
    check("inbox: Delete dismisses focused and advances", key(kVK_Delete, "\u{7f}") && c.waiting.count == 2 && c.inboxFocus?.text == "ws-m: three?")
    check("inbox: out-of-range digit or letter ignored", !key(kVK_ANSI_1, "1") && !key(kVK_ANSI_X, "x") && c.waiting.count == 2)
    c.ping(#"{"text": "ws-n: four?"}"#)
    check("inbox: Shift+Delete confirms and Esc cancels", key(kVK_Delete, "\u{7f}", .shift) && c.inboxConfirm && key(kVK_Escape, "\u{1b}") && !c.inboxConfirm && c.waiting.count == 3)
    _ = key(kVK_Delete, "\u{7f}", .shift)
    check("inbox: Return clears all without sending", key(kVK_Return, "\r") && c.waiting.isEmpty && c.run == nil && !c.inboxConfirm
          && c.questions.filter { $0.text.hasPrefix("ws-m") || $0.text.hasPrefix("ws-n") }.allSatisfy { $0.answer == "(dismissed)" })
    c.ping(#"{"text": "3.22 ship?\nOptions: ship | hold", "key": "@lift", "ws": ["feat-3", "fix-1"]}"#)
    check("inbox: asked list carries workspace names", c.asked.count == 1 && (c.asked[0]["ws"] as? [String]) == ["feat-3", "fix-1"])
    c.ping(#"{"resolve": "@lift", "why": "shipped"}"#)
    check("inbox: resolve empties asked", c.asked.isEmpty)
    // silent reopen restores a resolved ping under its new key without firing a second banner
    c.lastBanner = nil
    c.ping(#"{"reopen": "@lift", "key": "@lift-2", "question": "3.22 ship?", "options": ["ship", "hold"], "ws": ["feat-3", "fix-1"]}"#)
    check("inbox: reopen restores resolved ping quietly with new key",
          c.waiting.contains(where: { $0.key == "@lift-2" && $0.text == "3.22 ship?" }) && c.lastBanner == nil)
    c.ping(#"{"resolve": "@lift-2", "why": "done"}"#)
    check("inbox: resolve on reopened key closes it", c.waiting.allSatisfy { $0.key != "@lift-2" })
    // an in-place reopen takes the reopen's delivery policy and kind: a kind moved to the board since stays off the queue (#636)
    c.ping(#"{"text": "ws-z: inferred?\nOptions: a | b", "key": "@lone"}"#)
    c.ping(#"{"resolve": "@lone", "why": "moved"}"#)
    c.lastBanner = nil  // its first ask's banner; the reopen must not fire another
    c.ping(#"{"reopen": "@lone", "question": "ws-z: inferred?", "options": ["a", "b"], "ws": ["ws-z"], "delivery": "board", "ping_kind": "merge-held"}"#)
    check("inbox: in-place reopen onto the board takes the reopen's workspaces, so its card still shows it",
          c.openQuestions.contains { $0.key == "@lone" && $0.deliveryPolicy == "board" && $0.ws == ["ws-z"] } && c.lastBanner == nil)
    c.ping(#"{"resolve": "@lone", "why": "done"}"#)
    c.ping(#"{"reopen": "@lift-2", "question": "3.22 ship?", "options": ["ship", "hold"], "delivery": "board", "ping_kind": "merge-held"}"#)
    check("inbox: in-place reopen applies the reopen's delivery and kind",
          c.openQuestions.contains { $0.key == "@lift-2" && $0.deliveryPolicy == "board" && $0.kind == "merge-held" }
          && !c.waiting.contains { $0.key == "@lift-2" } && c.lastBanner == nil)
    c.ping(#"{"resolve": "@lift-2", "why": "done"}"#)
    // a reopen with no resolved item to restore (the app restarted) rebuilds it with the ping's own delivery policy (#636)
    c.ping(#"{"reopen": "@hold", "key": "@hold", "question": "ws-r: board reopen?", "options": ["retry", "leave"], "delivery": "board", "ping_kind": "agent-stuck"}"#)
    check("inbox: reopen fallback keeps a board ping on the board, quietly",
          c.openQuestions.contains { $0.key == "@hold" && $0.deliveryPolicy == "board" && $0.kind == "agent-stuck" }
          && !c.waiting.contains { $0.key == "@hold" } && c.lastBanner == nil)
    c.ping(#"{"resolve": "@hold", "why": "done"}"#)
    // a revoked phone's untaken Chief answer reopens only that exact record in place, clearing its answer and notifying observers
    var revokedChanges = 0
    c.onQuestionsChanged = { revokedChanges += 1 }
    c.ping(#"{"text": "ws-rev: lint only?\nOptions: Retry | Skip", "key": "@rev-k", "record": "rec-rev-1"}"#)
    c.ping(#"{"resolve_record": "rec-rev-1", "reason": "answered on your phone", "answered": "Only the lint job"}"#)
    c.ping(#"{"text": "ws-rev: other?\nOptions: Yes | No", "key": "@rev-k", "record": "rec-rev-2"}"#)
    c.ping(#"{"resolve_record": "rec-rev-2", "reason": "answered on your phone", "answered": "Keep it"}"#)
    revokedChanges = 0
    c.lastBanner = nil
    c.ping(#"{"reopen": "@rev-k", "key": "@rev-k", "record": "rec-rev-1", "revoked": true, "question": "ws-rev: lint only?", "options": ["Retry", "Skip"]}"#)
    let rev1 = c.questions.filter { $0.record == "rec-rev-1" }
    let rev2 = c.questions.filter { $0.record == "rec-rev-2" }
    check("inbox: revoked reopen revives exact answered record in place without duplicates",
          rev1.count == 1 && rev1[0].answer == nil && rev1[0].answeredAt == nil && c.waiting.contains(where: { $0.record == "rec-rev-1" })
          && rev2.count == 1 && rev2[0].answer == "Keep it" && revokedChanges == 1 && c.lastBanner == nil)
    c.onQuestionsChanged = {}
    c.ping(#"{"resolve_record": "rec-rev-1", "reason": "answered on your phone", "answered": "Retry"}"#)
    // a second outbox (this Mac's beside the server's): its own `seen`, its pings answer here, and each host's resolve closes only its own
    ud.removeObject(forKey: "seen-\(hostNorm(host))"); ud.set(9, forKey: "seen")
    check("inbox: the count from before per-host keys still holds for `host`", c.seen() == 9)
    let mac = isLocalHost(host) ? "other-host" : "local", seenServer = c.seen()  // the host the run isn't on
    c.ping("#start 7", from: mac)
    c.ping(#"{"text": "mac-ws: stuck?", "key": "@stuck"}"#, from: mac)
    c.ping(#"{"text": "srv-ws: stuck?", "key": "@stuck"}"#)
    c.ping(#"{"resolve": "@stuck"}"#)
    let left = c.waiting.filter { $0.key == "@stuck" }
    check("inbox: a second outbox keeps its host, seen and resolve: \(left.map { $0.host ?? "-" })",
          c.seen(mac) == 8 && c.seen() == seenServer + 2 && left.count == 1 && left[0].host == mac && left[0].text == "mac-ws: stuck?")
    c.ping(#"{"resolve": "@stuck"}"#, from: mac)
    check("inbox: its own resolve closes its ping", c.waiting.allSatisfy { $0.key != "@stuck" })

    // Delivery policy (issue #636): banner vs desk vs board, quiet on top, AutonomyReport decode, Settings search
    c.questions = []; c.unread = 0; c.lastBanner = nil; c.resetBannerBudget()
    let prevQuiet = ud.bool(forKey: "quiet"); defer { ud.set(prevQuiet, forKey: "quiet") }
    ud.set(false, forKey: "quiet")
    // 1. banner (and omitted delivery -> banner): raises banner, in waiting/decisions/asked, bumps unread
    c.asks(#"{"text": "ws-b: watch check?\nOptions: Yes | No", "key": "ws-b", "ws": ["ws-b"], "delivery": "banner"}"#)
    check("delivery: banner raises notification, waits in queue, bumps unread",
          c.lastBanner?["text"] as? String == "ws-b: watch check?" && c.waiting.count == 1 && c.unread == 1
          && ((c.decisions["pings"] as? [[String: Any]])?.count == 1)
          && (c.asked.first?["delivery"] as? String == "banner"))
    // 2. desk: no banner, still in waiting, decisions, asked, glance count, and bumps unread
    c.lastBanner = nil
    c.ping(#"{"text": "ws-d: review verdict?\nOptions: Approve | Hold", "key": "ws-d", "ws": ["ws-d"], "delivery": "desk"}"#)
    let dqPingsAfterDesk = (c.decisions["pings"] as? [[String: Any]]) ?? []
    check("delivery: desk skips banner but stays in waiting, Decision Queue, asked and unread",
          c.lastBanner == nil && c.waiting.count == 2 && c.unread == 2
          && dqPingsAfterDesk.contains { ($0["text"] as? String) == "ws-d: review verdict?" && ($0["delivery"] as? String) == "desk" }
          && c.asked.contains { ($0["text"] as? String) == "ws-d: review verdict?" && ($0["delivery"] as? String) == "desk" })
    // 3. board: no banner, NOT in waiting or Decision Queue or unread, STILL in openQuestions & asked (workspace card/hex only)
    c.lastBanner = nil
    c.ping(#"{"text": "ws-o: board note\nOptions: OK | Ignore", "key": "ws-o", "ws": ["ws-o"], "delivery": "board"}"#)
    let dqPingsAfterBoard = (c.decisions["pings"] as? [[String: Any]]) ?? []
    check("delivery: board skips banner, waiting, Decision Queue and unread, but stays on workspace card (asked/openQuestions)",
          c.lastBanner == nil && c.waiting.count == 2 && c.unread == 2
          && !dqPingsAfterBoard.contains { ($0["text"] as? String) == "ws-o: board note" }
          && c.openQuestions.contains { $0.text == "ws-o: board note" && $0.deliveryPolicy == "board" }
          && c.asked.contains { ($0["text"] as? String) == "ws-o: board note" && ($0["delivery"] as? String) == "board" })
    // Clear all in inbox clears banner+desk but leaves board-only workspace card ping untouched
    c.clearInbox()
    check("delivery: clearInbox leaves board-only ping open on workspace card",
          c.waiting.isEmpty && c.openQuestions.count == 1 && c.openQuestions[0].text == "ws-o: board note")
    c.ping(#"{"resolve": "ws-o", "why": "done"}"#)
    check("delivery: resolve closes board-only ping", c.openQuestions.isEmpty && c.asked.isEmpty)
    // 4. unknown delivery value defaults to banner; quiet silences banner on top
    c.lastBanner = nil
    c.asks(#"{"text": "ws-u: unknown policy?", "key": "ws-u", "delivery": "future-mode"}"#)
    check("delivery: unknown policy defaults to banner",
          c.lastBanner?["text"] as? String == "ws-u: unknown policy?" && c.waiting.last?.deliveryPolicy == "banner")
    c.lastBanner = nil; ud.set(true, forKey: "quiet")
    c.ping(#"{"text": "ws-q: silenced by quiet?", "key": "ws-q", "delivery": "banner"}"#)
    check("delivery: Quiet suppresses banner on top of banner policy",
          c.lastBanner == nil && c.waiting.contains { $0.text == "ws-q: silenced by quiet?" })
    ud.set(false, forKey: "quiet")
    // 5. AutonomyReport decodes both with and without delivery (older host compatibility), and Settings search matches "notifications"
    let withDelivery = try? JSONDecoder().decode(AutonomyReport.self, from: Data(#"{"auto":[],"gate":0.35,"kinds":[],"candidates":[],"recent":[],"delivery":[{"kind":"review-verdict","policy":"desk","default":"desk"}]}"#.utf8))
    let withoutDelivery = try? JSONDecoder().decode(AutonomyReport.self, from: Data(#"{"auto":[],"gate":0.35,"kinds":[],"candidates":[],"recent":[]}"#.utf8))
    check("delivery: AutonomyReport decodes delivery list and stays backward-compatible without it",
          withDelivery?.delivery?.first == AutonomyReport.Delivery(kind: "review-verdict", policy: "desk")
          && withoutDelivery != nil && withoutDelivery?.delivery == nil)
    check("delivery: Settings search for notifications finds Autonomy",
          SettingsView.matches(SettingsView.gl, query: "notifications").contains { $0.0 == "Autonomy" })
    // 6. Full send answers (#682): the report's entries and evidence decode (and a host without them still does), the box's words
    let bars = try? JSONDecoder().decode(AutonomyReport.self, from: Data(#"{"auto":[],"gate":0.35,"kinds":[],"candidates":[],"recent":[],"written_bar":[{"repo":"acme/web","kinds":["agent-waiting","ci-green"],"min":0.7,"evidence":{"lo":0.7,"hi":0.9,"n":58,"took":54}},{"min":0.85,"evidence":{"lo":0.85,"hi":0.9,"n":0,"took":0}}],"bar_default":0.9,"bar_default_evidence":{"lo":0.9,"hi":1.0,"n":1,"took":1},"bar_kinds":["agent-waiting"],"bar_repos":["acme/web"],"bar_bands":{}}"#.utf8))
    let first = bars?.writtenBar?.first, second = bars?.writtenBar?.last
    check("full send bar: AutonomyReport decodes written_bar, its evidence, the default and the choices; older hosts leave them nil",
          first?.repo == "acme/web" && first?.kinds == ["agent-waiting", "ci-green"] && first?.min == 0.7 && second?.repo == nil
          && bars?.barDefault == 0.9 && bars?.barKinds == ["agent-waiting"] && bars?.barRepos == ["acme/web"] && withoutDelivery?.writtenBar == nil)
    check("full send bar: scope, evidence and picker titles in plain words",
          first.map(FullSendBar.scope) == "acme/web · Agent waiting, CI green" && second.map(FullSendBar.scope) == "All repos · All questions"
          && FullSendBar.evidence(first?.evidence) == "At 0.7–0.9 you took its pick 54 of 58 times."
          && FullSendBar.evidence(bars?.barDefaultEvidence) == "At 0.9 and up you took its pick 1 of 1 time."
          && FullSendBar.evidence(second?.evidence) == "No answers of yours at 0.85–0.9 yet."
          && FullSendBar.title(0.9) == "Strict (0.9)" && FullSendBar.title(1.0) == "Ask me always (1.0)" && FullSendBar.title(0.85) == "Custom (0.85)"
          && FullSendBar.title(0.9995) == "Custom (0.9995)" && FullSendBar.title(0.8995) == "Custom (0.8995)" && FullSendBar.title(0.99999) == "Custom (0.99999)"
          && FullSendBar.num(0.7) == "0.7" && FullSendBar.num(1.0) == "1.0")
    check("full send bar: set and remove send the entry's exact scope to autonomy.py",
          first.map { FullSendBar.args($0, "0.8") } == ["--written-bar", "0.8", "--repo", "acme/web", "--kinds", "agent-waiting,ci-green"]
          && second.map { FullSendBar.args($0, "off") } == ["--written-bar", "off"])
    let help = FullSendBar.help(host: "devbox").map(\.text).joined(separator: " ") + " " + FullSendBar.command
    check("full send bar: the (?) names what the bar is and everything it never covers, the once-per-step rule, the log's Undo and where it's set",
          ["How sure", "sends an agent", "own options keep the default", "sign-offs", "held merges", "goals", "accepting a failed check", "overriding a block", "discarding work", "destructive commands",
           "once per commit and step", "Full send log", "Undo", "autonomy.json on devbox", "autonomy.py set --written-bar"].allSatisfy(help.contains))
    check("full send bar: Settings search for full send finds Autonomy", SettingsView.matches(SettingsView.gl, query: "full send answers").contains { $0.0 == "Autonomy" })

    c.name = "  Jarvis "; c.doneNaming()
    check("core: rename trims and persists", c.name == "Jarvis" && !c.editingName && ud.string(forKey: "name") == "Jarvis")
    c.name = " "; c.doneNaming()
    check("core: empty name falls back to Greenlight", c.name == "Greenlight")
}

