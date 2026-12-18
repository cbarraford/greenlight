import AppKit
import Carbon
import Foundation
import Security
import SwiftUI
import WebKit

// MARK: core, config, inbox, and keychain unit tests

/// Deterministic offline Core/Config/Models/DWIM/Projects/Keychain unit tests.
func runCoreOfflineUnitTests(check: (String, Bool) -> Void) {
    let claudeErr = "There's an issue with the selected model (gemini-4-neon-high). It may not exist or you may not have access to it. Run --model to pick a different model."
    let stale = staleBackendNote(model: "gemini-4-neon-high", error: claudeErr, host: "devbox", code: "~/.claude/skills/greenlight")
    check("stale host: a Gemini model sent to Claude Code by an old chat.py says to update the host, not that the model is missing: \(stale ?? "nil")",
          stale?.contains("Greenlight on devbox is older than this app") == true && stale?.contains("~/.claude/skills/greenlight") == true
          && staleBackendNote(model: "claude-opus-5-5", error: claudeErr, host: "devbox", code: "x") == nil
          && staleBackendNote(model: "gemini-4-neon-high", error: "quota exhausted", host: "devbox", code: "x") == nil)
    let old = Date(timeIntervalSinceNow: -2 * 86400)
    let swept = staleTestDomains([("dev.greenlight.uitest.111.plist", old), ("dev.greenlight.unittest.222.plist", Date()),
                                  ("dev.greenlight.uitest.333.plist", old), ("dev.greenlight.uitest.s0dfd05a6.plist", old), ("dev.greenlight.uitest.sbbd5e53b.plist", Date()),
                                  ("Greenlight-00c56d0114dede37.plist", old), ("Greenlight-0eeb385cf124934f.plist", Date()),
                                  ("dev.greenlight.app.plist", old), ("dev.greenlight.app.l1-multi-window.plist", old)],
                                 alive: { $0 == 333 })
    check("test defaults sweep: dead pids' suites and day-old binary and kept domains go; live, fresh, app and dev-copy ones stay: \(swept)",
          swept == ["dev.greenlight.uitest.111", "dev.greenlight.unittest.222", "dev.greenlight.uitest.s0dfd05a6", "Greenlight-00c56d0114dede37"])
    let oldSave = #"{"role":"greenlight","text":"hi","steps":[],"duration":1,"options":[],"failed":false}"#
    let loaded = (try? JSONDecoder().decode(Msg.Saved.self, from: Data(oldSave.utf8))).map(Msg.init)
    let am = Msg(.greenlight, "denied"); am.approvals = [Approval(id: "0123456789ab", tool: "Bash", what: "orca host list")]
    let back = (try? JSONEncoder().encode(am.saved)).flatMap { try? JSONDecoder().decode(Msg.Saved.self, from: $0) }.map(Msg.init)
    let dm = Msg(.greenlight, "denied"); dm.approvals = am.approvals; dm.decided = "denied"
    let backDenied = (try? JSONEncoder().encode(dm.saved)).flatMap { try? JSONDecoder().decode(Msg.Saved.self, from: $0) }.map(Msg.init)
    check("approvals: a transcript saved before them loads; pending comes back expired while denied persists across relaunch",
          loaded?.approvals.isEmpty == true && loaded?.decided == nil && back?.approvals == am.approvals && back?.decided == "expired" && backDenied?.decided == "denied")
    let fz = fuzzy("evm test", "run the evm unit tests")
    check("!! and !$ expand as whole words only", expandBang("cat !$ again: !!", "open x/y.go") == "cat x/y.go again: open x/y.go" && expandBang("now!! !4521", "z") == "now!! !4521")
    check("fuzzy: in-order letters match, best start wins: \(fz?.pos ?? [])", fz?.pos.first == 8 && fuzzy("evm test", "open an MR") == nil && fuzzy("ETS", "unit tests") != nil)
    let w0 = newNeeds(nil, [["name": "a", "state": "needs", "why": "x"]]), w1 = newNeeds(w0.now, [["name": "a", "state": "needs"], ["name": "b", "state": "needs", "why": "ci"], ["name": "c", "state": "working"]])
    let cp: [[String: Any]] = [["name": "acme/fix-ci", "path": "/w/widgets/fix-ci/", "resume": ["session": "mc-r1"]], ["name": "other", "path": "/w/other"]]
    check("console: [console: …] finds its workspace by session, path or its last part, or name; typed keys aren't the wheel, a focus report or an arrow",
          ["mc-r1", "/w/widgets/fix-ci", "fix-ci", "acme/fix-ci"].allSatisfy { consolePuck($0, cp)?["path"] as? String == "/w/widgets/fix-ci/" }
          && consolePuck("ci", cp) == nil && consolePuck(" ", cp) == nil
          && consolePuck("fix-ci", cp + [["name": "b", "path": "/w/gadgets/fix-ci"]]) == nil  // two worktrees end in fix-ci: no guess
          && typedKeys("y") && typedKeys("\r") && typedKeys("\u{1b}[<93;1;1My") && typedKeys("\u{1b}[200~yes\u{1b}[201~") && !typedKeys("\u{1b}[<65;10;5M\u{1b}[<65;10;5M")
          && !typedKeys("\u{1b}]11;rgb:0000/0000/0000\u{1b}\\") && !typedKeys("\u{1b}P>|tmux\u{1b}\\") && !typedKeys("\u{1b}[I") && !typedKeys("\u{1b}[B") && !typedKeys("\u{1b}OA") && !typedKeys("")
          && pointedStep(Pointed(path: "/w/x", name: "x", host: "local", at: Date(timeIntervalSinceNow: -601), typed: Date()), [["path": "/w/x", "agent": ["state": "working"]]]) == nil
          && pointedStep(Pointed(path: "/w/x", name: "x", host: "local", typed: Date(timeIntervalSinceNow: -61)), [["path": "/w/x", "agent": ["state": "working"]]]) == nil  // typed a while ago: a timeout, not their answer
          && pointedStep(Pointed(path: "/w/x", name: "x", host: "local", typed: Date(timeIntervalSinceNow: -5)), [["path": "/w/x", "agent": ["state": "working"]]])?.moved == "working"
          && !typedKeys("\u{7f}\u{7f}"))
    // Esc or a menu's "No, tell it what to do" leaves a draft box the board reads `done`: not an answer while they type (#350 review)
    let doneAt: [[String: Any]] = [["path": "/w/x", "agent": ["state": "done"]]], typedAt = Date()
    let quiet = Pointed(path: "/w/x", name: "x", host: "local", typed: typedAt)
    check("console: done counts once the pane is quiet (8 s), working at once",
          pointedStep(quiet, doneAt, now: typedAt.addingTimeInterval(5)).map { $0.moved == nil } == true  // still typing, maybe: held, not let go
          && pointedStep(quiet, doneAt, now: typedAt.addingTimeInterval(9))?.moved == "done"
          && pointedStep(quiet, [["path": "/w/x", "agent": ["state": "working"]]], now: typedAt.addingTimeInterval(1))?.moved == "working")
    check("watch: launch isn't news, a newly-needing workspace is", w0.new.isEmpty && w1.new == ["b": "ci"] && w1.now.count == 2)
    let wp: [[String: Any]] = [["name": "ana/rsi-loop", "path": "/w/ledger/rsi-loop", "repo": "ledger", "state": "needs"],
                               ["name": "chat-scope", "path": "/w/greenlight/chat-scope", "repo": "greenlight", "state": "needs"],
                               ["name": "made-since", "path": "/w/greenlight/made-since", "repo": "greenlight", "state": "needs"],
                               ["name": "no-repo", "path": "/w/x/no-repo", "repo": "", "state": "needs"],
                               ["name": "fix-ci", "path": "/w/ledger/fix-ci", "repo": "ledger", "state": "needs"],
                               ["name": "fix-ci", "path": "/w/greenlight/fix-ci", "repo": "greenlight", "state": "working"]]
    let wn = ["ana/rsi-loop": "decide", "chat-scope": "approve", "made-since": "ci", "no-repo": "goal", "fix-ci": "ci"]
    let gl = focusScope(["paths": ["/w/greenlight/chat-scope"], "repos": ["greenlight"]]), byPath = focusScope(["paths": ["/w/x/no-repo"], "repos": [""]])
    check("watch: in the greenlight window it asks about greenlight's workspaces only, and holds ledger's for a window that shows it",
          inScope(wn, wp, gl) == (["chat-scope": "approve", "made-since": "ci"], ["ana/rsi-loop": "decide", "no-repo": "goal", "fix-ci": "ci"])
          && inScope(wn, wp, byPath) == (["no-repo": "goal"], ["ana/rsi-loop": "decide", "chat-scope": "approve", "made-since": "ci", "fix-ci": "ci"])
          && inScope(wn, wp, nil) == (wn, [:]) && inScope(wn, wp, focusScope(["paths": [], "repos": []])) == ([:], wn))
    check("watch: the scope is the projects picked while a window shows them; none picked or no window up hears every project",
          windowScope(paths: ["/w/greenlight/chat-scope"], repos: ["greenlight"], shown: true) == gl
          && windowScope(paths: ["/w/greenlight/chat-scope"], repos: ["greenlight"], shown: false) == nil
          && windowScope(paths: nil, repos: nil, shown: true) == nil && windowScope(paths: [], repos: nil, shown: true) == focusScope(["paths": [], "repos": []]))
    let hp: [[String: Any]] = [["name": "acme/mr-5339", "mr": ["ref": "!5339", "title": "pending liquidity receipts"]], ["name": "selkie"], ["name": "mr-1802"]]
    check("hexes: Chief's [hexes: …] line, stripped and resolved; the model's picks only when the reply points at them",
          staged("Merge it.\nOptions: yes | no\n[hexes: selkie, !5339, nope]").hexes == ["selkie", "!5339", "nope"]
          && staged("Merge it.\nOptions: yes | no\n[hexes: selkie]").text == "Merge it.\nOptions: yes | no"
          && staged("Nothing.\n[hexes:]").hexes == [] && staged("Hi").hexes == nil && staged("Hi [hexes: sel").text == "Hi"
          && resolveHexes(["selkie", "!5339", "mr-5339", "nope"], hp) == ["selkie", "acme/mr-5339"]
          && grounded("re-review merge request 5339", hp[0]) && grounded("the pending liquidity receipts change", hp[0])
          && grounded("I'd highlight selkie", hp[1]) && !grounded("Okay, let me know what's next.", hp[2]) && !grounded("about 18020 things", hp[2]))
    let duplicates: [[String: Any]] = [["name": "same", "mr": ["title": "unrelated title"]],
                                      ["name": "same", "mr": ["title": "pending liquidity receipts"]]]
    check("hexes: a later workspace with the same name can be grounded by its MR title",
          (hexCandidates("the pending liquidity receipts change", duplicates, named: []).first?["mr"] as? [String: Any])?["title"] as? String == "pending liquidity receipts")
    var s1q = SystemOneSaveQueue()
    let saveFirst = s1q.enqueue("provider"), saveEarly = s1q.enqueue("fallback")
    let saveSecond = s1q.finished(), saveLast = s1q.finished()
    check("System One: rapid Settings saves run in selection order, then refresh",
          saveFirst == "provider" && saveEarly == nil && saveSecond == "fallback" && saveLast == nil && s1q.empty && !s1q.busy)
    // DashStreamState.patchFullSend + FullSendConfQueue (#743)
    var fsStream = DashStreamState()
    fsStream.patchFullSend(["min_confidence": 0.0])  // no-op when lastSnap == nil
    check("DashStreamState.patchFullSend: nil lastSnap stays nil", fsStream.lastSnap == nil)
    _ = fsStream.apply(["kind": "full", "seq": 1, "rev": "s:1", "ts": 100, "pucks": [], "full_send": ["model": "claude-opus-5-5", "effort": "high", "min_confidence": 0.75]])
    fsStream.patchFullSend(["min_confidence": 0.0, "zone": "yolo", "yolo": true])
    let patchedFS = fsStream.lastSnap?["full_send"] as? [String: Any]
    check("DashStreamState.patchFullSend: merges confidence fields without dropping model/effort",
          patchedFS?["model"] as? String == "claude-opus-5-5" && patchedFS?["effort"] as? String == "high"
          && (patchedFS?["min_confidence"] as? Double) == 0.0 && patchedFS?["zone"] as? String == "yolo"
          && (patchedFS?["yolo"] as? Bool) == true)
    _ = fsStream.apply(["kind": "heartbeat", "seq": 2, "ts": 105])
    let afterHbFS = fsStream.lastSnap?["full_send"] as? [String: Any]
    check("DashStreamState.patchFullSend: patched fields survive subsequent heartbeat",
          (afterHbFS?["min_confidence"] as? Double) == 0.0 && afterHbFS?["zone"] as? String == "yolo")
    var fsq = FullSendConfQueue()
    let fs1 = fsq.enqueue(valStr: "0.5000", seq: 1, originID: "winA")
    let fs2 = fsq.enqueue(valStr: "0.0000", seq: 1, originID: "winB")
    check("FullSendConfQueue: rapid multi-window saves serialize and coalesce",
          fs1?.gen == 1 && fs2 == nil && fsq.saving && fsq.latestGen == 2 && fsq.hadSuperseded)
    let c1 = fsq.finish(gen: 1, valStr: "0.5000", ok: true, parsed: ["ok": true, "min_confidence": 0.5, "zone": "bold", "yolo": false])
    check("FullSendConfQueue: superseded success still patches snapshots and mirrors local, then advances to queued item",
          c1.shouldPatchSnapshots && c1.localMirrorVal == "0.5000" && !c1.broadcastSuccess && c1.next?.gen == 2 && c1.next?.originID == "winB")
    let c2 = fsq.finish(gen: 2, valStr: "0.0000", ok: false, parsed: ["ok": false, "error": "ssh timeout"])
    check("FullSendConfQueue: failed queued save notifies error with prior confirmed fallback and unlocks superseded windows",
          !c2.shouldPatchSnapshots && c2.notifyError && c2.notifySupersededRollback
          && (c2.fallbackBroadcast?["min_confidence"] as? Double) == 0.5 && c2.next == nil && !fsq.saving)
    let mQueued = fsq.enqueueLocalMirror("0.9000")
    let mNext = fsq.finishLocalMirror(), mDone = fsq.finishLocalMirror()
    check("FullSendConfQueue: local mirror writes serialize without overlapping",
          mQueued == nil && mNext == "0.9000" && mDone == nil && !fsq.localSaving)
    var fsqLocal = FullSendConfQueue()
    _ = fsqLocal.enqueue(valStr: "0.7500", seq: 1, originID: "winA")
    let cLocal = fsqLocal.finish(gen: 1, valStr: "0.7500", ok: true, parsed: ["ok": true, "min_confidence": 0.75], mirrorLocal: false)
    check("FullSendConfQueue: local-only saves do not mark localSaving dirty",
          cLocal.shouldPatchSnapshots && cLocal.localMirrorVal == nil && !fsqLocal.localSaving)
    check("an inherited GREENLIGHT_HOME under this Mac's home goes to a host as its own $HOME, not this Mac's; other paths stay",
          shellPath(homeRelative(NSHomeDirectory() + "/.greenlight")) == "\"$HOME\"/'.greenlight'"
          && homeRelative("~/.greenlight") == "~/.greenlight" && homeRelative("/srv/gl") == "/srv/gl")
    check("System One: changing primary to its fallback swaps the old primary into fallback",
          fallbackAfterPrimaryChange(from: "jev", to: "haiku", fallback: "haiku") == "jev"
          && fallbackAfterPrimaryChange(from: "jev", to: "local", fallback: "haiku") == "haiku")
    let p0: [[String: Any]] = [["name": "a", "state": "working", "step": "ci", "owner": "agent", "action": "fix CI", "agent": ["state": "working", "type": "claude", "tool": "Bash", "input": "make", "last": "On it."]],
                               ["name": "z", "state": "done", "step": "merged", "owner": "nobody"]]
    let p1: [[String: Any]] = [["name": "a", "state": "needs", "step": "review", "owner": "me", "action": "approve it", "agent": ["state": "waiting", "type": "claude", "tool": "Bash", "input": "make", "last": "CI is green. Merge?"]],
                               ["name": "b", "state": "working", "step": "ci", "owner": "agent", "agent": ["state": "working", "type": "codex"]]]
    let f0 = feedDiff(nil, p0), f1 = feedDiff(f0.now, p1), said = f1.lines.map { "\($0.1) \($0.2) \($0.3)" }
    check("verbose: launch's snapshot is the baseline, then moves, agents and last words: \(said)", f0.lines.isEmpty && said == [
        "a move working → needs, ci → review (waits on me) · approve it", "a agent claude waiting on you", "a said CI is green. Merge?",
        "b move on the board: working, ci (waits on agent)", "z move off the board"]
        && f1.lines.first!.0 == .greenlight && f1.lines[1].0 == .agents)
    let work: [[String: Any]] = [["name": "a", "state": "working", "step": "ci", "owner": "agent", "agent": ["state": "working", "type": "claude", "tool": "Edit", "input": "x.go", "last": "On it."]]]
    let wl = feedDiff(feedDiff(nil, p0).now, work).lines.map { "\($0.1) \($0.2) \($0.3)" }
    check("verbose: a working agent's new tool call, and nothing else that stayed put: \(wl)", wl == ["a call Edit(x.go)", "z move off the board"])
    let fd = Feed()
    fd.add(.chief, "C", .think, "Check "); fd.add(.chief, "C", .think, "CI."); fd.add(.chief, "C", .status, "Thinking"); fd.add(.chief, "C", .status, "Thinking")
    fd.add(.chief, "C", .call, "  "); (0..<(Feed.cap + 5)).forEach { _ in fd.add(.agents, "a", .said, "hi") }
    check("verbose: thinking streams into one line, a status isn't repeated, blanks dropped, the newest \(Feed.cap) kept",
          fd.lines.count == Feed.cap && fd.lines.allSatisfy { $0.src == .agents } && { let g = Feed(); g.add(.chief, "C", .think, "Check "); g.add(.chief, "C", .think, "CI.")
              g.add(.chief, "C", .status, "Thinking"); g.add(.chief, "C", .status, "Thinking"); g.add(.chief, "C", .call, " "); g.only = .agents
              return g.lines.map(\.text) == ["Check CI.", "Thinking"] && g.shown.isEmpty }())
    let t0 = Date(timeIntervalSince1970: 1_000_000), br = Run("q")
    check("byline: nothing yet is nothing, not filler", byline(br, now: t0, lead: false) == "" && { br.status = "Mulling…"; br.thinking = true; return byline(br, now: t0, lead: true) == "Thinking" }())
    br.steps = [Step(id: "a", title: "Read SKILL.md", detail: "", ok: true, start: t0, end: t0 + 2), Step(id: "b", title: "Ran gh pr list", detail: "", ok: false, start: t0 + 2, end: t0 + 5),
                Step(id: "c", title: "Ran greenlight.py scan", detail: "", start: t0 + 5)]
    check("byline: the running step, the steps done and failed, the latest finished (✗ when it failed): \(byline(br, now: t0 + 6, lead: true))",
          byline(br, now: t0 + 6, lead: true) == "Ran greenlight.py scan · 2 steps done, 1 failed · ✗ Ran gh pr list"
          && byline(br, now: t0 + 6, lead: false) == "✗ Ran gh pr list")
    br.steps[2].ok = true; br.steps[2].end = t0 + 9; br.status = "Writing a reply"; br.thinking = false
    check("byline: a finished step is what just completed, and the lead moves on: \(byline(br, now: t0 + 9, lead: true))",
          byline(br, now: t0 + 9, lead: true) == "Writing a reply · 3 steps done, 1 failed · ✓ Ran greenlight.py scan")
    br.plan = Plan(done: 2, total: 5, title: "Checking CI", eta: 150, at: t0 + 9); br.thinking = true
    check("byline: the agent's plan and its item on now; its paced time left (coarse) on the card: \(byline(br, now: t0 + 10, lead: true))",
          byline(br, now: t0 + 10, lead: true) == "Checking CI · 2 of 5 tasks done · ✓ Ran greenlight.py scan"  // the stage can't count it down
          && byline(br, now: t0 + 10, lead: false) == "2 of 5 tasks done · about 2 min left · ✓ Ran greenlight.py scan"
          && byline(br, now: t0 + 9 + 151, lead: false) == "2 of 5 tasks done · ✓ Ran greenlight.py scan")  // run past it: no estimate, never a negative one
    br.plan?.eta = nil
    check("byline: no pace, no time left", !byline(br, now: t0 + 10, lead: false).contains("left"))
    br.steps[0].title = String(repeating: "x", count: 60); br.steps[1].end = nil; br.steps[1].ok = nil; br.steps[2].end = t0
    check("byline: a long finished title is cut, so the line stays one glance", byline(br, now: t0 + 10, lead: false).hasSuffix("✓ " + String(repeating: "x", count: 39) + "…"))
    check("byline: time left is never seconds", timeLeft(10) == "under a minute left" && timeLeft(70) == "about a minute left" && timeLeft(400) == "about 7 min left"
          && timeLeft(3000) == "over 20 min left" && timeLeft(0) == nil && timeLeft(-5) == nil)
    check("Chief's [console: mc-…] opens a tab and isn't shown", staged("Here it is.\n[console: mc-ab12]") == Staged(text: "Here it is.", stage: nil, console: "mc-ab12") && staged("Opening [console: mc-a").text == "Opening")
    check("Chief's [open: URL] opens a forge page and isn't shown", staged("Here's the PR.\n[open: https://github.com/acme/widgets/pull/7]")
          == Staged(text: "Here's the PR.", stage: nil, open: URL(string: "https://github.com/acme/widgets/pull/7"))
          && staged("Opening [open: https://gitl").text == "Opening" && staged("Opening [open: https://gitl").open == nil  // still streaming
          && staged("[open: <https://gitlab.com/acme/widgets/-/merge_requests/3>]\n[open: https://github.com/x/y]").open == URL(string: "https://gitlab.com/acme/widgets/-/merge_requests/3"))
    check("[open: …] only sends the browser to http(s) on a forge host",
          forgeURL("http://www.github.com/a/b/issues/1") != nil && forgeURL("HTTPS://GitLab.com/a/b") != nil
          && ["javascript:alert(1)", "file:///etc/passwd", "ssh://github.com/a/b", "https://evil.com/github.com", "https://github.com.evil.com/a",
              "https://me" + "@github.com/a", "https://github.com" + "@evil.com/a", "https://github.com:8443/a", "https://gist.github.com/a", "github.com/a/b", ""]
              .allSatisfy { forgeURL($0) == nil }
          && staged("No.\n[open: https://evil.com/x]") == Staged(text: "No.", stage: nil))
    check("[open: [!3](URL)]: a Markdown link inside opens its URL and leaves nothing behind, streaming or done",
          staged("Here.\n[open: [!3](https://gitlab.com/acme/widgets/-/merge_requests/3)]\nMore.")
              == Staged(text: "Here.\n\nMore.", stage: nil, open: URL(string: "https://gitlab.com/acme/widgets/-/merge_requests/3"))
          && staged("Here. [open: [!3](https://gitl").text == "Here." && staged("Here. [open: [!3](https://gitlab.com/a/b)").text == "Here."
          && staged("[open: [x](https://evil.com/a)]").open == nil)
    check("[open: …] cut off before its ] is hidden but never opens", staged("Looking.\n[open: https://github.com/acme/widgets/pull/7") == Staged(text: "Looking.", stage: nil)
          && staged("[open: [!3](https://github.com/acme/widgets/pull/3)").open == nil && staged("[open: https://github.com/acme/widgets/pull/3 [x]").open == nil)
    let manyLinks = "Opened: [open: " + (1...12).map { "[!\($0)](https://gitlab.com/acme/widgets/-/merge_requests/\($0))" }.joined(separator: ", ") + "\nMore.", reT0 = Date()
    check("[open: …] never backtracks: a dozen links, unclosed, parse at once; a half-typed one is hidden while it streams",
          staged(manyLinks).open == nil && Date().timeIntervalSince(reT0) < 0.5 && staged("Here. [open: [").text == "Here." && staged("Here. [open: [!3").text == "Here.")
    let taskVoice = staged("On it, I'll check back after CI.\n[screen]\nTracking **fix-ci**.\n[task: Check CI | done when: ci_green | links: fix-ci, [#42](https://github.com/acme/repo/pull/42)]\n[task: Follow up Friday | done when: time:2026-12-18T09:00:00Z | source: promise]\n[hexes: fix-ci]")
    let manyTasks = "On it.\n[task: " + (1...12).map { "[!\($0)](https://gitlab.com/acme/widgets/-/merge_requests/\($0))" }.joined(separator: ", ") + "\nMore.", taskT0 = Date()
    check("[task: …] hidden on marker lines in chat and voice (single, multiple, malformed, streaming, nested links), inline prose and code kept",
          staged("On it.\nOptions: ok | wait\n[task: Fix flaky test | done when: mr_merged | links: fix-flaky]\n[hexes: fix-flaky]")
              == Staged(text: "On it.\nOptions: ok | wait", stage: nil, hexes: ["fix-flaky"])
          && staged("On it.\n[task: A | done when: ci_green] [hexes: fix-flaky]") == Staged(text: "On it.", stage: nil, hexes: ["fix-flaky"])
          && staged("On it.\n[task: Fix flaky").text == "On it."
          && staged("Hi [task: Fix").text == "Hi [task: Fix"
          && staged("Done.\n[task:]\n[task: | done when: bogus]\n[hexes:]").text == "Done."
          && taskVoice.text == "On it, I'll check back after CI." && taskVoice.screen == "Tracking **fix-ci**." && taskVoice.hexes == ["fix-ci"]
          && !taskVoice.shown.contains("[task:") && !spokenSoFar(taskVoice.text).contains("[task:")
          && staged("Use `[task: title | done when: manual]` in replies.").text == "Use `[task: title | done when: manual]` in replies."
          && staged("Example:\n```\n[task: inside fence | done when: manual]\n```").text.contains("[task: inside fence | done when: manual]")
          && staged(manyTasks).text == "On it.\nMore." && Date().timeIntervalSince(taskT0) < 0.5)
    check("projects: a pick is never empty: none, or none still listed, is all; a gone one drops out of the rest",
          livePick(nil, known: ["a"]) == nil && livePick([], known: nil) == nil && livePick([], known: ["a"]) == nil && livePick(["gone"], known: ["a", ""]) == nil
          && livePick(["a", "gone"], known: ["a", ""]) == ["a"] && livePick([""], known: ["a", ""]) == [""] && livePick(["gone"], known: nil) == ["gone"])
    let seedSuite = "gl-test-seed-\(UUID().uuidString)"
    if let d = UserDefaults(suiteName: seedSuite) {
        defer { d.removePersistentDomain(forName: seedSuite) }
        d.set(["pauth"], forKey: "termOnly0"); seedCenterPick(d)
        let carried = d.array(forKey: "centerOnly") as? [String] == ["pauth"]
        d.set(["pmetrics"], forKey: "termOnly0"); seedCenterPick(d)
        let once = d.array(forKey: "centerOnly") as? [String] == ["pauth"]
        d.removeObject(forKey: "centerOnly"); d.removeObject(forKey: "termOnly0"); seedCenterPick(d)
        let all = (d.array(forKey: "centerOnly") as? [String]) == [] && livePick(d.array(forKey: "centerOnly") as? [String], known: nil) == nil
        check("projects: the main Center starts on the pick it shared with its Basement, once; none saved is All, kept as [] so it's never re-seeded",
              carried && once && all)
    }
    let savedProjs: [[String: Any]] = [
        ["id": "p1", "name": "Platform", "repos": ["acme/widgets"], "dirs": ["/notes"]],
        ["id": "p2", "name": "Review", "repos": [String](), "dirs": ["/w/review"]],
    ]
    let sampleTrees: [[String: Any]] = [
        ["project": "acme/widgets", "path": "/w/widgets", "main": true, "agent": "none"],
        ["project": "acme/widgets", "path": "/w/fix", "main": false, "agent": "working"],
        ["project": "octo/greenlight", "path": "/w/greenlight", "main": true, "agent": "none", "cfg": ["name": "Greenlight"]],
        ["project": "octo/greenlight", "path": "/w/feat", "main": false, "agent": "working"],
        ["project": "octo/other", "path": "/w/review", "main": false, "agent": "none"],
        ["project": "octo/other", "path": "/w/loose", "main": false, "agent": "none"],
    ]
    let builtProjs = buildProjectList(saved: savedProjs, trees: sampleTrees, dark: true)
    let byId = { (id: String) in builtProjs.first { $0["id"] as? String == id } }
    check("projects: buildProjectList merges projects.json + .greenlight.json and computes paths, repos and busy",
          builtProjs.count == 4
          && (byId("p1")?["repos"] as? [String]) == ["acme/widgets"]
          && Set(byId("p1")?["paths"] as? [String] ?? []) == ["/w/widgets", "/w/fix"]
          && (byId("p1")?["busy"] as? Int) == 1
          && (byId("pgreenlight")?["name"] as? String) == "Greenlight"
          && (byId("pgreenlight")?["repos"] as? [String]) == ["octo/greenlight"]
          && Set(byId("pgreenlight")?["paths"] as? [String] ?? []) == ["/w/greenlight", "/w/feat"]
          && (byId("pgreenlight")?["busy"] as? Int) == 1
          && (byId("p2")?["paths"] as? [String]) == ["/w/review"]
          && (byId("p2")?["repos"] as? [String]) == []
          && (byId("")?["paths"] as? [String]) == ["/w/loose"]
          && (byId("")?["repos"] as? [String]) == [])
    let fallbackProjs = buildProjectList(saved: savedProjs, trees: [], dark: false, fallback: true)
    check("projects: fallback preserves saved repos/dirs when dash.py trees fails",
          (fallbackProjs.first { $0["id"] as? String == "p1" }?["repos"] as? [String]) == ["acme/widgets"]
          && (fallbackProjs.first { $0["id"] as? String == "p1" }?["color"] as? String) == "#B25000")
    check("projects: dashboard holds snapshot until projectsLoaded for filtered windows, and chip doesn't flash All",
          canShowDashboard(only: nil, projectsLoaded: false)
          && !canShowDashboard(only: ["pgreenlight"], projectsLoaded: false)
          && canShowDashboard(only: ["pgreenlight"], projectsLoaded: true)
          && projectChip(only: ["pgreenlight"], projList: [], projectsLoaded: false).text == ""
          && projectChip(only: nil, projList: [], projectsLoaded: false).text == "All projects"
          && projectChip(only: ["pgreenlight"], projList: builtProjs, projectsLoaded: true).text == "Greenlight"
          && projectChip(only: ["gone"], projList: builtProjs, projectsLoaded: true).text == "All projects")
    check("terminal: hasSavedTermTabs detects non-empty saved layouts for launch preload",
          !hasSavedTermTabs(nil)
          && !hasSavedTermTabs(Data("not json".utf8))
          && !hasSavedTermTabs(Data(#"{"tabs":[]}"#.utf8))
          && hasSavedTermTabs(Data(#"{"tabs":[{"ws":"/w/a","tree":{"s":"mc-1"}}]}"#.utf8)))
    let mainScr = NSRect(x: 0, y: 0, width: 1440, height: 875), right = NSRect(x: 1440, y: 0, width: 2560, height: 1415)
    check("windows: a restored frame stays on a screen that's there, and comes back from one that's gone",
          fitOnScreen(NSRect(x: 1600, y: 200, width: 1280, height: 800), screens: [mainScr, right]) == NSRect(x: 1600, y: 200, width: 1280, height: 800)
          && fitOnScreen(NSRect(x: 1600, y: 200, width: 1280, height: 800), screens: [mainScr]) == NSRect(x: 80, y: 37.5, width: 1280, height: 800)
          && fitOnScreen(NSRect(x: -5000, y: 0, width: 3000, height: 2000), screens: [mainScr]) == mainScr
          && fitOnScreen(NSRect(x: 1400, y: 100, width: 800, height: 600), screens: [mainScr]) == NSRect(x: 320, y: 137.5, width: 800, height: 600)  // 40pt of its bar on screen
          && fitOnScreen(NSRect(x: 1300, y: 100, width: 800, height: 600), screens: [mainScr]) == NSRect(x: 1300, y: 100, width: 800, height: 600)
          && fitOnScreen(NSRect(x: 100, y: 870, width: 800, height: 600), screens: [mainScr]) != NSRect(x: 100, y: 870, width: 800, height: 600)  // bar above the top
          && fitOnScreen(NSRect(x: 5, y: 5, width: 10, height: 10), screens: []) == NSRect(x: 5, y: 5, width: 10, height: 10))
    check("windows: a saved frame is read as saved, not rescaled onto another screen",
          savedFrame("70 90 1300 900 0 0 1728 1084 ") == NSRect(x: 70, y: 90, width: 1300, height: 900)
          && savedFrame("-960 -578 1000 700 0 0 1728 1084") == NSRect(x: -960, y: -578, width: 1000, height: 700)
          && savedFrame(nil) == nil && savedFrame("") == nil && savedFrame("1 2 3") == nil && savedFrame("0 0 0 0 0 0 1 1") == nil)
    check("windows: a new window cascades off the one you're in, at least its minimum and inside that screen",
          cascadeFrame(NSRect(x: 100, y: 100, width: 800, height: 600), min: NSSize(width: 480, height: 520), in: mainScr) == NSRect(x: 130, y: 70, width: 800, height: 600)
          && cascadeFrame(NSRect(x: 100, y: 300, width: 900, height: 420), min: NSSize(width: 480, height: 520), in: mainScr) == NSRect(x: 130, y: 170, width: 900, height: 520)  // a view window's size: grown to L1's
          && cascadeFrame(mainScr, min: NSSize(width: 480, height: 520), in: mainScr) == mainScr  // from a full-screen one: stays on it
          && cascadeFrame(NSRect(x: 1700, y: 300, width: 800, height: 600), min: .zero, in: right) == NSRect(x: 1730, y: 270, width: 800, height: 600)  // the second monitor's
          && cascadeFrame(NSRect(x: 3700, y: 10, width: 800, height: 600), min: .zero, in: right) == NSRect(x: 3200, y: 0, width: 800, height: 600)
          && cascadeFrame(NSRect(x: 0, y: 0, width: 10, height: 10), min: NSSize(width: 20, height: 20), in: nil) == NSRect(x: 30, y: -40, width: 20, height: 20))
    check("windows: a floor switch hands the next floor the same frame, grown only to its minimum from the top-left",
          sharedFrame(NSRect(x: 100, y: 100, width: 1300, height: 900), min: NSSize(width: 801, height: 520)) == NSRect(x: 100, y: 100, width: 1300, height: 900)
          && sharedFrame(NSRect(x: 1700, y: 300, width: 900, height: 600), min: NSSize(width: 801, height: 520)) == NSRect(x: 1700, y: 300, width: 900, height: 600)  // a second monitor's: stays there
          && sharedFrame(NSRect(x: 100, y: 300, width: 600, height: 400), min: NSSize(width: 801, height: 520)) == NSRect(x: 100, y: 180, width: 801, height: 520)  // the title bar stays put
          && sharedFrame(mainScr, min: NSSize(width: 801, height: 520)) == mainScr
          && sharedFrame(NSRect(x: 1400, y: 30, width: 300, height: 160), min: NSSize(width: 801, height: 520), in: mainScr) == NSRect(x: mainScr.maxX - 801, y: mainScr.minY, width: 801, height: 520)  // grown at a corner: back on its screen
          && sharedFrame(NSRect(x: 1400, y: 30, width: 900, height: 600), min: NSSize(width: 801, height: 520), in: mainScr) == NSRect(x: 1400, y: 30, width: 900, height: 600))  // not grown: left where you put it
    do {  // two full-screen floors on two monitors, each one's floor switch making a share: the first guest, still up, isn't left bare
        let app = App(), look = ChromeLook()
        func floor(_ at: String) -> FloorWindow {
            let w = FloorWindow(contentRect: NSRect(x: 0, y: 0, width: 900, height: 600), styleMask: [.titled, .closable, .miniaturizable, .resizable],
                                backing: .buffered, defer: false)
            w.isReleasedWhenClosed = false
            let s = FloorState(); s.at = at; s.project = at
            floorBar(w, Floors(s: s, look: look, go: { _ in })); return w
        }
        let hostA = floor("greenlight"), guestA = floor("basement"), hostB = floor("greenlight"), guestB = floor("basement")
        let bar = { (w: NSWindow) in w.standardWindowButton(.closeButton)?.superview?.superview }
        let barState = { (w: NSWindow) in app.floorViews(w).map { ($0.bar.rootView.s, $0.chip.rootView.s) } }
        let hostAOwn = barState(hostA)
        app.joinShare(guestA, host: hostA); guestA.orderFront(nil)
        let bareA = guestA.guest && bar(guestA)?.isHidden == true && guestA.styleMask.contains(.fullSizeContentView)
            && barState(hostA)?.0 === barState(guestA)?.0
        app.joinShare(guestB, host: hostB)
        let backA = guestA.isVisible && !guestA.guest && bar(guestA)?.isHidden == false && !guestA.styleMask.contains(.fullSizeContentView)
            && barState(hostA)?.0 === hostAOwn?.0 && barState(hostA)?.1 === hostAOwn?.1
        let bareB = guestB.guest && bar(guestB)?.isHidden == true && app.fsShare?.guest === guestB
        app.leaveShare(); for w in [hostA, guestA, hostB, guestB] { w.orderOut(nil) }
        check("windows: a share taken over by another monitor's gives its guest, still up, its own title bar back (bare first \(bareA), back \(backA), new one bare \(bareB))",
              bareA && backA && bareB)
    }
    check("dwim: only words dwim.py knows leave the Chief path", dwimCandidate("park the two auth ones") && dwimCandidate("Kick off CI fixes on the red ones")
          && dwimCandidate("hold #42") && dwimCandidate("don't merge #42") && dwimCandidate("unpark billing") && dwimCandidate("fix the merge conflicts on search")
          && dwimCandidate("fix for CI #42") && dwimCandidate("put #42 on ice")
          && !dwimCandidate("what's on fire?") && !dwimCandidate("merge #42") && !dwimCandidate("parking lot ideas") && !dwimCandidate("")
          && !dwimCandidate("park\nthe auth ones") && voiceCommand("Undo that.") == .undo && voiceCommand("undo #42") == nil && voiceCommand("cancel #42") == nil && voiceCommand("undo the deploy") == nil)
    check("dwim: snapshot facts trimmed for dwim.py", dwimPucks([["name": "a", "page": ["big": 1], "agent": ["state": "working", "last": "x"]]]).first.map {
        $0["page"] == nil && ($0["agent"] as? [String: String]) == ["state": "working"] && $0["name"] as? String == "a" } == true)
    check("dwim: scope excludes other projects", dwimScopedPucks([["name": "a", "path": "/a", "repo": "A"], ["name": "b", "path": "/b", "repo": "B"]], #"{"paths":["/a"],"repos":["A"]}"#).count == 1)
    let twoRefs: [[String: Any]] = [["name": "other-fix", "path": "/o", "repo": "other", "mr": ["ref": "!21"]],
                                    ["name": "app-fix", "path": "/a", "repo": "app", "mr": ["ref": "!21"]],
                                    ["name": "other-only", "path": "/p", "repo": "other"]]
    let appWindow = #"{"paths":["/a"],"repos":["app"]}"#
    check("hexes: in a window, a ref two projects share lights the window's; a name only another project has still lights; no window: as before",
          resolveHexes(["!21"], twoRefs, scope: appWindow) == ["app-fix"] && resolveHexes(["other-only"], twoRefs, scope: appWindow) == ["other-only"]
          && resolveHexes(["!21"], twoRefs, scope: nil) == ["other-fix"])
    check("dwim: queued fallback shows only the user's words", Core.Queued(text: "(routing note)\npark #42", shown: "park #42").display == "park #42")
    let firstToast = DwimToast(text: "Hold A", applying: true), secondToast = DwimToast(text: "Hold B", applying: true)
    var finishedFirst = firstToast; finishedFirst.applying = false; finishedFirst.undo = "undo-a"
    check("dwim: each quick action keeps its own Undo", keepingToast(keepingToast([firstToast], secondToast), finishedFirst) == [finishedFirst, secondToast])
    let toastCore = Core(session: -9001); var firstSeen = 0, secondSeen = 0
    toastCore.show(firstToast, for: nil, onToast: { _ in firstSeen += 1 })
    toastCore.show(secondToast, for: nil, onToast: { _ in secondSeen += 1 })
    toastCore.show(finishedFirst, for: nil)
    check("dwim: concurrent palette actions keep separate toast listeners", firstSeen == 2 && secondSeen == 1)
    var inFlightUndo = finishedFirst; inFlightUndo.undoing = true
    check("dwim: repeated Undo waits for the first request", canBeginDwimUndo(finishedFirst) && !canBeginDwimUndo(inFlightUndo))
    var planGate = DwimPlans(); let cancelledPlan = planGate.begin("hold #42"); let cancelledText = planGate.cancel(); let activePlan = planGate.begin("park #42")
    check("dwim: Stop and Clear invalidate an in-flight plan", cancelledText == ["hold #42"] && !planGate.finish(cancelledPlan) && planGate.finish(activePlan))
    let stopCore = Core(session: -9002), stoppingChief = Run("Chief answer")
    let stopPlan = stopCore.plans.begin("hold #42")
    stoppingChief.stopping = true; stopCore.run = stoppingChief; stopCore.stop()
    check("dwim: Stop invalidates a plan while Chief is active", !stopCore.plans.finish(stopPlan))
    try? FileManager.default.removeItem(at: stopCore.transcriptFile)
    check("dwim: failed Undo reply keeps its retry control", dwimUndoReply("", 1) == nil && dwimUndoReply("{}", 0) == nil
          && dwimUndoReply(#"{"ok":true,"undone":["a"],"kept":[]}"#, 0) != nil)
    check("dwim: lost apply reply retains a known Undo id", dwimApplyReply("", failure: "lost", recovery: "abc123abc123")["undo"] as? String == "abc123abc123"
          && dwimApplyReply(#"{"undo":null,"errors":["can't record Undo"]}"#, failure: "lost", recovery: "abc123abc123")["undo"] is NSNull)
    check("dwim: mixed bulk notice names skipped targets", dwimSkipped(["skipped": [["ws": "billing", "why": "agent working"]]]) == " Skipped billing: agent working.")
    let wsCard = workspaceSpec(["name": "mr-5339", "state": "needs", "why": "approve it", "step": "review_bot", "action": "assign the bot", "goal": "",
                                "mr": ["ref": "!5339", "title": "receipts", "pipeline": "failed", "draft": false]])
    check("focus: the stage's card for the workspace you switched to",
          wsCard["title"] as? String == "mr-5339" && (wsCard["items"] as? [[String: String]])?.map { $0["label"]! } == ["!5339 receipts", "Needs you", "Next: review bot"]
          && (wsCard["items"] as? [[String: String]])?.first?["detail"] == "CI failed")
    check("focus: Chief's BOARD is the window's worktrees and their repos, so a workspace made since is on it",
          focusScope(["paths": ["/w/a"], "repos": ["greenlight"]]) == #"{"paths":["\/w\/a"],"repos":["greenlight"]}"#
          && focusScope(["paths": ["/w/a"]]) == #"{"paths":["\/w\/a"],"repos":[]}"# && focusScope(["view": "overview"]) == nil)
    check("focus: Chief hears which window and workspace you were in",
          focusLine(terminal: 2, project: "Platform", ["name": "mr-5339", "path": "/w/mr-5339", "mr": "!5339"]) == "a Basement terminal window showing Platform, on the tab for workspace mr-5339 (/w/mr-5339, !5339)"
          && focusLine(terminal: nil, project: "", ["page": "acme/mr-5339", "view": "overview"]) == "the dashboard, with workspace acme/mr-5339 open"
          && focusLine(terminal: nil, project: "", ["view": "list"]) == "the dashboard (list)")
    do {  // the Keychain cache, on a fake Keychain: what a launch reads again, and what a failed save keeps
        let real = keychainOps, acct = "greenlight-selftest"
        var item: String?, reads = 0, adds = 0, readFails: OSStatus?, updateFails: OSStatus?, addFails: OSStatus?, deleteFails: OSStatus?
        func mine(_ q: CFDictionary) -> Bool { (q as NSDictionary)[kSecAttrAccount as String] as? String == acct }  // other accounts go to the real Keychain
        func value(_ d: CFDictionary) -> String? { ((d as NSDictionary)[kSecValueData as String] as? Data).map { String(decoding: $0, as: UTF8.self) } }
        var fake = real
        fake.copy = { q, out in
            guard mine(q) else { return real.copy(q, out) }
            reads += 1
            if let st = readFails { return st }
            guard let item else { return errSecItemNotFound }
            out?.pointee = Data(item.utf8) as CFData
            return errSecSuccess
        }
        fake.update = { q, v in
            guard mine(q) else { return real.update(q, v) }
            if let st = updateFails { return st }
            guard item != nil else { return errSecItemNotFound }
            item = value(v); return errSecSuccess
        }
        fake.add = { q, out in
            guard mine(q) else { return real.add(q, out) }
            if let st = addFails { return st }
            guard item == nil else { return errSecDuplicateItem }
            item = value(q); adds += 1; return errSecSuccess
        }
        fake.delete = { q in
            guard mine(q) else { return real.delete(q) }
            if let st = deleteFails { return st }
            guard item != nil else { return errSecItemNotFound }
            item = nil; return errSecSuccess
        }
        func relaunch() { keyLock.lock(); keys[acct] = nil; keyLock.unlock() }
        keyLock.lock(); keychainOps = fake; keyLock.unlock(); relaunch()
        let missing = [keychain(acct), keychain(acct)], missingReads = reads
        addFails = errSecInteractionNotAllowed
        let refusedFirst = keychain(acct, set: "sk-0"), afterRefusedFirst = keychain(acct), refusedFirstItem = item, refusedFirstReads = reads
        addFails = nil
        let first = keychain(acct, set: "sk-1"), firstItem = item
        relaunch(); readFails = errSecUserCanceled; reads = 0
        let denied = [keychain(acct), keychain(acct)], deniedReads = reads
        relaunch(); readFails = errSecAuthFailed; reads = 0
        let refused = [keychain(acct), keychain(acct)]
        let second = keychain(acct, set: "sk-2"), afterSet = keychain(acct), setReads = reads  // the refused read only: the set is cached
        relaunch(); readFails = errSecInteractionNotAllowed; reads = 0
        let locked = [keychain(acct), keychain(acct)], lockedReads = reads
        readFails = nil
        let unlocked = [keychain(acct), keychain(acct)], unlockedReads = reads
        updateFails = errSecInteractionNotAllowed; reads = 0  // add and delete would work: a refused update mustn't fall back to them
        let badSave = keychain(acct, set: "sk-rejected"), afterBadSave = item
        updateFails = nil; deleteFails = errSecInteractionNotAllowed
        let badRemove = keychain(acct, set: ""), afterBadRemove = item, kept = keychain(acct), keptReads = reads  // still cached: no read
        deleteFails = nil; reads = 0
        let removed = keychain(acct, set: ""), afterRemove = keychain(acct), removeReads = reads
        keyLock.lock(); keys[acct] = nil; keychainOps = real; keyLock.unlock()
        check("keychain: a first key is added (a refused add saves and caches nothing), a denied read isn't asked again until the key is set, a locked one is read again, then cached",
              missing == [nil, nil] && missingReads == 1 && refusedFirst == nil && afterRefusedFirst == nil && refusedFirstItem == nil && refusedFirstReads == 1
              && first == "sk-1" && firstItem == "sk-1" && adds == 1
              && denied == [nil, nil] && deniedReads == 1 && refused == [nil, nil] && second == "sk-2" && afterSet == "sk-2" && setReads == 1 && adds == 1
              && locked == [nil, nil] && lockedReads == 2 && unlocked == ["sk-2", "sk-2"] && unlockedReads == 3)
        check("keychain: a refused save or remove keeps the saved and the cached key; a removal sticks",
              badSave == nil && afterBadSave == "sk-2" && badRemove == nil && afterBadRemove == "sk-2" && kept == "sk-2" && keptReads == 0
              && removed == "" && afterRemove == nil && item == nil && removeReads == 0)
    }
    // Config helpers: safeJSON, shellPath, shellQuote, paneWhere, remoteArgv, Theme, harnessOf, RulesStore, Diag, ssh
    check("config: safeJSON preserves valid JSON objects and falls back cleanly",
          safeJSON(#"{"ok":true,"n":1}"#).contains("\"ok\":true")
          && safeJSON("not json", fallback: ["a": 1]) == #"{"a":1}"#
          && safeJSON("[1,2]", fallback: [:]) == "{}")
    check("config: shellQuote escapes single quotes safely",
          shellQuote("plain") == "'plain'" && shellQuote("a'b") == "'a'\\''b'")
    check("config: runsScripts: workspaces, the home and @local can be asked how a turn ended; another @host can't",
          runsScripts("/w/ok") && runsScripts("") && runsScripts("@local") && runsScripts("@" + host) && (host == "devbox-other" || !runsScripts("@devbox-other")) && (host == "localhost" || !runsScripts("@localhost")))
    do {  // each host's pane states are published once: the other fetch's publish doesn't replay them
        var srv: [String: Any]? = ["trees": [["path": "/srv/a"]], "panes": ["mc-srv": ["state": "working"]]]
        var mac: [String: Any]? = ["trees": [["path": "/mac/a"]], "panes": ["mc-mac": ["state": "working"]]]
        let first = treesToPublish(server: &srv, local: &mac, merge: true, primaryHost: "devbox")
        srv = ["trees": [["path": "/srv/a"]], "panes": ["mc-srv": ["state": "done"]]]  // the next refresh: the server answers first
        let second = treesToPublish(server: &srv, local: &mac, merge: true, primaryHost: "devbox")
        let panesOf = { (o: [String: Any]?) in ((o?["panes"] as? [String: Any]) ?? [:]).keys.sorted() }
        var only: [String: Any]? = ["trees": [], "panes": ["mc-1": ["state": "done"]]], none: [String: Any]? = nil
        let single = treesToPublish(server: &only, local: &none, merge: false, primaryHost: "local")
        check("config: treesToPublish sends each host's pane states once, never the other host's stale ones; trees stay merged",
              panesOf(first) == ["mc-mac", "mc-srv"] && panesOf(second) == ["mc-srv"]
              && ((second?["panes"] as? [String: Any])?["mc-srv"] as? [String: Any])?["state"] as? String == "done"
              && ((second?["trees"] as? [[String: Any]]) ?? []).count == 2 && panesOf(single) == ["mc-1"] && only?["panes"] == nil
              && panesOf(treesToPublish(server: &srv, local: &mac, merge: true, primaryHost: "devbox")) == [])  // a failed fetch republishes none
        let t0 = Date(), tree: [String: Any] = ["trees": [["path": "/srv/a"]], "panes": ["mc-srv": ["state": "done"]]]
        var r = PaneReplay()
        r.add(["mc-srv": ["state": "working"]], now: t0); r.add(["mc-mac": ["state": "working"]], now: t0.addingTimeInterval(1))
        let both = panesOf(r.replay(tree, now: t0.addingTimeInterval(3))), old = panesOf(r.replay(tree, now: t0.addingTimeInterval(40)))
        r.start()  // the next refresh began; a page loading before it publishes gets the trees only
        let inFlight = r.replay(tree, now: t0.addingTimeInterval(41))
        r.add(["mc-mac": ["state": "working"]], now: t0.addingTimeInterval(50)); r.add(nil, now: t0.addingTimeInterval(54)); r.add([String: Any](), now: t0.addingTimeInterval(55))
        let afterEmpty = panesOf(r.replay(tree, now: t0.addingTimeInterval(56)))  // 6 s after the states came: empty publishes don't refresh them
        r.add(["mc-srv": ["state": "done"]], now: t0.addingTimeInterval(57))  // the server's answer, 7 s after the Mac's
        let lateHost = panesOf(r.replay(tree, now: t0.addingTimeInterval(57)))  // dated by the Mac's: nothing stale rides along
        check("config: PaneReplay gives a loading page both hosts' fresh states, never stale ones or the last refresh's",
              both == ["mc-mac", "mc-srv"] && old == [] && panesOf(inFlight) == [] && ((inFlight?["trees"] as? [[String: Any]]) ?? []).count == 1
              && afterEmpty == [] && lateHost == [] && r.replay(nil) == nil)
    }
    do {  // splits drained while a window hadn't loaded: each open window's first load gets them all, a reload none
        let now = Date(), ms = now.timeIntervalSince1970 * 1000
        func split(_ s: String, _ ts: Double) -> [String: Any] { ["op": "split", "session": s, "ts": ts] }
        func sessions(_ e: [[String: Any]]) -> [String] { e.compactMap { $0["session"] as? String } }
        var r = PaneReplay()
        r.hold([split("mc-new", ms - 1000), split("mc-old", ms - 301_000)], open: [])  // no window yet: held
        r.hold(nil, open: [])
        let a = sessions(r.takeHeld(for: 0, open: [0, 2], now: now)), aReload = r.takeHeld(for: 0, open: [0, 2], now: now)
        r.hold([split("mc-mid", ms)], open: [0, 2])  // window 2 still loading: held for it (0 took it live)
        let b = sessions(r.takeHeld(for: 2, open: [0, 2], now: now))  // the window still loading when 0 took them
        r.hold([split("mc-live", ms)], open: [0, 2])  // every open window loaded: delivered live, never held
        let late = r.takeHeld(for: 3, open: [0, 2, 3], now: now)  // every open window had them: dropped
        r.forget(2, open: [0, 3]); r.hold([split("mc-next", ms)], open: [0, 2, 3])
        let reused = sessions(r.takeHeld(for: 2, open: [0, 2, 3], now: now))  // a closed window's id back as a new window: its first load
        r.hold([split("mc-gone", ms)], open: [0, 2, 3, 4]); r.forget(4, open: [0, 2, 3])  // the one it was held for closed unloaded
        let after = r.takeHeld(for: 5, open: [0, 2, 3, 5], now: now)
        var lone = PaneReplay()  // the only window closes before it loads: no window left, the next one to load gets them
        lone.hold([split("mc-wait", ms)], open: [7]); lone.forget(7, open: [])
        let next = sessions(lone.takeHeld(for: 8, open: [8], now: now))
        check("config: PaneReplay gives held splits to each window's first load (never expired ones), a reload none, then drops them",
              a == ["mc-new"] && aReload.isEmpty && b == ["mc-new", "mc-mid"] && late.isEmpty && reused == ["mc-next"] && after.isEmpty && next == ["mc-wait"]
              && r.replay(["trees": [], "pane_events": [["op": "split"]]])?["pane_events"] == nil)
    }
    do {  // one host's payload after a fetch or a frame: never an older listing over a newer one, never a drained split lost
        let cur: [String: Any] = ["trees": [["path": "/w/a"], ["path": "/w/new"]], "listOk": true, "listedAt": 200]
        let older = #"{"trees": [{"path": "/w/a"}], "listOk": true, "listedAt": 190, "pane_events": [{"op": "split", "session": "mc-s"}]}"#
        let newer = #"{"trees": [{"path": "/w/a"}], "listOk": true, "listedAt": 300}"#, legacy = #"{"trees": [], "listOk": true}"#
        func paths(_ o: [String: Any]?) -> [String] { ((o?["trees"] as? [[String: Any]]) ?? []).compactMap { $0["path"] as? String } }
        func parse(_ j: String) -> [String: Any] { ((try? JSONSerialization.jsonObject(with: Data(j.utf8))) as? [String: Any]) ?? [:] }
        func splits(_ o: [String: Any]?) -> Int { (o?["pane_events"] as? [[String: Any]])?.count ?? 0 }
        let lateFrame = afterFetch(cur, got: parse(older), frameNewer: true), slowList = afterFetch(cur, got: parse(older), frameNewer: false)
        let postOp = afterFetch(cur, got: parse(newer), frameNewer: true)  // a tree op's fetch listed after a frame that landed first
        let failed = afterFetch(cur, got: parsedTrees("Traceback"), frameNewer: false), failedLate = afterFetch(cur, got: parsedTrees(""), frameNewer: true)
        let olderFrame = newerTrees(parse(older), over: cur), newerFrame = newerTrees(parse(newer), over: cur)
        let lateFetch = afterFetch(cur, got: ["trees": [], "listedAt": 100, "pane_events": [["op": "split"]]], frameNewer: true)
        check("config: afterFetch/newerTrees keep the newest listing, mark a failed fetch stale and deliver a dropped payload's splits",
              paths(lateFrame) == ["/w/a", "/w/new"] && splits(lateFrame) == 1  // listed before the frame: the frame's, the fetch's splits
              && paths(slowList) == ["/w/a", "/w/new"] && splits(slowList) == 1
              && paths(postOp) == ["/w/a"]  // listed after it: the fetch's, however they landed
              && failed?["listOk"] as? Bool == false && paths(failed) == ["/w/a", "/w/new"]
              && failedLate?["listOk"] as? Bool == true  // a failure after a newer frame leaves the frame's listing as it was
              && paths(olderFrame) == ["/w/a", "/w/new"] && splits(olderFrame) == 1 && paths(newerFrame) == ["/w/a"]
              && paths(newerTrees(["trees": [], "listedAt": 50], over: cur)) == []  // its clock stepped back a minute: taken, never frozen
              && paths(lateFetch) == ["/w/a", "/w/new"] && splits(lateFetch) == 1  // listed over 60 s before a frame that landed first
              && paths(afterFetch(cur, got: parse(legacy), frameNewer: true)) == [] && afterFetch(nil, got: nil, frameNewer: false) == nil
              && parsedTrees(#"{"trees": []}"#) != nil && parsedTrees("[1]") == nil)
    }
    check("config: paneWhere validates @host and absolute paths without ..",
          paneWhere("@devbox")?.host == "devbox" && paneWhere("@bad host") == nil
          && paneWhere("/w/ok")?.cwd == "/w/ok" && paneWhere("/w/../etc") == nil && paneWhere("")?.cwd == "")
    check("config: remoteArgv routes local vs ssh host",
          remoteArgv("echo 1", on: "local").0.hasPrefix("/") && remoteArgv("echo 1", on: "devbox").0 == "/usr/bin/ssh"
          && remoteArgv("echo 1", on: "devbox").1.contains("devbox"))
    check("config: Theme blends, dark detection, state colors, fonts, models and effortName",
          themes[0].dark && !themes.first(where: { $0.name == "GitHub Light" })!.dark
          && named("missingKey", "Nord").name == "Nord" && harnessOf("claude-opus-5-5") == "claude"
          && harnessOf("gemini-4-neon-high") == "agy" && harnessOf("codex") == "codex"
          && harnessOf("gpt-6-luna") == "codex" && harnessOf("o4-mini") == "codex"
          && harnessOf("gpt-oss-120b-medium") == "agy" && harnessOf("agy:claude-opus-5-5-high") == "agy"
          && routeModel("agy:claude-opus-5-5-high").harness == "agy" && routeModel("agy:claude-opus-5-5-high").id == "claude-opus-5-5-high"
          && routeModel("mystery-7").harness == "claude" && routeModel("mystery-7").id == "mystery-7"
          && modelSupportsEffort("claude-opus-5-5") && modelSupportsEffort("codex") && modelSupportsEffort("gpt-6-luna")
          && modelSupportsEffort("agy") && !modelSupportsEffort("gemini-4-neon-high")
          && llmInvocation("hi", model: "claude-haiku-5-5").args.contains("--tools")
          && llmInvocation("hi", model: "gpt-6-luna", effort: "max").args.contains("model_reasoning_effort=high")
          && llmInvocation("hi", model: "claude-haiku-5-5").args.contains("--safe-mode")
          && llmInvocation("hi", model: "gpt-6-luna").args.contains("shell_tool") && llmInvocation("hi", model: "gpt-6-luna").args.contains("--json")
          && llmInvocation("hi", model: "gpt-6-luna").args.joined(separator: " ").contains("-s read-only")
          && llmInvocation("hi", model: "gpt-6-luna").shell.hasPrefix(#"d=$(mktemp -d)"#)
          && toollessReply("codex", #"{"item":{"type":"command_execution"}}"# + "\n" + #"{"type":"turn.completed"}"#) == ""
          && toollessReply("codex", #"{"type":"","item":{"type":"command_execution"}}"# + "\n"
                           + #"{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}"# + "\n" + #"{"type":"turn.completed"}"#) == ""
          && !isLimitErrorText(toollessFailureText("codex", out: #"{"type":"item.completed","item":{"type":"agent_message","text":"HTTP 429"#, err: ""))
          && llmInvocation("hi", model: "gpt-6-luna").shell.contains(shellQuote(#"permissions.none.filesystem={":minimal"="none"}"#))
          && llmInvocation("hi", model: "agy:claude-sonnet-5-5-low").harness == "agy"
          && llmInvocation("hi", model: "agy:claude-sonnet-5-5-low").args.joined(separator: " ").contains("run_command(*)")
          && toollessReply("codex", #"{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}"# + "\n" + #"{"type":"turn.completed"}"#) == "ok"
          && toollessReply("codex", #"{"type":"item.started","item":{"type":"command_execution"}}"# + "\n"
                           + #"{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}"# + "\n" + #"{"type":"turn.completed"}"#) == ""
          && toollessReply("codex", #"{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}"#) == ""
          && toollessReply("agy", #"{"event":"step_update","step_update":{"step_type":"tool"}}"# + "\n"
                           + #"{"event":"result","result":{"status":"SUCCESS","response":"ok"}}"#) == ""
          && toollessReply("claude", "plain") == "plain"
          && !isLimitErrorText(toollessFailureText("codex", out: #"{"type":"item.completed","item":{"type":"agent_message","text":"You've hit your usage limit"}}"#, err: ""))
          && isLimitErrorText(toollessFailureText("codex", out: #"{"type":"turn.failed","error":{"message":"You've hit your usage limit"}}"#, err: ""))
          && isLimitErrorText(toollessFailureText("codex", out: "", err: "HTTP 429 Too Many Requests"))
          && isAuthErrorText("error: authentication failed or timed out")
          && !isAuthErrorText("fatal: Authentication failed for 'https://github.com/o/r.git/'")
          && parseAgyStreamResult("{\"event\":\"result\",\"result\":{\"status\":\"SUCCESS\",\"response\":\"ok\"}}") == "ok"
          && parseAgyStreamResult("{\"event\":\"result\",\"result\":{\"status\":\"ERROR\",\"response\":\"no\"}}") == ""
          && effortName("xhigh") == "Extra high" && effortName("low") == "Low"
          && !fontChoices.isEmpty && !models.isEmpty && !accents.isEmpty)
    check("toolless: a plain quota or sign-in line at exit 0 is no tool step; a host run's stdout and stderr split at its mark",
          !toollessExitTookTool("codex", "HTTP 429 Too Many Requests") && toollessTookTool("codex", "HTTP 429 Too Many Requests")
          && !toollessExitTookTool("codex", "warning: config file ignored\nNot logged in \u{00B7} Please run /login")
          && !toollessExitTookTool("agy", "HTTP 429 Too Many Requests")
          && toollessExitTookTool("codex", #"{"type":"item.started","item":{"type":"command_execution"}}"#)
          && toollessExitTookTool("codex", "noise\n" + #"{"type":"thread.started","thread_id":"t"}"#)
          && isAuthErrorText(toollessFailureText("codex", out: "Not logged in \u{00B7} Please run /login", err: ""))
          && hostCLISplit("a\nb\n\nM\nerr\n", mark: "M") == ("a\nb\n", "err\n") && hostCLISplit("\nM\n", mark: "M") == ("", "")
          && hostCLISplit("lost", mark: "M") == ("lost", "") && hostCLISplit("M\nerr", mark: "M") == ("", "err"))
    _ = (StatusInk.needs, StatusInk.yourMove, StatusInk.working, StatusInk.crashed, StatusInk.queued, StatusInk.done,
         StatusInk.needsInk, StatusInk.crashedInk, StatusInk.workingInk, bg, fg, card, surface, line, edge, dim, sub, bubble, accent,
         sys(size: 13), sys(size: 13, design: .monospaced), sys(size: 13, face: "Menlo"), chatFace(size: 13))
    check("config: three accents (§2.3); an old swatch migrates to the nearest, the theme's own to Signal",
          accents.map(\.id) == ["signal", "teal", "graphite"] && migratedAccent("2AC3DE") == "teal" && migratedAccent("7aa2f7") == "teal"
          && migratedAccent("BD93F9") == "teal" && migratedAccent("9ECE6A") == "signal" && migratedAccent("F5A524") == "signal" && migratedAccent(nil) == "signal")
    check("config: appearance is one setting for every window: System leaves NSApp's own, Light and Dark override it",
          App.appearances.map(\.0) == ["auto", "light", "dark"] && Floors.levels.map(\.1) == ["Center", "Basement", "Pipe"])
    ud.set("gemini-4-neon", forKey: "testSavedModel")
    check("config: savedModel migrates legacy gemini-4-neon id", savedModel("testSavedModel", fallback: "codex") == "gemini-4-neon-medium")
    do {
        // ModelManufacturer, baked-effort splitting, modelIcon, nearestEffort, and buildModelCatalog
        check("config: ModelManufacturer.of classifies Anthropic, OpenAI, Google, and Other models",
              ModelManufacturer.of("claude-opus-5-5") == .anthropic
              && ModelManufacturer.of("claude") == .anthropic
              && ModelManufacturer.of("agy:claude-opus-5-5-high") == .anthropic
              && ModelManufacturer.of("gpt-6.2-sol") == .openai
              && ModelManufacturer.of("o4-mini") == .openai
              && ModelManufacturer.of("codex") == .openai
              && ModelManufacturer.of("codex:astra-9") == .openai
              && ModelManufacturer.of("gpt-oss-120b-medium") == .openai
              && ModelManufacturer.of("gemini-4-neon-high") == .google
              && ModelManufacturer.of("agy") == .google
              && ModelManufacturer.of("gemini") == .google
              && ModelManufacturer.of("opencode") == .other
              && ModelManufacturer.of("pi") == .other
              && ModelManufacturer.of("mystery-7") == .other)

        let sp1 = splitBakedEffort(id: "gemini-4-neon-high", name: "Gemini 4 Neon (High)")
        let sp2 = splitBakedEffort(id: "gemini-4-neon-xhigh", name: "Gemini 4 Neon · Extra high")
        let sp3 = splitBakedEffort(id: "agy:claude-opus-5-5-low", name: "Claude Opus 5.5 (Low) · agy")
        let sp4 = splitBakedEffort(id: "claude-opus-5-5", name: "Opus 5.5")
        let sp5 = splitBakedEffort(id: "gemini-pro-orchestrator-neon", name: "Orchestrator (Neon)")
        check("config: splitBakedEffort collapses agy baked-effort slugs and strips effort labels",
              sp1.baseID == "gemini-4-neon" && sp1.baseName == "Gemini 4 Neon" && sp1.bakedEffort == "high"
              && sp2.baseID == "gemini-4-neon" && sp2.baseName == "Gemini 4 Neon" && sp2.bakedEffort == "xhigh"
              && sp3.baseID == "agy:claude-opus-5-5" && sp3.baseName == "Claude Opus 5.5 · agy" && sp3.bakedEffort == "low"
              && sp4.baseID == "claude-opus-5-5" && sp4.baseName == "Opus 5.5" && sp4.bakedEffort == nil
              && sp5.baseID == "gemini-pro-orchestrator-neon" && sp5.bakedEffort == nil)

        let iconSamples: [(String, String, String)] = [
            ("claude-opus-5-5", "claude", "sparkles"),
            ("claude-sonnet-5-5", "claude", "spark"),
            ("claude-haiku-5-5", "claude", "bolt"),
            ("claude-fable-5-2", "claude", "wand"),
            ("gpt-6.2-sol", "codex", "sparkles"),
            ("gpt-6-luna", "codex", "bolt"),
            ("o4-mini", "codex", "bolt"),
            ("gpt-daybreak-blue-latest", "codex", "wand"),
            ("gpt-oss-120b", "agy", "branch"),
            ("gemini-4-neon", "agy", "sparkles"),
            ("gemini-4-carbon", "agy", "spark"),
            ("gemini-3.8-flash", "agy", "bolt"),
            ("gemini-pro-orchestrator-neon", "agy", "grid"),
            ("codex", "codex", "terminal"),
            ("agy", "agy", "terminal"),
            ("opencode", "opencode", "terminal"),
            ("claude-unknown-1", "claude", "claude"),
            ("codex:custom-1", "codex", "openai"),
            ("agy:custom-1", "agy", "agy"),
        ]
        check("config: modelIcon maps every model tier and manufacturer to a valid DS icon",
              iconSamples.allSatisfy { modelIcon(for: $0.0, harness: $0.1) == $0.2 && DSIcons.all[$0.2] != nil }
              && ModelManufacturer.allCases.allSatisfy { DSIcons.all[$0.icon] != nil && !$0.name.isEmpty })

        check("config: nearestEffort matches exact, clamps down, falls back to lowest, and handles unknown levels",
              nearestEffort("high", in: ["low", "medium", "high"]) == "high"
              && nearestEffort("max", in: ["low", "medium", "high", "xhigh"]) == "xhigh"
              && nearestEffort("xhigh", in: ["low", "medium", "high"]) == "high"
              && nearestEffort("low", in: ["medium", "high"]) == "medium"
              && nearestEffort("unknown", in: ["low", "medium", "high"]) == "medium"
              && nearestEffort("high", in: ["medium"]) == "medium")

        let sampleRaw: [(String, String)] = [
            ("Opus 5.5", "claude-opus-5-5"),
            ("Haiku 5.5", "claude-haiku-5-5"),
            ("Claude Opus 5.5 (Low) · agy", "agy:claude-opus-5-5-low"),
            ("Claude Opus 5.5 (High) · agy", "agy:claude-opus-5-5-high"),
            ("GPT-6.2-Sol", "gpt-6.2-sol"),
            ("Codex default", "codex"),
            ("GPT-OSS 120B (Medium) · agy", "gpt-oss-120b-medium"),
            ("Gemini 4 Neon (High)", "gemini-4-neon-high"),
            ("Gemini 4 Neon (Low)", "gemini-4-neon-low"),
            ("Gemini 4 Neon (XHigh)", "gemini-4-neon-xhigh"),
            ("Gemini 4 Neon (Medium)", "gemini-4-neon-medium"),
            ("Gemini CLI", "gemini"),
            ("OpenCode", "opencode"),
        ]
        let fullCat = buildModelCatalog(from: sampleRaw, current: "gemini-4-neon-high")
        check("catalog only reports discovery failure after an unsuccessful lookup",
              ModelDiscovery.idle.caption(source: nil) == nil
              && ModelDiscovery.loading.caption(source: nil) == nil
              && ModelDiscovery.failed.caption(source: nil) == "Bundled · discovery unavailable"
              && ModelDiscovery.loaded.caption(source: "live") == "Catalog · live")
        let extra = [("OpenCode default", "opencode"), ("Vendor model", "opencode:vendor/small")]
        let group = buildModelCatalog(from: extra, current: "opencode").first
        check("catalog search by name and id keeps provider defaults automatic",
              group?.matching("SMALL").first?.id == "opencode:vendor/small"
              && group?.matching("default").first?.id == "opencode"
              && group?.matching("absent").isEmpty == true
              && resolvedModelFallbacks(saved: nil, primaryModel: "claude", rawOptions: extra, tier: .fast).first?.model == "opencode")
        let writerCat = buildModelCatalog(from: sampleRaw, current: "claude-haiku-5-5") { writerHarnesses.contains(harnessOf($0)) }
        let anthropic = fullCat.first { $0.manufacturer == .anthropic }
        let openai = fullCat.first { $0.manufacturer == .openai }
        let google = fullCat.first { $0.manufacturer == .google }
        let other = fullCat.first { $0.manufacturer == .other }
        let neon = google?.choices.first { $0.id == "gemini-4-neon" }
        let agyOpus = anthropic?.choices.first { $0.id == "agy:claude-opus-5-5" }
        let oss = openai?.choices.first { $0.id == "gpt-oss-120b" }
        let gemCli = google?.choices.first { $0.id == "gemini" }
        let activeNeon = activeModelSelection(in: fullCat, modelId: "gemini-4-neon-high")
        let customCat = buildModelCatalog(from: sampleRaw, current: "mystery-custom")
        let neonMax = neon?.resolve(desiredEffort: "max")
        let neonLow = neon?.resolve(desiredEffort: "low")
        check("config: buildModelCatalog groups by manufacturer, collapses baked-effort variants, and preserves current selection",
              fullCat.map(\.manufacturer) == [.anthropic, .openai, .google, .other]
              && writerCat.map(\.manufacturer) == [.anthropic, .openai, .google]
              && anthropic?.choices.map(\.name) == ["Opus 5.5", "Opus 5.5 · agy", "Haiku 5.5"]  // most expensive first
              && agyOpus?.supportedEfforts == ["low", "high"]
              && neon?.supportedEfforts == ["low", "medium", "high", "xhigh"]
              && neon?.supportsEffortSlider == true
              && neonMax?.modelId == "gemini-4-neon-xhigh" && neonMax?.effort == "xhigh"
              && neonLow?.modelId == "gemini-4-neon-low" && neonLow?.effort == "low"
              && oss?.supportsEffortSlider == false && oss?.fixedEffort == "medium"
              && gemCli?.supportedEfforts.isEmpty == true && gemCli?.fixedEffort == nil
              && other?.choices.map(\.id) == ["opencode"]
              && activeNeon?.group.manufacturer == .google && activeNeon?.choice.id == "gemini-4-neon"
              && neon.map { currentModelEffort(for: $0, modelId: "gemini-4-neon-high", storedEffort: "low") } == "high"
              && customCat.first { $0.manufacturer == .other }?.choices.contains { $0.id == "mystery-custom" } == true)

        // Cost order: Claude by list price, other providers by codename tier, a harness's own default last.
        let costRaw: [(String, String)] = [
            ("Haiku 5.5", "claude-haiku-5-5"), ("Sonnet 5.5", "claude-sonnet-5-5"), ("Opus 5.5", "claude-opus-5-5"),
            ("Fable 5.2", "claude-fable-5-2"), ("Fable 5.1", "claude-fable-5-1"),
            ("Codex default", "codex"), ("GPT-6-Luna", "gpt-6-luna"), ("GPT-6.2-Astra", "gpt-6.2-astra"),
            ("GPT-6.2-Sol", "gpt-6.2-sol"), ("GPT-6.1-Sol", "gpt-6.1-sol"), ("GPT-OSS 120B (Medium) · agy", "gpt-oss-120b-medium"),
            ("Gemini 3.8 Flash (Medium)", "gemini-3.8-flash-medium"), ("Gemini 4 Argon (Medium)", "gemini-4-argon-medium"),
            ("Antigravity default", "agy"), ("Gemini 4 Neon (High)", "gemini-4-neon-high"),
        ]
        let costCat = buildModelCatalog(from: costRaw, current: "claude-opus-5-5")
        let ids = { (m: ModelManufacturer) in costCat.first { $0.manufacturer == m }?.choices.map(\.id) ?? [] }
        check("config: ModelSelector lists each provider's models most expensive first",
              ids(.anthropic) == ["claude-fable-5-1", "claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
              && ids(.openai) == ["gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6-luna", "gpt-oss-120b", "codex"]
              && ids(.google) == ["gemini-4-neon", "gemini-4-argon", "gemini-3.8-flash", "agy"]
              && modelCostRank("agy:claude-opus-5-5") == modelCostRank("claude-opus-5-5")
              && modelCostRank("claude-mystery-9") > modelCostRank("claude-haiku-5-5"))

        // Favorites: a model and its effort, toggled by the star, saved to ud, labelled with the effort.
        let favNeon = neon.map { modelFavorite(for: $0, desiredEffort: "max") }
        let favCli = gemCli.map { modelFavorite(for: $0, desiredEffort: "high") }
        let favOpus = ModelFavorite(model: "claude-opus-5-5", effort: "high")
        let once = togglingFavorite(favOpus, in: [])
        if let d = try? JSONEncoder().encode([favOpus, favNeon].compactMap { $0 }) { ud.set(d, forKey: "testModelFavorites") }
        ud.set(Data("not json".utf8), forKey: "testBadFavorites")
        check("config: favorites remember model and effort, toggle, persist, and label with the effort",
              favNeon == ModelFavorite(model: "gemini-4-neon-xhigh", effort: "xhigh")
              && favCli == ModelFavorite(model: "gemini", effort: "")
              && once == [favOpus] && togglingFavorite(favOpus, in: once).isEmpty
              && togglingFavorite(ModelFavorite(model: "claude-opus-5-5", effort: "low"), in: once).count == 2
              && savedModelFavorites("testModelFavorites") == [favOpus, ModelFavorite(model: "gemini-4-neon-xhigh", effort: "xhigh")]
              && savedModelFavorites("testBadFavorites").isEmpty && savedModelFavorites("testUnsetFavorites").isEmpty
              && modelFavoriteLabel(favOpus, in: fullCat) == "Opus 5.5 · High"
              && modelFavoriteLabel(ModelFavorite(model: "gemini-4-neon-xhigh", effort: "xhigh"), in: fullCat) == "Gemini 4 Neon · Extra high"
              && modelFavoriteLabel(ModelFavorite(model: "gemini", effort: ""), in: fullCat) == "Gemini CLI"
              && modelFavoriteLabel(ModelFavorite(model: "gemini-4-neon-xhigh", effort: "xhigh"), in: []) == "Gemini 4 Neon · Extra high")

        let selCore = Core()
        selCore.modelFavorites = [favOpus]
        let favPersisted = savedModelFavorites() == [favOpus]
        selCore.modelFavorites = []
        check("config: Core.modelFavorites persists to ud", favPersisted && savedModelFavorites().isEmpty)
        selCore.termNameEffort = "high"
        let selView = ModelSelector(c: selCore, title: "Test model", hint: "Hint", model: Binding(get: { selCore.model }, set: { selCore.model = $0 }), effort: Binding(get: { selCore.effort }, set: { selCore.effort = $0 }), fallbacks: Binding(get: { selCore.modelFallbacks }, set: { selCore.modelFallbacks = $0 }), tier: .capable)
        _ = selView
        check("config: Core.termNameEffort persists to ud and effortNotes covers every effort level",
              ud.string(forKey: "termNameEffort") == "high"
              && efforts.allSatisfy { !(effortNotes[$0] ?? "").isEmpty })

        // Per-provider model fallbacks: auto defaults per tier, custom order/dedupe, primary switch retention, CLI args, usage cap parsing.
        let fbRaw: [(String, String)] = [
            ("Opus 5.5", "claude-opus-5-5"), ("Haiku 5.5", "claude-haiku-5-5"),
            ("Gemini 4 Neon (High)", "gemini-4-neon-high"), ("Gemini 3.8 Flash (Medium)", "gemini-3.8-flash-medium"),
            ("GPT-6.2-Sol", "gpt-6.2-sol"), ("GPT-6-Luna", "gpt-6-luna"), ("Codex default", "codex"),
        ]
        let autoCapable = resolvedModelFallbacks(saved: nil, primaryModel: "claude-opus-5-5", rawOptions: fbRaw, tier: .capable)
        let autoFast = resolvedModelFallbacks(saved: nil, primaryModel: "claude-haiku-5-5", rawOptions: fbRaw, tier: .fast, allowedHarnesses: writerHarnesses)
        let customSaved = [
            ModelFallback(harness: "codex", model: "gpt-6.2-sol", effort: "high"),
            ModelFallback(harness: "agy", model: "gemini-4-neon-high", effort: "high"),
            ModelFallback(harness: "codex", model: "gpt-6-luna", effort: "low"),
        ]
        let resolvedCustom = resolvedModelFallbacks(saved: customSaved, primaryModel: "claude-opus-5-5", rawOptions: fbRaw, tier: .capable)
        let sameProvider = defaultFallbackChoice(for: "claude", in: fbRaw, tier: .capable, excluding: "claude-opus-5-5")
        let savedSameProvider = resolvedModelFallbacks(saved: [sameProvider].compactMap { $0 } + customSaved,
            primaryModel: "claude-opus-5-5", rawOptions: fbRaw, tier: .capable)
        let afterSwitch = updatingFallbacksAfterPrimaryChange(oldPrimary: "claude-opus-5-5", oldEffort: "high", newPrimary: "gemini-4-neon-high", saved: customSaved)
        let afterEmptySwitch = updatingFallbacksAfterPrimaryChange(oldPrimary: "claude-opus-5-5", oldEffort: "high", newPrimary: "gemini-4-neon-high", saved: [])
        let autoArgs = fallbackCLIArgs(resolvedCustom, explicit: false)
        let cliArgs = fallbackCLIArgs(resolvedCustom, explicit: true)
        let noFbArgs = fallbackCLIArgs([], explicit: true)
        let nowEpoch: TimeInterval = 2_000_000_000
        let sampleUsage: [[String: Any]] = [
            ["id": "claude", "at": nowEpoch - 20, "windows": [["label": "5h", "pct": 100.0, "resets": nowEpoch + 600]]],
            ["id": "codex", "at": nowEpoch - 20, "windows": [["label": "Week", "pct": 100.0, "resets": nowEpoch - 5]]],
            ["id": "agy", "at": nowEpoch - 20, "note": "5h and Week: Claude and GPT", "windows": [["label": "5h", "pct": 100.0, "resets": nowEpoch + 600]]],
        ]
        selCore.modelFallbacks = [ModelFallback(harness: "agy", model: "gemini-4-neon-high", effort: "high")]
        let fbPersisted = savedModelFallbacks("modelFallbacks") == selCore.modelFallbacks
        var fallbackEvents = 0
        let fbSub = selCore.$modelFallbacks.dropFirst().sink { _ in fallbackEvents += 1 }
        selCore.model = "claude-sonnet-5-5"  // same harness, fallbacks unchanged: must not fire spurious @Published writeback
        let noSpuriousFallbackWrite = fallbackEvents == 0
        _ = fbSub
        selCore.modelFallbacks = nil
        selCore.recordLocalLimit("claude", now: Date(timeIntervalSince1970: nowEpoch))
        func agyPools(gemini: Double) -> [[String: Any]] {
            [["id": "agy", "at": nowEpoch, "windows": [["label": "5h", "pct": gemini]],
              "pools": [["label": "5h", "pct": gemini, "family": "Gemini"], ["label": "Week", "pct": 100, "family": "Claude + GPT"]]]]
        }
        check("a full Claude + GPT pool does not cap Antigravity's Gemini models",
              cappedHarnessesFromUsage(agyPools(gemini: 40), now: nowEpoch).isEmpty)
        check("a full Gemini pool caps Antigravity", cappedHarnessesFromUsage(agyPools(gemini: 100), now: nowEpoch) == ["agy"])
        check("empty subscriptions never cap and per-subscription pools preserve family scoping",
              cappedHarnessesFromUsage([["id": "claude", "subscriptions": [[String: Any]]()]], now: nowEpoch).isEmpty
              && cappedHarnessesFromUsage([["id": "agy", "subscriptions": [
                  ["at": nowEpoch, "pools": [["label": "5h", "pct": 100, "family": "Gemini"], ["label": "Week", "pct": 100, "family": "Claude + GPT"]]],
                  ["at": nowEpoch, "pools": [["label": "5h", "pct": 40, "family": "Gemini"], ["label": "Week", "pct": 100, "family": "Claude + GPT"]]],
              ]]], now: nowEpoch).isEmpty
              && cappedHarnessesFromUsage([["id": "agy", "subscriptions": [
                  ["at": nowEpoch, "pools": [["label": "5h", "pct": 100, "family": "Gemini"]]],
                  ["at": nowEpoch, "pools": [["label": "5h", "pct": 100, "family": "Gemini"]]],
              ]]], now: nowEpoch) == ["agy"])
        let cappedNow = selCore.isLocallyCapped("claude", now: Date(timeIntervalSince1970: nowEpoch + 60))
        let uncappedAfterReset = !selCore.isLocallyCapped("claude", now: Date(timeIntervalSince1970: nowEpoch + 301))
        selCore.recordLocalLimit("agy", model: "gemini-4-neon-high", now: Date(timeIntervalSince1970: nowEpoch))
        let scopedCap = selCore.isLocallyCapped("agy", model: "gemini-4-neon-high", now: Date(timeIntervalSince1970: nowEpoch + 60))
            && !selCore.isLocallyCapped("agy", model: "gemini-3.8-flash-medium", now: Date(timeIntervalSince1970: nowEpoch + 60))
        check("config: per-provider model fallbacks auto-default by tier, dedupe, retain previous primary, format CLI args, and detect usage caps",
              autoCapable.map(\.harness) == ["agy", "codex"]
              && autoCapable[0].model == "gemini-4-neon-high" && autoCapable[1].model == "gpt-6.2-sol"
              && autoFast.map(\.harness) == ["agy", "codex"]
              && autoFast[0].model == "gemini-3.8-flash-medium" && autoFast[1].model == "gpt-6-luna" && autoFast[1].effort == "low"
              && resolvedCustom.map(\.harness) == ["codex", "agy"]
              && savedSameProvider.map(\.model) == ["claude-haiku-5-5", "gpt-6.2-sol", "gemini-4-neon-high"]
              && afterSwitch?.first?.harness == "claude" && afterSwitch?.first?.model == "claude-opus-5-5"
              && afterEmptySwitch == []
              && autoArgs == ""
              && cliArgs == " --fallback 'gpt-6.2-sol@high' --fallback 'gemini-4-neon-high@high'"
              && noFbArgs == " --no-fallback"
              && cappedHarnessesFromUsage(sampleUsage, now: nowEpoch) == Set(["claude"])
              && cappedHarnessesFromUsage([["id": "claude", "subscriptions": [
                  ["windows": [["label": "5h", "pct": 100, "resets": nowEpoch + 600]]],
                  ["windows": [["label": "5h", "pct": 20, "resets": nowEpoch + 600]]],
              ]]], now: nowEpoch).isEmpty
              && cappedHarnessesFromUsage([["id": "claude", "subscriptions": [
                  ["windows": [["label": "5h", "pct": 100, "resets": nowEpoch + 600]]],
                  ["windows": [["label": "5h", "pct": 100, "resets": nowEpoch + 1200]]],
              ]]], now: nowEpoch) == Set(["claude"])
              && isLimitErrorText("You've hit your 5-hour limit")
              && !isLimitErrorText("line 429: syntax error")
              && !isLimitErrorText("all good")
              && isAuthErrorText("Please run /login") && !isLimitErrorText("Please run /login")
              && isAuthErrorText("Error: authentication required. Run 'agy' to log in, then retry.")
              && isAuthErrorText("error: authentication failed or timed out")
              && cappedNow && uncappedAfterReset && scopedCap
              && fbPersisted && noSpuriousFallbackWrite && savedModelFallbacks("modelFallbacks") == nil)
    }
    do {
        let saved = ["model", "modelFallbacks", "effort", "nextModel", "nextEffort", "nextFallbacks"].map { ($0, ud.object(forKey: $0)) }
        defer { for (k, v) in saved { if let v { ud.set(v, forKey: k) } else { ud.removeObject(forKey: k) } } }
        let core = Core()
        let codex = ModelFallback(harness: "codex", model: "gpt-6-luna", effort: "medium")
        let agy = ModelFallback(harness: "agy", model: "gemini-4-neon-low", effort: "low")
        for (first, backup) in [(codex, agy), (agy, codex)] {
            core.localLimitUntil = [:]
            core.model = first.model; core.effort = first.effort; core.modelFallbacks = [backup]
            core.nextModel = backup.model; core.nextEffort = backup.effort; core.nextFallbacks = [first]
            check("desktop helpers follow their own primary and effort (\(first.harness))",
                  core.helperChain(.look) == [first, backup] && core.helperChain(.status) == [backup, first])
            core.recordLocalLimit(first.harness)
            check("desktop helpers skip a capped provider (\(first.harness))",
                  core.helperChain(.look) == [backup] && core.helperChain(.status) == [backup])
            core.recordLocalLimit(backup.harness)
            check("desktop helpers stop when all are capped", core.helperChain(.look).isEmpty && core.helperChain(.status).isEmpty)
        }
        core.localLimitUntil = [:]
        core.model = agy.model; core.effort = agy.effort; core.modelFallbacks = [codex]
        core.nextModel = agy.model; core.nextEffort = agy.effort; core.nextFallbacks = [codex]
        let now = Date().timeIntervalSince1970
        func pool(_ label: String, resets: TimeInterval) -> [[String: Any]] {
            [["id": "agy", "name": "Antigravity", "state": "ok", "at": now, "windows": [["label": label, "pct": 100, "resets": resets]]]]
        }
        core.updateUsageCaps(pool("Gemini", resets: now + 300))
        check("desktop helpers skip a model whose own pool is full, for restyling and status",
              core.helperChain(.look) == [codex] && core.helperChain(.status) == [codex])
        core.updateUsageCaps(pool("Claude", resets: now + 300))
        check("a full pool of another family leaves the model usable", core.helperChain(.look) == [agy, codex])
        // agy's Claude and GPT pools come only in `pools` (usage.view), with their family; the meters' `windows` don't show them
        let claudeOnAgy = ModelFallback(harness: "agy", model: "agy:claude-sonnet-5-5-low", effort: "low")
        core.modelFallbacks = [claudeOnAgy, codex]
        core.updateUsageCaps([["id": "agy", "at": now, "windows": [["label": "Gemini", "pct": 10]],
                               "pools": [["label": "Gemini", "pct": 10], ["label": "5h", "pct": 100, "resets": now + 300, "family": "Claude"]]]])
        check("a full Antigravity Claude pool, seen only in pools, skips its Claude model and keeps Gemini",
              core.helperChain(.look) == [agy, codex])
        // a Gemini group's full 5h (its family in pools) holds Gemini models only, not the whole harness
        core.updateUsageCaps([["id": "agy", "at": now, "windows": [["label": "5h", "pct": 100, "resets": now + 300]],
                               "pools": [["label": "5h", "pct": 100, "resets": now + 300, "family": "Gemini"]]]])
        check("a Gemini-scoped 5h window leaves Antigravity's Claude model usable",
              core.helperChain(.look) == [claudeOnAgy, codex] && core.isLocallyCapped("agy", model: "gemini-4-neon-low"))
        core.modelFallbacks = [codex]
        core.updateUsageCaps(pool("Gemini", resets: now - 1))
        check("the model comes back once its pool resets", core.helperChain(.look) == [agy, codex] && core.helperChain(.status) == [agy, codex])
        check("usage pools follow harness_limits' family rules",
              usageWindowApplies("agy", label: "Gemini", note: "", model: "gemini-4-neon-low")
              && !usageWindowApplies("agy", label: "Gemini", note: "", model: "claude-opus-5-5")
              && usageWindowApplies("agy", label: "Week", note: "Gemini", model: nil)
              && !usageWindowApplies("agy", label: "Week", note: "Claude + GPT", model: nil)
              && usageWindowApplies("agy", label: "5h", note: "", model: "gpt-6-luna")
              && !usageWindowApplies("agy", label: "5h", note: "Claude and GPT models", model: "gemini-4-neon-low")
              && usageWindowApplies("claude", label: "Opus", note: "", model: "claude-opus-5-5")
              && !usageWindowApplies("claude", label: "Opus", note: "", model: "claude-haiku-5-5"))
        // Full 4-pool agy shape (Gemini 5h + Week, Claude + GPT 5h + Week): Gemini Week caps Gemini and default agy, not Claude
        let agyFourPools: [[String: Any]] = [[
            "id": "agy", "at": now,
            "windows": [["label": "5h", "pct": 20, "resets": now + 3600], ["label": "Week", "pct": 100, "resets": now + 400_000]],
            "pools": [
                ["label": "5h", "pct": 20, "resets": now + 3600, "family": "Gemini"],
                ["label": "Week", "pct": 100, "resets": now + 400_000, "family": "Gemini"],
                ["label": "5h", "pct": 0, "family": "Claude + GPT"],
                ["label": "Week", "pct": 0, "resets": now + 86_400, "family": "Claude + GPT"],
            ],
        ]]
        core.updateUsageCaps(agyFourPools)
        check("Antigravity Gemini weekly cap holds Gemini and default agy while leaving Claude on agy usable",
              cappedHarnessesFromUsage(agyFourPools, now: now) == ["agy"]
              && core.isLocallyCapped("agy", model: "gemini-4-neon-low", now: Date(timeIntervalSince1970: now))
              && core.isLocallyCapped("agy", model: nil, now: Date(timeIntervalSince1970: now))
              && !core.isLocallyCapped("agy", model: "claude-sonnet-5-5-low", now: Date(timeIntervalSince1970: now)))
        core.updateUsageCaps(nil)
        core.model = "opencode"; core.modelFallbacks = [codex]
        check("an unsupported primary skips to a writer", core.helperChain(.look) == [codex])
    }
    do {  // Settings durations: "NaN" / "∞" typed in the field, or a NaN already saved, never reach the page (a NaN boot dict dropped term.bootstrap)
        let saved = ["sidebarSlide", "rideTime"].map { ($0, ud.object(forKey: $0)) }  // --selftest runs this on the real defaults
        defer { for (k, v) in saved { if let v { ud.set(v, forKey: k) } else { ud.removeObject(forKey: k) } } }
        ud.set(Double.nan, forKey: "sidebarSlide"); ud.set(Double.infinity, forKey: "rideTime")
        let nanLoaded = Core().sidebarSlide == 0.25 && storedSeconds("sidebarSlide") == nil && storedSeconds("rideTime") == nil
        ud.set(1.5, forKey: "sidebarSlide")
        let kept = storedSeconds("sidebarSlide") == 1.5
        check("seconds: NaN/∞ rejected, 0–5 clamp, a saved NaN loads the default",
              clampedSeconds(.nan) == nil && clampedSeconds(.infinity) == nil && clampedSeconds(-1) == 0
              && clampedSeconds(7) == 5 && clampedSeconds(0.3) == 0.3 && nanLoaded && kept)
    }
    let rs = RulesStore()
    rs.got(["stages": [["key": "qa", "req": "qa", "done": "label= "]], "builtins": ["ci": "CI"], "options": ["k": "ok"], "rules": "r", "intro": "i", "source": "default"])
    rs.save()
    let badLabelStatus = rs.status
    rs.stages[0].done = "check= "
    rs.save()
    let badCheckStatus = rs.status
    rs.stages[0].done = "signoff"; rs.options["k"] = "bad`tick"
    rs.save()
    let badOptStatus = rs.status
    rs.gotAuto(["kinds": [["kind": "ci", "when": "fail", "gates": ["a"]]], "on": ["ci": 0]])
    rs.kind = "review"
    rs.gotReview(["kind": "review", "text": "custom", "default": "def", "own": true, "vars": ["mr"]])
    rs.note = "gone"; rs.gotNotes(["notes": [["name": "keep", "text": "hi"]]])
    check("config: RulesStore validates stage done/options and parses payloads",
          badLabelStatus.contains("label") && badCheckStatus.contains("CI check") && badOptStatus.contains("backticks")
          && rs.autoOn["ci"] == 0 && rs.reviewOwn && rs.reviewVars.contains("{mr}") && rs.notes.count == 1 && rs.note.isEmpty)
    do {
        let t0 = Date(timeIntervalSince1970: 1000), old = t0, new = t0.addingTimeInterval(60)
        check("treesFresh: the stream's frames keep the sidebar fresh only while every host it lists sends them; a fetch always does",
              treesFresh(fetch: old, server: new, local: .distantPast, needsLocal: false) == new  // greenlight on this Mac: its frames
              && treesFresh(fetch: old, server: new, local: old, needsLocal: true) == old  // the Mac's stream failing: stale, the tick fetches
              && treesFresh(fetch: old, server: new, local: new, needsLocal: true) == new
              && treesFresh(fetch: new, server: .distantPast, local: .distantPast, needsLocal: true) == new)  // no stream: the fetch's
    }
    check("macSide: the Mac's own scan, stream and trees run beside a server, never in a test run but the uitest server session's",
          macSideOn(host: "srv", uitest: false, selftest: false, uitestOnServer: false)
          && !macSideOn(host: "local", uitest: false, selftest: false, uitestOnServer: false)
          && !macSideOn(host: "", uitest: false, selftest: false, uitestOnServer: false)
          && !macSideOn(host: "srv", uitest: true, selftest: false, uitestOnServer: false)  // a --uitest run on a server: nothing on the Mac
          && !macSideOn(host: "srv", uitest: false, selftest: true, uitestOnServer: false)
          && !macSideOn(host: "srv", uitest: true, selftest: true, uitestOnServer: true)
          && macSideOn(host: "uitest-remote", uitest: true, selftest: false, uitestOnServer: true)
          && !macSideOn(host: "local", uitest: true, selftest: false, uitestOnServer: true))
    check("sshBinary: the uitest server session's panes, tunnels and commands all take the fixture's shim, never the real ssh",
          sshBinary(uitestOnServer: false, env: ["GREENLIGHT_SSH_BIN": "/x/shim"]) == "/usr/bin/ssh"
          && sshBinary(uitestOnServer: true, env: ["GREENLIGHT_SSH_BIN": "/x/shim"]) == "/x/shim"
          && sshBinary(uitestOnServer: true, env: [:]) == "/usr/bin/false")
    check("diag: classify and verb map stderr and scripts safely",
          Diag.classify("Permission denied (publickey)") == "auth"
          && Diag.classify("Connection timed out") == "timeout"
          && Diag.classify("Connection refused") == "network"
          && Diag.classify("command not found") == "not_found"
          && Diag.classify("HTTP 429 rate limit") == "rate_limit"
          && Diag.classify("Traceback (most recent)") == "traceback"
          && Diag.classify("Traceback (most recent call last):\nPermissionError: [Errno 13] Permission denied: '/Users'") == "traceback"
          && Diag.classify("") == "none" && Diag.classify("weird") == "other"
          && Diag.verb("python3 /x/scripts/dash.py task repos") == "dash.task"
          && Diag.verb("echo hi") == "shell" && Diag.cpu() >= 0 && Diag.rss() > 0)
    check("diag: verb names dash.py tree's op, only the ops the app sends, never a path",
          Diag.verb("python3 /x/scripts/dash.py tree info '/w/a b'") == "dash.tree.info"
          && Diag.verb("python3 /x/scripts/dash.py tree rm '/w/a' --force") == "dash.tree.rm"
          && Diag.verb("python3 /x/scripts/dash.py tree reset-attempts '/w/a'") == "dash.tree.reset-attempts"
          && Diag.verb("python3 /x/scripts/dash.py tree secretname '/w/a'") == "dash.tree"
          && Diag.verb("python3 /x/scripts/dash.py tree infox") == "dash.tree"
          && Diag.verb("python3 /x/scripts/dash.py tree") == "dash.tree"
          && Diag.verb("python3 /x/scripts/dash.py trees") == "dash.trees"
          && Diag.verb("python3 /x/scripts/chat.py send info") == "chat.send")
    do {
        let slept = Diag.hangTiming(awakeNs: 3_040_000_000, wallNs: 1_803_000_000_000)
        let awake = Diag.hangTiming(awakeNs: 2_500_000_000, wallNs: 2_900_000_000)
        let skew = Diag.hangTiming(awakeNs: 2_500_000_000, wallNs: 2_400_000_000)  // clocks read a hair apart
        check("diag: a hang's secs are awake time; wall_secs keeps the sleep, slept marks over 1 s of it",
              slept["secs"] as? Double == 3.0 && slept["wall_secs"] as? Double == 1803.0 && slept["slept"] as? Bool == true
              && awake["secs"] as? Double == 2.5 && awake["wall_secs"] as? Double == 2.9 && awake["slept"] as? Bool == false
              && skew["wall_secs"] as? Double == 2.5 && skew["slept"] as? Bool == false)
        var ring = Diag.Crumbs()
        let empty = ring.fields(hangAt: 10)
        for (i, t) in ["action:palette", "rpc:dash.trees", "floor:basement", "rpc:dash.tree.info"].enumerated() {
            ring.add(t, at: UInt64(i + 1) * 1_000_000_000, main: t.hasPrefix("floor"))  // RPC exits land off main
        }
        let f = ring.fields(hangAt: 6_500_000_000), late = ring.fields(hangAt: 2_500_000_000)
        check("diag: the breadcrumb ring keeps the newest 3; last is the newest, last_ago its seconds before the hang",
              empty.isEmpty && ring.items.map(\.token) == ["rpc:dash.trees", "floor:basement", "rpc:dash.tree.info"]
              && f["last"] as? String == "rpc:dash.tree.info" && f["last2"] as? String == "floor:basement"
              && f["last3"] as? String == "rpc:dash.trees" && f["last_ago"] as? Double == 2.5 && f["op"] == nil)
        check("diag: after the ping, main's crumb is the work in flight (negative last_ago); another thread's can't be the cause",
              late["last"] as? String == "floor:basement" && late["last_ago"] as? Double == -0.5
              && late["last2"] as? String == "rpc:dash.trees" && late["last3"] == nil)
        var ops = Diag.Ops()
        let idle = ops.fields(now: 5_000_000_000)
        ops.push("a", at: 1_000_000_000)
        ops.push("b", at: 2_000_000_000)
        let inner = ops.fields(now: 4_500_000_000)
        ops.pop()
        let outer = ops.fields(now: 4_500_000_000)
        ops.pop(); ops.pop()  // one leave too many does nothing
        let skewed = { var o = Diag.Ops(); o.push("c", at: 9_000_000_000); return o.fields(now: 8_000_000_000) }()
        check("diag: a hang's op is the innermost handler main is in and op_secs its time in it; leave gives the outer back; none: no op",
              idle.isEmpty && inner["op"] as? String == "b" && inner["op_secs"] as? Double == 2.5
              && outer["op"] as? String == "a" && outer["op_secs"] as? Double == 3.5
              && ops.items.isEmpty && ops.fields(now: 6_000_000_000).isEmpty && skewed["op_secs"] as? Double == 0.0)
        let base = Diag.look.snapshot().ops.items.count
        Diag.enter("a"); Diag.enter("b"); Diag.leave()
        let mid = Diag.look.snapshot().ops
        Diag.leave()
        check("diag: Diag.enter/leave on main push and pop the handler stack the watchdog reads",
              Thread.isMainThread && mid.items.count == base + 1 && mid.items.last?.token == "a" && Diag.look.snapshot().ops.items.count == base)
        check("diag: crumbs come from actions, RPC exits and floor moves only",
              Diag.crumb("action", ["cmd": "palette"]) == "action:palette" && Diag.crumb("ssh_exit", ["verb": "dash.trees", "rc": 0]) == "rpc:dash.trees"
              && Diag.crumb("floor", ["to": "basement"]) == "floor:basement" && Diag.crumb("sample", ["rss_mb": 1]) == nil
              && Diag.crumb("action", ["page": "terminal"]) == nil)
        check("diag: a web view's page is the bundled page it shows, else other",
              Diag.page(URL(fileURLWithPath: "/x/Greenlight.app/Contents/Resources/terminal.html")) == "terminal"
              && Diag.page(URL(string: "file:///x/dashboard.html?l=1#a")) == "dashboard" && Diag.page(URL(fileURLWithPath: "/x/stage.html")) == "stage"
              && Diag.page(URL(string: "https://example.com/private-repo")) == "other" && Diag.page(nil) == "other")
        let mb: UInt64 = 1 << 20
        let hs = [Diag.Helper(pid: 10, gpu: false, page: "terminal", footprint: 2_000 * mb, cpuNs: 90_000_000_000, start: 5),
                  Diag.Helper(pid: 11, gpu: false, page: "dashboard", footprint: 300 * mb, cpuNs: 40_000_000_000, start: 5),
                  Diag.Helper(pid: 12, gpu: false, page: "stage", footprint: 100 * mb, cpuNs: 6_000_000_000, start: 500),  // new since the last sample
                  Diag.Helper(pid: 13, gpu: false, page: "other", footprint: 50 * mb, cpuNs: 7_000_000_000, start: 5),  // older, unseen: adds none
                  Diag.Helper(pid: 20, gpu: true, page: "", footprint: 120 * mb, cpuNs: 80_000_000_000, start: 5)]
        let h = Diag.helperFields(hs, prevCPU: [10: 30_000_000_000, 11: 40_000_000_000, 20: 50_000_000_000], since: 100, awakeSecs: 300)
        check("diag: the sample's helper fields sum and max WebContent footprint, tag the max's page, and take CPU over awake time",
              h["wc_n"] as? Int == 4 && h["wc_mb"] as? Int == 2_450 && h["wc_max_mb"] as? Int == 2_000 && h["page"] as? String == "terminal"
              && h["wc_cpu_pct"] as? Double == 22.0 && h["gpu_mb"] as? Int == 120 && h["gpu_cpu_pct"] as? Double == 10.0
              && Diag.helperFields([], prevCPU: [:], since: 0, awakeSecs: 300).isEmpty
              && Diag.helperFields(Array(hs.prefix(1)), prevCPU: [10: 99_000_000_000], since: 100, awakeSecs: 300)["wc_cpu_pct"] as? Double == 0.0)
        let me = Diag.readProc(getpid())
        check("diag: readProc reads this process's footprint and CPU in ns; a dead pid reads nil",
              (me?.footprint ?? 0) > 1 << 20 && (me?.cpuNs ?? 0) > 0 && Diag.readProc(-1) == nil
              && Diag.readHelpers(nil).isEmpty && Diag.readHelpers(Diag.WebPids(web: [getpid(): "other"], gpu: nil)).first?.pid == getpid())
        let had = Diag.webs.allObjects.count
        var tracked = false
        autoreleasepool {
            let w = WKWebView(frame: .zero)
            Diag.track(w)
            tracked = Diag.webs.allObjects.contains { $0 === w } && Diag.webs.allObjects.count == had + 1
        }
        check("diag: the web view registry holds views weakly", tracked && Diag.webs.allObjects.count == had)
    }
    do {
        var lines = [String](), exitCode: Int32?
        _ = ssh("printf 'hello\\nworld\\n'", on: "local", onLine: { lines.append($0) }, onExit: { exitCode = $0 })
        let until = Date() + 5
        while exitCode == nil && Date() < until { RunLoop.main.run(until: Date() + 0.02) }
        var failCode: Int32?
        _ = ssh("echo 'Permission denied' >&2; exit 7", on: "local", onExit: { failCode = $0 })
        let until2 = Date() + 5
        while failCode == nil && Date() < until2 { RunLoop.main.run(until: Date() + 0.02) }
        check("config: ssh() streams stdout lines and reports exit codes",
              lines == ["hello", "world"] && exitCode == 0 && failCode == 7)
        func isClosed(_ h: FileHandle?) -> Bool {
            guard let h else { return false }
            do { _ = try h.readToEnd(); return false } catch { return true }
        }
        let probe = Pipe()
        try? probe.fileHandleForWriting.close()
        let openNotClosed = !isClosed(probe.fileHandleForReading)
        try? probe.fileHandleForReading.close()
        let closedIsClosed = isClosed(probe.fileHandleForReading)
        check("config: isClosed distinguishes an open EOF pipe from a closed handle (open=\(openNotClosed), closed=\(closedIsClosed))",
              openNotClosed && closedIsClosed)
        // a daemon keeps both pipes: finish() times out promptly and closes both read handles even while Process is retained
        var heldCode: Int32?
        let heldT0 = Date()
        let heldProc = ssh("sleep 2 & exit 3", on: "local", onExit: { heldCode = $0 })
        let until3 = Date() + 5
        while heldCode == nil && Date() < until3 { RunLoop.main.run(until: Date() + 0.02) }
        let heldElapsed = Date().timeIntervalSince(heldT0)
        let drainDone = heldT0 + 2.4
        while Date() < drainDone { RunLoop.main.run(until: Date() + 0.05) }  // let sleep 2 close write ends (avoids EAGAIN) while heldProc stays retained
        let heldOutClosed = isClosed((heldProc.standardOutput as? Pipe)?.fileHandleForReading)
        let heldErrClosed = isClosed((heldProc.standardError as? Pipe)?.fileHandleForReading)
        check("config: ssh() survives a held pipe, times out promptly, and closes read handles even while Process is retained (rc=\(heldCode ?? -1), secs=\(String(format: "%.2f", heldElapsed)), out=\(heldOutClosed), err=\(heldErrClosed))",
              heldCode == 3 && heldElapsed < 1.5 && heldOutClosed && heldErrClosed)
        var rc0ErrDone = 0
        for _ in 0..<10 {
            _ = ssh("printf 'stderr noise\\n' >&2; printf 'ok\\n'", on: "local", onExit: { if $0 == 0 { rc0ErrDone += 1 } })
        }
        let until4 = Date() + 5
        while rc0ErrDone < 10 && Date() < until4 { RunLoop.main.run(until: Date() + 0.02) }
        check("config: ssh() survives rc=0 with active stderr without a close race", rc0ErrDone == 10)
        let buffered = Pipe()
        var got = Data()
        let bufQ = DispatchQueue(label: "greenlight.test.pipe.buf")
        let bufReader = PipeReader(buffered.fileHandleForReading, on: bufQ) { got.append($0) }
        try? buffered.fileHandleForWriting.write(contentsOf: Data("hello".utf8))
        try? buffered.fileHandleForWriting.close()
        bufReader.finish(within: 2)
        check("config: PipeReader reads buffered data to EOF and closes the handle",
              got == Data("hello".utf8) && isClosed(buffered.fileHandleForReading))
        let heldPipe = Pipe()
        let heldQ = DispatchQueue(label: "greenlight.test.pipe.held")
        let heldReader = PipeReader(heldPipe.fileHandleForReading, on: heldQ) { _ in }
        heldReader.finish(within: 0.05)
        try? heldPipe.fileHandleForWriting.close()
        check("config: PipeReader.finish() times out and closes a held pipe without waiting for the writer",
              isClosed(heldPipe.fileHandleForReading))
    }
    // issue 128: Open in editor and a dropped or pasted file, as the app hands them on
    let vs = "com.microsoft.VSCode", zed = "dev.zed.Zed", cursor = "com.todesktop.230313mzl4w4u92"
    check("Open in editor: this Mac opens the folder in whichever editor; no folder, nothing",
          editorOpen(bid: vs, host: "", cwd: "/w/a") == .folder("/w/a") && editorOpen(bid: zed, host: "local", cwd: "/w/a") == .folder("/w/a")
          && editorOpen(bid: vs, host: "devbox", cwd: "") == nil)
    check("Open in editor: a remote host is Zed's ssh:// project, else VS Code's or Cursor's vscode-remote URL, a space in the path encoded",
          editorOpen(bid: zed, host: "devbox", cwd: "/srv/u/w/a") == .zedCLI("ssh://devbox/srv/u/w/a")
          && editorOpen(bid: vs, host: "devbox", cwd: "/srv/u/w/a") == URL(string: "vscode://vscode-remote/ssh-remote+devbox/srv/u/w/a").map(EditorOpen.url)
          && editorOpen(bid: cursor, host: "devbox", cwd: "/srv/u/my w") == URL(string: "cursor://vscode-remote/ssh-remote+devbox/srv/u/my%20w").map(EditorOpen.url))
    check("Open file in editor: supports line/col locally and over SSH, percent-encodes Zed ssh://, preserves remote /tmp, rejects traversal or relative paths",
          normalizePosixPath("/tmp/a/./b.py") == "/tmp/a/b.py"
          && normalizePosixPath("src/app.py", cwd: "/srv/repo") == "/srv/repo/src/app.py"
          && normalizePosixPath("~/notes.md", localHome: "/opt/test-home") == "/opt/test-home/notes.md"
          && normalizePosixPath("~/notes.md", localHome: nil) == nil
          && normalizePosixPath("../etc/passwd", cwd: "/srv/repo") == nil
          && editorOpenFile(bid: zed, host: "local", path: "/w/a/foo.py", line: 42, col: 5) == .zedCLI("/w/a/foo.py:42:5")
          && editorOpenFile(bid: zed, host: "devbox", path: "/srv/my dir/a.py", line: 3) == .zedCLI("ssh://devbox/srv/my%20dir/a.py:3")
          && editorOpenFile(bid: vs, host: "local", path: "/w/a/foo.py", line: 10) == URL(string: "vscode://file/w/a/foo.py:10").map(EditorOpen.url)
          && editorOpenFile(bid: vs, host: "local", path: "/w/a/foo.py", line: nil, col: 9) == URL(string: "vscode://file/w/a/foo.py").map(EditorOpen.url)
          && editorOpenFile(bid: cursor, host: "devbox", path: "/srv/a.swift", line: 7) == URL(string: "cursor://vscode-remote/ssh-remote+devbox/srv/a.swift:7").map(EditorOpen.url)
          && editorOpenFile(bid: zed, host: "local", path: "rel/foo.py") == nil
          && editorOpenFile(bid: zed, host: "local", path: "/w/../etc/passwd") == nil)
    do {
        var peSrv: [String: Any]? = ["trees": [], "panes": [:], "pane_events": [["op": "split", "session": "mc-s1"]]]
        var peMac: [String: Any]? = ["trees": [], "panes": [:], "pane_events": [["op": "split", "session": "mc-m1"]]]
        let pub = treesToPublish(server: &peSrv, local: &peMac, merge: true, primaryHost: "devbox")
        let pr = PaneReplay()
        let rep = pr.replay(pub)
        check("config: treesToPublish merges pane_events once and PaneReplay strips them on reload",
              (pub?["pane_events"] as? [[String: Any]])?.count == 2
              && peSrv?["pane_events"] == nil && peMac?["pane_events"] == nil
              && rep?["pane_events"] == nil)
    }
    check("a dropped file's name: tagged, plain characters, 80 at most, never hidden or empty",
          droppedFileName("pasted.png", tag: "ab12cd34") == "ab12cd34-pasted.png"
          && droppedFileName("my file;$(rm -rf).txt", tag: "t") == "t-my_file___rm_-rf_.txt"
          && droppedFileName("../../.ssh/authorized_keys", tag: "t") == "t-file.._.._.ssh_authorized_keys"
          && droppedFileName(".env", tag: "t") == "t-file.env" && droppedFileName("", tag: "t") == "t-file"
          && droppedFileName(String(repeating: "x", count: 200), tag: "t") == "t-" + String(repeating: "x", count: 80)
          && droppedFileName("a").count == 10)
}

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
    c.ping(#"{"text": "ws-b: watch check?\nOptions: Yes | No", "key": "ws-b", "ws": ["ws-b"], "delivery": "banner"}"#)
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
    c.ping(#"{"text": "ws-u: unknown policy?", "key": "ws-u", "delivery": "future-mode"}"#)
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

    // Also test through real Core.ping(): 4th banner ping stays in waiting/decisions for the next round
    c.resetBannerBudget(); c.questions = []; c.lastBanner = nil
    for i in 1...4 {
        c.lastBanner = nil
        c.ping(#"{"text": "ws-\#(i): watch?\nOptions: Yes | No", "key": "ws-\#(i)", "ping_kind": "watch", "delivery": "banner"}"#)
    }
    check("desk budget: 4th banner ping via Core.ping() suppresses banner but stays queued for the next round",
          c.lastBanner == nil && c.waiting.count == 4 && c.waiting.last?.text == "ws-4: watch?")
    // A custom kind in Always interrupt matches the outbox's raw `kind` (its ping_kind is only "custom")
    c.alwaysInterrupt = ["release-window"]; c.lastBanner = nil
    c.ping(#"{"text": "ws-5: release window?\nOptions: Open | Wait", "key": "ws-5", "ping_kind": "custom", "kind": "release-window", "delivery": "banner"}"#)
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
    let roundBanner = c.lastBanner
    let repeatRound = c.checkRound(now: utc(2026, 12, 14, 8, 35), calendar: cal)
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
          && (c.lastBanner?["text"] as? String) == "Round: 3 decisions, 0 settled without you" && waitedOut?.n == 3)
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

    // A second Center's chat follows the main one's budget and exempt list
    let second = Core(session: 9)
    second.follow(c)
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

/// Unit tests for Chief's morning brief and end-of-day handoff (#645).
func runBriefUnitTests(check: (String, Bool) -> Void) {
    // 1. roundBriefKind classification across schedules and away hours (including start == end inactive away hours)
    let defaultAway = AwayHours(enabled: true, startMinutes: 180, endMinutes: 480, interruptKinds: [])  // 03:00-08:00
    let nineToFiveAway = AwayHours(enabled: true, startMinutes: 22 * 60, endMinutes: 7 * 60, interruptKinds: [])  // 22:00-07:00
    let noAway = AwayHours(enabled: false, startMinutes: 180, endMinutes: 480, interruptKinds: [])
    let equalAway = AwayHours(enabled: true, startMinutes: 12 * 60, endMinutes: 12 * 60, interruptKinds: [])
    check("brief: roundBriefKind picks first day round as morning and last day round as handoff, skipping mid-day and away slots",
          Core.roundBriefKind(slotLabel: "08:30", roundTimes: Core.defaultRoundTimes, away: defaultAway) == "morning"
          && Core.roundBriefKind(slotLabel: "12:30", roundTimes: Core.defaultRoundTimes, away: defaultAway) == nil
          && Core.roundBriefKind(slotLabel: "16:30", roundTimes: Core.defaultRoundTimes, away: defaultAway) == nil
          && Core.roundBriefKind(slotLabel: "00:30", roundTimes: Core.defaultRoundTimes, away: defaultAway) == "handoff"
          && Core.roundBriefKind(slotLabel: "08:30", roundTimes: ["08:30", "12:30", "17:30", "01:00"], away: nineToFiveAway) == "morning"
          && Core.roundBriefKind(slotLabel: "17:30", roundTimes: ["08:30", "12:30", "17:30", "01:00"], away: nineToFiveAway) == "handoff"
          && Core.roundBriefKind(slotLabel: "01:00", roundTimes: ["08:30", "12:30", "17:30", "01:00"], away: nineToFiveAway) == nil
          && Core.roundBriefKind(slotLabel: "04:00", roundTimes: ["04:00"], away: defaultAway) == nil
          && Core.roundBriefKind(slotLabel: "09:00", roundTimes: ["09:00"], away: defaultAway) == "morning"
          && Core.roundBriefKind(slotLabel: "06:00", roundTimes: ["06:00", "12:00", "18:00"], away: noAway) == "morning"
          && Core.roundBriefKind(slotLabel: "18:00", roundTimes: ["06:00", "12:00", "18:00"], away: noAway) == "handoff"
          && Core.roundBriefKind(slotLabel: "08:30", roundTimes: ["08:30", "17:00"], away: equalAway) == "morning"
          && Core.roundBriefKind(slotLabel: "17:00", roundTimes: ["08:30", "17:00"], away: equalAway) == "handoff")

    // 2. checkBrief fires morning brief even in empty state (n=0, settled=0), posts in chat + 1 notification, zero budget spent
    let c = Core(session: 0)
    defer { try? FileManager.default.removeItem(at: c.questionsURL); try? FileManager.default.removeItem(at: c.transcriptFile) }
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(secondsFromGMT: 0)!
    func utc(_ y: Int, _ m: Int, _ d: Int, _ h: Int, _ min: Int) -> Date {
        cal.date(from: DateComponents(year: y, month: m, day: d, hour: h, minute: min, second: 0))!
    }
    c.awayCalendar = cal
    c.awayHoursEnabled = true; c.awayStartMinutes = 180; c.awayEndMinutes = 480
    c.roundTimes = Core.defaultRoundTimes
    c.briefsEnabled = true; c.speakBriefs = false
    c.lastBriefSlot = ""; c.deskReady = true; c.questions = []; c.pucks = []; c.msgs = []; c.missed = 0
    c.popoverShown = { false }
    c.bannerBudget = 0; c.resetBannerBudget()

    var runnerCalls: [(String, String, String?)] = []
    c.briefRunner = { kind, slot, awayUntil, done in
        runnerCalls.append((kind, slot, awayUntil))
        if kind == "morning" {
            done(BriefPayload(kind: "morning", headline: "Nothing needs you; 4 merged overnight",
                              markdown: "**Morning brief** — Nothing needs you; 4 merged overnight.",
                              spoken: "Good morning. Nothing needs you; 4 merged overnight.", empty: true))
        } else {
            done(BriefPayload(kind: "handoff", headline: "2 running overnight · 1 held for the morning",
                              markdown: "**End-of-day handoff**\n\n### Running overnight\n- ws-1",
                              spoken: "End of day handoff. Two running overnight.", empty: false))
        }
    }

    let tMorning = utc(2026, 12, 16, 8, 30)
    c.awayClock = { tMorning }
    let firedMorning = c.checkBrief(now: tMorning, calendar: cal)
    let repeatMorning = c.checkBrief(now: utc(2026, 12, 16, 8, 35), calendar: cal)
    let morningBanner = c.lastBanner
    let morningChatOk = c.msgs.last?.text == "**Morning brief** — Nothing needs you; 4 merged overnight." && c.missed == 1
    check("brief: morning brief fires at first round even when empty, appends to chat, posts one openChat banner, deduplicates, spends no budget",
          firedMorning == "morning" && repeatMorning == nil && runnerCalls.count == 1
          && morningChatOk
          && morningBanner?["pingKind"] as? String == "morning-brief"
          && morningBanner?["text"] as? String == "Nothing needs you; 4 merged overnight"
          && morningBanner?["openChat"] as? Bool == true
          && c.bannerBudgetUsed(on: tMorning, calendar: cal) == 0)

    // Mid-day round fires neither brief nor handoff
    c.lastBanner = nil
    let tNoon = utc(2026, 12, 16, 12, 30)
    c.awayClock = { tNoon }
    let noonBrief = c.checkBrief(now: tNoon, calendar: cal)
    check("brief: mid-day round dispatches no brief", noonBrief == nil && c.lastBanner == nil)

    // Last day round (00:30) fires handoff with awayUntil = "08:00"
    let tEod = utc(2026, 12, 17, 0, 30)
    c.awayClock = { tEod }
    let firedEod = c.checkBrief(now: tEod, calendar: cal)
    let eodBanner = c.lastBanner
    check("brief: EOD handoff fires at last day round with awayUntil, appends to chat, posts eod-handoff banner",
          firedEod == "handoff" && runnerCalls.last?.2 == "08:00"
          && c.msgs.last?.text.contains("**End-of-day handoff**") == true
          && eodBanner?["pingKind"] as? String == "eod-handoff"
          && eodBanner?["openChat"] as? Bool == true)

    // 3. briefsEnabled = false and secondary windows suppress briefs; transient failure retries after backoff
    c.awayClock = { tMorning }
    c.briefsEnabled = false; c.lastBriefSlot = ""; c.lastBanner = nil
    let disabledBrief = c.checkBrief(now: tMorning, calendar: cal)
    c.briefsEnabled = true
    let secondary = Core(session: 1)
    defer { try? FileManager.default.removeItem(at: secondary.questionsURL); try? FileManager.default.removeItem(at: secondary.transcriptFile) }
    secondary.deskReady = true; secondary.roundTimes = Core.defaultRoundTimes; secondary.lastBriefSlot = ""
    let secondaryBrief = secondary.checkBrief(now: tMorning, calendar: cal)
    var failOnce = true
    c.briefRunner = { _, _, _, done in
        if failOnce { failOnce = false; done(nil); return }
        done(BriefPayload(kind: "morning", headline: "Recovered brief", markdown: "**Morning brief** recovered", spoken: "Recovered.", empty: false))
    }
    let firstTry = c.checkBrief(now: tMorning, calendar: cal)
    let duringBackoff = c.checkBrief(now: tMorning.addingTimeInterval(15), calendar: cal)
    let afterBackoff = c.checkBrief(now: tMorning.addingTimeInterval(65), calendar: cal)
    check("brief: briefsEnabled=false and secondary windows skip; transient failure backs off 60s then succeeds",
          disabledBrief == nil && secondaryBrief == nil
          && firstTry == "morning" && duringBackoff == nil && afterBackoff == "morning"
          && c.msgs.last?.text == "**Morning brief** recovered")

    // 4. Voice stage: spoken only when voice.on AND speakBriefs == true (and not quiet), resets chiefDrew for next watch/check-in
    let sample = BriefPayload(kind: "morning", headline: "Nothing needs you; 4 merged overnight",
                              markdown: "**Morning brief** — Nothing needs you; 4 merged overnight.",
                              spoken: "Good morning. Nothing needs you; four merged overnight.", empty: true)
    c.voice.on = true; c.voice.lastSpoken = ""
    c.speakBriefs = false
    c.deliverBrief(sample, slot: "2026-12-16 08:30", now: tMorning, calendar: cal)
    let silentWhenSettingOff = c.voice.lastSpoken.isEmpty
    c.speakBriefs = true
    c.deliverBrief(sample, slot: "2026-12-16 08:30", now: tMorning, calendar: cal)
    let spokeWhenSettingOn = c.voice.lastSpoken.contains("four merged overnight")
    let chiefDrewReset = !c.voice.chiefDrew  // next watch/checkIn turn must still draw on stage
    // While voice holds the floor (queued speech from above), a second brief does not cut in
    c.voice.lastSpoken = ""
    c.deliverBrief(sample, slot: "2026-12-16 08:30", now: tMorning, calendar: cal)
    let silentWhenHoldingFloor = c.voice.lastSpoken.isEmpty
    c.voice.hush(); c.voice.muted = false  // release floor so Quiet is tested on its own
    c.voice.lastSpoken = ""
    ud.set(true, forKey: "quiet")
    c.deliverBrief(sample, slot: "2026-12-16 08:30", now: tMorning, calendar: cal)
    let silentWhenQuiet = c.voice.lastSpoken.isEmpty
    ud.set(false, forKey: "quiet")
    c.voice.on = false; c.voice.lastSpoken = ""
    c.deliverBrief(sample, slot: "2026-12-16 08:30", now: tMorning, calendar: cal)
    let silentWhenVoiceOff = c.voice.lastSpoken.isEmpty
    c.speakBriefs = false
    check("brief voice: speaks on voice stage only when voice is on, speakBriefs enabled, idle, and not quiet; resets chiefDrew",
          silentWhenSettingOff && spokeWhenSettingOn && chiefDrewReset && silentWhenHoldingFloor && silentWhenQuiet && silentWhenVoiceOff)

    // 4b. Stale completion & mid-flight briefsEnabled=false guard; launch catch-up survives transient failure
    c.resetBriefRuntimeState()
    var pendingDone: ((BriefPayload?) -> Void)?
    c.briefRunner = { _, _, _, done in pendingDone = done }
    let startedStale = c.checkBrief(now: tMorning, calendar: cal)
    c.briefsEnabled = false
    pendingDone?(sample)  // toggled off while in-flight -> must NOT deliver or stamp lastBriefSlot
    let droppedWhenDisabled = c.lastBriefSlot == ""
    c.briefsEnabled = true; c.resetBriefRuntimeState()
    var abaCallbacks: [(BriefPayload?) -> Void] = []
    c.briefRunner = { _, _, _, done in abaCallbacks.append(done) }
    c.awayClock = { tMorning }
    _ = c.checkBrief(now: tMorning, calendar: cal)  // request #1 for 08:30
    c.resetBriefRuntimeState()  // supersedes #1
    let startedSecond = c.checkBrief(now: tMorning, calendar: cal)  // request #2 for the SAME 08:30 slot (ABA)
    let msgsBeforeStale = c.msgs.count
    let stalePayload = BriefPayload(kind: "morning", headline: "Stale #1", markdown: "**Morning brief** STALE #1", spoken: "Stale.", empty: false)
    let freshPayload = BriefPayload(kind: "morning", headline: "Fresh #2", markdown: "**Morning brief** FRESH #2", spoken: "Fresh.", empty: false)
    abaCallbacks[0](nil)  // stale failure from #1 must not clear in-flight or poison #2
    abaCallbacks[0](stalePayload)  // stale success from #1 must not deliver or stamp lastBriefSlot
    let staleIgnored = c.msgs.count == msgsBeforeStale && c.lastBriefSlot == ""
    abaCallbacks[1](freshPayload)  // #2 must still deliver cleanly
    let secondDelivered = c.msgs.last?.text == "**Morning brief** FRESH #2" && c.lastBriefSlot == "2026-12-16 08:30"

    // Completion-time away check (doneAt): starts at 02:59 (outside away 03:00-08:00), finishes at 03:02 (inside away) -> voice stays silent & banner held
    c.roundTimes = ["02:50", "17:00"]; c.resetBriefRuntimeState()
    c.voice.on = true; c.voice.hush(); c.voice.muted = false; c.voice.lastSpoken = ""
    c.speakBriefs = true; c.lastBanner = nil
    var awayCrossingDone: ((BriefPayload?) -> Void)?
    c.briefRunner = { _, _, _, done in awayCrossingDone = done }
    let tPreAway = utc(2026, 12, 16, 2, 59)
    c.awayClock = { tPreAway }
    let startedPreAway = c.checkBrief(now: tPreAway, calendar: cal)
    c.awayClock = { utc(2026, 12, 16, 3, 2) }  // away hours began while brief.py was running
    let handoffPayload = BriefPayload(kind: "handoff", headline: "1 running overnight",
                                      markdown: "**End-of-day handoff** crossing away",
                                      spoken: "End of day handoff crossing into away hours.", empty: false)
    awayCrossingDone?(handoffPayload)
    let doneAtSuppressedVoice = startedPreAway == "handoff" && c.lastBriefSlot == "2026-12-16 02:50"
        && c.msgs.last?.text == "**End-of-day handoff** crossing away"
        && c.lastBanner == nil && c.voice.lastSpoken.isEmpty
    c.voice.on = false; c.speakBriefs = false
    c.awayClock = { utc(2026, 12, 16, 8, 5) }; _ = c.flushAwayHeld(); c.lastBanner = nil  // drain held banner from above

    c.roundTimes = Core.defaultRoundTimes  // saved schedule for launchCore to read at init (keeping briefCaughtUp = false)
    let launchCore = Core(session: 0)
    defer { try? FileManager.default.removeItem(at: launchCore.questionsURL); try? FileManager.default.removeItem(at: launchCore.transcriptFile) }
    launchCore.awayCalendar = cal; launchCore.awayHoursEnabled = true; launchCore.awayStartMinutes = 180; launchCore.awayEndMinutes = 480
    launchCore.briefsEnabled = true; launchCore.lastBriefSlot = ""
    launchCore.deskSince = utc(2026, 12, 16, 8, 59); launchCore.deskReady = true
    var launchFailOnce = true
    launchCore.briefRunner = { _, _, _, done in
        if launchFailOnce { launchFailOnce = false; done(nil); return }
        done(sample)
    }
    let tLaunch1 = utc(2026, 12, 16, 9, 1)  // past 08:30+30m, eligible via launchWindow
    launchCore.awayClock = { tLaunch1 }
    let launchTry1 = launchCore.checkBrief(now: tLaunch1, calendar: cal)
    let tLaunch2 = tLaunch1.addingTimeInterval(65)
    launchCore.awayClock = { tLaunch2 }
    let launchTry2 = launchCore.checkBrief(now: tLaunch2, calendar: cal)
    check("brief races: drops disabled/ABA-stale completions, suppresses voice on doneAt away crossing, preserves launch catch-up",
          startedStale == "morning" && droppedWhenDisabled && startedSecond == "morning" && staleIgnored && secondDelivered
          && doneAtSuppressedVoice && launchTry1 == "morning" && launchTry2 == "morning" && launchCore.lastBriefSlot == "2026-12-16 08:30")

    // 5. HeldBanner preserves openChat across away hours hold & replay
    let tAway = utc(2026, 12, 16, 4, 0)
    c.awayClock = { tAway }; c.lastBanner = nil
    c.notify(title: "Greenlight: Morning brief", body: "Held brief", subtitle: nil, reply: false, id: "brief:held",
             delivery: "banner", pingKind: "morning-brief", now: tAway, calendar: cal, openChat: true)
    let heldDuringAway = c.lastBanner == nil
    c.awayClock = { utc(2026, 12, 16, 8, 5) }
    let flushed = c.flushAwayHeld()
    check("brief away: HeldBanner preserves openChat across away-hours replay",
          heldDuringAway && flushed == 1 && c.lastBanner?["openChat"] as? Bool == true && c.lastBanner?["pingKind"] as? String == "morning-brief")

    // 6. Settings search finds both Autonomy (Morning brief & handoff) and Chat & voice (Speak daily briefs)
    check("brief settings: search matches Autonomy and Chat & voice",
          SettingsView.matches(SettingsView.gl, query: "morning").contains { $0.0 == "Autonomy" }
          && SettingsView.matches(SettingsView.gl, query: "handoff").contains { $0.0 == "Autonomy" }
          && SettingsView.matches(SettingsView.mac, query: "briefs").contains { $0.0 == "Chat & voice" })

    // 7. MDText parses ATX headings (#..######) cleanly for briefs and general chat markdown without leaking literal hashes
    let briefMD = """
    **Morning brief**

    ### Overnight
    1 merged, 1 moved.
    - Merged: acme/api#101 — Fix auth retry

    ### Waiting on you
    1. **acme/api#99** — Merge #99 to main now?
    2. **ws-ci** — Pause dispatches?
    """
    let briefBlocks = MDText.parseBlocks(briefMD)
    let briefHeadings = briefBlocks.filter { $0.heading > 0 }
    let edgeMD = """
    # Title
    ## Section ###
    ### C#
    ###### Deep #1
    ### Status 🟢\r
    #123 is an issue ref
    ####### seven hashes
        # indented code
    ###\u{20}\u{20}\u{20}
    ### ###
    ```python
    # comment inside fence
    ```
    """
    let edgeBlocks = MDText.parseBlocks(edgeMD)
    let edgeHeadings = edgeBlocks.filter { $0.heading > 0 }
    let edgeParas = edgeBlocks.filter { $0.heading == 0 && $0.mark == nil }.map(\.text).joined(separator: "\n")
    check("brief markdown: MDText parses ATX headings (#..######), strips closing hashes, preserves non-headings and fenced code",
          briefHeadings.map(\.heading) == [3, 3]
          && briefHeadings.map(\.text) == ["Overnight", "Waiting on you"]
          && briefBlocks.allSatisfy { !$0.text.hasPrefix("### ") }
          && briefBlocks.first(where: { $0.mark == "1." })?.gap == true
          && briefBlocks.first(where: { $0.mark == "2." })?.gap == false
          && edgeHeadings.map(\.heading) == [1, 2, 3, 6, 3]
          && edgeHeadings.map(\.text) == ["Title", "Section", "C#", "Deep #1", "Status 🟢"]
          && edgeParas.contains("#123 is an issue ref")
          && edgeParas.contains("####### seven hashes")
          && edgeParas.contains("# indented code")
          && edgeParas.contains("# comment inside fence"))
}

/// Runs the main run loop until `done()` holds or `secs` pass: a fixed short spin flakes on a loaded runner, where the
/// main-queue blocks it waits for haven't run yet. True when `done()` held.
@discardableResult
func spin(until done: () -> Bool, secs: Double = 5) -> Bool {
    let deadline = Date() + secs
    while !done() && Date() < deadline { RunLoop.main.run(until: Date() + 0.01) }
    return done()
}

/// Deterministic Core.swift state-machine tests using `sshOverride` (zero real subprocesses).
func runCoreUnitTests(check: (String, Bool) -> Void) {
    defer { sshOverride = nil }
    var sshLog = [(remote: String, host: String, stdin: String)]()
    var responder: (String, String, String) -> (lines: [String], code: Int32) = { _, _, _ in ([], 0) }
    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        let (lines, code) = responder(remote, h, stdin)
        for l in lines { onLine(l) }
        onExit(code)
        return Process()
    }

    // 1. Core.follow bidirectional settings sync + restyle + acted + fed + model switching
    let mainC = Core(session: -9010), childC = Core(session: -9011)
    defer {
        try? FileManager.default.removeItem(at: mainC.transcriptFile)
        try? FileManager.default.removeItem(at: mainC.questionsURL)
        try? FileManager.default.removeItem(at: childC.transcriptFile)
        try? FileManager.default.removeItem(at: childC.questionsURL)
    }
    childC.follow(mainC)
    mainC.effort = "high"
    childC.name = "Buddy"
    let syncedEffort = childC.effort == "high", syncedName = mainC.name == "Buddy"
    let look0 = mainC.look
    mainC.restyle { fontSize = 14 }
    mainC.verbose = true
    mainC.acted("ws1", "merge", 0, "{}")
    mainC.acted("ws1", "merge", 1, #"{"error":"conflict"}"#)
    mainC.acted("ws1", "start an agent", 0, #"{"ok":false,"waiting":"trust","status":"sent, waiting on a trust prompt"}"#)
    // #175: each button that did something waits for Chief's next turn; a rescan, a confirm or a preflight question doesn't
    mainC.acted("Greenlight", "rescan", 0, "", tell: false)
    mainC.acted("ws1", "delete the workspace", 0, #"{"risks":["it's pinned"]}"#)
    mainC.acted("ws1", "start a task", 0, #"{"paused":true}"#)
    check("core: acted queues what each button did for Chief, not a rescan, a confirm or a preflight question",
          mainC.doneSince == ["- merge on ws1: done", "- merge on ws1: failed: conflict", "- start an agent on ws1: sent, waiting on a trust prompt"])
    check("core: actedLine names the MR and head (dash.py's, else the board row's) and cuts a long error short",
          actedLine("ws1", "merge", nil, ["ref": "#153", "sha": "0123456789abcdef"]) == "- merge on ws1 (#153, head 0123456789ab): done"
          && actedLine("ws1", "merge", "drift", ["error": "drift"], ["ref": "#9", "sha": "feedbeef"]) == "- merge on ws1 (#9, head feedbeef): failed: drift"
          && actedLine("ws2", "mark ready", "exit 1", nil) == "- mark ready on ws2: failed: exit 1"
          && actedLine("w", "merge", String(repeating: "x\n", count: 400), nil) == "- merge on w: failed: " + String(repeating: "x ", count: 150)
          && actedLine("w", "merge", nil, ["ref": "", "sha": ""]) == "- merge on w: done"
          && actedLine("n", "new workspace", nil, ["ok": true, "warn": "Setup failed (x); no agent started"]) == "- new workspace on n: done, but: Setup failed (x); no agent started"
          && mainC.made(#"{"ok":true,"name":"fix-it"}"#) == nil && mainC.made(#"{"ok":true,"path":"/srv/w/new"}"#) == "/srv/w/new"  // tree new answers a path, never a name
          && mainC.made(#"{"error":"no"}"#) == nil
          && sidebarOps.filter { actedVerb[$0] == nil } == ["info", "diff", "preview"])  // a new sidebar op that changes board state needs a verb
    for i in 0..<20 { mainC.acted("ws\(i)", "park", 0, "{}") }
    let capped = mainC.doneSince
    var sent: [String] = []
    responder = { r, _, _ in
        if r.contains("chat.py send") { sent.append(r); return ([#"{"e":"done","ok":\#(sent.count > 1),"text":"ok"}"#], 0) }
        return ([], 0)
    }
    mainC.send("hi")  // fails: the buttons come back for the next turn
    let kept = mainC.doneSince
    mainC.send("hi again")
    check("core: a chat turn takes the buttons as --done, once, out of the message; a failed turn gives them back",
          capped.count == Core.doneCap && capped.first == Core.doneMore && capped.last == "- park on ws19: done"
          && sent.count == 2 && sent.allSatisfy { $0.contains(" --done ") && $0.contains("park on ws19") } && kept == capped
          && mainC.doneSince.isEmpty && !mainC.msgs.contains { $0.text.contains("--done") || $0.text.contains("park on ws19") })
    mainC.fed([["name": "w1", "state": "working", "step": "ci", "owner": "agent"]])
    mainC.fed([["name": "w1", "state": "needs", "step": "review", "owner": "me"]])
    mainC.model = "codex"
    let switchedNote = mainC.msgs.last?.text.contains("recent exchanges from this chat") == true
    mainC.model = "claude-opus-5-5"
    check("core: follow syncs settings bidirectionally, restyle bumps look, acted/fed log, model switch resets meter",
          syncedEffort && syncedName && mainC.look == look0 + 1 && switchedNote && mainC.context == 0
          && mainC.feed.lines.contains { $0.kind == .failed && $0.text.contains("conflict") })

    // 2. testHost, loadGreenlightEvery, setGreenlightEvery
    mainC.runHost = "box"
    responder = { _, _, _ in (["ok"], 0) }; mainC.testHost(); let hOk = mainC.hostCheck
    responder = { _, _, _ in (["nopy"], 3) }; mainC.testHost(); let hNoPy = mainC.hostCheck
    responder = { _, _, _ in ([], 255) }; mainC.testHost(); let h255 = mainC.hostCheck
    responder = { _, _, _ in ([], 1) }; mainC.testHost(); let hMiss = mainC.hostCheck
    check("core: testHost formats ok/nopy/ssh/missing states",
          hOk.contains("ready") && hNoPy.contains("no python3") && h255.contains("BatchMode") && hMiss.contains("Clone"))

    responder = { _, _, _ in ([#"{"schedule":"*/15 * * * *","enabled":true}"#], 0) }
    mainC.loadGreenlightEvery()
    let every15 = spin(until: { !mainC.greenlightEveryLoading }) && mainC.greenlightEvery == 15 && mainC.greenlightEveryNote.isEmpty
    responder = { _, _, _ in ([#"{"schedule":"*/15 * * * *","enabled":false}"#], 0) }
    mainC.loadGreenlightEvery()
    let everyOff = spin(until: { !mainC.greenlightEveryLoading }) && mainC.greenlightEvery == 0
    responder = { _, _, _ in ([], 1) }
    mainC.loadGreenlightEvery(); mainC.setGreenlightEvery(20); mainC.setGreenlightEvery(0)
    // The failed read queues its own note before both saves. Wait for the save result.
    let saveFailed = spin(until: { mainC.greenlightEveryNote.hasPrefix("Couldn't save") })
    check("core: loadGreenlightEvery and setGreenlightEvery update interval and error notes",
          every15 && everyOff && saveFailed)

    // 3. Autonomy: loadAutonomy, setAutonomy, undoAudit, gate
    let autJSON = #"{"auto":["milestone"],"gate":0.4,"kinds":[{"kind":"milestone","eligible":true,"opted":true,"n":5,"right":5,"acc":1.0}],"candidates":[],"recent":[]}"#
    responder = { r, _, _ in
        if r.contains("autonomy.py settings") { return ([autJSON], 0) }
        if r.contains("autonomy.py gate") { return ([#"{"ok": false, "score": 0.1}"#], 1) }
        return ([], 0)
    }
    var qAuto = Question(text: "Set milestone?", options: ["yes", "no"], ping: true); qAuto.answer = "Auto: yes"; qAuto.auto = "aud-1"
    mainC.questions = [qAuto]
    mainC.loadAutonomy()
    mainC.setAutonomy(["--gate", "0.4"])
    mainC.undoAuto(qAuto)
    var gateHeld: Bool?
    mainC.gate("watch", text: "ping?") { ok, _ in gateHeld = !ok }
    responder = { _, _, _ in ([#"{"ok": true, "delivery": "desk"}"#], 0) }
    var gateAllowed: Bool?, gateDelivery: String?
    mainC.gate("watch", text: "ping?") { ok, delivery in gateAllowed = ok; gateDelivery = delivery }
    check("core: autonomy load/set/undoAudit and gate held/allowed work cleanly",
          mainC.autonomy?.gate == 0.4 && mainC.questions.first?.auto == nil
          && mainC.questions.first?.answer?.hasPrefix("Reconsidering:") == true
          && gateHeld == true && gateAllowed == true && gateDelivery == "desk")
    var qOther = qAuto; qOther.id = UUID(); qOther.auto = "aud-2"; qOther.host = isLocalHost(host) ? "other-host" : "local"
    mainC.questions = [qOther]
    let undoFrom = sshLog.count
    mainC.undoAuto(qOther)
    let undos = sshLog[undoFrom...].filter { $0.remote.contains("autonomy.py undo") }
    check("core: Ask again on an auto answer runs autonomy.py undo once, on the host that answered it",
          undos.count == 1 && sameHost(undos[0].host, qOther.host ?? ""))
    var twin = Question(text: "Rebase the twin?", options: ["Rebase"], ping: true, key: "@twin"); twin.host = host
    var twinOther = twin; twinOther.id = UUID(); twinOther.host = qOther.host
    mainC.questions = [twin, twinOther]
    let sentBefore = sshLog.count
    mainC.dismissOn(mainC.waiting, "cleared")  // what Clear all sends (clearInbox skips it under a test run: selftest)
    let dismisses = sshLog[sentBefore...].filter { $0.remote.contains("decisions.py dismiss") }
    let perHost = dismisses.map { d in (hostNorm(d.host), (try? JSONSerialization.jsonObject(with: Data(d.stdin.utf8))) as? [[String: Any]] ?? []) }
    check("core: Clear all dismisses each question on the host that asked it, one call per host: \(perHost.map { "\($0.0)×\($0.1.count)" })",
          perHost.count == 2 && Set(perHost.map(\.0)) == [hostNorm(host), hostNorm(qOther.host ?? "")]
          && perHost.allSatisfy { $0.1.count == 1 && $0.1[0]["reason"] as? String == "cleared" && $0.1[0]["key"] as? String == "@twin" })

    // A Chief turn that fails after decisions.py recorded the answer (an id) leaves it answered: confirmed there, so not back
    var chiefRec = Question(text: "Ship the docs?", options: ["Ship"], ping: true, key: "@chief-rec"); chiefRec.host = host; chiefRec.answer = "Ship"
    var chiefNew = Question(text: "Ship the site?", options: ["Ship"], ping: true, key: "@chief-new"); chiefNew.host = host; chiefNew.answer = "Ship"
    mainC.questions = [chiefRec, chiefNew]
    responder = { r, _, _ in r.contains("chat.py send") ? ([#"{"e":"done","ok":false,"text":"turn failed"}"#], 0) : ([], 0) }
    mainC.send("(Replying to your question: \"Ship the docs?\")\nShip", shown: "Ship", answering: Answering(q: chiefRec, text: "Ship", recorded: true))
    spin(until: { mainC.run == nil })
    mainC.send("(Replying to your question: \"Ship the site?\")\nShip", shown: "Ship", answering: Answering(q: chiefNew, text: "Ship"))
    spin(until: { mainC.run == nil && mainC.questions.first { $0.key == "@chief-new" }?.answer == nil })
    check("core: a failed Chief turn sends back only an answer its host hasn't recorded",
          mainC.questions.first { $0.key == "@chief-rec" }?.answer == "Ship" && mainC.questions.first { $0.key == "@chief-new" }?.answer == nil)
    mainC.questions = []

    mainC.questions = []

    // 4. System One: load, set (swap fallback), key, test
    responder = { r, _, _ in
        if r.contains("decide.py test") { return ([#"{"results":[{"provider":"jev","ok":true,"ms":42},{"provider":"haiku","ok":false,"error":"timeout"}]}"#], 0) }
        return ([#"{"provider":"jev","fallback":"haiku","key":true}"#], 0)
    }
    mainC.loadSystemOne()
    mainC.setSystemOne(provider: "haiku")
    mainC.setSystemOneKey("sk-s1")
    mainC.setSystemOneKey("")
    mainC.testSystemOne()
    let s1TestRes = mainC.s1Test
    responder = { _, _, _ in ([#"{"results":[]}"#], 0) }; mainC.testSystemOne(); let s1Off = mainC.s1Test
    responder = { _, _, _ in ([], 1) }; mainC.testSystemOne(); let s1Fail = mainC.s1Test
    check("core: System One config, fallback swap, key, and test formatting",
          mainC.s1Key && s1TestRes.contains("Jev answered in 42 ms") && s1TestRes.contains("Haiku: timeout")
          && s1Off.contains("Off:") && s1Fail.contains("No answer"))

    // 5. Chat streaming: send + event(start/status/step/step_done/plan/think/text_reset/text/usage/done) + compact + stop + clear + queue
    mainC.light = { _, _ in }
    mainC.attached = [Attached(id: "ws1", label: "ws1", color: .blue, mrs: 1, text: "Workspace ws1")]
    mainC.focus = "the dashboard (list)"
    responder = { r, _, _ in
        if r.contains("chat.py send") {
            return ([
                #"{"e":"start","engine":"claude","model":"claude-opus-5-5"}"#,
                #"{"e":"status","text":"Reading board","thinking":true}"#,
                #"{"e":"step","id":"s1","title":"Ran scan","detail":"d","call":"scan()","input":"full input"}"#,
                #"{"e":"step_done","id":"s1","ok":true,"out":"ok","full":"full output"}"#,
                #"{"e":"plan","done":1,"total":3,"title":"Checking","eta":60}"#,
                #"{"e":"think","delta":"Hmm"}"#,
                #"{"e":"text_reset"}"#,
                #"{"e":"text","delta":"Done.\nOptions: yes | no\n[hexes: ws1]"}"#,
                #"{"e":"usage","context":4200,"tps":28.5,"out":120}"#,
                #"{"e":"done","ok":true,"context":4200,"window":200000,"question_id":"feed-cafe","text":"Done.\nOptions: yes | no\n[hexes: ws1]"}"#,
            ], 0)
        }
        if r.contains("chat.py compact") {
            return ([#"{"e":"done","ok":true,"context":1200,"window":200000,"text":""}"#], 0)
        }
        return ([], 0)
    }
    mainC.send("Check ws1")
    let chatMsg = mainC.msgs.last
    let matchedQ = chatMsg.flatMap { mainC.question(for: $0) }
    let askingHost = mainC.chatHost
    mainC.chatHost = "another-host"
    let keptAskingHost = matchedQ.map { mainC.askedOn($0) == askingHost } == true
    mainC.chatHost = askingHost
    mainC.compact()
    let compactMsg = mainC.msgs.last?.text ?? ""
    check("core: chat streaming handles all event kinds, options, context meter, and compact",
          chatMsg?.text == "Done." && chatMsg?.options == ["yes", "no"] && keptAskingHost && matchedQ?.decisionID == "feed-cafe"
          && mainC.context == 1200 && mainC.window == 200000 && compactMsg.contains("Compacted"))

    for provider in ["codex", "gemini-4-neon-high"] {
        mainC.model = provider
        mainC.context = 8500
        responder = { r, _, _ in
            if r.contains("chat.py compact --model") && r.contains(provider) {
                return ([#"{"e":"done","ok":true,"context":0,"text":"Fresh session."}"#], 0)
            }
            return ([], 1)
        }
        mainC.compact()
        check("core: compact on \(provider) resets the meter and keeps the pending question",
              mainC.context == 0 && mainC.msgs.last?.text == "Fresh session."
              && chatMsg.flatMap { mainC.question(for: $0) }?.decisionID == "feed-cafe")
    }
    mainC.model = "claude-opus-5-5"

    check("core: Claude Compact stays available on return before a new usage report", mainC.context == 0 && mainC.canCompact)

    let waitingBeforeExpired = mainC.waiting.count
    responder = { r, _, _ in
        r.contains("chat.py send") ? ([
            #"{"e":"done","ok":true,"question_status":"expired","text":"Merge #42?\nOptions: Merge | Wait"}"#,
        ], 0) : ([], 0)
    }
    mainC.send("Ask about PR 42")
    check("core: expired question event keeps the reply and creates no answer controls or inbox entry",
          mainC.msgs.last?.text == "Merge #42?" && mainC.msgs.last?.questionExpired == true
          && mainC.msgs.last?.options.isEmpty == true && mainC.waiting.count == waitingBeforeExpired)

    var browsed: [URL] = []
    mainC.browse = { browsed.append($0) }
    responder = { r, _, _ in
        guard r.contains("chat.py send") else { return ([], 0) }
        return ([#"{"e":"text_reset"}"#, #"{"e":"text","delta":"Hmm.\n[open: https://github.com/acme/widgets/pull/6"}"#,  // cut off: never opens
                 #"{"e":"text_reset"}"#, #"{"e":"text","delta":"Opening it.\n[open: https://github.com/acme/widgets/pull/7]"}"#,
                 #"{"e":"text_reset"}"#, #"{"e":"text","delta":"It's open."}"#, #"{"e":"done","ok":true,"text":"It's open."}"#], 0)
    }
    mainC.send("Pop up PR 7")
    let carried = browsed, openMsg = mainC.msgs.last?.text
    responder = { r, _, _ in
        r.contains("chat.py send") ? ([#"{"e":"done","ok":false,"text":"Failed.\n[open: https://github.com/acme/widgets/pull/8]"}"#], 1) : ([], 0)
    }
    mainC.send("Pop up PR 8")
    check("core: [open: URL] opens once a reply finishes, even from a block a later one replaced; a failed reply opens nothing",
          carried == [URL(string: "https://github.com/acme/widgets/pull/7")!] && openMsg == "It's open." && browsed == carried)

    // Chief's [console: …] on a waiting agent: the user answers it in its terminal, the board sees it work, Chief carries on, once
    var consoled: [String] = [], carryOns = 0
    mainC.openConsole = { consoled.append($0) }
    let agentAt = { (st: String) -> [[String: Any]] in
        [["name": "ws-wait", "path": "/w/ws-wait", "agentSessions": ["mc-wait1"], "agent": ["state": st]], ["name": "ws-b", "path": "/w/ws-b", "agent": ["state": "waiting"]]]
    }
    let snap = { (st: String) in mainC.pucks = agentAt(st); mainC.fed(mainC.pucks) }  // as App.queueBuilds: the board, then fed
    responder = { r, _, s in
        if r.contains("dwim.py plan") {  // a board command dwim does alone: nothing reaches Chief, so send() never runs
            return ([#"{"route":"direct","verb":"park","toast":"Parked ws-b","say":"Parked ws-b","actions":[{"verb":"park","ws":"ws-b"}]}"#], 0)
        }
        if r.contains("dwim.py apply") { return ([#"{"done":["ws-b"],"errors":[],"unchanged":[],"undo":"u9","ms":3}"#], 0) }
        guard r.contains("chat.py send") else { return r.contains("autonomy.py gate") ? ([#"{"ok": true}"#], 0) : ([], 0) }
        if s.contains("no longer waiting on them") { carryOns += 1; return ([#"{"e":"done","ok":true,"text":"It moved on. Next, ws-b."}"#], 0) }
        if s.contains("[point]") { return ([#"{"e":"done","ok":true,"text":"Type yes in its terminal.\n[console: mc-wait1]"}"#], 0) }
        return ([#"{"e":"done","ok":true,"text":"ok"}"#], 0)
    }
    snap("working"); mainC.send("[point] not waiting")
    let notWaiting = consoled == ["mc-wait1"] && mainC.pointed == nil  // opened, but nothing to answer
    snap("waiting"); mainC.send("[point] walk me through the blocked ones")
    let armed = consoled.count == 2 && mainC.pointed?.path == "/w/ws-wait"
    mainC.typed(in: "/w/ws-b"); snap("waiting"); snap("working")  // keys in another worktree; then it moves on its own (a prompt timing out)
    let noClaim = carryOns == 0 && mainC.pointed == nil
    snap("waiting"); mainC.send("[point] again")
    mainC.typed(in: "/w/ws-wait/"); snap("waiting")
    let typedWaiting = carryOns == 0 && mainC.pointed?.typed != nil
    snap("working")
    let fired = carryOns == 1 && mainC.pointed == nil && mainC.msgs.contains { $0.text == "ws-wait's agent is working again: carrying on." }
        && sshLog.last { $0.stdin.contains("no longer waiting") }?.stdin.contains("they typed in ws-wait's terminal, and its agent is now working") == true
    snap("working"); snap("done")
    let once = carryOns == 1
    snap("waiting"); mainC.send("[point] newer"); mainC.typed(in: "/w/ws-wait"); mainC.send("never mind, next one")
    snap("working")
    let newerDrops = carryOns == 1 && mainC.pointed == nil
    snap("waiting"); mainC.send("[point] typed one"); mainC.typed(in: "/w/ws-wait")
    let chatSends = sshLog.filter { $0.remote.contains("chat.py send") }.count
    mainC.questions.removeAll()  // no open question for the words to answer
    mainC.input = "park ws-b"; mainC.submit()  // the composer: a board command dwim does alone drops it too
    let submitDrops = mainC.pointed == nil && sshLog.filter { $0.remote.contains("chat.py send") }.count == chatSends
    snap("working")
    let submitNoFire = carryOns == 1
    // a board command dwim does alone while the pointing reply still runs: that reply opens its console but arms nothing (#350 review)
    let unparked = sshOverride
    var pointing: ((String) -> Void)?
    sshOverride = { remote, h, stdin, onLine, onExit in
        if stdin.contains("[point] slow") { pointing = onLine; return Process() }
        return unparked?(remote, h, stdin, onLine, onExit)
    }
    snap("waiting"); mainC.send("[point] slow")
    let opened = consoled.count
    mainC.input = "park ws-b"; mainC.submit()
    sshOverride = unparked
    pointing?(#"{"e":"done","ok":true,"text":"Type yes in its terminal.\n[console: mc-wait1]"}"#)
    let staleNoArm = pointing != nil && mainC.run == nil && consoled.count == opened + 1 && mainC.pointed == nil
    snap("waiting"); mainC.send("[point] by voice"); mainC.typed(in: "/w/ws-wait")
    mainC.voice.ptt = true  // the turn ends without starting a recognizer
    mainC.voice.heard = "captions off"; mainC.voice.turn()
    let commandKeeps = mainC.pointed != nil  // a voice command ("stop" cutting Chief off) isn't a newer message
    mainC.voice.heard = "park ws-b"; mainC.voice.turn()
    let spokenDrops = mainC.pointed == nil
    mainC.voice.ptt = false; mainC.voice.captions = true
    snap("waiting"); mainC.send("[point] asked on the server", on: "devbox"); mainC.typed(in: "/w/ws-wait")  // an inbox answer to another host's Chief
    let armedThere = mainC.pointed?.host == "devbox"
    snap("working")
    let carriedThere = carryOns == 2 && sshLog.last { $0.stdin.contains("no longer waiting") }?.host == "devbox"
    // held: voice mode speaking, then a watch turn in flight; each goes once it's free
    snap("waiting"); mainC.send("[point] voice"); mainC.typed(in: "/w/ws-wait")
    mainC.voice.on = true; mainC.voice.isLive = false; mainC.voice.speaking = 1
    snap("working")
    let heldSpeaking = carryOns == 2 && mainC.pointed?.moved == "working"
    mainC.voice.speaking = 0; mainC.voice.lines = ["The question it just asked, not yet playing"]; snap("working")
    let heldLines = carryOns == 2  // a reply queued to be said holds it too, before `speaking` counts it
    mainC.voice.lines = []; snap("working")
    let afterSpeaking = carryOns == 3 && sshLog.last { $0.stdin.contains("no longer waiting") }?.stdin.hasPrefix(voiceNote) == true
    mainC.voice.isLive = true; mainC.voice.lines = []  // drop the carry-on's own reply, queued to be said
    let liveFree = !mainC.voice.holdsFloor
    mainC.voice.heard = "um"; mainC.voice.lastIn = Date()
    let liveHeld = liveFree && mainC.voice.holdsFloor  // GPT-Live mid-sentence holds it, but not words it never hands off
    mainC.voice.lastIn = Date(timeIntervalSinceNow: -11)
    let liveLetGo = !mainC.voice.holdsFloor
    mainC.voice.heard = ""; mainC.voice.isLive = false
    mainC.voice.on = false
    var parked: ((String) -> Void)?
    let plain = sshOverride
    sshOverride = { remote, h, stdin, onLine, onExit in
        if stdin.contains("Greenlight's watch") { parked = onLine; return Process() }  // in flight until the test finishes it
        return plain?(remote, h, stdin, onLine, onExit)
    }
    snap("waiting"); mainC.send("[point] held by a turn"); mainC.typed(in: "/w/ws-wait")
    mainC.watch = true; mainC.watchedAt = .distantPast; mainC.needs = [:]
    mainC.watched(agentAt("waiting").map { var p = $0; p["state"] = "needs"; return p })
    let watching = parked != nil && mainC.run?.watch == true
    snap("working")
    let heldTurn = carryOns == 3 && mainC.pointed?.moved == "working"
    parked?(#"{"e":"done","ok":true,"text":"(nothing)"}"#)
    sshOverride = plain
    let afterTurn = carryOns == 4 && mainC.pointed == nil
    // a carry-on's next [console: …] waits if they typed in a pane since their answer (it would take their keys); it opens when they didn't
    var carrying: ((String) -> Void)?, carryStdin = ""
    sshOverride = { remote, h, stdin, onLine, onExit in
        if stdin.contains("no longer waiting") { carrying = onLine; carryStdin = stdin; return Process() }
        return plain?(remote, h, stdin, onLine, onExit)
    }
    let nextOne = #"{"e":"done","ok":true,"text":"It moved on. Next, ws-b.\n[console: ws-b]"}"#
    snap("waiting"); mainC.send("[point] guard"); mainC.typed(in: "/w/ws-wait")
    mainC.voice.on = true; mainC.voice.speaking = 1; snap("working")  // moved, but held while voice mode speaks
    let shownBefore = consoled.count
    mainC.typed(in: "/w/ws-wait")  // typing again in its pane (a draft for it) before the carry-on even starts
    mainC.voice.speaking = 0; mainC.voice.on = false; snap("working")
    carrying?(nextOne)
    let keptKeys = carrying != nil && consoled.count == shownBefore && mainC.msgs.last?.text == "Next: ws-b, not opened: you may still be typing in ws-wait's terminal."
        && mainC.pointed?.name == "ws-b"  // still armed: they can open it themselves
    carrying = nil
    snap("waiting"); mainC.send("[point] guard, quiet"); mainC.typed(in: "/w/ws-wait"); snap("working")
    carrying?(nextOne)
    let openedNext = carrying != nil && consoled.last == "ws-b"
    carrying = nil
    snap("waiting"); mainC.send("[point] guard, done")
    mainC.keyAt = Date(timeIntervalSinceNow: -9); mainC.pointed?.typed = mainC.keyAt  // answered 9 s ago, quiet since
    let shownDone = consoled.count
    snap("done")
    let askedDone = carryStdin.contains("has an unsent draft") && carryStdin.contains("is now done")
    carrying?(nextOne)  // done reads like a draft after Esc too: named, not opened
    let namedNext = carrying != nil && askedDone && consoled.count == shownDone && mainC.msgs.last?.text == "Next: ws-b, not opened: you may still be typing in ws-wait's terminal." && mainC.pointed?.name == "ws-b"
    sshOverride = plain
    check("core: [console:] on a waiting agent carries on once the user answers it there (not on its own, another worktree, or after a newer message), once, held while speaking or a turn runs: "
          + "\(notWaiting) \(armed) \(noClaim) \(typedWaiting) \(fired) \(once) \(newerDrops) \(submitDrops) \(submitNoFire) \(staleNoArm) \(commandKeeps) \(spokenDrops) \(armedThere) \(carriedThere) \(heldSpeaking) \(heldLines) \(afterSpeaking) \(liveHeld) \(liveLetGo) \(watching) \(heldTurn) \(afterTurn) \(keptKeys) \(openedNext) \(namedNext)",
          notWaiting && armed && noClaim && typedWaiting && fired && once && newerDrops && submitDrops && submitNoFire && staleNoArm && commandKeeps && spokenDrops && armedThere && carriedThere && heldSpeaking && heldLines && afterSpeaking && liveHeld && liveLetGo && watching && heldTurn && afterTurn && keptKeys && openedNext && namedNext)

    // 6. Watch turn & ping auto/suggest/start
    mainC.pucks = [["name": "ws-watch", "state": "needs", "why": "ci"]]
    responder = { r, _, _ in
        if r.contains("autonomy.py gate") { return ([#"{"ok": true}"#], 0) }
        if r.contains("chat.py send") { return ([#"{"e":"done","ok":true,"text":"(nothing)"}"#], 0) }
        return ([], 0)
    }
    mainC.watched([["name": "ws-old", "state": "working"]])
    mainC.watched([["name": "ws-old", "state": "working"], ["name": "ws-watch", "state": "needs", "why": "ci"]])
    mainC.ping("#start 42")
    let seen42 = mainC.seen() == 42 && mainC.connected
    mainC.ping(#"{"text":"Auto q?\nOptions: a | b","key":"k-auto","auto":{"id":"a9","choice":"a"}}"#)
    mainC.ping(#"{"text":"Sug q?\nOptions: x | y","key":"k-sug","suggest":{"choice":"x","prob":0.88,"count":4,"agree":4}}"#)
    let sugQ = mainC.waiting.first { $0.key == "k-sug" }
    check("core: watchTurn suppresses (nothing), ping parses #start, auto, and suggest",
          seen42 && mainC.questions.contains { $0.auto == "a9" && $0.answer == "Auto: a" }
          && sugQ?.suggest?.choice == "x" && sugQ?.suggest?.count == 4)

    // 7. DWIM direct apply -> undo (success, kept-conflict, failure), pending cancel, fallback, empty actions
    responder = { r, _, _ in
        if r.contains("dwim.py plan") {
            return ([#"{"route":"direct","verb":"park","toast":"Parked ws1","say":"Parked ws1","actions":[{"verb":"park","ws":"ws1"}]}"#], 0)
        }
        if r.contains("dwim.py apply") { return ([#"{"done":["ws1"],"errors":[],"unchanged":[],"undo":"u123","ms":12}"#], 0) }
        if r.contains("dwim.py undo") { return ([#"{"ok":true,"undone":["ws1"],"kept":[]}"#], 0) }
        return ([], 0)
    }
    mainC.dwim("park ws1", source: "chat") { _ in }
    let appliedToast = mainC.latestUndoableToast
    mainC.undoToast(appliedToast?.id)
    let undidMsg = mainC.msgs.last?.text ?? ""

    // Undo failure keeps retry toast; kept-conflict keeps retry toast
    responder = { r, _, _ in
        if r.contains("dwim.py plan") {
            return ([#"{"route":"direct","verb":"hold","toast":"Held ws1","actions":[{"verb":"hold","ws":"ws1"}]}"#], 0)
        }
        if r.contains("dwim.py apply") { return ([#"{"done":["ws1"],"errors":[],"unchanged":[],"undo":"u456","ms":9}"#], 0) }
        if r.contains("dwim.py undo") { return ([#"{"ok":true,"undone":[],"kept":["ws1"]}"#], 0) }
        return ([], 0)
    }
    mainC.dwim("hold ws1", source: "chat") { _ in }
    mainC.undoToast()
    let keptMsg = mainC.msgs.last?.text ?? ""

    // Fallback to Chief passes verb note
    responder = { _, _, _ in ([#"{"route":"chief","verb":"merge","why":"needs confirmation"}"#], 0) }
    var chiefNote = ""
    mainC.dwim("merge ws1", source: "chat") { chiefNote = $0 }

    // Empty actions shows info toast
    responder = { _, _, _ in ([#"{"route":"direct","verb":"park","toast":"Already parked","actions":[]}"#], 0) }
    mainC.dwim("park ws1", source: "chat") { _ in }

    // Pending launch toast cancelled by undoToast
    responder = { _, _, _ in ([#"{"route":"direct","verb":"fix","launch":true,"toast":"Fixing ws1","actions":[{"verb":"fix","ws":"ws1"}]}"#], 0) }
    mainC.dwim("fix ci ws1", source: "chat") { _ in }
    let hadPending = mainC.toasts.contains { $0.pending }
    mainC.undoToast()
    let cancelledPending = !mainC.toasts.contains { $0.pending }
    check("core: DWIM plan/apply/undo/kept/pending-cancel/fallback/empty flows",
          appliedToast?.undo == "u123" && undidMsg.lowercased().contains("undid")
          && keptMsg.contains("Undo the newer edit") && chiefNote.contains("read this as merge")
          && hadPending && cancelledPending)

    // 8. History key navigation (⌃R, arrows, recall, ⌃U, ⌃W, ⌥., !!)
    mainC.sent = [Sent(t: "run unit tests", at: Date()), Sent(t: "fix lint errors", at: Date())]
    let tv = NSTextView(frame: NSRect(x: 0, y: 0, width: 200, height: 60))
    func ev(_ code: Int, _ ch: String, _ m: NSEvent.ModifierFlags = []) -> NSEvent {
        NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: m, timestamp: 0, windowNumber: 0, context: nil,
                         characters: ch, charactersIgnoringModifiers: ch, isARepeat: false, keyCode: UInt16(code))!
    }
    let openedSearch = mainC.historyKey(ev(kVK_ANSI_R, "r", .control), tv) && mainC.hq == ""
    _ = mainC.historyKey(ev(kVK_DownArrow, ""), tv)
    _ = mainC.historyKey(ev(kVK_UpArrow, ""), tv)
    _ = mainC.historyKey(ev(kVK_Return, "\r"), tv)
    let pickedHist = mainC.input == "run unit tests" && mainC.hq == nil
    mainC.input = "echo !!"; let expanded = mainC.historyKey(ev(kVK_Return, "\r"), tv) && mainC.input == "echo run unit tests"
    tv.string = "hello world"; tv.setSelectedRange(NSRange(location: 11, length: 0))
    _ = mainC.historyKey(ev(kVK_ANSI_W, "w", .control), tv)
    let killedWord = tv.string == "hello "
    _ = mainC.historyKey(ev(kVK_ANSI_U, "u", .control), tv)
    let killedLine = tv.string == ""
    _ = mainC.historyKey(ev(kVK_ANSI_Period, ".", .option), tv)
    let yankedLast = tv.string == "tests"
    mainC.input = ""; let recalled = mainC.recall(0) && mainC.input == "run unit tests" && mainC.recall(-1) && mainC.input == ""
    // ⌃C clears input, or stops active run; Esc closes ⌃R
    mainC.input = "temp"; _ = mainC.historyKey(ev(kVK_ANSI_C, "c", .control), tv)
    let ctrlCCleared = mainC.input.isEmpty
    _ = mainC.historyKey(ev(kVK_ANSI_R, "r", .control), tv)
    _ = mainC.historyKey(ev(kVK_Escape, "\u{1b}"), tv)
    let escClosedSearch = mainC.hq == nil
    check("core: historyKey supports Ctrl-R, arrows, bang expand, Ctrl-W/U/C, Option-. and recall",
          openedSearch && pickedHist && expanded && killedWord && killedLine && yankedLast && recalled && ctrlCCleared && escClosedSearch)

    // 9. reply(to:), choose, submit, failed/stale-backend/reset/console chat events, DWIM errors & early undo
    mainC.questions = []
    mainC.ping(#"{"text":"Ship !9?\nOptions: ship | hold","key":"k-ship"}"#)
    let shipQ = mainC.waiting.first { $0.key == "k-ship" }!
    responder = { _, _, _ in ([#"{"e":"done","ok":true,"text":"Shipped."}"#], 0) }
    mainC.reply(to: "Ship !9?", "ship", questionID: shipQ.id)
    let validReplyAnswered = mainC.waiting.isEmpty
    mainC.reply(to: "Ship !9?", "stale", questionID: UUID())
    let expiredRecorded = mainC.msgs.last?.text.contains("no longer open") == true
    mainC.reply(to: "Ship !9?", "legacy")
    mainC.reply(to: "Freeform alert", "noted", freeform: true)
    let splitQ = Question(text: "- CI green\n\nMerge it?", options: ["merge", "hold"], ping: false)
    mainC.questions.append(splitQ)
    mainC.reply(to: "Merge it?\n\n- CI green", "merge", questionID: splitQ.id, freeform: true)
    let splitAnswered = mainC.waiting.isEmpty && mainC.questions.first { $0.id == splitQ.id }?.answer == "merge"
    mainC.reply(to: "Merge it?\n\n- CI green", "actually hold", questionID: splitQ.id, freeform: true)  // already answered: freeform falls back to send, never expires
    check("core: freeform notification reply closes a reordered [screen] chat Question by questionID and falls back once answered",
          splitAnswered && !(mainC.msgs.last?.text.contains("no longer open") == true))
    mainC.questions = []
    let older = Question(text: "Ship the first run?", options: ["yes", "no"], ping: false)
    let newer = Question(text: "Ship the second run?", options: ["yes", "no"], ping: false)
    mainC.questions.append(contentsOf: [older, newer])
    let olderMsg = Msg(.greenlight, older.text); olderMsg.options = older.options
    let newerMsg = Msg(.greenlight, newer.text); newerMsg.options = newer.options
    mainC.msgs.append(contentsOf: [olderMsg, newerMsg])
    responder = { r, _, _ in r.contains("chat.py send") ? ([#"{"e":"done","ok":true,"text":"Done."}"#], 0) : ([], 0) }
    mainC.choose(olderMsg, "no")
    let onlyOlderAnswered = mainC.questions.first { $0.id == older.id }?.answer == "no"
        && mainC.questions.first { $0.id == newer.id }?.answer == nil
    let olderSent = sshLog.last { $0.remote.contains("chat.py send") }?.stdin.contains("(Replying to your chat question #1: \"Ship the first run?\")\nno") == true
    mainC.choose(newerMsg, "yes")
    let newerAnswered = mainC.questions.first { $0.id == newer.id }?.answer == "yes"
    check("core: each pending chat card answers only its own question and names it for Chief",
          onlyOlderAnswered && olderSent && newerAnswered
          && sshLog.last { $0.remote.contains("chat.py send") }?.stdin.contains("(Replying to your chat question #1: \"Ship the second run?\")\nyes") == true)
    mainC.questions = []
    var sameOld = Question(text: "Which run?", options: ["first", "second"], ping: false)
    var sameNew = Question(text: "Which run?", options: ["first", "second"], ping: false)
    sameOld.decisionID = "feed-cafe"; sameNew.decisionID = "beef-cafe"
    mainC.questions.append(contentsOf: [sameOld, sameNew])
    let sameOldMsg = Msg(.greenlight, sameOld.text); sameOldMsg.options = sameOld.options
    let sameNewMsg = Msg(.greenlight, sameNew.text); sameNewMsg.options = sameNew.options
    mainC.msgs.append(contentsOf: [sameOldMsg, sameNewMsg])
    let mappedDistinctly = mainC.question(for: sameOldMsg)?.id == sameOld.id && mainC.question(for: sameNewMsg)?.id == sameNew.id
    mainC.choose(sameNewMsg, "second")
    let sameNewSent = sshLog.last { $0.remote.contains("chat.py send") }?.stdin.contains("(Replying to your chat question #2@beef-cafe: \"Which run?\")\nsecond") == true
    mainC.dismissOn([sameOld])
    let dismissed = sshLog.last { $0.remote.contains("decisions.py dismiss") }.flatMap { $0.stdin.data(using: .utf8) }
        .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [[String: Any]] }?.first
    check("core: identically worded cards map to separate records and the chosen occurrence reaches Chief",
          mappedDistinctly && sameNewSent && (dismissed?["decision_id"] as? String) == "feed-cafe"
          && (dismissed?["ordinal"] as? Int) == 1 && mainC.questions.first { $0.id == sameOld.id }?.answer == nil)
    let msgWithOpts = Msg(.greenlight, "Pick one"); msgWithOpts.options = ["a", "b"]
    mainC.msgs.append(msgWithOpts)
    mainC.choose(msgWithOpts, "a")
    // submit with whitespace, with DWIM candidate, and with open chat question
    mainC.input = "   "; mainC.submit()
    mainC.attached = []
    responder = { _, _, _ in ([#"{"route":"direct","verb":"park","toast":"Parked","actions":[]}"#], 0) }
    mainC.input = "park #42"; mainC.submit()
    // Failed step, stale-backend error, [chat: reset], and DWIM apply error + undo failure
    mainC.model = "gemini-4-neon-high"
    responder = { r, _, _ in
        if r.contains("chat.py send") {
            return ([
                #"{"e":"step","id":"s2","title":"Run test","detail":"","call":"pytest"}"#,
                #"{"e":"step_done","id":"s2","ok":false,"out":"fail"}"#,
                #"{"e":"done","ok":false,"text":"There's an issue with the selected model (gemini-4-neon-high)."}"#,
            ], 0)
        }
        return ([], 0)
    }
    mainC.send("Run tests")
    let staleNoteHit = mainC.msgs.last?.text.contains("older than this app") == true
    mainC.model = "claude-opus-5-5"
    responder = { r, _, _ in
        if r.contains("chat.py send") { return ([#"{"e":"done","ok":true,"text":"Fresh.\n[chat: reset]"}"#], 0) }
        return ([], 0)
    }
    mainC.send("Start over")
    // [chat: reset] clears on a later main-queue turn; until it has, a send is queued behind it (clearing > 0)
    let resetCleared = spin { mainC.clearing == 0 } && mainC.msgs.first?.text.hasPrefix("Context cleared") == true
    // DWIM apply error + undo failure retry
    responder = { r, _, _ in
        if r.contains("dwim.py plan") { return ([#"{"route":"direct","verb":"park","toast":"Parked","actions":[{"verb":"park","ws":"a"}]}"#], 0) }
        if r.contains("dwim.py apply") { return ([#"{"done":[],"errors":["locked"],"unchanged":[],"undo":"u-err","ms":5}"#], 0) }
        if r.contains("dwim.py undo") { return ([], 1) }
        return ([], 0)
    }
    mainC.dwim("park a", source: "chat") { _ in }
    let errToast = mainC.toasts.last
    mainC.undoToast(errToast?.id)
    let retryMsg = mainC.msgs.last?.text.contains("Undo didn't finish") == true
    // Queueing while busy + clear(keepQueue: true) + tailOutbox
    var delayedExit: ((Int32) -> Void)?
    sshOverride = { remote, _, _, _, onExit in
        if remote.contains("chat.py send") { delayedExit = onExit } else { onExit(0) }
        return Process()
    }
    mainC.send("first")
    mainC.send("second")
    let queuedWhileBusy = mainC.queue.count == 1
    mainC.stop()
    delayedExit?(1)
    let stoppedMsg = mainC.msgs.contains { $0.text == "Stopped." }
    mainC.clear()
    check("core: reply, choose, submit, stale-backend, reset, DWIM error/retry, and stop/queue flows",
          validReplyAnswered && expiredRecorded && staleNoteHit && resetCleared && errToast?.failed == true && retryMsg && queuedWhileBusy && stoppedMsg)

    // 9a. An inbox ping's reply goes to the Chief on the host that asked it, not the host the chat is switched to, as the bare
    // reply decisions.heard matches there: this chat's focus, --done buttons and --only scope stay for this chat's next turn
    var sends = [(host: String, remote: String, stdin: String)]()
    sshOverride = { remote, h, stdin, onLine, onExit in
        if remote.contains("chat.py send") { sends.append((h, remote, stdin)); onLine(#"{"e":"done","ok":true,"text":"ok"}"#) }
        onExit(0)
        return Process()
    }
    _ = spin { mainC.clearing == 0 && mainC.run == nil }
    let oldChatHost = mainC.chatHost
    mainC.chatHost = "local"
    mainC.focus = "the ledger window"; mainC.focusSent = ""; mainC.doneSince = ["Merge #7: ok"]
    let oldScope = mainC.scope; mainC.scope = { #"["ledger"]"# }
    var remotePing = Question(text: "ws: verifier uncertain", options: ["proceed", "leave it"], ping: true, key: "ws"); remotePing.host = "srv"
    let oldPing = Question(text: "old: merge?", options: ["merge now", "keep waiting"], ping: true, key: "old")  // saved before `host`: the backend's
    mainC.questions += [remotePing, oldPing]
    mainC.answer(remotePing, "proceed")
    let notedThere = mainC.msgs.contains { $0.text.hasPrefix("Answered on srv") }
    _ = spin { mainC.run == nil }
    let bare = sends.first.map { $0.stdin == "(Replying to your question: \"ws: verifier uncertain\")\nproceed" &&
        !$0.remote.contains("--only") && !$0.remote.contains("--done") } ?? false
    let stateKept = mainC.focusSent == "" && mainC.doneSince == ["Merge #7: ok"]
    mainC.answer(oldPing, "merge now")
    _ = spin { mainC.run == nil }
    mainC.send("plain chat")
    _ = spin { mainC.run == nil }
    mainC.scope = oldScope
    mainC.chatHost = oldChatHost
    check("core: a ping's reply runs bare on the host that asked (\(sends.map(\.host))); a ping without a host and plain chat stay here",
          sends.map(\.host) == ["srv", host, "local"] && notedThere && bare && stateKept && sends.last?.remote.contains("--only") == true)

    // 9a2. Cross-host ping replies preserve r.runHost for approvals, follow-up Options:, [chat: reset], host equivalence, and per-host clearingByHost
    do {
        let xh = Core(session: -9096)
        let prevSsh = sshOverride
        defer {
            sshOverride = prevSsh
            try? FileManager.default.removeItem(at: xh.transcriptFile)
            try? FileManager.default.removeItem(at: xh.questionsURL)
        }
        xh.model = "claude-opus-5-5"
        xh.chatHost = "local"
        xh.scope = { #"["ledger"]"# }
        xh.doneSince = ["LocalBtn: ok"]

        // Host equivalence: "" and "local" are the same host; a local-alias ping does not take the cross-host path
        let hostEqOk = sameHost("", "local") && sameHost("local", "") && !sameHost("srv", "local") && !sameHost("srv", "") && sameHost("srv", "srv")
        var xhSends = [(host: String, remote: String, stdin: String)]()
        var xhNews = [String]()
        var replyMode = "plain"
        sshOverride = { remote, h, stdin, onLine, onExit in
            if remote.contains("chat.py new") {
                xhNews.append(h)
                onExit(0)
                return Process()
            }
            if remote.contains("chat.py send") {
                xhSends.append((h, remote, stdin))
                switch replyMode {
                case "approve":
                    onLine(#"{"e":"approval","items":[{"id":"0123456789ab","tool":"Bash","kind":"exec","what":"gh pr merge 1","always":["Bash(gh pr merge:*)"]}]}"#)
                    onLine(#"{"e":"usage","context":99999}"#)
                    onLine(#"{"e":"done","ok":true,"text":"Need ok on srv.","context":99999,"window":128000}"#)
                case "deny":
                    onLine(#"{"e":"approval","items":[{"id":"fedcba987654","tool":"Bash","kind":"exec","what":"git push"}]}"#)
                    onLine(#"{"e":"done","ok":true,"text":"Need push ok on srv."}"#)
                case "options":
                    onLine(#"{"e":"done","ok":true,"text":"Merge #42 too?\nOptions: merge | hold"}"#)
                case "reset":
                    onLine(#"{"e":"done","ok":true,"text":"Resetting remote.\n[chat: reset]"}"#)
                default:
                    onLine(#"{"e":"done","ok":true,"text":"ok"}"#)
                }
            }
            onExit(0)
            return Process()
        }

        var localAliasPing = Question(text: "mac: run build?", options: ["yes", "no"], ping: true, key: "mac")
        localAliasPing.host = ""
        xh.questions.append(localAliasPing)
        xh.answer(localAliasPing, "yes")
        let localAliasSameHost = !xh.msgs.contains { $0.text.hasPrefix("Answered on this Mac") }
            && xhSends.last?.remote.contains("--only") == true
        xh.doneSince = ["LocalBtn: ok"]  // restore after same-host turn consumed it

        // Cross-host approval preserves r.runHost, keeps chatHost's pending approval & context meter intact, and routes approve/always to "srv"
        xh.context = 42_000; xh.window = 200_000
        let localPending = Msg(.greenlight, "local pending")
        localPending.approvals = [Approval(id: "aaaabbbbcccc", tool: "Bash", what: "ls /tmp", kind: "exec")]
        localPending.approvalsAt = Date()
        xh.msgs.append(localPending)
        replyMode = "approve"
        var srvApprovePing = Question(text: "ws: merge pr?", options: ["merge", "wait"], ping: true, key: "ws-app")
        srvApprovePing.host = "srv"
        xh.questions.append(srvApprovePing)
        xh.answer(srvApprovePing, "merge")
        let remoteApproveMsg = xh.msgs.last
        let savedHostRoundTrip = remoteApproveMsg.flatMap { try? JSONEncoder().encode($0.saved) }
            .flatMap { try? JSONDecoder().decode(Msg.Saved.self, from: $0) }
            .map(Msg.init)?.host == "srv"
        let meterAndLocalKept = remoteApproveMsg?.host == "srv" && localPending.decided == nil
            && xh.context == 42_000 && xh.window == 200_000
        replyMode = "plain"
        xhSends.removeAll()
        if let m = remoteApproveMsg { xh.approve(m, always: true) }
        let approvedOnSrv = remoteApproveMsg?.decided == "always" && xhSends.count == 1
            && xhSends[0].host == "srv" && xhSends[0].remote.contains("--approve") && xhSends[0].remote.contains("--always")
            && !xhSends[0].remote.contains("--only") && !xhSends[0].remote.contains("--done")
            && xh.doneSince == ["LocalBtn: ok"] && localPending.decided == nil

        // Cross-host deny does not pollute chatHost's doneSince
        replyMode = "deny"
        var srvDenyPing = Question(text: "ws: push?", options: ["push", "no"], ping: true, key: "ws-deny")
        srvDenyPing.host = "srv"
        xh.questions.append(srvDenyPing)
        xh.answer(srvDenyPing, "push")
        let remoteDenyMsg = xh.msgs.last
        if let m = remoteDenyMsg { xh.deny(m) }
        let deniedClean = remoteDenyMsg?.decided == "denied" && xh.doneSince == ["LocalBtn: ok"]
        localPending.decided = "denied"  // clear local pending so queue tests below run freely

        // Cross-host follow-up Options: propagates host, does not hijack chatHost submit(), and routes choose() to "srv" without closing chatHost questions
        replyMode = "options"
        var srvOptPing = Question(text: "ws: check?", options: ["go", "stop"], ping: true, key: "ws-opt")
        srvOptPing.host = "srv"
        xh.questions.append(srvOptPing)
        xh.answer(srvOptPing, "go")
        let followMsg = xh.msgs.last
        let followQ = followMsg.flatMap { xh.question(for: $0) }
        replyMode = "plain"
        xhSends.removeAll()
        xh.input = "local composer message"
        xh.submit()
        let submitStayedLocal = xhSends.count == 1 && xhSends[0].host == "local"
            && xhSends[0].remote.contains("--only") && xh.questions.first { $0.id == followQ?.id }?.answer == nil
        let localChatQ = Question(text: "Local choice?", options: ["a", "b"], ping: false)
        xh.questions.append(localChatQ)
        xhSends.removeAll()
        if let m = followMsg { xh.choose(m, "merge") }
        let followRouted = followMsg?.host == "srv" && followQ?.host == "srv" && followQ?.ping == false
            && xhSends.count == 1 && xhSends[0].host == "srv"
            && xhSends[0].stdin == "(Replying to your chat question #1: \"Merge #42 too?\")\nmerge"
            && xh.questions.first { $0.id == localChatQ.id }?.answer == nil

        // Cross-host [chat: reset] does not clear chatHost
        xhNews.removeAll()
        replyMode = "reset"
        var srvResetPing = Question(text: "ws: reset?", options: ["yes", "no"], ping: true, key: "ws-rst")
        srvResetPing.host = "srv"
        xh.questions.append(srvResetPing)
        xh.answer(srvResetPing, "yes")
        RunLoop.main.run(until: Date() + 0.05)
        let resetIgnored = xhNews.isEmpty && xh.clearing == 0
            && xh.msgs.first?.text.hasPrefix("Context cleared") != true

        // Per-host clearingByHost: answering a "srv" ping while "srv" is clearing queues it,
        // without blocking "local" chat sends, and drains once "srv"'s `chat.py new` exits
        var srvNewExit: ((Int32) -> Void)?
        xhSends.removeAll()
        sshOverride = { remote, h, stdin, onLine, onExit in
            if remote.contains("chat.py new") {
                if h == "srv" { srvNewExit = onExit } else { onExit(0) }
                return Process()
            }
            if remote.contains("chat.py send") {
                xhSends.append((h, remote, stdin))
                onLine(#"{"e":"done","ok":true,"text":"ok"}"#)
            }
            onExit(0)
            return Process()
        }
        xh.chatHost = "srv"
        xh.switchProject(to: "local", label: "mac-app")
        let clearStates = xh.clearing == 0 && xh.clearingCount(on: "srv") == 1 && srvNewExit != nil
        var clearRacePing = Question(text: "ws: still clearing?", options: ["ok", "no"], ping: true, key: "ws-clr")
        clearRacePing.host = "srv"
        xh.questions.append(clearRacePing)
        xh.answer(clearRacePing, "ok")
        let queuedForSrv = xh.queue.count == 1 && xhSends.isEmpty
        xh.queue.append(Core.Queued(text: "queued local while srv clears"))
        xh.next()  // must skip the clearing "srv" item and run the queued "local" turn
        let localNotBlocked = xhSends.map(\.host) == ["local"] && xh.queue.count == 1 && xh.queue.first?.on == "srv"
        srvNewExit?(0)
        let srvDrainedAfterNew = xh.clearingCount(on: "srv") == 0 && xh.queue.isEmpty && xhSends.map(\.host) == ["local", "srv"]

        check("core: cross-host approvals/deny/Options/submit/reset, host equivalence, and per-host clearingByHost (\(hostEqOk),\(localAliasSameHost),\(savedHostRoundTrip),\(meterAndLocalKept),\(approvedOnSrv),\(deniedClean),\(submitStayedLocal),\(followRouted),\(resetIgnored),\(clearStates),\(queuedForSrv),\(localNotBlocked),\(srvDrainedAfterNew))",
              hostEqOk && localAliasSameHost && savedHostRoundTrip && meterAndLocalKept && approvedOnSrv
              && deniedClean && submitStayedLocal && followRouted && resetIgnored && clearStates && queuedForSrv && localNotBlocked && srvDrainedAfterNew)
    }

    // 9b. Turns that outlive the app: the "turn" id is kept until the reply, a dropped connection follows the turn again,
    // a relaunch picks it up (or notes it's gone), and quitting leaves it for the next launch
    let tid = String(repeating: "ab", count: 16)
    var follows = 0
    var followReply: (lines: [String], code: Int32) = ([], 0)
    var pendingMidTurn = false
    Core.refollowDelay = 0
    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        if remote.contains("chat.py send") {
            onLine(#"{"e":"turn","id":"\#(tid)"}"#)
            onLine("Last login: from the shell")  // not the turn's: follow never sends it
            onLine(#"{"e":"step","id":"s1","title":"Looking","detail":"","call":""}"#)
            pendingMidTurn = (ud.dictionary(forKey: mainC.pendingKey)?["id"] as? String) == tid
            onLine(#"{"e":"step","id":"s2","title":"Reading","detail":{"a":1}"#)  // cut off by the drop, at a "}" even
            onExit(255)  // the connection drops before the reply
        } else if remote.contains("chat.py follow") {
            follows += 1
            for l in followReply.lines { onLine(l) }
            onExit(followReply.code)
        } else { onExit(0) }
        return Process()
    }
    followReply = ([#"{"e":"step","id":"s1","title":"Looking","detail":"","call":""}"#, #"{"e":"step","id":"s2","title":"Reading","detail":"","call":""}"#,
                    #"{"e":"done","ok":true,"text":"Back."}"#], 0)
    let wasVerbose = mainC.verbose
    mainC.verbose = true; mainC.feed.clear()
    mainC.send("A long one")
    RunLoop.main.run(until: Date() + 0.1)
    let refollowed = follows == 1 && mainC.msgs.last?.text == "Back." && mainC.msgs.last?.steps.map(\.id) == ["s1", "s2"]  // s1 once, s2 whole
        && sshLog.contains { $0.remote.contains("follow '\(tid)'") || $0.remote.contains("follow \(tid)") }
        && mainC.feed.lines.filter { $0.kind == .call && $0.text.contains("Looking") }.count == 1  // the replayed step isn't logged again
    mainC.verbose = wasVerbose
    let clearedAfterReply = ud.dictionary(forKey: mainC.pendingKey) == nil && mainC.run == nil
    // a long turn through more drops than the tries: each follow brings something new, so the tries start over
    let followOverride = sshOverride
    var drops = 0
    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        if remote.contains("chat.py send") {
            onLine(#"{"e":"turn","id":"\#(tid)"}"#)
            onExit(255)
        } else if remote.contains("chat.py follow") {
            drops += 1
            for k in 0..<drops { onLine(#"{"e":"status","text":"step \#(k)"}"#) }  // the log so far, one line longer each time
            if drops > 6 { onLine(#"{"e":"done","ok":true,"text":"Made it."}"#); onExit(0) } else { onExit(255) }
        } else { onExit(0) }
        return Process()
    }
    mainC.send("Very long")
    RunLoop.main.run(until: Date() + 0.2)
    let triesReset = drops == 7 && mainC.msgs.last?.text == "Made it."
    sshOverride = followOverride
    followReply = ([], 255)  // the host stays away: five tries, then lost, but the id stays for the next launch
    follows = 0
    mainC.send("Another")
    RunLoop.main.run(until: Date() + 0.2)
    let gaveUp = follows == 5 && mainC.msgs.last?.text.contains("Lost the connection") == true && mainC.run == nil
        && (ud.dictionary(forKey: mainC.lostKey)?["id"] as? String) == tid
    // the next sends take over pendingKey: one fails before its "turn" (the host still away), one is refused there
    sshOverride = { _, _, _, _, onExit in onExit(255); return Process() }
    mainC.send("While away")
    RunLoop.main.run(until: Date() + 0.05)
    sshOverride = { _, _, _, onLine, onExit in
        onLine(#"{"e":"turn","id":"\#(String(repeating: "cd", count: 16))"}"#)
        onLine(#"{"e":"done","ok":false,"text":"Another message is still running in this chat."}"#)
        onExit(0)
        return Process()
    }
    mainC.send("Back again")
    RunLoop.main.run(until: Date() + 0.05)
    let lostKept = (ud.dictionary(forKey: mainC.lostKey)?["id"] as? String) == tid && mainC.run == nil
    sshOverride = followOverride
    followReply = ([#"{"e":"done","ok":true,"text":"The lost one."}"#], 0)
    mainC.resumeTurn()  // the next launch
    RunLoop.main.run(until: Date() + 0.05)
    let lostResumed = mainC.msgs.last?.text == "The lost one." && ud.dictionary(forKey: mainC.lostKey) == nil
        && ud.dictionary(forKey: mainC.pendingKey) == nil
    ud.set(["id": tid, "question": "From before", "watch": false, "checkIn": false], forKey: mainC.pendingKey)
    followReply = ([#"{"e":"done","ok":true,"text":"Resumed."}"#], 0)
    mainC.resumeTurn()
    RunLoop.main.run(until: Date() + 0.05)
    let resumed = mainC.msgs.last?.text == "Resumed." && ud.dictionary(forKey: mainC.pendingKey) == nil
    ud.set(["id": tid, "question": "Pruned", "watch": false, "checkIn": false], forKey: mainC.pendingKey)
    followReply = ([], 3)
    mainC.resumeTurn()
    let goneNoted = mainC.msgs.last?.text.contains("is gone") == true && mainC.run == nil && ud.dictionary(forKey: mainC.pendingKey) == nil
    ud.set(["id": "../../etc", "question": "Bad"], forKey: mainC.pendingKey)
    follows = 0
    mainC.resumeTurn()
    let badIdIgnored = mainC.run == nil && follows == 0 && ud.dictionary(forKey: mainC.pendingKey) == nil
    ud.removeObject(forKey: mainC.pendingKey)
    Core.quitting = true  // the app quits mid-turn: nothing is finished, the id stays for the next launch
    mainC.send("Quitting")
    let keptForRelaunch = mainC.run != nil && (ud.dictionary(forKey: mainC.pendingKey)?["id"] as? String) == tid
    Core.quitting = false
    ud.set(["id": tid], forKey: mainC.lostKey)
    mainC.clear()
    let clearForgets = ud.dictionary(forKey: mainC.pendingKey) == nil && ud.dictionary(forKey: mainC.lostKey) == nil
    Core.refollowDelay = 2.0
    check("core: turns keep their id until the reply, follow again after a drop, resume after a relaunch, and survive quitting",
          pendingMidTurn && refollowed && clearedAfterReply && triesReset && gaveUp && lostKept && lostResumed && resumed && goneNoted && badIdIgnored && keptForRelaunch && clearForgets)

    // 10. Additional Core branches: error notes, inbox R/1/Up keys, question(for:) fallback, tailOutbox, voice-on DWIM, checkInTurn
    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        let (lines, code) = responder(remote, h, stdin)
        for l in lines { onLine(l) }
        onExit(code)
        return Process()
    }
    responder = { _, _, _ in ([], 1) }
    mainC.loadAutonomy(); mainC.setAutonomy(["--gate", "0.5"]); mainC.undoAudit("bad")
    let autErr = mainC.autonomyNote.contains("Couldn't")
    mainC.setSystemOne(provider: "jev")
    responder = { _, _, _ in ([#"{"provider":"local","fallback":"","key":false}"#], 0) }
    mainC.loadSystemOne()
    let s1WriteErr = mainC.s1Note.contains("Couldn't save")
    // inboxKey R, digit 1, Up arrow
    mainC.questions = []
    mainC.ping(#"{"text":"First?\nOptions: go | stay","key":"k1"}"#)
    mainC.ping(#"{"text":"Second?\nOptions: a | b","key":"k2"}"#)
    _ = mainC.inboxKey(ev(kVK_DownArrow, ""))
    _ = mainC.inboxKey(ev(kVK_UpArrow, ""))
    let openedReply = mainC.inboxKey(ev(kVK_ANSI_R, "r")) && mainC.replyingTo != nil
    responder = { _, _, _ in ([#"{"e":"done","ok":true,"text":"Ok"}"#], 0) }
    let pickedDigit = mainC.inboxKey(ev(kVK_ANSI_1, "1")) && mainC.waiting.count == 1
    // question(for:) fallback by options when text differs
    mainC.questions.append(Question(text: "Original wording", options: ["optA", "optB"], ping: false))
    let reworded = Msg(.greenlight, "Reworded"); reworded.options = ["optA", "optB"]
    mainC.msgs.append(reworded)
    let matchedFallback = mainC.question(for: reworded)?.text == "Original wording"
    // tailOutbox + DWIM with voice.on = true
    responder = { r, _, _ in
        if r.contains("outbox.jsonl") { return (["#start 5", #"{"text":"Tailed ping?","key":"kt"}"#], 0) }
        if r.contains("dwim.py plan") { return ([#"{"route":"direct","verb":"park","toast":"Parked v","say":"Parked v","actions":[{"verb":"park","ws":"v"}]}"#], 0) }
        if r.contains("dwim.py apply") { return ([#"{"done":["v"],"errors":[],"unchanged":[],"undo":"uv1","ms":4}"#], 0) }
        if r.contains("dwim.py undo") { return ([#"{"ok":true,"undone":["v"],"kept":[]}"#], 0) }
        return ([], 0)
    }
    mainC.tailOutbox()
    mainC.voice.on = true; mainC.voice.isLive = false
    mainC.dwim("park v", source: "voice") { _ in }
    mainC.undoToast()
    mainC.voice.on = false
    // checkIn() when idle past threshold (if atMac)
    mainC.checkInMins = 1; mainC.lastActive = Date(timeIntervalSinceNow: -120); mainC.checkedIn = false
    responder = { _, _, _ in ([#"{"ok": true}"#], 0) }
    mainC.checkIn()
    check("core: error notes, inbox R/1/Up, question fallback, tailOutbox, and voice-on DWIM paths",
          autErr && s1WriteErr && openedReply && pickedDigit && matchedFallback && mainC.waiting.contains { $0.key == "kt" })
    // an open chat question asked since the last action holds the check-in; a ping, another host's, an answered one or an older one doesn't.
    // checkInHeld is both of checkIn()'s guards (checkIn() itself also needs real HID input in the last 2 minutes, so it can't be driven here)
    mainC.questions = []; mainC.lastActive = Date(timeIntervalSinceNow: -120)
    let freeBefore = !mainC.hasOpenChatQuestion && !mainC.checkInHeld
    mainC.questions.append(Question(text: "Ping?", options: ["a"], ping: true))
    let pingFree = !mainC.hasOpenChatQuestion && !mainC.checkInHeld
    var elsewhere = Question(text: "Other host?", options: ["a", "b"], ping: false); elsewhere.host = "elsewhere.invalid"
    mainC.questions.append(elsewhere)
    let otherHostFree = !mainC.hasOpenChatQuestion && !mainC.checkInHeld
    mainC.questions.append(Question(text: "Next?", options: ["x", "y"], ping: false))
    let holds = mainC.hasOpenChatQuestion && mainC.checkInHeld
    mainC.lastActive = Date()
    let olderFree = !mainC.hasOpenChatQuestion && !mainC.checkInHeld
    mainC.lastActive = Date(timeIntervalSinceNow: -120)  // back before the question, so only the answer can free it
    mainC.questions = mainC.questions.map { var q = $0; q.answer = "x"; return q }
    let answeredFree = !mainC.hasOpenChatQuestion && !mainC.checkInHeld
    check("core: an open chat question holds the idle check-in",
          freeBefore && pingFree && otherHostFree && holds && olderFree && answeredFree)

    // 11. RulesStore full sshOverride lifecycle + Core helpers (localShown, hostPending, shortcut, showDockIcon, pasteFiles, maxTotal, gemini-4-neon migration)
    var removedStdin = [String]()
    var removeErr = false
    responder = { r, _, s in
        if r.contains("task 'repos'") {
            return ([#"{"repos":[{"name":"widgets","path":"acme/widgets","checkout":"/srv/widgets"}],"registered":["/srv/widgets","/srv/local-only"],"ade":"native"}"#], 0)
        }
        if r.contains("task 'repo-remove'") {
            removedStdin.append(s)
            if removeErr { return ([#"{"error":"repo 'local-only' names 2 registered repos"}"#], 0) }
            return ([#"{"ok":true,"repo":"widgets","unregistered":["/srv/widgets"],"removed_config":["lifecycle"],"still_in_ade":false}"#], 0)
        }
        if r.contains("instructions-") { return ([#"{"text":"Be brief"}"#], 0) }
        if r.contains("memory-") { return ([#"{"notes":[{"name":"n1","text":"hello"}]}"#], 0) }
        if r.contains("lifecycle-") { return ([#"{"stages":[{"key":"ci","req":"ci","done":"ci"}],"options":{},"rules":"","intro":"","source":"default","builtins":{"ci":"CI"}}"#], 0) }
        if r.contains("autorun-") { return ([#"{"on":{"ci":0},"kinds":[{"kind":"ci","when":"fail","gates":["a"]}]}"#], 0) }
        if r.contains("prompt-") { return ([#"{"kind":"review","text":"Mine","default":"Def","own":true,"vars":["mr"]}"#], 0) }
        return ([], 0)
    }
    let rs = RulesStore()
    rs.load(); rs.setAuto("ci", 0); rs.reviewOwn = true; rs.review = "Custom"; rs.saveReview()
    rs.save(); rs.reset(); rs.saveInstructions(); rs.note = "n1"; rs.noteText = "body"; rs.saveNote(); rs.deleteNote()
    let loadedBoth = rs.repos.contains("widgets") && rs.repos.contains("local-only") && rs.repoCheckouts["widgets"] == "/srv/widgets" && rs.adeBackend == "native"
    removeErr = true
    var errCallbackHit = false
    rs.removeRepo("local-only") { _ in errCallbackHit = true }
    let keptOnErr = !errCallbackHit && rs.repos.contains("local-only") && rs.projNote.contains("2 registered repos")
    removeErr = false
    var removedNote: String?
    rs.pick("widgets")
    rs.removeRepo("widgets") { removedNote = $0 }
    let removedOk = removedNote == "" && !rs.repos.contains("widgets") && rs.repoPaths["widgets"] == nil
        && rs.repoCheckouts["widgets"] == nil && rs.repo.isEmpty
        && (removedStdin.last?.contains("/srv/widgets") ?? false) && (removedStdin.last?.contains("acme/widgets") ?? false)
    _ = (mainC.localShown, mainC.hostPending, mainC.shortcut, mainC.pasteFiles())
    mainC.dockIcon = "Default"
    // Legacy gemini-4-neon migration on session 0 (uses isolated unittest UserDefaults)
    ud.set("gemini-4-neon", forKey: "model")
    let migC = Core(session: 0)
    let migrated = ud.string(forKey: "model") == "gemini-4-neon-medium" && migC.msgs.contains { $0.text.contains("agy") }
    // maxTotal (>20 MB) refusal in Core.attach
    let bigChunk = Data(repeating: 0x41, count: 4 << 20)
    mainC.files = (0..<4).map { ChatFile(name: "f\($0).png", kind: "image", data: bigChunk, thumb: nil) }
    mainC.attach(Data(repeating: 0x41, count: 4_500_000), name: "f5.png")
    RunLoop.main.run(until: Date() + 0.1)
    check("core: RulesStore round-trip, removeRepo, legacy gemini-4-neon migration, and helpers",
          loadedBoth && keptOnErr && removedOk && rs.instructions == "Be brief" && migrated && !bigChunk.isEmpty)

    // 12. Per-project host setting, resolution, snapshot/tree merging, and project switch clearing chat context onto target host
    let hostMap = parseRepoHosts([
        "greenlight-ios": ["mode": "mac", "target": "mac", "needs_mac": true, "reason": "Xcode project"],
        "greenlight": ["mode": "auto", "target": "mac", "needs_mac": true, "reason": "macOS/iOS app"],
        "backend": ["mode": "auto", "target": "server", "needs_mac": false, "reason": ""],
        "api": ["mode": "server", "target": "server", "needs_mac": false, "reason": ""],
    ])
    let hostProjs: [[String: Any]] = [
        ["id": "pios", "name": "iOS", "repos": ["org/greenlight-ios"], "paths": ["/w/ios"]],
        ["id": "pgl", "name": "Greenlight", "repos": ["greenlight"], "paths": ["/w/gl"]],
        ["id": "papi", "name": "API", "repos": ["api", "backend"], "paths": ["/w/api"]],
    ]
    check("project host: server default for All/server repos, local for mac/auto-mac projects, mixed -> server",
          resolveProjectHost(only: nil, projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "devbox"
          && resolveProjectHost(only: ["pios"], projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "local"
          && resolveProjectHost(only: ["pgl"], projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "local"
          && resolveProjectHost(only: ["papi"], projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "devbox"
          && resolveProjectHost(only: ["pios", "pgl"], projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "local"
          && resolveProjectHost(only: ["pios", "papi"], projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox") == "devbox"
          && resolveProjectHost(only: ["papi"], projList: hostProjs, repoHosts: hostMap, defaultHost: "local") == "local"
          && lookupRepoHost("org/greenlight-ios", in: hostMap)?.target == "mac"
          && lookupRepoHost("api", in: hostMap)?.target != "mac"
          && hostBadgeName("local", defaultHost: "devbox") == "Mac"
          && hostBadgeName("devbox", defaultHost: "devbox") == "devbox")
    func scoped(up: Bool = false, shown: Bool = true, narrowed: Bool = true, chief: String = "devbox", _ only: [String]) -> Bool {
        basementScopesChief(upstairs: up, basementShown: shown, centerNarrowed: narrowed, chiefHost: chief,
                            basementHost: resolveProjectHost(only: only, projList: hostProjs, repoHosts: hostMap, defaultHost: "devbox"))
    }
    check("Chief's scope: the Basement's pick only while it's the floor that's up (upstairs, even with the Center shown under it), the Center narrowed, on Chief's host",
          scoped(["papi"]) && scoped(chief: "local", ["pios"]) && !scoped(["pios"]) && !scoped(chief: "local", ["papi"])
          && !scoped(up: true, ["papi"]) && !scoped(shown: false, ["papi"]) && !scoped(narrowed: false, ["papi"]))

    let mergedSnap = mergeSnapshots(
        ["ts": 10, "scanned": 10, "pucks": [["name": "srv-1", "path": "/srv/1", "nativeHost": true]], "trees": [["path": "/mac/1", "nativeHost": false], ["path": "/srv/tree", "nativeHost": true]]],
        ["ts": 12, "scanned": 12, "pucks": [
            ["name": "srv-1", "path": "/srv/1", "nativeHost": false],
            ["name": "mac-1", "path": "/mac/1", "nativeHost": true],
        ], "trees": [["path": "/srv/1", "nativeHost": false]]],
        primaryHost: "devbox", secondaryHost: "local"
    )
    let mergedSnapPrimaryErr = mergeSnapshots(
        ["ts": 10, "scanned": 10, "scan_started": 8, "scan_error": ["ts": 15, "msg": "GitLab login expired", "fix": "run glab auth login, then ↻"], "pucks": [], "trees": []],
        ["ts": 12, "scanned": 12, "pucks": [], "trees": []],
        primaryHost: "devbox", secondaryHost: "local"
    )
    let mergedSnapSecondaryErr = mergeSnapshots(
        ["ts": 10, "scanned": 10, "pucks": [], "trees": []],
        ["ts": 12, "scanned": 12, "scan_error": ["ts": 18, "msg": "Orca unreachable", "fix": "check Orca is running, then ↻"], "pucks": [], "trees": []],
        primaryHost: "devbox", secondaryHost: "local"
    )
    let mergedSnapBothErr = mergeSnapshots(
        ["ts": 10, "scanned": 10, "scan_error": ["ts": 15, "msg": "GitLab login expired", "fix": ""], "pucks": [], "trees": []],
        ["ts": 12, "scanned": 12, "scan_error": ["ts": 20, "msg": "GitHub rate limited", "fix": ""], "pucks": [], "trees": []],
        primaryHost: "devbox", secondaryHost: "local"
    )
    check("mergeSnapshots preserves scan_error across dual-host merges, picks the newer error, and omits scan_started",
          (mergedSnapPrimaryErr?["scan_error"] as? [String: Any])?["msg"] as? String == "GitLab login expired"
          && mergedSnapPrimaryErr?["scan_started"] == nil
          && (mergedSnapSecondaryErr?["scan_error"] as? [String: Any])?["msg"] as? String == "Orca unreachable"
          && (mergedSnapBothErr?["scan_error"] as? [String: Any])?["msg"] as? String == "GitHub rate limited")
    let halves = (mergedSnapPrimaryErr?["halves"] as? [[String: Any]]) ?? []
    check("mergeSnapshots keeps each host's own ts, scan time and scan start beside the max (a frozen half shows; a scan settles its own host's hexes)",
          halves.count == 2 && halves[0]["host"] as? String == "devbox" && halves[0]["ts"] as? Int == 10 && halves[0]["scan_started"] as? Int == 8
          && halves[1]["host"] as? String == "local" && halves[1]["label"] as? String == "Mac" && halves[1]["scanned"] as? Int == 12 && halves[1]["scan_started"] == nil
          && mergedSnapPrimaryErr?["ts"] as? Int == 12
          && (mergeSnapshots(nil, ["ts": 5, "pucks": []], primaryHost: "devbox", secondaryHost: "local")?["halves"] as? [[String: Any]])?.count == 1)
    let mergedPucks = (mergedSnap?["pucks"] as? [[String: Any]]) ?? []
    let mergedSnapTrees = (mergedSnap?["trees"] as? [[String: Any]]) ?? []
    let mergedTrees = mergeTreesPayload(
        ["trees": [["path": "/srv/a", "project": "greenlight", "nativeHost": true]], "panes": ["mc-srv": ["state": "done"]],
         "repoHosts": ["greenlight": ["mode": "auto", "target": "server", "needs_mac": false, "reason": ""]], "ts": 200, "scanned": 190],
        ["trees": [["path": "/srv/a", "project": "greenlight", "nativeHost": false],
                   ["path": "/mac/a", "project": "greenlight", "nativeHost": true]], "panes": ["mc-mac": ["state": "working"]],
         "repoHosts": ["greenlight": ["mode": "server", "target": "server", "needs_mac": true, "reason": "macOS/iOS app"]],
         "ts": 210, "scanned": 150, "scan_error": ["msg": "Orca unreachable", "fix": "", "ts": 205]],
        primaryHost: "devbox", secondaryHost: "local"
    )
    let combinedHost = parseRepoHosts(mergedTrees?["repoHosts"])["greenlight"]
    let mergedPanes = (mergedTrees?["panes"] as? [String: Any]) ?? [:]
    let mergedTreeList = (mergedTrees?["trees"] as? [[String: Any]]) ?? []
    let foldedMap = mergeRepoHostMaps([:], parseRepoHosts([
        "ios-app": ["mode": "server", "target": "server", "needs_mac": false, "reason": ""],
        "acme/ios-app": ["mode": "mac", "target": "mac", "needs_mac": true, "reason": "Xcode project"],
    ]))
    let preservedAutoMap = mergeRepoHostMaps([:], parseRepoHosts([
        "mac-app": ["mode": "auto", "target": "server", "needs_mac": false, "reason": ""],
        "acme/mac-app": ["mode": "server", "target": "server", "needs_mac": true, "reason": "macOS/iOS app"],
    ]))
    let downgradedMap = setRepoHostInMap(foldedMap, repo: "ios-app",
                                         info: RepoHostInfo(mode: "server", target: "server", needsMac: false, reason: ""))
    let savedOnlyHost = resolveProjectHost(
        only: ["pempty"],
        projList: [["id": "pempty", "name": "Empty", "repos": [String](), "paths": [String]()]],
        savedProjects: [["id": "pempty", "name": "Empty", "repos": ["acme/ios-app"], "dirs": [String]()]],
        repoHosts: foldedMap, defaultHost: "devbox"
    )
    let srvUsage: [[String: Any]] = [["id": "claude", "state": "ok"]], macUsage: [[String: Any]] = [["id": "codex", "state": "na"]]
    let uBoth = mergeSnapshots(["usage": srvUsage], ["usage": macUsage], primaryHost: "devbox", secondaryHost: "local")?["usage"] as? [[String: Any]]
    let uMac = mergeTreesPayload(["usage": [[String: Any]]()], ["usage": macUsage], primaryHost: "devbox", secondaryHost: "local")?["usage"] as? [[String: Any]]
    let uNone = mergeTreesPayload(["trees": [[String: Any]]()], nil, primaryHost: "devbox", secondaryHost: "local")?["usage"]
    let listOf: ([String: Any]?, [String: Any]?) -> Bool? = { mergeTreesPayload($0, $1, primaryHost: "devbox", secondaryHost: "local")?["listOk"] as? Bool }
    check("trees merge: listOk is false when either host's listing was incomplete (tmux or an ADE), true when both were complete or said nothing",
          listOf(["listOk": true], ["listOk": true]) == true && listOf(["listOk": false], ["listOk": true]) == false
          && listOf(["listOk": true], ["listOk": false]) == false && listOf(["trees": [[String: Any]]()], nil) == true
          && listOf(nil, ["listOk": true]) == false)  // no server trees: its sessions unknown
    var pubSrv: [String: Any]? = ["trees": [[String: Any]](), "listOk": true], pubMac: [String: Any]? = nil
    let srvOnly = treesToPublish(server: &pubSrv, local: &pubMac, merge: true, primaryHost: "devbox", localPending: true)
    let macFailed = treesToPublish(server: &pubSrv, local: &pubMac, merge: true, primaryHost: "devbox", localPending: false)
    let localOnly = treesToPublish(server: &pubMac, local: &pubSrv, merge: false, primaryHost: "local")
    var noSrv: [String: Any]? = nil, mac: [String: Any]? = ["trees": [[String: Any]](), "listOk": true]
    let srvComing = treesToPublish(server: &noSrv, local: &mac, merge: true, primaryHost: "devbox", serverPending: true)
    mac = ["trees": [[String: Any]](), "listOk": true]
    let srvFailed = treesToPublish(server: &noSrv, local: &mac, merge: true, primaryHost: "devbox", serverPending: false)
    check("trees publish: hostsPending while a host's first trees are coming; not once its fetch failed or when it never runs, nor for one host alone",
          srvOnly?["hostsPending"] as? Bool == true && srvOnly?["listOk"] as? Bool == true
          && macFailed?["hostsPending"] == nil && localOnly?["hostsPending"] == nil
          && srvComing?["hostsPending"] as? Bool == true && srvFailed?["hostsPending"] == nil && srvFailed?["listOk"] as? Bool == false)
    do {
        let localTrees: [String: Any] = ["trees": [["path": "/mac"], ["path": "/both"]]]
        let remote: [String: Any] = ["trees": [["path": "/server"], ["path": "/both"]]]
        func rows(_ server: [String: Any]?) -> [[String: Any]] {
            mergeTreesPayload(server, localTrees, primaryHost: "devbox", secondaryHost: "local")?["trees"] as? [[String: Any]] ?? []
        }
        let failed = rows(afterFetch(remote, got: nil, frameNewer: false))
        check("trees: local lookup stays ready without the server, stale sessions and duplicate native paths are marked",
              rows(nil).first?["_listOk"] as? Bool == true
              && failed.first?["_stale"] as? Bool == true && failed.first?["_listOk"] as? Bool == false
              && failed.last?["_listOk"] as? Bool == true && failed.last?["_runHost"] as? String == "local"
              && failed.first(where: { $0["path"] as? String == "/both" })?["_ambiguous"] as? Bool == true)
    }
    let uDup = mergeSnapshots(["usage": srvUsage], ["usage": srvUsage.map { var m = $0; m["state"] = "failed"; return m }],
                              primaryHost: "devbox", secondaryHost: "local")?["usage"] as? [[String: Any]]
    let rescueWin: [[String: Any]] = [["label": "5h", "pct": 20]]
    let rescueMac: [[String: Any]] = [["id": "claude", "state": "ok", "windows": rescueWin]]
    let uRescue = mergeSnapshots(["usage": [["id": "claude", "state": "failed"]]], ["usage": rescueMac],
                                 primaryHost: "devbox", secondaryHost: "local")?["usage"] as? [[String: Any]]
    let dirtyUsage: [Any] = [NSNull(), ["id": "claude", "state": "ok"] as [String: Any]]
    let uDirty = mergeSnapshots(["usage": dirtyUsage], nil, primaryHost: "devbox", secondaryHost: "local")?["usage"] as? [[String: Any]]
    check("usage meters: merged snapshots and trees carry each agent once, greenlight's host's first (Mac rescues a failed primary), tolerating bad elements",
          uBoth?.compactMap { $0["id"] as? String } == ["claude", "codex"] && uMac?.compactMap { $0["id"] as? String } == ["codex"]
          && uNone == nil && uDup?.count == 1 && uDup?.first?["state"] as? String == "ok"
          && uRescue?.count == 1 && uRescue?.first?["state"] as? String == "ok"
          && uDirty?.count == 1 && uDirty?.first?["id"] as? String == "claude")
    check("project host: nativeHost wins on paired Orca dedupe, org/repo fold is deterministic, and savedProjects resolves empty-tree projects",
          mergedPucks.count == 2
          && mergedSnapTrees.count == 1 && mergedSnapTrees[0]["path"] as? String == "/srv/tree"
          && mergedPucks.first { $0["name"] as? String == "mac-1" }?["_runHost"] as? String == "local"
          && mergedPucks.first { $0["name"] as? String == "srv-1" }?["_runHost"] as? String == "devbox"
          && mergedTreeList.count == 2
          && mergedTrees?["scanned"] as? Int == 190 && mergedTrees?["ts"] as? Int == 200  // the Basement footer's scan facts: greenlight's host's first
          && mergedTrees?["scan_error"] == nil  // all from greenlight's host: never the Mac's error beside the server's scan time
          && mergedTreeList.first { $0["path"] as? String == "/srv/a" }?["_runHost"] as? String == "devbox"
          && mergedPanes["mc-srv"] != nil && mergedPanes["mc-mac"] != nil
          && combinedHost?.mode == "auto" && combinedHost?.target == "mac" && combinedHost?.needsMac == true
          && foldedMap["ios-app"]?.target == "mac"
          && preservedAutoMap["mac-app"]?.mode == "auto" && preservedAutoMap["mac-app"]?.target == "mac" && preservedAutoMap["mac-app"]?.needsMac == true
          && downgradedMap["ios-app"]?.target == "server" && downgradedMap["acme/ios-app"]?.target == "server" && downgradedMap["acme/ios-app"]?.needsMac == true
          && savedOnlyHost == "local")

    // Verify switchProject clears docked attachments, tracks clearing per host (slow old host never blocks new host),
    // keeps serverConnected separate from local connected, and preserves DWIM toast runHost across switches.
    var oldNewFinish: ((Int32) -> Void)?
    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        if remote.contains("chat.py new") && h == "devbox" { oldNewFinish = onExit; return Process() }
        let (lines, code) = responder(remote, h, stdin)
        for l in lines { onLine(l) }
        onExit(code)
        return Process()
    }
    sshLog.removeAll()
    responder = { r, _, _ in
        if r.contains("chat.py send") { return ([#"{"e":"done","ok":true,"text":"Running on Mac"}"#], 0) }
        if r.contains("dwim.py undo") { return ([#"{"ok":true,"undone":["w1"],"kept":[]}"#], 0) }
        return ([], 0)
    }
    let swC = Core(session: 9)
    var undocked = [String]()
    swC.unattach = { undocked.append($0) }
    swC.attached = [Attached(id: "old-ws", label: "old-ws", color: .gray, mrs: 1, text: "old ctx", sent: true)]
    swC.serverConnected = false
    swC.syncChatHost("devbox")
    let offlineOnSrv = !swC.connected
    swC.msgs.append(Msg(.you, "old server msg"))
    swC.context = 5000; swC.window = 200000
    swC.show(DwimToast(text: "Parked w1", undo: "u-srv", runHost: "devbox"), for: nil)
    swC.switchProject(to: "local", label: "iOS")
    let newCalls = sshLog.filter { $0.remote.contains("chat.py new") }
    let switchedClean = swC.chatHost == "local" && swC.context == 0 && swC.window == 0
        && swC.attached.isEmpty && undocked == ["old-ws"]
        && swC.connected && swC.clearing == 0
        && swC.msgs.count == 1 && swC.msgs[0].text == "Switched to iOS on this Mac. New conversation."
        && newCalls.map(\.host) == ["devbox", "local"]
    sshLog.removeAll()
    swC.send("build ios app")
    let sentOnLocalWhileOldHung = sshLog.contains { $0.remote.contains("chat.py send") && $0.host == "local" }
    swC.undoToast()
    let undoHitOldHost = sshLog.contains { $0.remote.contains("dwim.py undo") && $0.host == "devbox" }
    oldNewFinish?(0)
    check("project host: switchProject clears attachments, doesn't block on old host, keeps connected accurate, and preserves DWIM undo host",
          offlineOnSrv && switchedClean && sentOnLocalWhileOldHung && undoHitOldHost)

    sshOverride = { remote, h, stdin, onLine, onExit in
        sshLog.append((remote, h, stdin))
        let (lines, code) = responder(remote, h, stdin)
        for l in lines { onLine(l) }
        onExit(code)
        return Process()
    }
    responder = { r, _, _ in
        if r.contains("task 'host-set'") { return ([#"{"repo":"widgets","mode":"mac","target":"mac","needs_mac":false,"reason":"","options":{"host":"mac"},"source":"yours"}"#], 0) }
        return ([], 0)
    }
    rs.repo = "widgets"
    rs.setHost("mac")
    check("project host: RulesStore.setHost persists mode and updates repoHostTarget",
          rs.repoHostMode == "mac" && rs.repoHostTarget == "mac" && rs.repoHosts["widgets"]?.target == "mac")

    // 13. Pane recorder tmux hooks & quoting
    let hooks = App.paneRecorderHooks()
    check("app: paneRecorderHooks emits idempotent after-new-session and client-attached pipe-pane hooks",
          hooks.count == 2
          && hooks[0].contains("after-new-session[1]")
          && hooks[1].contains("client-attached[1]")
          && hooks.allSatisfy { $0.contains("#{pane_pipe}") && $0.contains("pane_log.py") && $0.contains("pipe-pane -O") }
          && App.tmuxQuote(#"a"b\c$HOME"#) == #""a\"b\\c\$HOME""#
          && App.tmuxFormatEscape("dir#1/file#2") == "dir##1/file##2")
    let attach = delegate.paneCmd(session: "mc-agent", cwd: "/w/agent", on: "local")
    check("pane: a live agent session attaches read-write, with our tmux options, outside an inherited tmux client",
          attach.contains("unset TMUX; printf") && attach.contains("new-session -A -s 'mc-agent'")
          && attach.contains("set -g status off") && !attach.contains("attach -r"))
    check("pane: a plain shell cds itself into the folder, as tmux skips -c once its server's own cwd is gone",
          attach.hasSuffix(" " + shellQuote("cd '") + "\"$q\"" + shellQuote("' 2>/dev/null || cd; ") + shellQuote("exec $SHELL -l"))
          && attach.contains(#"q=$(printf %s "$PWD" | sed "s/'/'\\\\''/g" && printf x); q=${q%x}; h=$(printf %s "$f" | sed "s/'/'\\\\''/g" && printf x); h=${h%x}; "#))
    let beside = delegate.paneCmd(session: "mc-new", cwd: "/w/agent", on: "local", from: "mc-src")
    let ask = beside.range(of: "d=$(\(App.tmux) display-message -p -t '=mc-src:' '#{pane_current_path}' 2>/dev/null && printf x)")
    let guardAt = beside.range(of: "tmux_server.py ensure"), startAt = beside.range(of: "unset TMUX; printf")
    check("pane: a new tab or split beside a pane (from) asks tmux for that pane's folder past ensure's guard (a deaf server is never asked), before tmux starts; a bad name asks nothing",
          ask != nil && guardAt != nil && startAt != nil && guardAt!.upperBound < ask!.lowerBound && ask!.upperBound <= startAt!.lowerBound
          && beside.components(separatedBy: "display-message").count == 2 && !attach.contains("display-message")
          && App.inheritCd(from: "") == "" && App.inheritCd(from: "x; rm -rf ~") == "" && App.inheritCd(from: "mc-a b") == "")
    check("pane: closing a tab ends its own tmux session, never an agent's it attached (keep) nor one another pane shows",
          App.closeEnds(["cmd": "close"], session: "mc-shell", held: { _ in false })
          && !App.closeEnds(["cmd": "close", "keep": true], session: "mc-agent", held: { _ in false })
          && !App.closeEnds(["cmd": "close"], session: "mc-agent", held: { _ in true })
          && !App.closeEnds(["cmd": "close"], session: nil, held: { _ in false }))
    let layout = #"{"cur":0,"tabs":[{"ws":"/w/a","tree":{"col":true,"flex":["1","1"],"kids":[{"s":"mc-a1"},{"s":"mc-agent","keep":true}]}},{"ws":"@h:/w/b","tree":{"s":"mc-b"}},{"ws":"/w/c"}]}"#
    let panes = App.layoutPanes(Data(layout.utf8)).map { "\($0["session"] ?? "")|\($0["ws"] ?? "")|\($0["keep"] ?? "")" }
    check("pane: a saved layout (an L1 Basement a relaunch never made again) lists each pane's session, its tab's worktree and keep, as closeAll would",
          panes == ["mc-a1|/w/a|false", "mc-agent|/w/a|true", "mc-b|@h:/w/b|false"]
          && App.layoutPanes(nil).isEmpty && App.layoutPanes(Data("[]".utf8)).isEmpty && App.layoutPanes(Data("{\"tabs\":7}".utf8)).isEmpty)

    // paneCmd's long run, for real: a login shell, then tmux where it's on PATH (else that shell), evals it byte for byte past tmux's
    // 16 KB command line, prints runMark and leaves no temp file; onto the live session again it saves nothing. Its own tmux socket,
    // no pane recorder (its hooks name the real socket and home), killed after through a login shell as the pane found tmux.
    // paneCmd puts its file in $TMPDIR, or /tmp: here the check's own, so another run's or the app's files never count. The
    // pane's interactive zsh reads an empty ZDOTDIR (a $SHELL that isn't zsh still reads its own rc), not the runner's dotfiles: on the CI Mac oh-my-zsh's due update
    // (prompt mode) took its lock and waited on "update? [Y/n]" in the pane's silent tty, so the run never ran (2026-12-10).
    do {
        let dir = NSTemporaryDirectory() + "gl-unit-run-\(getpid())-it's", out = dir + "/got", tmp = dir + "/tmp", zdot = dir + "/zdot"  // the pane's own cd must escape the quote
        let sock = "tmux -L \(shellQuote("gl-unit-run-\(getpid())")) -f /dev/null"
        let login = { (cmd: String) -> Int32 in
            let p = Process(); p.executableURL = URL(fileURLWithPath: ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh")
            p.arguments = ["-lc", cmd]; p.standardInput = FileHandle.nullDevice; p.standardOutput = FileHandle.nullDevice; p.standardError = FileHandle.nullDevice
            do { try p.run() } catch { return -1 }
            let until = Date() + 10
            while p.isRunning && Date() < until { RunLoop.main.run(until: Date() + 0.05) }
            if p.isRunning { p.terminate(); return -1 }  // a wedged tmux or rc: fail the check, don't hang the suite
            return p.terminationStatus
        }
        _ = login("\(sock) kill-server 2>/dev/null"); try? FileManager.default.removeItem(atPath: dir)  // a killed earlier run with this pid
        for d in [tmp, zdot] { try? FileManager.default.createDirectory(atPath: d, withIntermediateDirectories: true) }
        FileManager.default.createFile(atPath: zdot + "/.zshrc", contents: Data())  // none at all: zsh's new-user menu waits on a key
        let prompt = String(repeating: "it's \"q\" $HOME `x` \\ #S #{session_name} → ;\n\t", count: 400)
        let run = "printf %s \(shellQuote(prompt)) > \(shellQuote(out))", mark = "\u{1b}]6973;greenlight-run\u{07}"
        let leftovers = { (try? FileManager.default.contentsOfDirectory(atPath: tmp))?.filter { $0.hasPrefix("greenlight-run.") }.count ?? 0 }
        let hasTmux = login("command -v tmux") == 0
        let full = delegate.paneCmd(session: "gl-unit-run", cwd: dir, on: "local", run: run)
        let bare = full.replacingOccurrences(of: " \\; " + App.paneRecorderHooks().joined(separator: " \\; "), with: "").replacingOccurrences(of: App.tmux, with: sock)
        let cmd = "export TMPDIR=\(shellQuote(tmp)) ZDOTDIR=\(shellQuote(zdot)); " + bare  // this sh (its mktemp), tmux's server and every zsh it starts inherit both
        let hermetic = !bare.contains("pane_log.py") && !bare.contains(App.tmux) && bare.count < full.count  // else it runs nothing
        check("pane: the long-run check's command has its own tmux socket and no pane recorder", hermetic)
        func launch(until done: @escaping (String) -> Bool) -> String {
            let p = Pty(); var shown = Data()
            p.onOutput = { shown.append($0) }
            p.start(cols: 80, rows: 24, cmd: cmd)
            let until = Date() + 15
            while !done(String(decoding: shown, as: UTF8.self)) && Date() < until { RunLoop.main.run(until: Date() + 0.05) }
            RunLoop.main.run(until: Date() + 0.5)
            p.stop(); return String(decoding: shown, as: UTF8.self)
        }
        let tmuxMark = "\u{1b}]6973;greenlight-tmux\u{07}"
        let first = hermetic ? launch { _ in FileManager.default.fileExists(atPath: out) } : "", got = try? String(contentsOfFile: out, encoding: .utf8)
        let viaTmux = first.contains(tmuxMark)
        check("pane: a long run reaches its shell whole (\(prompt.utf8.count) bytes, \(viaTmux ? "via tmux" : "no tmux")), runMark printed, no temp file left",
              hermetic && viaTmux == hasTmux && got == prompt && first.contains(mark) && leftovers() == 0)
        if viaTmux {
            try? FileManager.default.removeItem(atPath: out)
            let again = launch { $0.contains(tmuxMark) }  // tmux, not this shell, has it: a broken live branch would exec the brief here
            check("pane: a run onto its live session (a reconnect that raced the mark) is marked, not run again, and saves no file",
                  again.contains(mark) && again.contains(tmuxMark) && !FileManager.default.fileExists(atPath: out) && leftovers() == 0)
            // the server this pane started has tmux_server.NOFILE open files, not the app's 256 (it never lowers a higher one)
            _ = login("\(sock) run-shell 'ulimit -n' > \(shellQuote(dir + "/lim"))")
            let lim = (try? String(contentsOfFile: dir + "/lim", encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            check("pane: the tmux server a pane starts gets at least 8192 open files (got \(lim))", lim == "unlimited" || (Int(lim) ?? 0) >= 8192)
            // ⌘T / ⌘D beside a pane that cd'd away: the new shell starts in that pane's live folder; an unknown session, the workspace's
            let deep = dir + "/deep"; try? FileManager.default.createDirectory(atPath: deep, withIntermediateDirectories: true)
            _ = login("\(sock) new-session -d -s mc-unit-src -c \(shellQuote(deep))")
            let at = { (from: String) -> String in
                _ = login("cd \(shellQuote(dir)); " + App.inheritCd(from: from).replacingOccurrences(of: App.tmux, with: sock) + "pwd > \(shellQuote(dir + "/at"))")
                return (try? String(contentsOfFile: dir + "/at", encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            }
            let inherited = at("mc-unit-src"), fallback = at("mc-unit-gone")
            check("pane: beside a pane in another folder the new shell starts there (\(inherited)); beside a session this host lacks, in the workspace's (\(fallback))",
                  inherited.hasSuffix("/gl-unit-run-\(getpid())-it's/deep") && fallback.hasSuffix("/gl-unit-run-\(getpid())-it's"))
            let lineDir = dir + "/line\n"; try? FileManager.default.createDirectory(atPath: lineDir, withIntermediateDirectories: true)
            _ = login("\(sock) new-session -d -s mc-unit-line -c \(shellQuote(lineDir))")
            _ = login("cd \(shellQuote(dir)); " + App.inheritCd(from: "mc-unit-line").replacingOccurrences(of: App.tmux, with: sock) + "pwd > \(shellQuote(dir + "/at"))")
            let rawAt = (try? String(contentsOfFile: dir + "/at", encoding: .utf8)) ?? ""
            check("pane: inherited live folder preserves a trailing newline", rawAt.hasSuffix("/line\n\n"))
            let lineOut = dir + "/line-got", lineRun = "pwd > \(shellQuote(lineOut))"
            let lineFull = delegate.paneCmd(session: "gl-unit-line", cwd: lineDir, on: "local", run: lineRun)
            let lineCmd = lineFull.replacingOccurrences(of: " \\; " + App.paneRecorderHooks().joined(separator: " \\; "), with: "").replacingOccurrences(of: App.tmux, with: sock)
            let p = Pty(); var lineShown = Data()
            p.onOutput = { lineShown.append($0) }
            p.start(cols: 80, rows: 24, cmd: lineCmd)
            let lineUntil = Date() + 15
            while !FileManager.default.fileExists(atPath: lineOut) && Date() < lineUntil { RunLoop.main.run(until: Date() + 0.05) }
            p.stop()
            let lineGot = (try? String(contentsOfFile: lineOut, encoding: .utf8)) ?? ""
            check("pane: a new shell preserves a folder ending in newline through its own cd", lineGot.hasSuffix("/line\n\n"))
        }
        _ = login("\(sock) kill-server 2>/dev/null")
        check("pane: the long-run check's tmux server is gone", [1, 127].contains(login("\(sock) has-session 2>/dev/null")))  // not -1: couldn't ask
        // ensure's rc 3 (a server holds the socket but doesn't answer): a plain shell that says why, and no tmux server started
        if hermetic && hasTmux {
            let deaf = cmd.replacingOccurrences(of: "\(pyCmd(on: "local"))/tmux_server.py ensure", with: "sh -c 'exit 3'")
            let p = Pty(); var shown = Data(); p.onOutput = { shown.append($0) }
            p.start(cols: 80, rows: 24, cmd: deaf)
            let text = { String(decoding: shown, as: UTF8.self) }, said = { text().contains("no second one was started") }, until = Date() + 15
            while !said() && Date() < until { RunLoop.main.run(until: Date() + 0.05) }
            RunLoop.main.run(until: Date() + 0.5); p.stop()
            check("pane: a deaf tmux server (ensure rc 3) gets a plain shell that says why: no second server, no tmux or run mark, run not run",
                  deaf != cmd && said() && [1, 127].contains(login("\(sock) has-session 2>/dev/null"))
                  && !text().contains(tmuxMark) && !text().contains(mark) && !FileManager.default.fileExists(atPath: out) && leftovers() == 0)
            _ = login("\(sock) kill-server 2>/dev/null")
        }
        _ = login("rm -f \"${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)/gl-unit-run-\(getpid())\"")  // then its socket, which tmux leaves
        try? FileManager.default.removeItem(atPath: dir)
    }

    // A Mac-side turn that died because greenlight's scripts aren't on the Mac says so; a server drop is still a drop.
    let missing = Core.lostText("local", localBackendMissing, server: "srv")
    let gone = Core.lostText("srv", 2, server: "srv"), allLocal = Core.lostText("local", 2, server: "local")
    check("project host: a Mac without greenlight's scripts gets the fix, not \"Lost the connection to this Mac\"",
          missing.contains("aren't on this Mac") && missing.contains("srv") && !missing.contains("Lost the connection")
          && gone == "Lost the connection to srv (exit 2)." && allLocal == "Lost the connection to this Mac (exit 2).")
    check("project host: tests never prefix Mac-side commands with a backend copy", localBackendPrefix(server: "srv").isEmpty)
    // resumeOf accepts a validated ASCII agent sessionId and rejects metacharacters, leading dashes, newlines, non-ASCII, or oversized tokens.
    let okRes = delegate.resumeOf(["harness": "claude", "sessionId": "0eb62452-d4f6-4e8d-a381-64ec2d0e3137", "bin": "/opt/bin/claude"])
    let badRes = delegate.resumeOf(["harness": "claude", "sessionId": "bad;whoami", "bin": "/bad/../bin"])
    let dashRes = delegate.resumeOf(["harness": "codex", "sessionId": "--evil"])
    let nlRes = delegate.resumeOf(["harness": "agy", "sessionId": "abc\n"])
    let uniRes = delegate.resumeOf(["harness": "claude", "sessionId": "aé"])
    let bigRes = delegate.resumeOf(["harness": "claude", "sessionId": String(repeating: "a", count: 129)])
    check("resumeOf: accepts safe ASCII sessionId and rejects shell/flag/newline/unicode/oversize injection",
          okRes["harness"] == "claude" && okRes["sessionId"] == "0eb62452-d4f6-4e8d-a381-64ec2d0e3137" && okRes["bin"] == "/opt/bin/claude"
          && badRes["sessionId"] == nil && badRes["bin"] == nil && dashRes["sessionId"] == nil
          && nlRes["sessionId"] == nil && uniRes["sessionId"] == nil && bigRes["sessionId"] == nil)

    let loginRes = delegate.resumeOf(["harness": "claude", "sessionId": "abc", "home": "/h/.claude-two"])
    let badLogin = delegate.resumeOf(["harness": "claude", "session": "mc-a1", "sessionId": "abc", "home": "/h/my dir"])
    check("resumeOf: a session's login directory goes along; one that can't be typed resumes nothing, only a live session attaches",
          loginRes["home"] == "/h/.claude-two" && loginRes["sessionId"] == "abc"
              && delegate.resumeOf(["harness": "claude", "sessionId": "abc", "home": "~"])["home"] == "~" && badLogin == ["session": "mc-a1"])

    // 10. Chief approvals: lifecycle, queue hold, TTL expiry, harness switch, voiceNote, and deny persistence
    do {
        let ac = Core(session: -9099)
        defer {
            try? FileManager.default.removeItem(at: ac.transcriptFile)
            try? FileManager.default.removeItem(at: ac.questionsURL)
        }
        ac.model = "claude-opus-5-5"
        var approveCalls: [(remote: String, stdin: String)] = []
        var watchCalls = 0
        responder = { r, _, stdin in
            if r.contains("autonomy.py gate") { return ([#"{"ok": true}"#], 0) }
            if r.contains("chat.py send") && stdin.contains("Greenlight's watch") {
                watchCalls += 1
                return ([#"{"e":"done","ok":true,"text":"(nothing)"}"#], 0)
            }
            if r.contains("chat.py send") {
                approveCalls.append((r, stdin))
                if stdin.contains("trigger denial") {
                    ac.queue.append(Core.Queued(text: "queued follow-up"))
                    return ([#"{"e":"approval","items":[{"id":"0123456789ab","tool":"Bash","what":"orca host list"}]}"#,
                             #"{"e":"done","ok":true,"text":"Needs approval."}"#], 0)
                }
                return ([#"{"e":"done","ok":true,"text":"Done."}"#], 0)
            }
            return ([], 0)
        }
        // Denial arrives: holds queued message and blocks watchTurn while pending
        ac.send("trigger denial")
        let pendingMsg = ac.msgs.last
        let heldQueue = ac.hasPendingApproval && pendingMsg?.approvals.count == 1 && pendingMsg?.approvalsAt != nil && ac.queue.count == 1
        ac.watched([["name": "ws-a", "state": "working"]])
        ac.watched([["name": "ws-a", "state": "needs", "why": "ci"]])
        let watchBlocked = watchCalls == 0
        // deny() ignores non-approval messages, persists "denied", records doneSince, and drains the held queue
        let plainMsg = Msg(.greenlight, "plain"); ac.deny(plainMsg)
        let ignoredPlain = plainMsg.decided == nil
        if let pm = pendingMsg { ac.deny(pm) }
        let savedData = try? Data(contentsOf: ac.transcriptFile)
        let savedMsgs = savedData.flatMap { try? JSONDecoder().decode([Msg.Saved].self, from: $0) } ?? []
        let deniedPersisted = pendingMsg?.decided == "denied" && savedMsgs.contains { $0.decided == "denied" }
            && ac.queue.isEmpty && approveCalls.last?.remote.contains("--done") == true
            && approveCalls.last?.remote.contains("Denied: orca host list") == true

        // approve() prepends voiceNote when voice.on is true and sends --approve
        approveCalls.removeAll()
        let vm = Msg(.greenlight, "needs"); vm.approvals = [Approval(id: "fedcba987654", tool: "Bash", what: "orca host list")]; vm.approvalsAt = Date()
        ac.msgs.append(vm); ac.voice.on = true; ac.voice.isLive = false
        ac.approve(vm)
        ac.voice.on = false
        let approvedVoice = vm.decided == "approved" && approveCalls.count == 1
            && approveCalls[0].remote.contains("--approve") && approveCalls[0].stdin.hasPrefix(voiceNote)

        // Switching away from Claude expires open approvals as expired_harness and blocks approve()
        approveCalls.removeAll()
        let hm = Msg(.greenlight, "needs"); hm.approvals = [Approval(id: "111122223333", tool: "Bash", what: "orca host list")]; hm.approvalsAt = Date()
        ac.msgs.append(hm)
        ac.model = "codex"
        let harnessExpired = hm.decided == "expired_harness" && !ac.hasPendingApproval
        let nonClaudeMsg = Msg(.greenlight, "needs"); nonClaudeMsg.approvals = hm.approvals; nonClaudeMsg.approvalsAt = Date()
        ac.msgs.append(nonClaudeMsg)
        ac.approve(nonClaudeMsg)
        let blockedNonClaude = nonClaudeMsg.decided == nil && approveCalls.isEmpty
        nonClaudeMsg.decided = "expired_harness"
        ac.model = "claude-opus-5-5"

        // send() expires open approval immediately as expired_replaced
        let rm = Msg(.greenlight, "needs"); rm.approvals = [Approval(id: "444455556666", tool: "Bash", what: "orca host list")]; rm.approvalsAt = Date()
        ac.msgs.append(rm)
        ac.send("supersede it")
        let replacedExpired = rm.decided == "expired_replaced"

        // TTL expiry (1h) transitions to expired_ttl, rejects approve(), and unblocks watchTurn()
        approveCalls.removeAll()
        let tm = Msg(.greenlight, "needs"); tm.approvals = [Approval(id: "777788889999", tool: "Bash", what: "orca host list")]
        tm.approvalsAt = Date().addingTimeInterval(-(Core.approvalTTL + 5))
        ac.msgs.append(tm)
        let ttlNotPending = !ac.hasPendingApproval
        ac.approve(tm)
        let ttlExpired = tm.decided == "expired_ttl" && approveCalls.isEmpty
        ac.watched([["name": "ws-b", "state": "needs", "why": "ci"]])
        let watchUnblocked = watchCalls >= 1

        check("core: approvals hold queue, persist deny, support voiceNote, expire on harness/send/TTL, and gate watchTurn",
              heldQueue && watchBlocked && ignoredPlain && deniedPersisted && approvedVoice
              && harnessExpired && blockedNonClaude && replacedExpired && ttlNotPending && ttlExpired && watchUnblocked)
    }

    // 10b. Chief approvals (#292): exec calls Greenlight runs (issuing harness, Always allow), blocked calls never hold the queue
    do {
        let ec = Core(session: -9098)
        defer {
            try? FileManager.default.removeItem(at: ec.transcriptFile)
            try? FileManager.default.removeItem(at: ec.questionsURL)
        }
        ec.model = "claude-opus-5-5"
        var calls: [(remote: String, stdin: String)] = []
        var capped = true
        responder = { r, _, stdin in
            if r.contains("chat.py send") {
                calls.append((r, stdin))
                if r.contains("--approve") {
                    if capped { return ([#"{"e":"done","ok":false,"text":"Usage limit"}"#], 0) }
                    return ([#"{"e":"approval_accepted"}"#, #"{"e":"done","ok":false,"text":"Provider failed after acceptance"}"#], 0)
                }
                if stdin.contains("fallback command") {
                    return ([#"{"e":"approval","engine":"agy","items":[{"id":"0123456789af","tool":"Bash","kind":"exec","what":"printf test"}]}"#,
                             #"{"e":"done","ok":false,"text":"Permission denied"}"#], 0)
                }
                if stdin.contains("compound") {
                    return ([#"{"e":"approval","items":[{"id":"0123456789ab","tool":"Bash","kind":"exec","what":"gh pr view 1 --json a,b | head","always":["Bash(gh pr view:*)","rm -rf"]},{"id":"0123456789ac","tool":"Write","kind":"blocked","what":"/etc/x"}]}"#,
                             #"{"e":"done","ok":true,"text":"blocked: gh pr view"}"#], 0)
                }
                if stdin.contains("only blocked") {
                    return ([#"{"e":"approval","items":[{"id":"0123456789ad","tool":"Write","kind":"blocked","what":"/etc/x"}]}"#,
                             #"{"e":"done","ok":true,"text":"blocked: Write"}"#], 0)
                }
                return ([#"{"e":"done","ok":true,"text":"Done."}"#], 0)
            }
            return ([], 0)
        }
        ec.send("compound")
        let em = ec.msgs.last
        let parsed = em?.approvals.map(\.kind) == ["exec", "blocked"] && em?.approvals.first?.always == ["Bash(gh pr view:*)"]  // a non-Bash rule is dropped
            && em?.approvalsAt != nil && ec.hasPendingApproval
        let d = ec.decisions["approvals"] as? [[String: Any]] ?? []
        let dcalls = d.first?["calls"] as? [[String: Any]] ?? []
        let payload = dcalls.map { $0["kind"] as? String ?? "" } == ["exec", "blocked"] && (dcalls.first?["always"] as? [String]) == ["Bash(gh pr view:*)"]
        // The issuer can accept the same card after a switch or a quota rejection.
        ec.model = "codex"
        calls.removeAll()
        if let em { ec.decideApproval(em.id.uuidString, approve: true, always: true) }
        let survives = em?.decided == nil && em.map(ec.canApprove) == false && calls.isEmpty && ec.hasPendingApproval
        ec.model = "claude-opus-5-5"
        if let em { ec.approve(em, always: true) }
        check("core: a refused approval stays pending without claiming success",
              calls.count == 1 && em?.decided == nil && ec.hasPendingApproval && !ec.msgs.contains { $0.text.hasPrefix("Always allowed:") })
        capped = false
        calls.removeAll()
        if let em { ec.decideApproval(em.id.uuidString, approve: true, always: true) }
        let always = em?.decided == "always" && calls.count == 1 && calls[0].remote.contains("--approve") && calls[0].remote.contains("0123456789ab") && calls[0].remote.hasSuffix(" --always")
            && !calls[0].remote.contains("0123456789ac") && ec.msgs.contains { $0.role == .you && $0.text.hasPrefix("Always allowed: gh pr view") }
        ec.send("fallback command")
        let fallback = ec.msgs.last
        let held = fallback?.decided == nil && ec.hasPendingApproval && fallback.map(ec.canApprove) == false
        ec.model = "agy"
        check("core: fallback card waits for its provider", held && fallback.map(ec.canApprove) == true)
        if let fallback { ec.deny(fallback) }
        let mixed = Msg(.greenlight, "Claude fallback")
        mixed.approvals = [Approval(id: "0123456789ab", tool: "Read", what: "README.md", engine: "claude"),
                           Approval(id: "0123456789ac", tool: "Bash", what: "printf test", kind: "exec", engine: "claude")]
        ec.msgs.append(mixed)
        ec.model = "claude-opus-5-5"
        check("core: switching to Claude preserves fallback rules and commands", mixed.decided == nil && ec.canApprove(mixed))
        ec.deny(mixed)
        // a reply whose every call is blocked is answered at once: nothing to approve, nothing held
        ec.send("only blocked")
        let bm = ec.msgs.last
        let blocked = bm?.decided == "blocked" && !ec.hasPendingApproval && bm.map(ec.canApprove) == false
        // a plain approve sends no --always
        let pm = Msg(.greenlight, "needs"); pm.approvals = [Approval(id: "aaaabbbbcccc", tool: "Bash", what: "ls /x", kind: "exec", always: ["Bash(ls:*)"])]; pm.approvalsAt = Date()
        ec.msgs.append(pm); calls.removeAll()
        ec.approve(pm)
        let plain = pm.decided == "approved" && calls.count == 1 && !calls[0].remote.contains("--always")
        // a saved exec approval round-trips through the transcript
        let back = (try? JSONEncoder().encode(pm.saved)).flatMap { try? JSONDecoder().decode(Msg.Saved.self, from: $0) }.map(Msg.init)
        let roundTrip = back?.approvals.first?.kind == "exec" && back?.approvals.first?.always == ["Bash(ls:*)"]
        check("core: exec approvals run only on the issuer, Always allow sends --always, blocked calls never hold the queue (#292)",
              parsed && payload && survives && always && blocked && plain && roundTrip)
    }

    do {
        let slow = Pty()
        var output = Data()
        slow.onOutput = { output.append($0) }
        slow.start(cols: 80, rows: 24, cmd: "stty raw -echo && echo READY && sleep 3 && head -c 131073 | wc -c")
        let deadline = Date() + 10
        func received(_ text: String) -> Bool {
            while !String(decoding: output, as: UTF8.self).contains(text) && Date() < deadline {
                RunLoop.main.run(until: Date() + 0.05)
            }
            return String(decoding: output, as: UTF8.self).contains(text)
        }
        if received("READY") {
            slow.write(String(repeating: "x", count: 131072))
            slow.write("y")
        }
        check("pty: a paused reader receives the paste tail and next key", received("131073"))
        slow.stop()
    }

    // 14. Fast terminal tab launch: direct Pty exec, SshMux socket/args, and paneLaunch (no outer login shells)
    do {
        let env = Pty.ptyEnv()
        check("pty: ptyEnv sets terminal defaults and standard PATH dirs without duplicates",
              env["TERM"] == "xterm-256color" && env["COLORTERM"] == "truecolor" && env["TERM_PROGRAM"] == "Greenlight"
              && (env["PATH"] ?? "").contains("/opt/homebrew/bin") && (env["PATH"] ?? "").contains("/usr/local/bin")
              && (env["LANG"] != nil || env["LC_ALL"] != nil || env["LC_CTYPE"] != nil))

        let p = Pty(); var out = Data()
        p.onOutput = { out.append($0) }
        p.start(cols: 80, rows: 24, exe: "/bin/echo", args: ["direct-pty-ok"])
        let until = Date() + 5
        while !String(decoding: out, as: UTF8.self).contains("direct-pty-ok") && Date() < until { RunLoop.main.run(until: Date() + 0.02) }
        p.stop()
        check("pty: start(exe:args:) runs binary directly on a PTY without a login shell",
              String(decoding: out, as: UTF8.self).contains("direct-pty-ok"))

        let longHost = String(repeating: "h", count: 60) + ".example.internal"
        let s1 = SshMux.socketPath(dir: "/tmp/gl-mux-501", host: longHost, devArgs: [], slotId: 1, pid: 99999)
        let s2 = SshMux.socketPath(dir: "/tmp/gl-mux-501", host: longHost, devArgs: [], slotId: 2, pid: 99999)
        let sDev = SshMux.socketPath(dir: "/tmp/gl-mux-501", host: longHost, devArgs: ["-o", "ProxyCommand=nc -U x"], slotId: 1, pid: 99999)
        check("sshMux: socketPath stays well under macOS 104-byte sun_path limit and isolates slots/devArgs",
              s1.utf8.count < 80 && s1 != s2 && s1 != sDev && s1.hasSuffix(".sock"))

        let mArgs = SshMux.masterArgs(host: "box", sockPath: s1, devArgs: ["-o", "ProxyCommand=nc -U x"])
        check("sshMux: masterArgs sets ControlPersist=no, BatchMode=yes, ClearAllForwardings=yes, keepalives",
              mArgs.contains("-M") && mArgs.contains("-N") && mArgs.contains(s1)
              && mArgs.contains("ControlPersist=no") && mArgs.contains("BatchMode=yes")
              && mArgs.contains("ClearAllForwardings=yes") && mArgs.contains("ServerAliveInterval=5")
              && mArgs.contains("ServerAliveCountMax=2") && Array(mArgs.suffix(2)) == ["--", "box"])

        let loc = delegate.paneLaunch(session: "mc-fast1", cwd: "/tmp", on: "local")
        check("paneLaunch: local pane runs /bin/sh -c with fastPathPrefix (no outer login shell)",
              loc.exe == "/bin/sh" && loc.args.first == "-c" && (loc.args.last ?? "").contains(App.fastPathPrefix))

        let mux = delegate.paneLaunch(session: "mc-fast2", cwd: "/w/a", on: "box", muxSocket: s1)
        check("paneLaunch: remote muxed pane runs /usr/bin/ssh directly over muxSocket with sh -c (no $SHELL -lc)",
              mux.exe == "/usr/bin/ssh" && mux.args.contains("-S") && mux.args.contains(s1)
              && mux.args.contains("ControlMaster=no") && mux.args.contains("ControlPersist=no")
              && (mux.args.last ?? "").hasPrefix("exec sh -c ") && !(mux.args.last ?? "").contains("$SHELL -lc"))

        let dirLaunch = delegate.paneLaunch(session: "mc-fast3", cwd: "/w/a", on: "box", muxSocket: nil)
        check("paneLaunch: remote direct fallback uses ControlPath=none and exec sh -c",
              dirLaunch.exe == "/usr/bin/ssh" && dirLaunch.args.contains("ControlPath=none")
              && dirLaunch.args.contains("ControlMaster=no") && (dirLaunch.args.last ?? "").hasPrefix("exec sh -c "))

        let dArgs = SshMux.directArgs(host: "box", devArgs: ["-o", "ProxyCommand=nc -U x"], remoteCmd: "exec sh -c true")
        let ctIdx = dArgs.firstIndex(of: "ConnectTimeout=10")
        check("sshMux: directArgs bounds the connect at 10 s (not macOS's 75 s) and keeps -qt, keepalives and devArgs",
              dArgs.first == "-qt" && ctIdx != nil && ctIdx.map { dArgs[$0 - 1] == "-o" } == true
              && dArgs.contains("ServerAliveInterval=15") && dArgs.contains("ServerAliveCountMax=3")
              && dArgs.contains("ProxyCommand=nc -U x") && Array(dArgs.suffix(3)) == ["--", "box", "exec sh -c true"]
              && !dArgs.contains("BatchMode=yes"))

        let now = Date()
        check("termBridge: skipReason names why a pane opens without the bridge",
              TermBridgePool.skipReason(exists: false, ready: false, cooldownUntil: nil, now: now) == "no_bridge"
              && TermBridgePool.skipReason(exists: true, ready: false, cooldownUntil: nil, now: now) == "not_ready"
              && TermBridgePool.skipReason(exists: true, ready: true, cooldownUntil: nil, now: now) == "ready"
              && TermBridgePool.skipReason(exists: false, ready: false, cooldownUntil: now + 30, now: now) == "cooldown"
              && TermBridgePool.skipReason(exists: false, ready: false, cooldownUntil: now - 1, now: now) == "no_bridge"
              && TermBridgePool.skipReason(exists: true, ready: false, cooldownUntil: now + 30, now: now) == "not_ready"
              && delegate.termBridge.skipReason(on: "box") == "no_bridge")

        check("paneRecorderHooks: skips pipe-pane on gl-warm-* standby sessions until claimed",
              hooks.allSatisfy { $0.contains("gl-warm-*") })

        check("termBridge: hostKey normalizes local and remote hosts",
              TermBridgePool.hostKey("") == "local" && TermBridgePool.hostKey("local") == "local" && TermBridgePool.hostKey("box") == "box")
        check("termBridge: isBase64 accepts valid base64 and rejects empty strings and trailing newlines",
              TermBridgePool.isBase64("YWJjZA==") && !TermBridgePool.isBase64("")
              && !TermBridgePool.isBase64("YWJjZA==\n") && !TermBridgePool.isBase64("bad'quote"))
        let sArgs = SshMux.slaveArgs(host: "box", sockPath: s1, devArgs: ["-o", "ProxyCommand=nc -U x"], remoteCmd: "exec sh -c true")
        check("sshMux: slaveArgs keeps devArgs and ServerAlive keepalives for direct-fallback safety",
              sArgs.contains("ProxyCommand=nc -U x") && sArgs.contains("ServerAliveInterval=15") && sArgs.contains("ServerAliveCountMax=3"))
        let spec = TermBridgePool.launchSpec(for: "box")
        check("termBridge: remote launchSpec runs term_bridge.py over non-PTY SSH with keepalives",
              spec?.exe == "/usr/bin/ssh" && (spec?.args.contains("-T") ?? false)
              && (spec?.args.contains("BatchMode=yes") ?? false) && (spec?.args.contains("ClearAllForwardings=yes") ?? false)
              && (spec?.args.contains("ServerAliveInterval=5") ?? false)
              && (spec?.args.last ?? "").contains("term_bridge.py"))
    }

    // 15. Host resource metrics merge, parsing, Core sync, and level classification (#5)
    do {
        let srvMetric: [String: Any] = [
            "level": "warn", "reasons": ["ram"], "ts": 1730000001,
            "cpu": ["pct": 42.1, "load1": 3.2, "cores": 8, "level": "ok"],
            "mem": ["used_gb": 26.4, "total_gb": 32.0, "pct": 82.5, "level": "warn"],
            "swap": ["used_gb": 1.2, "total_gb": 8.0, "pct": 15.0, "level": "ok"],
            "disk": ["free_gb": 45.2, "total_gb": 500.0, "pct": 91.0, "level": "warn"],
        ]
        let macMetric: [String: Any] = [
            "level": "ok", "reasons": [String](), "ts": 1730000002,
            "cpu": ["load1": 1.5, "cores": 10, "level": "ok"],
            "mem": ["used_gb": 12.0, "total_gb": 32.0, "pct": 37.5, "level": "ok"],
            "disk": ["free_gb": 220.0, "total_gb": 500.0, "pct": 56.0, "level": "ok"],
        ]
        let mergedSnap = mergeSnapshots(
            ["ts": 10, "scanned": 10, "pucks": [[String: Any]](), "trees": [[String: Any]](), "hostMetrics": srvMetric],
            ["ts": 11, "scanned": 11, "pucks": [[String: Any]](), "trees": [[String: Any]](), "hostMetrics": macMetric],
            primaryHost: "devbox", secondaryHost: "local"
        )
        let snapMap = parseHostMetricsMap(mergedSnap?["hostMetrics"])
        let devSnap = hostMetricsEntry(in: snapMap, for: "devbox")
        let macSnap = hostMetricsEntry(in: snapMap, for: "")
        check("hostMetrics: mergeSnapshots combines primary and local metrics under host keys",
              devSnap?.level == .warn && devSnap?.reasons == ["ram"]
              && devSnap?.memSummary == "26.4 / 32.0 GB (83%)"
              && devSnap?.swapSummary == "1.2 / 8.0 GB (15%)"
              && devSnap?.diskSummary == "45.2 GB free / 500.0 GB (91%)"
              && devSnap?.reasonSummary == "High RAM"
              && macSnap?.level == .ok && macSnap?.cpu?.pct == nil && macSnap?.cpu?.load1 == 1.5
              && (macSnap?.cpuBarFraction ?? 0) > 0.14 && (macSnap?.cpuBarFraction ?? 1) < 0.16)

        mainC.updateHostMetrics(mergedSnap?["hostMetrics"])
        check("hostMetrics: Core.updateHostMetrics stores typed host snapshots",
              mainC.hostMetrics["devbox"]?.level == .warn && mainC.hostMetrics["local"]?.level == .ok)

        var srvTrees: [String: Any]? = ["trees": [[String: Any]](), "listOk": true, "hostMetrics": srvMetric]
        var locTrees: [String: Any]? = ["trees": [[String: Any]](), "listOk": true, "hostMetrics": macMetric]
        let pubMerged = treesToPublish(server: &srvTrees, local: &locTrees, merge: true, primaryHost: "devbox")
        let pubMap = parseHostMetricsMap(pubMerged?["hostMetrics"])
        check("hostMetrics: treesToPublish merges hostMetrics for multi-host payloads",
              pubMap["devbox"]?.level == .warn && pubMap["local"]?.level == .ok)

        var singleTrees: [String: Any]? = ["trees": [[String: Any]](), "listOk": true, "hostMetrics": macMetric]
        var noLocal: [String: Any]? = nil
        let pubSingle = treesToPublish(server: &singleTrees, local: &noLocal, merge: false, primaryHost: "local")
        check("hostMetrics: treesToPublish normalizes single-host payload under its host key",
              parseHostMetricsMap(pubSingle?["hostMetrics"])["local"]?.level == .ok)

        let critSnap = HostMetricsSnapshot(dict: [
            "level": "warn", "reasons": ["disk"], "ts": 100,
            "disk": ["free_gb": 1.2, "total_gb": 500.0, "pct": 99.8, "level": "critical"],
        ])
        check("hostMetrics: component critical elevates overall level and HostMetricsLevel orders ok < warn < critical",
              critSnap?.level == .critical && critSnap?.reasonSummary == "Critical: disk"
              && HostMetricsLevel.ok < HostMetricsLevel.warn && HostMetricsLevel.warn < HostMetricsLevel.critical)
    }

    // 16. Decision Queue (⌘⇧U): Core.decisions payload, decisionsKey stability, suggest/about forwarding, and decideApproval
    do {
        let dc = Core(session: -9098)
        defer {
            try? FileManager.default.removeItem(at: dc.transcriptFile)
            try? FileManager.default.removeItem(at: dc.questionsURL)
        }
        dc.model = "claude-opus-5-5"
        var dqCalls: [String] = []
        responder = { r, _, _ in
            if r.contains("chat.py send") {
                dqCalls.append(r)
                return ([#"{"e":"done","ok":true,"text":"Done."}"#], 0)
            }
            return ([], 0)
        }
        let q1 = Question(text: "Deploy now?", options: ["Yes", "Hold"], ping: true, key: "ws-key",
                          suggest: Suggest(choice: "Yes", prob: 0.9, count: 10, agree: 9))
        var q2 = Question(text: "Already answered", options: ["Ok"], ping: true)
        q2.answer = "Ok"
        let q3 = Question(text: "Nightly summary", options: [], ping: true, ws: [])
        dc.questions = [q1, q2, q3]

        let openNilAt = Msg(.greenlight, "needs"); openNilAt.approvals = [Approval(id: "aaa111", tool: "Read", what: "README.md")]
        let stale = Msg(.greenlight, "old"); stale.approvals = [Approval(id: "bbb222", tool: "Bash", what: "rm -rf /tmp/x")]
        stale.approvalsAt = Date().addingTimeInterval(-(Core.approvalTTL + 10))
        let toDeny = Msg(.greenlight, "deny-me"); toDeny.approvals = [Approval(id: "ccc333", tool: "Bash", what: "git push")]
        toDeny.approvalsAt = Date()
        dc.msgs = [openNilAt, stale, toDeny]

        let d = dc.decisions
        let pings = d["pings"] as? [[String: Any]] ?? []
        let approvals = d["approvals"] as? [[String: Any]] ?? []
        let p1 = pings.first { ($0["id"] as? String) == q1.id.uuidString }
        let p1Suggest = p1?["suggest"] as? [String: Any]
        let key1 = dc.decisionsKey
        let key2 = dc.decisionsKey  // approvalsAt == nil must stay deterministic across ticks

        dc.decideApproval(stale.id.uuidString, approve: false)  // TTL-expired: marks expired_ttl, never denied
        let staleExpired = stale.decided == "expired_ttl"
        dc.decideApproval(toDeny.id.uuidString, approve: false)
        let deniedOk = toDeny.decided == "denied"
        dc.decideApproval(openNilAt.id.uuidString, approve: true)
        let approvedOk = openNilAt.decided == "approved" && dqCalls.contains { $0.contains("--approve") && $0.contains("aaa111") }
        dc.decideApproval(UUID().uuidString, approve: true)  // unknown id is a no-op

        check("core: decisions forwards waiting pings (with about/suggest), open approvals, stable decisionsKey, and decideApproval",
              pings.count == 2 && (p1?["ws"] as? [String]) == ["ws-key"]
              && (p1Suggest?["choice"] as? String) == "Yes" && (p1Suggest?["agree"] as? Int) == 9
              && approvals.count == 2 && (d["claude"] as? Bool) == true
              && !key1.isEmpty && key1 == key2 && staleExpired && deniedOk && approvedOk)
    }
    mainC.clear()
}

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
    let agyBothWindows: [[String: Any]] = [[
        "id": "agy", "name": "Antigravity", "state": "ok",
        "windows": [["label": "5h", "pct": 19.5, "resets": now + 10_800], ["label": "Week", "pct": 59.7, "resets": now + 400_000]],
        "pools": [
            ["label": "5h", "pct": 19.5, "resets": now + 10_800, "family": "Gemini"],
            ["label": "Week", "pct": 59.7, "resets": now + 400_000, "family": "Gemini"],
            ["label": "5h", "pct": 0, "family": "Claude + GPT"],
            ["label": "Week", "pct": 100, "resets": now + 86_400, "family": "Claude + GPT"],
        ],
    ]]
    let agyGlance = glanceMeters(agyBothWindows, now: now)
    check("glance meters: Antigravity shows both Gemini 5h and Week bars without leaking Claude + GPT pools",
          agyGlance.count == 1 && agyGlance[0].id == "agy" && agyGlance[0].name == "Antigravity"
          && agyGlance[0].short == GlanceBar(pct: 19.5) && agyGlance[0].week == GlanceBar(pct: 59.7))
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

/// The app's refresh deletes finished workspaces: App.rescan() runs `cleanup.py apply --rescan` once its scan has exited 0,
/// never beside it (they'd race on a worktree) and never after a failed scan. Stubbed ssh only: nothing real runs.
func runRescanCleanupUnitTests(check: (String, Bool) -> Void) {
    let prev = sshOverride
    defer { sshOverride = prev; rescanCleanupStubbed = false }
    rescanCleanupStubbed = true
    var cmds = [String](), scanExit: ((Int32) -> Void)?
    sshOverride = { remote, _, _, _, onExit in
        cmds.append(remote)
        if remote.contains("greenlight.py scan") { scanExit = onExit } else { onExit(0) }
        return Process()
    }
    let cleanups = { cmds.filter { $0.contains("cleanup.py apply --rescan") }.count }
    delegate.rescan()
    let scanned = cmds.contains { $0.contains("greenlight.py scan") }, notBeside = cleanups() == 0
    scanExit?(0)
    spin { cleanups() == 1 }
    let ranAfter = cleanups() == 1 && cmds.last { $0.contains("cleanup.py") }?.hasSuffix(">/dev/null 2>&1") == true
    spin { !delegate.rescanning }
    cmds.removeAll(); scanExit = nil
    delegate.rescan()
    scanExit?(2)
    spin(until: { !delegate.rescanning }, secs: 2)
    spin(until: { false }, secs: 0.2)  // a cleanup would be queued on the main queue: give it the chance
    check("rescan: cleanup.py apply --rescan runs after a successful scan (not beside it: \(notBeside)), never after a failed one",
          scanned && notBeside && ranAfter && scanExit != nil && cleanups() == 0)
    // a test run (this process: selftest) whose ssh is overridden by something else, like --uitest's treesHold: no cleanup at all
    rescanCleanupStubbed = false
    cmds.removeAll(); scanExit = nil
    delegate.rescan()
    scanExit?(0)
    spin(until: { !delegate.rescanning }, secs: 2)
    spin(until: { false }, secs: 0.2)
    check("rescan: a test run never issues cleanup.py, even with an ssh override set (\(cmds.count) command(s))", scanExit != nil && cleanups() == 0)
}

/// A pointer click still works when an accessibility modifier replaces the Button with an inert element.
func runSettingsChoiceAccessibilityTest(check: (String, Bool) -> Void) {
    NSApp.finishLaunching()  // --unittest bypasses app.run(). AppKit needs its accessibility server for the last check.
    let app = AXUIElementCreateApplication(getpid())
    let enhanced = "AXEnhancedUserInterface" as CFString
    AXUIElementSetAttributeValue(app, enhanced, kCFBooleanTrue)
    defer { AXUIElementSetAttributeValue(app, enhanced, kCFBooleanFalse) }
    var presses = 0
    let view = NSHostingView(rootView: SettingsChoice(title: "Dark", selected: false, floor: "greenlight", dark: true) {
        presses += 1
    })
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 200, height: 180), styleMask: [.titled], backing: .buffered, defer: false)
    window.contentView = view
    window.orderBack(nil)
    defer { window.orderOut(nil) }
    view.layoutSubtreeIfNeeded()
    func choice() -> AnyObject? {
        (view.accessibilityChildren() as? [AnyObject])?.first { $0.accessibilityLabel?() == "Dark" }
    }
    spin(until: { choice() != nil })
    let button = choice()
    check("Settings choice exposes a named button and activates through accessibility",
          button?.accessibilityRole?() == .button && button?.accessibilityPerformPress?() == true && presses == 1)

    // Real rendered MDText view: brief ATX headings must render their titles with zero literal "###" syntax.
    let mdSample = "**Morning brief**\n\n### Overnight\n1 merged.\n\n### Waiting on you\n1. **acme/api#99** — Merge?"
    let mdView = NSHostingView(rootView: MDText(text: mdSample).frame(width: 360))
    let mdWin = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 380, height: 260), styleMask: [.titled], backing: .buffered, defer: false)
    mdWin.contentView = mdView
    mdWin.orderBack(nil)
    defer { mdWin.orderOut(nil) }
    mdView.layoutSubtreeIfNeeded()
    let valueSel = NSSelectorFromString("accessibilityValue")
    func renderedStrings(_ node: AnyObject) -> [String] {
        var out: [String] = []
        if let st = node as? NSAccessibilityStaticText, let v = st.accessibilityValue(), !v.isEmpty {
            out.append(v)
        } else if let obj = node as? NSObject, obj.responds(to: valueSel),
                  let v = obj.perform(valueSel)?.takeUnretainedValue() as? String, !v.isEmpty {
            out.append(v)
        }
        if let l = node.accessibilityLabel?(), !l.isEmpty { out.append(l) }
        if let t = node.accessibilityTitle?(), !t.isEmpty { out.append(t) }
        for child in (node.accessibilityChildren?() as? [AnyObject]) ?? [] {
            out.append(contentsOf: renderedStrings(child))
        }
        return out
    }
    spin(until: { renderedStrings(mdView).contains(where: { $0.contains("Overnight") }) })
    let mdTexts = renderedStrings(mdView)
    let joined = mdTexts.joined(separator: "\n")
    check("MDText renders ATX headings in Center chat without literal ### syntax",
          joined.contains("Morning brief") && joined.contains("Overnight") && joined.contains("Waiting on you")
          && joined.contains("acme/api#99") && !joined.contains("###"))
}

/// Use real pipes, exit codes and stream framing without relying on a signed-in CLI.
func runDesktopAnswerTests(check: (String, Bool) -> Void) {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let saved = ["codexBin", "agyBin"].map { ($0, ud.object(forKey: $0)) }
    defer {
        try? FileManager.default.removeItem(at: dir)
        for (k, v) in saved { if let v { ud.set(v, forKey: k) } else { ud.removeObject(forKey: k) } }
    }
    do {
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false)
        let app = App()
        let codex = ModelFallback(harness: "codex", model: "codex", effort: "low")
        let agy = ModelFallback(harness: "agy", model: "agy", effort: "low")
        func install(_ name: String, _ body: String) throws {
            let url = dir.appendingPathComponent(name)
            try ("#!/bin/bash\nset -euo pipefail\ncat >/dev/null\n" + body).write(to: url, atomically: true, encoding: .utf8)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: url.path)
            ud.set(url.path, forKey: name + "Bin")
        }
        func reply(_ chain: [ModelFallback]) -> String? {
            var result: String?
            app.desktopAnswer("Write a status", chain: chain) { result = $0 }
            return spin(until: { result != nil }) ? statusReply(result ?? "") : nil
        }
        func codexSays(_ text: String) -> String {  // codex exec --json's stdout for one reply
            let message = #"{"type":"item.completed","item":{"type":"agent_message","text":"# + text + "}}"
            return "echo " + shellQuote(message) + "; echo " + shellQuote(#"{"type":"turn.completed"}"#)
        }
        try install("codex", codexSays(#""{\"line\":\"Codex\"}""#))
        try install("agy", #"echo '{"event":"result","result":{"status":"SUCCESS","response":"{\"line\":\"Antigravity\"}"}}'"#)
        check("desktop helpers read each CLI alone", reply([codex]) == "Codex" && reply([agy]) == "Antigravity")
        try install("codex", "echo 'HTTP 429' >&2; exit 1")
        check("desktop helpers retry after a quota error", reply([codex, agy]) == "Antigravity" && app.greenlight.isLocallyCapped("codex"))
        app.greenlight.localLimitUntil = [:]
        // a plain quota or sign-in line at exit 0 is codex's own, never a tool step: it holds codex or moves on
        try install("codex", "echo 'HTTP 429 Too Many Requests'")
        check("desktop helpers retry after a plain quota line at exit 0", reply([codex, agy]) == "Antigravity" && app.greenlight.isLocallyCapped("codex"))
        app.greenlight.localLimitUntil = [:]
        try install("codex", "echo 'warning: config file ignored'; echo 'Not logged in \u{00B7} Please run /login' >&2")
        check("desktop helpers move on from a plain sign-in line at exit 0", reply([codex, agy]) == "Antigravity" && !app.greenlight.isLocallyCapped("codex"))
        // a dev copy's run on the host's CLI, through the real shell template (under errexit + noclobber, as a login profile may set):
        // its stderr comes back apart from the reply
        let fakeShell = dir.appendingPathComponent("loginsh")
        try "#!/bin/sh\nset -eC\neval \"$2\"\n".write(to: fakeShell, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: fakeShell.path)
        let hostTmp = dir.appendingPathComponent("host-tmp")
        try FileManager.default.createDirectory(at: hostTmp, withIntermediateDirectories: false)
        // macOS /usr/bin/mktemp ignores TMPDIR without a template, so route the test's mktemp calls into hostTmp
        let fakeMktemp = dir.appendingPathComponent("mktemp")
        try "#!/bin/sh\nexec /usr/bin/mktemp \"$@\" \"$TMPDIR/gl.XXXXXX\"\n".write(to: fakeMktemp, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: fakeMktemp.path)
        let savedSsh = sshOverride
        defer { sshOverride = savedSsh }
        sshOverride = { remote, _, stdin, onLine, onExit in
            let p = Process(), inPipe = Pipe(), outPipe = Pipe()
            p.executableURL = URL(fileURLWithPath: "/bin/sh"); p.arguments = ["-c", remote]
            p.environment = ["SHELL": fakeShell.path, "PATH": dir.path + ":/usr/bin:/bin", "HOME": NSHomeDirectory(), "TMPDIR": hostTmp.path]
            p.standardInput = inPipe; p.standardOutput = outPipe; p.standardError = FileHandle.nullDevice
            guard (try? p.run()) != nil else { onExit(-1); return p }
            inPipe.fileHandleForWriting.write(Data(stdin.utf8)); try? inPipe.fileHandleForWriting.close()
            let text = String(decoding: outPipe.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            p.waitUntilExit()
            var lines = text.components(separatedBy: "\n")
            if lines.last == "" { lines.removeLast() }
            lines.forEach(onLine); onExit(p.terminationStatus)
            return p
        }
        func hostRun(_ body: String) throws -> (code: Int32, out: String, err: String) {
            try install("codex", body)
            let inv = llmInvocation("Write a status", model: "codex")
            var got: (Int32, String, String)?
            askHostCLI(inv.shell, stdin: inv.stdin, on: "devbox") { got = ($0, $1, $2) }
            return got ?? (-1, "", "")
        }
        let ok = try hostRun("echo 'Reading prompt from stdin...' >&2; " + codexSays(#""{\"line\":\"Codex\"}""#))
        let hostSignedOut = try hostRun("echo 'Error: Not logged in. Run `codex login`' >&2; exit 1")
        check("a dev copy's host CLI run keeps stderr out of the reply and hands it to the sign-in check",
              ok.code == 0 && statusReply(toollessReply("codex", ok.out)) == "Codex" && ok.err.contains("Reading prompt")
              && hostSignedOut.code == 1 && hostSignedOut.out.isEmpty && isAuthErrorText(toollessFailureText("codex", out: hostSignedOut.out, err: hostSignedOut.err)))
        let hostQuotaFail = try hostRun("echo 'HTTP 429 Too Many Requests' >&2; exit 1")
        check("a dev copy's host CLI run surfaces a failed quota line even under errexit",
              hostQuotaFail.code == 1 && hostQuotaFail.out.isEmpty && isLimitErrorText(toollessFailureText("codex", out: hostQuotaFail.out, err: hostQuotaFail.err)))
        let hostQuotaErr0 = try hostRun("echo 'HTTP 429 Too Many Requests' >&2")
        check("a dev copy's host CLI run surfaces an exit-0 quota line on stderr",
              hostQuotaErr0.code == 0 && hostQuotaErr0.out.isEmpty && isLimitErrorText(toollessFailureText("codex", out: hostQuotaErr0.out, err: hostQuotaErr0.err)))
        let hostQuotaOut0 = try hostRun("echo 'Reading prompt from stdin...' >&2; echo 'HTTP 429 Too Many Requests'")
        check("a dev copy's host CLI run surfaces an exit-0 quota line on stdout",
              hostQuotaOut0.code == 0 && toollessReply("codex", hostQuotaOut0.out).isEmpty && !toollessExitTookTool("codex", hostQuotaOut0.out)
              && isLimitErrorText(toollessFailureText("codex", out: hostQuotaOut0.out, err: hostQuotaOut0.err)))
        let sawTmp = try hostRun(#"test -n "$(ls -A "$TMPDIR")" && "# + codexSays(#""{\"line\":\"Tmp\"}""#))
        var abortCode: Int32 = -1
        askHostCLI("kill -TERM $$", stdin: "", on: "devbox") { code, _, _ in abortCode = code }
        let hostTmpClean = (try? FileManager.default.contentsOfDirectory(atPath: hostTmp.path))?.isEmpty == true
        check("a dev copy's host CLI run cleans its temp files on normal exit and on a SIGTERM to its shell",
              sawTmp.code == 0 && statusReply(toollessReply("codex", sawTmp.out)) == "Tmp" && abortCode == 143 && hostTmpClean)
        // a mark line that never got written (printf failed on a still-open stdout): its stderr stays out of the reply
        try "#!/bin/sh\nset -eC\nprintf() { return 1; }\neval \"$2\"\n".write(to: fakeShell, atomically: true, encoding: .utf8)
        let noMark = try hostRun("echo 'Reading prompt from stdin...' >&2; " + codexSays(#""{\"line\":\"NoMark\"}""#))
        check("a dev copy's host CLI run drops stderr when its mark line fails",
              noMark.code == 0 && statusReply(toollessReply("codex", noMark.out)) == "NoMark" && !noMark.out.contains("Reading prompt") && noMark.err.isEmpty)
        // also exercise zsh -f (macOS default login shell) under errexit + noclobber and SIGTERM cleanup
        try "#!/bin/zsh -f\nset -eC\neval \"$2\"\n".write(to: fakeShell, atomically: true, encoding: .utf8)
        let zshQuota = try hostRun("echo 'HTTP 429 Too Many Requests' >&2; exit 1")
        var zshAbort: Int32 = -1
        askHostCLI("kill -TERM $$", stdin: "", on: "devbox") { code, _, _ in zshAbort = code }
        let zshTmpClean = (try? FileManager.default.contentsOfDirectory(atPath: hostTmp.path))?.isEmpty == true
        check("a dev copy's host CLI run works under zsh errexit + noclobber and cleans temp files on SIGTERM",
              zshQuota.code == 1 && zshQuota.out.isEmpty && isLimitErrorText(toollessFailureText("codex", out: zshQuota.out, err: zshQuota.err))
              && zshAbort == 143 && zshTmpClean)
        try install("codex", codexSays(#""{\"line\":\"Codex\"}""#))
        try install("codex", codexSays(#""palette""#))
        try install("agy", #"echo '{"event":"result","result":{"status":"ERROR","error":"Individual quota reached"}}'"#)
        var look: String?
        app.desktopAnswer("Restyle", chain: [agy, codex]) { look = $0 }
        check("desktop helpers retry after a stream quota error", spin(until: { look != nil })
              && look?.trimmingCharacters(in: .whitespacesAndNewlines) == "palette" && app.greenlight.isLocallyCapped("agy"))
        app.greenlight.localLimitUntil = [:]
        // Antigravity's real signed-out failure: its stderr lines and result envelope, exit 1
        try install("agy", #"echo "Error: authentication required. Run 'agy' to log in, then retry." >&2; echo 'error: authentication failed or timed out' >&2; "#
                    + #"echo '{"event":"result","result":{"conversation_id":"","status":"ERROR","response":"","error":"authentication failed or timed out"}}'; exit 1"#)
        var signedOut: String?
        app.desktopAnswer("Restyle", chain: [agy, codex]) { signedOut = $0 }
        check("desktop helpers move on from a signed-out Antigravity", spin(until: { signedOut != nil })
              && signedOut?.trimmingCharacters(in: .whitespacesAndNewlines) == "palette" && !app.greenlight.isLocallyCapped("agy"))
    } catch { check("desktop helper CLI setup", false) }
}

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
    ud.set(-1, forKey: "bannerBudget")  // before the Cores: the morning's replays here are about away hours; runAwayBudgetTests spends the budget
    let c = Core(session: 0), side = Core(session: -9021), fresh = Core(session: -9022)
    defer {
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
    c.ping(#"{"text": "ws-a: merge held?\nOptions: merge | hold", "key": "ws-a", "ws": ["ws-a"], "ping_kind": "merge-held"}"#)
    check("away: a ping at 04:00 makes no banner, logs why: away, and waits in the queue marked held",
          c.lastBanner == nil && diagNotify(since: mark) == ["away"] && c.waiting.count == 1 && c.waiting[0].awayHeldAt == at(4) && c.unread == 1)
    mark = diagCount()
    c.ping(#"{"text": "ws-a: merge held?\nOptions: merge | hold", "key": "ws-a", "ws": ["ws-a"], "ping_kind": "merge-held"}"#)
    check("away: its repeat logs away (not replaced) and stays one question", c.lastBanner == nil && diagNotify(since: mark) == ["away"] && c.waiting.count == 1)
    c.ping(#"{"text": "nightly crashed?\nOptions: retry | wait", "key": "@automation-failed", "ping_kind": "automation-failed"}"#)
    check("away: an always-interrupt kind (crashed automation) still banners at 04:00",
          c.lastBanner?["text"] as? String == "nightly crashed?" && c.lastBanner?["pingKind"] as? String == "automation-failed")
    c.ping(#"{"resolve": "@automation-failed"}"#)
    c.lastBanner = nil; mark = diagCount()
    c.ping(#"{"text": "CI is down on fix-auth?\nOptions: retry | wait", "key": "@ci-outage", "ws": ["fix-auth"], "ping_kind": "ci-outage"}"#)
    check("away: a CI outage is held by default at 04:00 (why: away)", c.lastBanner == nil && diagNotify(since: mark) == ["away"])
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
    c.ping(#"{"text": "ws-b: review?\nOptions: ok | no", "key": "ws-b", "ping_kind": "review-verdict"}"#)
    c.ping(#"{"text": "ws-c: goal?\nOptions: ok | no", "key": "ws-c", "ping_kind": "goal"}"#)
    c.ping(#"{"text": "ws-d: cleanup?\nOptions: ok | no", "key": "ws-d", "ping_kind": "cleanup"}"#)
    c.ping(#"{"resolve": "ws-d", "why": "done"}"#)
    clock = at(8)
    let n = c.flushAwayHeld()
    check("away: at 08:00 several held questions become one round-up that opens the Decision Queue: \(n)",
          n == 2 && (c.lastBanner?["openQueue"] as? Bool) == true && (c.lastBanner?["bannerID"] as? String)?.hasPrefix("away-summary:0:") == true
          && (c.lastBanner?["text"] as? String)?.contains("ws-b: review?") == true && c.waiting.filter { ["ws-b", "ws-c"].contains($0.key) }.count == 2)

    // Two round-ups in one morning (two hosts caught up at different times) don't share an id, so neither replaces the other
    let firstID = c.lastBanner?["bannerID"] as? String
    clock = at(5)
    c.ping(#"{"text": "ws-b2: second?\nOptions: ok | no", "key": "ws-b2", "ping_kind": "goal"}"#)
    c.ping(#"{"text": "ws-c2: second?\nOptions: ok | no", "key": "ws-c2", "ping_kind": "goal"}"#)
    clock = at(8, 5)
    check("away: a second round-up the same morning has its own id",
          c.flushAwayHeld() == 2 && (c.lastBanner?["bannerID"] as? String).map { $0 != firstID && $0.hasPrefix("away-summary:0:") } == true)

    // A terminal alert held overnight keeps its own banner and its pane, beside a question in the same flush
    clock = at(5); c.lastBanner = nil
    c.ping(#"{"text": "ws-t: beside?\nOptions: ok | no", "key": "ws-t", "ping_kind": "goal"}"#)
    let pane: [String: Any] = ["wid": 1, "windowNumber": 7, "pane": 2, "ws": "ws-t"]
    c.notify(title: "Agent finished", body: "pane done", subtitle: nil, reply: false, id: "term-7", pane: pane, pingKind: "agent-finished")
    check("away: a terminal banner at 05:00 is held too", c.lastBanner == nil)
    clock = at(8); mark = diagCount()
    check("away: at 08:00 a held question and a held terminal alert each get their banner, the alert's pane kept",
          c.flushAwayHeld() == 2 && diagNotify(since: mark) == ["shown", "shown"] && c.lastBanner?["text"] as? String == "pane done"
          && (c.lastBanner?["pane"] as? [String: Any])?["windowNumber"] as? Int == 7 && !c.questions.contains { $0.awayHeldAt != nil })
    clock = at(5)
    side.ping(#"{"text": "ws-s1: one?\nOptions: ok | no", "key": "ws-s1", "ping_kind": "goal"}"#)
    side.ping(#"{"text": "ws-s2: two?\nOptions: ok | no", "key": "ws-s2", "ping_kind": "goal"}"#)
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
    c.ping(#"{"text": "ws-f: stuck?\nOptions: retry | stop", "key": "ws-f", "ping_kind": "agent-stuck"}"#)
    check("away: an agent-stuck ping at 04:00 is held", c.lastBanner == nil)
    c.awayInterruptKinds = AwayHours.defaultInterruptKinds + ["agent-stuck"]
    check("away: adding agent-stuck to Always interrupt shows the held one at once (still 04:00)", c.lastBanner?["text"] as? String == "ws-f: stuck?")
    c.awayInterruptKinds = AwayHours.defaultInterruptKinds

    // An answer that didn't send (decisions.answer exit 255 → answerBack) keeps its hold: both held questions come back at 08:00;
    // a retry that lands is never presented; one resolved while its answer was sending stays closed
    clock = at(4); c.lastBanner = nil
    c.ping(#"{"text": "ws-fail: keep them?\nOptions: Keep them | Drop", "key": "ws-fail", "ping_kind": "agent-stuck"}"#)
    c.ping(#"{"text": "ws-ctl: control?\nOptions: ok | no", "key": "ws-ctl", "ping_kind": "agent-stuck"}"#)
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
    c.ping(#"{"text": "ws-retry: retry lands?\nOptions: ok | no", "key": "ws-retry", "ping_kind": "agent-stuck"}"#)
    c.ping(#"{"text": "ws-gone: resolved meanwhile?\nOptions: ok | no", "key": "ws-gone", "ping_kind": "agent-stuck"}"#)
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
    c.ping(#"{"text": "ws-cap: still tracked?\nOptions: ok | no", "key": "ws-cap", "ping_kind": "agent-stuck"}"#)
    c.ping(#"{"text": "ws-cap2: newer?\nOptions: ok | no", "key": "ws-cap2", "ping_kind": "agent-stuck"}"#)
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
    c.ping(#"{"text": "ws-desk: old ask?\nOptions: ok | no", "key": "ws-desk", "ping_kind": "goal", "delivery": "desk"}"#)
    var deskStays = false
    if let dq = c.waiting.first(where: { $0.key == "ws-desk" }) {
        c.answer(dq, "ok", send: false)
        c.ping(#"{"text": "ws-desk: new ask?\nOptions: ok | no", "key": "ws-desk", "ping_kind": "goal", "delivery": "desk"}"#)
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
    c.ping(#"{"text": "ws-g: overnight?\nOptions: ok | no", "key": "ws-g", "ping_kind": "goal"}"#)
    clock = at(4).addingTimeInterval(24 * 3600 + 30 * 60)  // 04:30 the next day: away again
    check("away: held at 04:00, woken at 04:30 the next day: presented, not held another day",
          c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-g: overnight?")

    // A held auto-answer notice doesn't come back over a newer banner with its id
    clock = at(4); c.lastBanner = nil
    c.ping(#"{"text": "ws-h: keep draft?\nOptions: keep | ready", "key": "ws-h", "ping_kind": "keep-draft", "auto": {"id": "a1", "choice": "keep"}}"#)
    c.ping(#"{"text": "ws-h: nightly crashed?\nOptions: retry | wait", "key": "ws-h", "ping_kind": "automation-failed"}"#)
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
    c.ping(#"{"text": "ws-w: woke?\nOptions: ok | no", "key": "ws-w", "ping_kind": "goal"}"#)
    clock = at(9); Core.outboxGrace = 60; tnow += 120  // its outbox started long ago: only the wake makes it wait
    c.outboxWoke()
    check("away: right after a wake held pings wait", c.flushAwayHeld() == 0 && c.lastBanner == nil)
    tnow += 61
    check("away: then show", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-w: woke?")
    Core.outboxGrace = 0
    clock = at(4)
    c.ping(#"{"text": "ws-x2: dropped?\nOptions: ok | no", "key": "ws-x2", "ping_kind": "goal"}"#)
    clock = at(9); tnow += 400; c.outboxExited(host)  // launch and the last wake are long past: only the exit holds them
    check("away: a tail that exited holds its pings back until it starts again", c.flushAwayHeld() == 0)
    c.ping("#start 0")
    check("away: and its #start lets them go", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-x2: dropped?")
    clock = at(4)
    c.ping(#"{"text": "ws-x3: unreachable?\nOptions: ok | no", "key": "ws-x3", "ping_kind": "goal"}"#)
    clock = at(9); c.outboxExited(host); tnow += Core.outboxGiveUp - 100
    c.outboxExited(host)  // a failed retry later: the wait still counts from the first exit
    check("away: a host still down after retries holds its pings back until outboxGiveUp", c.flushAwayHeld() == 0)
    tnow += 150
    check("away: then shows them (outboxGiveUp since it went down, not since the last retry)",
          c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-x3: unreachable?")
    c.ping("#start 0"); tnow += 400  // a real session
    clock = at(4)
    c.ping(#"{"text": "ws-x5: flapping?\nOptions: ok | no", "key": "ws-x5", "ping_kind": "goal"}"#)
    clock = at(9); c.outboxExited(host)  // after a real session: down from now
    check("away: a tail that drops after a real session holds its pings back afresh", c.flushAwayHeld() == 0)
    tnow += Core.outboxGiveUp - 100; Core.outboxGrace = 60
    c.ping("#start 0"); tnow += 1; c.outboxExited(host)  // a retry whose tail starts and dies a second later: still down since the drop
    Core.outboxGrace = 0; tnow += 150
    check("away: a tail that starts and dies on each retry still gives up outboxGiveUp after the drop",
          c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-x5: flapping?")
    c.ping("#start 0"); tnow += 400
    clock = at(4)
    c.ping(#"{"text": "ws-x4: slept?\nOptions: ok | no", "key": "ws-x4", "ping_kind": "goal"}"#)
    clock = at(9); c.outboxExited(host); tnow += 3600; Core.outboxGrace = 30  // the tail died, then the Mac slept an hour
    c.outboxWoke()
    check("away: a tail that died before a sleep still holds its pings right after the wake", c.flushAwayHeld() == 0)
    c.ping("#start 0"); Core.outboxGrace = 0
    check("away: until it caught up again", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-x4: slept?")
    tnow += 400
    clock = at(4)
    c.ping(#"{"text": "ws-x6: lid?\nOptions: ok | no", "key": "ws-x6", "ping_kind": "goal"}"#)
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
    c.ping(#"{"text": "ws-x7: morning?\nOptions: ok | no", "key": "ws-x7", "ping_kind": "goal"}"#)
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
    c.ping(#"{"text": "ws-q2: quiet?\nOptions: ok | no", "key": "ws-q2", "ping_kind": "goal"}"#)
    clock = at(9); ud.set(true, forKey: "quiet")
    check("away: with Quiet on at 09:00 the held one keeps waiting", c.flushAwayHeld() == 0 && c.questions.contains { $0.key == "ws-q2" && $0.awayHeldAt != nil })
    ud.set(false, forKey: "quiet")
    check("away: Quiet off: it shows", c.flushAwayHeld() == 1 && c.lastBanner?["text"] as? String == "ws-q2: quiet?")

    // A repeat the backend re-classified updates the held question's kind in place (no second banner); its new kind can release it
    clock = at(4); c.lastBanner = nil
    c.ping(#"{"text": "ws-k: kind?\nOptions: ok | no", "key": "ws-k", "ping_kind": "agent-stuck"}"#)
    let kq = c.waiting.first { $0.key == "ws-k" }?.id
    c.ping(#"{"text": "ws-k: kind?\nOptions: ok | no", "key": "ws-k", "ping_kind": "trust-prompt"}"#)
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
    check("away: a scheduled round at 04:05 fires with settled=3 and its banner is held during away hours",
          heldRound?.settled == 3 && heldRound?.slot.hasSuffix(" 04:00") == true && c.lastBanner == nil)
    clock = at(8, 5)
    let replayedRound = c.flushAwayHeld()
    let roundInfo = c.lastBanner?["round"] as? [String: Any]
    check("away: at 08:05 the held round banner replays with its slot and settled count intact (#688)",
          replayedRound == 1 && c.lastBanner?["pingKind"] as? String == "round"
          && roundInfo?["slot"] as? String == heldRound?.slot
          && (roundInfo?["settled"] as? NSNumber)?.intValue == 3)

    // Turned off: a ping at 04:00 banners as before
    c.awayHoursEnabled = false; clock = at(4); c.lastBanner = nil
    c.ping(#"{"text": "ws-e: off?\nOptions: ok | no", "key": "ws-e", "ping_kind": "goal"}"#)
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
    first.ping(#"{"text": "ws-t: keep these tests?\nOptions: Keep them | Leave it", "key": "ws-t", "ping_kind": "agent-stuck", "record": "r-t"}"#)
    first.ping(#"{"text": "ws-c: trust this job?\nOptions: Keep them | Leave it", "key": "ws-c", "ping_kind": "trust-prompt", "record": "r-c"}"#)
    first.ping(#"{"text": "ws-d: next milestone?\nOptions: a | b", "key": "ws-d", "ping_kind": "goal", "delivery": "desk", "record": "r-d"}"#)
    first.ping(#"{"text": "ws-t: keep these tests?\nOptions: Keep them | Leave it", "key": "ws-t", "ping_kind": "agent-stuck", "record": "r-t2"}"#)  // same ask, new record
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
    b.ping(#"{"text": "ws-l: landed?\nOptions: ok | no", "key": "ws-l", "ping_kind": "goal", "record": "r-l"}"#)
    b.ping(#"{"text": "ws-a: asked again?\nOptions: ok | no", "key": "ws-a", "ping_kind": "goal", "record": "r-a"}"#)
    b.ping(#"{"text": "ws-r: resolved?\nOptions: ok | no", "key": "ws-r", "ping_kind": "goal", "record": "r-r"}"#)
    b.ping("#start 0", from: "other-host")
    b.ping(#"{"text": "ws-o: other host?\nOptions: ok | no", "key": "ws-o", "ping_kind": "goal"}"#, from: "other-host")
    let night = b.waiting.filter { ["ws-l", "ws-a", "ws-r", "ws-o"].contains($0.key ?? "") }
    for q in night { b.answer(q, "ok", send: false) }
    let marked = b.questions.filter { q in night.contains { $0.id == q.id } && q.sending?.heldAt != nil }.count
    b = launch(); states = []
    b.onAnswer = { _, _, state, _ in states.append(state) }
    b.ping(#"{"text": "ws-a: asked again?\nOptions: ok | no", "key": "ws-a", "ping_kind": "goal", "record": "r-a2"}"#)  // asked again meanwhile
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
    b.ping(#"{"text": "ws-s: settle?\nOptions: ok | no", "key": "ws-s", "ping_kind": "goal", "record": "r-s"}"#)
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
        c.ping(#"{"text": "\#(key): stuck?\nOptions: ok | no", "key": "\#(key)", "ping_kind": "\#(kind)"}"#)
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
    c.ping(#"{"text": "ws-rw: ship the window?\nOptions: ok | no", "key": "ws-rw", "ping_kind": "custom", "kind": "release-window"}"#)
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
        c.ping(#"{"text": "ws-k\#(n): again?\nOptions: ok | no", "key": "ws-k\#(n)", \#(from)}"#)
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
          shown && whys(since: m) == ["shown", "shown", "shown", "budget"] && c.bannerBudgetUsed() == 3)

    // Rebuilt after a restart at budget 3: it spends one too
    fresh.bannerBudget = 3; c.resetBannerBudget(); var q3 = q; q3.id = UUID(); q3.awayHeldAt = at(4); fresh.questions = [q3]; m = mark()
    check("away budget: after a restart a rebuilt held decision spends one of the day's three",
          fresh.flushAwayHeld() == 1 && whys(since: m) == ["shown"] && fresh.bannerBudgetUsed() == 1)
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
    c.ping(#"{"ts": 1797516900, "text": "ws-b1: stuck on test?\nOptions: Retry | Skip", "key": "b1", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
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
    c.ping(#"{"ts": 1797516910, "text": "ws-b2: watch check?\nOptions: Go | Stop", "key": "b2", "ping_kind": "watch", "delivery": "banner"}"#)
    c.questions = []  // answer both so only the 3rd (over-budget) remains
    c.lastBanner = nil
    c.ping(#"{"ts": 1797516920, "text": "ws-b3: third check?\nOptions: Yes | No", "key": "b3", "ping_kind": "watch", "delivery": "banner"}"#)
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
    c.ping(#"{"ts": 1797516930, "text": "CI outage on main?\nOptions: Pause | Retry", "key": "ci1", "ping_kind": "ci-outage", "delivery": "banner"}"#)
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
    c.ping(#"{"ts": 1797500000, "text": "q-away: stuck?\nOptions: Yes | No", "key": "q-away", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    let quietAwayDeferred = c.waiting.first?.deferredToRound == true && c.appScopedBannerWaiting.isEmpty
    clock = at(14, 0); c.bannerBudget = 0; c.questions = []
    c.ping(#"{"ts": 1797516000, "text": "q-ro: watch?\nOptions: Yes | No", "key": "q-ro", "ping_kind": "watch", "delivery": "banner"}"#)
    c.ping(#"{"ts": 1797516010, "text": "q-ci: CI outage?\nOptions: Pause | Retry", "key": "q-ci", "ping_kind": "ci-outage", "delivery": "banner"}"#)
    let quietRoDeferred = c.waiting.first(where: { $0.key == "q-ro" })?.deferredToRound == true
    let quietCiBanner = c.waiting.first(where: { $0.key == "q-ci" }).map { $0.isBannerWaiting && ($0.bannerReason?.contains("CI outage") == true) } == true
    ud.set(false, forKey: "quiet")
    check("#650 Quiet mode: defers during away hours and Rounds-only while keeping always-interrupt banner-level",
          quietAwayDeferred && quietRoDeferred && quietCiBanner)

    // Silent reopen clears stale bannerReason and defers (no new banner posted)
    c.bannerBudget = 3; c.resetBannerBudget(); c.questions = []; clock = at(14, 0)
    c.ping(#"{"ts": 1797516100, "text": "q-reopen: CI down?\nOptions: Pause | Retry", "key": "q-reopen", "ping_kind": "ci-outage", "delivery": "banner"}"#)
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
    c.ping(#"{"ts": 1797501000, "text": "aw-1: stuck?\nOptions: ok | no", "key": "aw-1", "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    c.ping(#"{"ts": 1797501010, "text": "aw-2: watch?\nOptions: ok | no", "key": "aw-2", "ping_kind": "watch", "delivery": "banner"}"#)
    clock = at(8, 30)
    let flushedMulti = c.flushAwayHeld()
    check("#650 multi-item flushAwayHeld under Rounds-only: defers non-exempt woken items to next round",
          flushedMulti == 2 && c.appScopedBannerWaiting.isEmpty && c.waiting.allSatisfy { $0.deferredToRound == true })

    // Auto-answered and deadline receipts do not get a "Couldn't wait" subtitle
    c.bannerBudget = 3; c.resetBannerBudget(); c.questions = []; c.lastBanner = nil; clock = at(14, 0)
    c.ping(#"{"ts": 1797516200, "text": "auto-1: approve?\nOptions: Yes | No", "key": "auto-1", "ping_kind": "agent-stuck", "delivery": "banner", "auto": {"id": "a1", "choice": "Yes"}}"#)
    let autoSub = c.lastBanner?["subtitle"] as? String ?? ""
    check("#650 auto-answer receipt: carries receipt subtitle rather than promise-breaker",
          autoSub == "Answered for you" && c.lastBanner?["bannerReason"] == nil)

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
    c.ping(#"{"ts": 1797502000, "text": "bill-away: stuck?\nOptions: ok | no", "key": "bill-away", "ws": ["fix-bill"], "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    let projAwayDeferred = c.waiting.first { $0.key == "bill-away" }?.deferredToRound == true

    clock = at(14, 0); c.bannerBudget = 0; c.questions = []
    c.ping(#"{"ts": 1797517000, "text": "bill-ro: stuck?\nOptions: ok | no", "key": "bill-ro", "ws": ["fix-bill"], "ping_kind": "agent-stuck", "delivery": "banner"}"#)
    c.ping(#"{"ts": 1797517010, "text": "bill-ci: CI down?\nOptions: Pause | Retry", "key": "bill-ci", "ws": ["fix-bill"], "ping_kind": "ci-outage", "delivery": "banner"}"#)
    let projRoDeferred = c.waiting.first { $0.key == "bill-ro" }?.deferredToRound == true
    let projCiHiddenWhileOut = c.appScopedBannerWaiting.isEmpty
    activeScopes = [authSc, billSc]
    let projCiVisibleInScope = c.appScopedBannerWaiting.contains { $0.key == "bill-ci" && $0.bannerReason == "Couldn’t wait: CI outage (always interrupts)" }
    activeScopes = [authSc]

    // why == "quiet" out-of-scope behaves identically to why == "project" (preserves always-interrupt for when project opens)
    ud.set(true, forKey: "quiet"); c.questions = []
    c.ping(#"{"ts": 1797517100, "text": "qbill-ci: CI down?\nOptions: Pause | Retry", "key": "qbill-ci", "ws": ["fix-bill"], "ping_kind": "ci-outage", "delivery": "banner"}"#)
    let quietOutHidden = c.appScopedBannerWaiting.isEmpty
    activeScopes = [authSc, billSc]
    let quietOutCiPreserved = c.appScopedBannerWaiting.contains { $0.key == "qbill-ci" && $0.bannerReason == "Couldn’t wait: CI outage (always interrupts)" }
    ud.set(false, forKey: "quiet")
    check("#650 project & quiet out-of-scope: defer away/over-budget while preserving always-interrupt with reason when project opens",
          projAwayDeferred && projRoDeferred && projCiHiddenWhileOut && projCiVisibleInScope && quietOutHidden && quietOutCiPreserved)

    // flushAwayHeld !allowsBanner under spent budget: defers budgeted ping, does NOT wrongly defer non-budgeted chat reply
    c.questions = []; c.bannerBudget = 0; c.resetBannerBudget(); activeScopes = [authSc, billSc]
    clock = at(4, 0)
    c.ping(#"{"ts": 1797503000, "text": "bill-aw-ping: stuck?\nOptions: ok | no", "key": "bill-aw-ping", "ws": ["fix-bill"], "ping_kind": "agent-stuck", "delivery": "banner"}"#)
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

    // pendingApprovalCount counts live approvals and skips decided / expired approvals
    c.msgs = []
    let liveApp = Msg(.greenlight, "live"); liveApp.approvals = [Approval(id: "a1", tool: "Bash", what: "echo ok")]; liveApp.approvalsAt = Date()
    let expApp = Msg(.greenlight, "exp"); expApp.approvals = [Approval(id: "a2", tool: "Bash", what: "echo old")]; expApp.approvalsAt = Date().addingTimeInterval(-Core.approvalTTL - 10)
    let decApp = Msg(.greenlight, "dec"); decApp.approvals = [Approval(id: "a3", tool: "Bash", what: "echo done")]; decApp.approvalsAt = Date(); decApp.decided = "approved"
    c.msgs = [liveApp, expApp, decApp]
    check("#650 pendingApprovalCount: counts only live undecided approvals within TTL",
          c.pendingApprovalCount() == 1 && c.hasPendingApproval)
}
