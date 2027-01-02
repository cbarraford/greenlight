import AppKit
import AVFoundation
import Carbon
import Combine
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
    let mark = "[question: answered 18f0a1-ab12]"
    check("Chief's [question: …] lines are hidden, closed or still streaming, and never part of the text or the options",
          staged("Sure.\n\(mark)\nMend it?\nOptions: Yes | No").parts.options == ["Yes", "No"]
          && staged("Sure.\n\(mark)\nMend it?\nOptions: Yes | No").parts.shown == "Sure.\nMend it?"
          && staged("Mend it?\nOptions: Yes | No\n`\(mark)`\n[hexes: selkie]").text == "Mend it?\nOptions: Yes | No"
          && staged("Sure.\n[question: answ").text == "Sure." && staged("I'd write \(mark) there.").text == "I'd write \(mark) there.")
    check("a [question: …] line between blank lines leaves one gap, and one inside a code block is an example that stays",
          staged("Hi.\n\n\(mark)\n\nMend it?\nOptions: Yes | No").parts.shown == "Hi.\n\nMend it?"
          && staged("Hi.\n\n\(mark)\n\n\(mark)\n\nMend it?").text == "Hi.\n\nMend it?"
          && staged("Hi.\n\n\(mark)\nMend it?").text == "Hi.\n\nMend it?"
          && staged("So:\n```\n\(mark)\n```\nMend it?").text == "So:\n```\n\(mark)\n```\nMend it?"
          && staged("Hi.\n[question: answ\nMend it?").text == "Hi.\n[question: answ\nMend it?"
          && staged("So:\n~~~~\n```\n~~~\n\(mark)\n~~~~\n\(mark)\nMend it?").text == "So:\n~~~~\n```\n~~~\n\(mark)\n~~~~\nMend it?"
          && staged("```echo hi``` ran.\n\(mark)\nMend it?").text == "```echo hi``` ran.\nMend it?"
          && staged("Here: ```stage\n{}\n```\n\(mark)\nMend it?").text == "Here: \nMend it?")
    check("a typed answer is an option only when it is that option, whatever its case, spacing or closing punctuation",
          pickedOption(["Blue, two coats", "Leave it"], " blue,  two coats. ") == "Blue, two coats"
          && ["blue", "Leave it as it is", "", "?", "Leave it?"].allSatisfy { pickedOption(["Blue, two coats", "Leave it"], $0) == nil })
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
    do {  // how a run shows its steps (RunLooks.swift)
        func st(_ from: Double, _ to: Double?) -> Step { Step(id: "\(from)", title: "s", detail: "", ok: to.map { _ in true }, start: t0 + from, end: to.map { t0 + $0 }) }
        check("run look: steps one after another stack, however long one takes", RunLook.of([], now: t0) == .stack
              && RunLook.of([st(0, 5), st(5, nil)], now: t0 + 600) == .stack && RunLook.of([st(0, 5), st(5, 90), st(90, nil)], now: t0 + 91) == .stack)
        let read = { (from: Double, screens: [AgentScreen]) in var s = st(from, from + 1); s.screens = screens; return s }
        let a = AgentScreen(id: "mc-a", text: "one"), b = AgentScreen(id: "mc-b", text: "two", ask: "Go on?"), a2 = AgentScreen(id: "mc-a", text: "three")
        check("run look: two steps at once make a line map, a brief overlap doesn't, and it stays one after they end", RunLook.of([st(0, 5), st(4.5, nil)], now: t0 + 8) == .stack
              && RunLook.of([st(0, nil), st(5, nil)], now: t0 + 5.5) == .stack && RunLook.of([st(0, nil), st(5, nil)], now: t0 + 7) == .line
              && RunLook.of([st(0, 9), st(1, 2), st(4, 6), st(9, nil)], now: t0 + 90) == .line)
        check("run look: agents' screens come over every other look, an empty read doesn't, and Phosphor keeps its list", RunLook.of([st(0, 40), st(1, nil), read(3, [a])], now: t0 + 50) == .screens
              && RunLook.of([read(0, [])], now: t0 + 2) == .stack && RunLook.of([st(0, 40), st(1, nil), read(3, [a])], now: t0 + 50, mono: true) == .stack)
        check("agents' screens: each session once, its newest reading in its first place", screensSeen([read(0, [a, b]), st(1, 2), read(2, [a2])]) == [a2, b])
        check("agents' screens: read off chat.py's event, and kept with the reply", AgentScreen(["id": "mc-b", "text": "two", "ask": "Go on?"]) == b && AgentScreen(["id": "mc-b"]) == nil && {
            let m = Msg(.greenlight, "done"); m.steps = [read(0, [b])]; m.count = "3 left"
            let back = (try? JSONEncoder().encode(m.saved)).flatMap { try? JSONDecoder().decode(Msg.Saved.self, from: $0) }.map(Msg.init)
            return back?.steps.first?.screens == [b] && back?.count == "3 left"
        }())
        check("Chief's [count: N words] is the number to draw and isn't shown; one that isn't a number draws nothing", staged("Three do.\n[count: 3 spaces need you]").count == "3 spaces need you"
              && staged("Three do.\n[count: 3 spaces need you]").text == "Three do." && staged("Three do.\n[count: 3 sp").text == "Three do." && staged("[count: many]").count == nil
              && dotCount("12 open PRs").map { [$0.n, $0.words] } == ["12", "open PRs"] && dotCount("7").map { [$0.n, $0.words] } == ["7", ""]
              && dotCount("12345 lines") == nil && dotCount("3.5 hours") == nil && dotCount("") == nil)
        check("a [count: …] that isn't alone on its line, or is in code, stays as it was written", ["let d = [count: total]", "```\n[count: 3 left]\n```", "[chat: [count: 3]reset]", "It is `[count: 99 failures]`."].allSatisfy {
            let st = staged($0); return st.text == $0 && st.count == nil && !st.reset })
        check("a count that can't be drawn is still said when it's the whole reply, and only then", staged("[count: 1,204 tests]").text == "1,204 tests" && staged("[count: 1,204 tests]").count == nil
              && staged("[count: 12 open PRs]").text == "" && staged("Many.\n[count: 1,204 tests]").text == "Many." && staged("[count: 1,20").text == ""
              && staged("[count: 1,204 tests]\nOptions: Run | Skip").parts.shown == "1,204 tests" && staged("[count: 1,204 tests]\nOptions: Run | Skip").parts.options == ["Run", "Skip"]
              && staged("[count: 1,204 tests]\n[screen]\nFour skipped.").parts.gist == "1,204 tests"
              && staged("[screen]\n[count: 12 secret items]\nMore.").count == nil && staged("[screen]\n[count: 12 secret items]\nMore.").parts.gist == ""
              && staged("[screen]\n[count: 12 secret items]\nMore.").parts.detail == "12 secret items\nMore.")
        check("a reply that is only its count keeps it as its text, with Options too, and says it once beside the dots", staged("[count: 12 open PRs]").body(count: "12 open PRs") == "12 open PRs"
              && staged("[count: 3 spaces]\nOptions: A | B").body(count: "3 spaces") == "3 spaces" && staged("").body(count: nil) == "(no reply)" && staged("Hi.").body(count: "3") == "Hi."
              && dotAnswer("12 open PRs", count: "12 open PRs").prose == "" && dotAnswer("Twelve.", count: "12 open PRs").prose == "Twelve."
              && dotAnswer("12 open PRs", count: nil).dots == nil && dotAnswer("12 open PRs", count: nil).prose == "12 open PRs")
        let board: [[String: Any]] = [["name": "fix-b", "agentSessions": ["mc-b"]], ["name": "fix-c", "agentSessions": ["mc-c"]]], c = AgentScreen(id: "mc-c", text: "x", ask: "Sure?")
        check("a reply's question shows the asking agent it is about, never another's, and none when two could be meant", screenAsked([read(0, [a, b, c])], about: ["fix-b"], board) == b
              && screenAsked([read(0, [b])], about: ["fix-c"], board) == nil && screenAsked([read(0, [b])], about: [], board) == nil && screenAsked([read(0, [b, c])], about: ["fix-b", "fix-c"], board) == nil)
        check("a bare tmux pane's screen opens nothing", b.opens && !AgentScreen(id: "%7", text: "x").opens)
        check("dot digits: ten of them, seven rows of five", DotDigits.rows.count == 10 && DotDigits.rows.allSatisfy { $0.count == 7 && $0.allSatisfy { (1..<32).contains($0) } })
        let bars = stepBars([st(2, 6), st(5.5, 20), st(10, nil), st(12, 13), st(14, 15)], start: t0, now: t0 + 30)
        check("line map: steps at the same time get their own lane, a brief overlap doesn't, a freed lane is used again: \(bars.map(\.lane))",
              bars.map(\.lane) == [0, 0, 1, 2, 2] && bars[2] == StepBar(step: 2, lane: 1)
              && stepBounds(st(10, nil), start: t0, now: t0 + 30) == (10, 30))
        check("line map: a clock behind a step's start gives no negative time",
              stepBars([st(5, nil)], start: t0, now: t0 + 4) == [StepBar(step: 0, lane: 0)]
              && stepBounds(st(5, nil), start: t0, now: t0 + 4) == (5, 5))
        check("line map: exactly one second of overlap still shares a lane",
              stepBars([st(0, 5), st(4, nil)], start: t0, now: t0 + 8).map(\.lane) == [0, 0])
        let same = stepBars((0..<5).map { _ in st(0, nil) }, start: t0, now: t0 + 40)
        check("line map: at most four lanes: \(same.map(\.lane))", same.map(\.lane) == [0, 1, 2, 3, 3])
        var named = [st(0, 1), st(1, nil)]; named[1].title = "Run the tests"
        check("run card: the status line counts steps only over the card that names the same step, and never hides a lost connection",
              countsSteps(named, status: "Run the tests", look: .stack) && !countsSteps(named, status: "Reconnecting to mini", look: .stack)
              && !countsSteps(named, status: "Run the tests", look: .line) && !countsSteps([], status: "", look: .stack))
        check("card stack: at most four, the newest in front, and one still going ahead of a later one that ended",
              CardStack.order((0..<6).map { st(Double($0), Double($0) + 1) }) == [2, 3, 4, 5] && CardStack.order([st(0, 1), st(1, nil), st(2, 3)]) == [0, 2, 1]
              && CardStack.order([st(0, 9), st(1, 3)]) == [1, 0])
        let kept = Msg(.greenlight, "done"); kept.start = t0
        let cut = Msg(.greenlight, "Stopped."); cut.failed = true; cut.steps = [st(0, 5), st(5, nil)]; cut.steps[1].end = t0 + 40  // as saved before a reply closed its steps
        let cutSteps = Msg(cut.saved).steps
        check("a stopped reply saved with its last step open doesn't load as still running", cutSteps.map(\.ok) == [true, false] && cutSteps[1].end == t0 + 40 && cutSteps[1].out == "interrupted")
        // Issue #1178.2: an open step under a successful reply ends as "no result" (ok == nil, end != nil), including across JSON save/reload
        var openUnderOk = st(5, nil); openUnderOk.title = "Check status"
        let closedOk = openUnderOk.closed(ok: true, at: t0 + 25)
        let okReply = Msg(.greenlight, "All set."); okReply.steps = [st(0, 5), closedOk]; okReply.start = t0; okReply.duration = 40
        let reloadedOk = (try? JSONEncoder().encode(okReply.saved)).flatMap { try? JSONDecoder().decode(Msg.Saved.self, from: $0) }.map(Msg.init)
        let legacyOpen = Msg(.greenlight, "Old ok."); legacyOpen.steps = [st(0, 5), st(5, nil)]
        let reloadedLegacyOk = Msg(legacyOpen.saved)
        check("step closed under a successful reply stays no result (not done) across save/reload, while done/failed steps keep their status",
              closedOk.ok == nil && closedOk.end == t0 + 25 && closedOk.state == .noResult && !closedOk.isRunning && closedOk.isNoResult
              && reloadedOk?.steps.map(\.state) == [.done, .noResult]
              && reloadedOk?.steps[1].end == t0 + 25
              && reloadedLegacyOk.steps.map(\.state) == [.done, .noResult]
              && CardStack.order([st(0, 1), closedOk, st(6, nil)]) == [0, 1, 2])
        // Issue #1178.1: a step's state is said in words, wherever its row or stop is drawn
        var failStep = st(0, 9); failStep.ok = false
        check("a step's state has its own words: done, failed, no result, running",
              [st(0, 5), failStep, closedOk, st(25, nil)].map(\.state.label) == ["Done", "Failed", "No result", "Running"])
        let again = (try? JSONEncoder().encode(kept.saved)).flatMap { try? JSONDecoder().decode(Msg.Saved.self, from: $0) }.map(Msg.init)
        check("a reply keeps its run's start across a relaunch, and one saved without it still loads", again?.start == t0 && loaded?.text == "hi" && loaded?.start == nil)
        let corner = DotStart(x: 0, y: 0), far = DotStart(x: 1.0.nextDown, y: 1.0.nextDown)
        check("dot field: the start is always one of the grid's dots, after a resize too",
              corner.dot(cols: 25, rows: 9) == (0, 0) && far.dot(cols: 25, rows: 9) == (24, 8) && far.dot(cols: 5, rows: 3) == (4, 2) && far.dot(cols: 0, rows: 0) == (0, 0))
        let starts = (0..<200).map { _ in DotStart().dot(cols: 25, rows: 9) }
        check("dot field: each new field picks its start at random, across and down",
              Set(starts.map(\.col)).count > 5 && Set(starts.map(\.row)).count > 3 && starts.allSatisfy { (0..<25).contains($0.col) && (0..<9).contains($0.row) })
    }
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
    let overlapping: [[String: Any]] = [
        ["id": "outer", "repos": [String](), "dirs": ["/src"]],
        ["id": "inner", "repos": ["explicit"], "dirs": ["/src/lib"]],
    ]
    let groupedTrees: [[String: Any]] = [
        ["project": "nested", "main": true, "path": "/src/lib/main"],
        ["project": "explicit", "main": true, "path": "/src/lib/other"],
        ["project": "nested", "path": "/elsewhere", "agent": "working"],
        ["project": "loose", "path": "/src2"],
        ["project": "loose", "path": "/src/local"],
    ]
    let grouped = buildProjectList(saved: overlapping, trees: groupedTrees, dark: true)
    check("projects: explicit repos win, first folder owns the repo, misses fall back per path",
          grouped.compactMap { $0["id"] as? String } == ["outer", "inner", ""]
          && grouped.first?["paths"] as? [String] == ["/src/lib/main", "/elsewhere", "/src/local"]
          && grouped.first?["busy"] as? Int == 1
          && grouped.last?["paths"] as? [String] == ["/src2"]
          && grouped.compactMap { $0["repos"] as? [String] } == [["nested"], ["explicit"], []])
    let regrouped = buildProjectList(saved: Array(overlapping.reversed()), trees: groupedTrees, dark: true)
    check("projects: the next refresh respects changed folder precedence",
          regrouped.first?["repos"] as? [String] == ["nested", "explicit"])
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
    check("runway: only one line starting “send …” goes to the page", sendWords("send tile-cache") && sendWords("  Send everything in review") && !sendWords("send")
          && !sendWords("sender is wrong") && !sendWords("please send it") && !sendWords("send a\nand b") && !sendWords("send " + String(repeating: "x", count: 400)))
    do {
        let ask: [String: Any] = ["cmd": "offer", "items": [["key": "k1", "name": "a", "word": "In review", "on": true], ["key": "k2", "name": "b", "word": "In checks", "on": false], ["key": "k3", "name": "bad\nname"], ["name": "no-key"]]]
        guard case .offer(let items)? = DashboardCommand.decode(ask) else { return check("runway: an offer decodes", false) }
        check("runway: an offer keeps the workspaces it can name", items.map(\.id) == ["k1", "k2"] && items.map(\.on) == [true, false] && DashboardCommand.decode(["cmd": "offer"]) == nil)
        let id = UUID().uuidString
        if case .sendBack(let got)? = DashboardCommand.decode(["cmd": "sendBack", "id": id]) { check("runway: an Undo names its send", got == id) } else { check("runway: an Undo names its send", false) }
        check("runway: an Undo without a real id is dropped", DashboardCommand.decode(["cmd": "sendBack", "id": "x"]) == nil && DashboardCommand.decode(["cmd": "sendBack"]) == nil)
        let core = Core(), web = WKWebView(), savedJS = callJSObserver
        var calls = [String]()
        callJSObserver = { w, fn, json in if w === web { calls.append(fn + " " + json) } }
        defer { callJSObserver = savedJS }
        core.board = { web.dashboardJS }
        core.offered(items)
        let first = core.offerPicked
        core.offerTick("k1", false); core.offerTick("k2", true)
        core.offered(items)  // the page posts the list again after a scan
        check("runway: one you kept back starts unticked, and a new list keeps your ticks", first == ["k1"] && core.offerPicked == ["k2"])
        core.offered([items[1]]); core.offered(items)
        check("runway: one you unticked stays so when it leaves the card a while and comes back", core.offerPicked == ["k2"])
        core.offerTick("k1", true); core.offered([items[1]])
        core.offered([RunwayOffer(["key": "k1", "name": "a", "on": false])!, items[1]])  // sent by hand meanwhile, and taken back
        check("runway: one you took back from the Runway comes back unticked", core.offerPicked == ["k2"])
        core.offerTick("k1", true); core.offered([RunwayOffer(["key": "k1", "name": "a", "on": true])!])
        core.offered([RunwayOffer(["key": "k1", "name": "a", "on": false])!, RunwayOffer(["key": "k3", "name": "c", "on": true])!])  // Not now, just as another got ready
        check("runway: one you said Not now to is unticked, though the card stays for another", core.offerPicked == ["k3"])
        core.offered([]); core.offered(items)
        check("runway: a card that went and came back starts from the page's ticks", core.offerPicked == ["k1"])
        calls = []; core.offerOff = ["k1", "k2"]; core.offerSend()
        check("runway: nothing ticked sends nothing", calls.isEmpty)
        let showed = core.offerShows; core.queue = [Core.Queued(text: "next")]
        check("runway: the offer waits while Chief has a message to get to", showed && !core.offerShows); core.queue = []
        core.offerOff = []; core.offerSend(); core.offerSend()
        check("runway: a double-click on the offer's Send sends once", calls.filter { $0.contains("offerSend") }.count == 1)
        core.input = "send a"; core.input = "send a now"; core.input = "hello"; core.input = "hello there"
        check("runway: the page hears “send …” as it's typed, and once that it stopped", calls.filter { $0.contains("sendMatch") }.count == 3 && calls.last?.contains("[\"\"]") == true)
        core.questions = [Question(text: "Send both?", options: ["Send both", "Hold"], ping: false)]; core.input = ""; calls = []
        core.pointed = Pointed(path: "/w/a", name: "a", host: "h")
        let choice = core.sendSaid("send both"), named = core.sendSaid("send a"); core.questions = []; core.sendAsking = nil  // no late hand-over to Chief
        check("runway: with a question open, its own choice answers it and any other “send …” still goes to the page", !choice && named && calls.filter { $0.contains("sendSay") }.count == 1)
        check("runway: a “send …” the page reads is a newer message: an earlier reply doesn't carry on by itself", core.pointed == nil)
        core.attachVisualContext(VisualContext(id: "vc-send", label: "Row 1", kind: "row", summary: "Row 1 summary"))
        let withVisual = core.sendSaid("send a"); core.visualContexts = []; core.visualContextRevealID = nil
        check("runway: a “send …” with visual context attached goes to Chief instead of the page", !withVisual && calls.filter { $0.contains("sendSay") }.count == 1)
        var pageUp = false  // the page is up before the stall, as in the app: a WebContent process still starting would answer late whatever the order
        web.evaluateJavaScript("window.mc = {sendMatch: () => 1, sendSay: () => ({reply: 'Sent.'})}; true") { _, _ in pageUp = true }
        let upBy = Date() + 30
        while !pageUp && Date() < upBy { RunLoop.main.run(until: Date() + 0.02) }
        check("runway: the test page is up", pageUp)
        core.msgs = []; core.input = "send a"
        let stall = Timer(timeInterval: 0, repeats: false) { _ in _ = core.sendSaid("send a"); Thread.sleep(forTimeInterval: 2.2) }  // the app's main thread, held past the page's time
        RunLoop.main.add(stall, forMode: .default)
        let until = Date() + 10
        while core.msgs.isEmpty && Date() < until { RunLoop.main.run(until: Date() + 0.02) }
        check("runway: after a stall of the app's own, the page's answer still comes before giving up on it (\(core.msgs.map(\.text)))", core.msgs.map(\.text) == ["send a", "Sent."])
        core.msgs = []; let m = Msg(.greenlight, "Sent 2."); core.msgs = [m]; core.offerSaid = ["o": m.id]
        core.sentBack("o"); let offerGone = core.msgs.isEmpty
        core.sentBack("typed")
        check("runway: Undo takes an offer's reply away, and leaves a line under what you typed", offerGone && core.msgs.count == 1 && core.msgs[0].role == .note)
        let app = App(); var ran = [String](), done = [() -> Void]()
        for n in ["on", "off"] { app.inOrder("h\na") { next in ran.append(n); done.append(next) } }
        app.inOrder("h\nb") { _ in ran.append("other") }
        let held = ran; done[0]()
        let after = ran; done[1]()
        check("runway: an Undo waits for its own send to finish, and holds no other workspace up", held == ["on", "other"] && after == ["on", "other", "off"] && app.fsRuns["h\na"] == nil)
        let mine = NSObject(), other = NSObject()
        app.wsHostByName["ws-u"] = "srv"
        let to = { (op: String, named: String?, undo: Bool, page: NSObject) in app.fullSendTo(op, "ws-u", named: named, undo: undo, page: ObjectIdentifier(page), fallback: "srv") }
        let went = to("on", nil, false, mine)
        app.wsHostByName["ws-u"] = "local"  // the second host loaded, with one of that name
        let theirs = to("on", nil, false, other)
        check("runway: an Undo goes to the host its page's send went to, whoever has the name by then", went?.host == "srv" && theirs?.host == "local"
              && to("off", nil, true, mine)?.host == "srv" && to("off", nil, false, mine)?.host == "local" && to("off", "local", true, mine)?.host == "local")
        let undone = to("off", nil, true, mine), again = to("on", nil, false, mine)  // sent, undone and sent again, all before the first has an answer
        went?.over = true
        check("runway: an Undo of a send that failed goes nowhere, and a later send's still goes", undone?.over == true && to("off", nil, true, mine) === again && again != nil)
        again?.over = true
        check("runway: an Undo of a send that failed goes nowhere, whoever else sent one of the name", to("off", nil, true, mine) == nil && to("off", nil, true, other)?.host == "local")
        let namedOn = to("on", "srv", false, mine), namedOff = to("off", "srv", true, mine); namedOn?.over = true
        check("runway: an Undo that names its host goes nowhere either once its send failed, and after a relaunch goes where it says",
              namedOff?.over == true && to("off", "srv", true, mine) == nil && to("off", "srv", true, other)?.host == "srv")
    }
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
          && focusLine(terminal: 2, project: "", ["name": "w", "path": "/w", "session": "mc-1"]) == "a Basement terminal window, on the tab for workspace w (/w), in terminal mc-1"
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
    check("config: shellQuote escapes single quotes safely including before combining marks",
          shellQuote("plain") == "'plain'" && shellQuote("a'b") == "'a'\\''b'"
          && Array(shellQuote("/tmp/Alice'\u{0301}s/repo").utf8) == Array("'/tmp/Alice'\\''\u{0301}s/repo'".utf8))
    do {
        let probes = [
            "/tmp/Alice's Projects/repo",
            "/tmp/Alice'\u{0301}s/repo",
            "/tmp/cafe\u{0301}/R&D/[team]/v1..v2/repo",
            "'\u{0301}'; echo pwn; #",
        ]
        let roundTripOK = probes.allSatisfy { probe in
            let res = Subprocess.runBounded(exe: "/bin/sh", args: ["-c", "printf '%s' " + shellQuote(probe)], timeout: 5)
            return res.exitCode == 0 && Array(res.stdout.utf8) == Array(probe.utf8)
        }
        check("config: shellQuote round-trips exact argument bytes through /bin/sh including apostrophe + combining mark", roundTripOK)
    }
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
        let old = parsedTrees(#"{"error": "Greenlight needs Python 3.12 or later"}"#)
        func says(_ o: [String: Any]?) -> String? { (o?["scan_error"] as? [String: Any])?["msg"] as? String }
        let first = afterFetch(nil, got: old, frameNewer: false), later = afterFetch(cur, got: old, frameNewer: false)
        let merged = mergeTreesPayload(first, ["trees": [["path": "/w/mac"]], "scanned": 5, "listOk": true], primaryHost: "devbox", secondaryHost: "local")
        check("config: a trees fetch that only says why is a failed one: its reason, never an empty listing",
              says(first) == "Greenlight needs Python 3.12 or later" && first?["listOk"] as? Bool == false && first?["_stale"] as? Bool == true
              && says(later) == says(first) && paths(later) == ["/w/a", "/w/new"] && later?["listOk"] as? Bool == false
              && says(afterFetch(cur, got: old, frameNewer: true)) == nil  // a frame since then: it works
              && says(merged) == says(first) && paths(merged) == ["/w/mac"])
    }
    do {  // a login shell whose PATH has only Apple's python3: the first usual folder with one of its own, never one that's already right
        let fm = FileManager.default, root = fm.temporaryDirectory.appendingPathComponent("gl py \(getpid())").path
        defer { try? fm.removeItem(atPath: root) }
        for d in ["apple", "new one", "mine", "none"] { try? fm.createDirectory(atPath: "\(root)/\(d)", withIntermediateDirectories: true) }
        for d in ["apple", "new one", "mine"] {
            fm.createFile(atPath: "\(root)/\(d)/python3", contents: Data("#!/bin/sh\necho '\(d)'\n".utf8), attributes: [.posixPermissions: 0o755])
        }
        func ran(_ path: String, _ sh: String, _ dirs: [String]) -> String {
            let p = Process(), out = Pipe()
            p.executableURL = URL(fileURLWithPath: sh)
            p.arguments = ["-c", findPython("python3 x", dirs: dirs.map { "\(root)/\($0)" }, apple: shellQuote("\(root)/apple/python3")) + "python3 x"]
            p.environment = ["PATH": path]; p.standardOutput = out; p.standardError = FileHandle.nullDevice
            guard (try? p.run()) != nil else { return "" }
            let d = out.fileHandleForReading.readDataToEndOfFile(); p.waitUntilExit()
            return String(decoding: d, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        check("config: findPython swaps Apple's python3, or none, for one in a usual folder, and leaves any other alone",
              ["/bin/sh", "/bin/zsh", "/bin/bash"].allSatisfy {
                  ran("\(root)/apple", $0, ["none", "new one"]) == "new one" && ran("/nonexistent", $0, ["none", "new one"]) == "new one"
                  && ran("\(root)/mine", $0, ["new one"]) == "mine" && ran("\(root)/apple", $0, ["none"]) == "apple"
              } && findPython("git status") == "")
    }
    check("config: paneWhere validates @host and absolute paths without ..",
          paneWhere("@devbox")?.host == "devbox" && paneWhere("@bad host") == nil
          && paneWhere("/w/ok")?.cwd == "/w/ok" && paneWhere("/w/my app")?.cwd == "/w/my app" && paneWhere("/w/$(id)") == nil && paneWhere("/w/../etc") == nil && paneWhere("")?.cwd == "")
    let devArgs = remoteArgv("echo 1", on: "devbox").1
    check("config: remoteArgv routes local vs ssh host and disables user ControlMaster on direct calls",
          remoteArgv("echo 1", on: "local").0.hasPrefix("/") && remoteArgv("echo 1", on: "devbox").0 == "/usr/bin/ssh"
          && devArgs.contains("devbox") && devArgs.contains("ControlMaster=no")
          && devArgs.contains("ControlPath=none") && devArgs.contains("ControlPersist=no"))
    let rpcArgs = SshMux.rpcArgs(host: "devbox", sockPath: "/tmp/gl-mux.sock", devArgs: [], remoteCmd: "echo 1")
    check("config: remoteArgv and SshMux.rpcArgs set tight ServerAlive keepalives (10s x 2) for prompt dead-socket detection",
          devArgs.contains("ServerAliveInterval=10") && devArgs.contains("ServerAliveCountMax=2")
          && rpcArgs.contains("ServerAliveInterval=10") && rpcArgs.contains("ServerAliveCountMax=2"))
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
    do {  // Settings › Appearance › Theme and Advanced colours (DESIGN.md §2.6)
        let prevTheme = themeName, prevAccent = accentName, prevCustom = customColors, prevDark = darkTheme, prevLight = lightTheme
        defer {
            themeName = prevTheme; accentName = prevAccent; customColors = prevCustom; darkTheme = prevDark; lightTheme = prevLight
            applyTheme()
        }
        let cleaned = cleanCustomColors([
            "light": ["canvas": "#f0f4fa", "accent": "001133", "fg": "+12345", "muted": "12#3456", "chrome": "##112233", "needs": "1\u{0301}23456", "working": "ß1234", "bad": "112233"],
            "dark": ["needs": "ff8800", "surface": "102030", "working": "zzzzzz"],
            "other": ["canvas": "112233"],
        ])
        check("theme: cleanCustomColors keeps strict 6-byte ASCII hex and drops malformed, Unicode combining, or unknown keys",
              cleaned == ["light": ["canvas": "F0F4FA", "accent": "001133"], "dark": ["needs": "FF8800", "surface": "102030"]]
              && srgbHex(.white) == "FFFFFF" && srgbHex(.black) == "000000"
              && srgbHex(NSColor(srgbRed: 1.2, green: -0.2, blue: 0.5, alpha: 1)) == "FF0080"
              && srgbHex(NSColor(patternImage: NSImage(size: NSSize(width: 1, height: 1)))) == nil)

        func resolveDark(_ c: NSColor) -> NSColor {
            var out = c
            NSAppearance(named: .darkAqua)?.performAsCurrentDrawingAppearance { out = c.usingColorSpace(.sRGB) ?? c }
            return out
        }
        themeName = "night"; accentName = "graphite"; customColors = [:]; applyTheme()
        let nightTheme = DSPalette.themes.first { $0.id == "night" }!
        let dynCanvas = dsDynamic { DS.Palette.bgCanvas }
        let nightCanvas = resolveDark(dynCanvas)
        check("theme: applyTheme updates DS.Palette, DS.AccentGraphite and dynamic AppKit NSColor for Night shift",
              DS.Palette.bgCanvas.dark == nightTheme.palette.bgCanvas.dark
              && DS.AccentGraphite.solid.dark == nightTheme.graphite.solid.dark
              && DS.AccentGraphite.solid.dark != DSPalette.themes[0].graphite.solid.dark
              && nightCanvas == nightTheme.palette.bgCanvas.ns(dark: true))

        themeName = "phosphor"; applyTheme()
        let phosphorTheme = DSPalette.themes.first { $0.id == "phosphor" }!
        let phosphorCanvas = resolveDark(dynCanvas)
        check("theme: dsDynamic tracks live theme switch and Phosphor enables mono UI flag",
              themeSet.mono && phosphorCanvas == phosphorTheme.palette.bgCanvas.ns(dark: true) && phosphorCanvas != nightCanvas)

        themeName = "forest"; accentName = "teal"
        customColors = [
            "dark": ["surface": "102030", "needs": "FF8800", "working": "FFFFFF", "accent": "FFFFFF"],
            "light": ["accent": "001133", "working": "001133"],
        ]
        applyTheme()
        let darkCSS = customColorCSS(dark: true), lightCSS = customColorCSS(dark: false)
        let forestInk = String(format: "#%06X", DSPalette.themes[0].palette.fgDefault.light)
        check("theme: customColorCSS emits status solid+fg+mix tints and contrasting on-solid per appearance",
              darkCSS["--ds-status-needs-solid"] == "#FF8800" && darkCSS["--ds-status-needs-fg"] == "#FF8800"
              && darkCSS["--ds-status-needs-bg"] == "color-mix(in srgb, #FF8800 16%, var(--ds-bg-surface))"
              && darkCSS["--ds-status-needs-border"] == "color-mix(in srgb, #FF8800 45%, var(--ds-bg-surface))"
              && darkCSS["--ds-status-working-solid"] == "#FFFFFF" && darkCSS["--ds-status-working-fg"] == "#FFFFFF"
              && darkCSS["--ds-status-working-on-solid"] == forestInk && lightCSS["--ds-status-working-on-solid"] == "#FFFFFF"
              && darkCSS["--ds-accent-on-solid"] == forestInk && darkCSS["--ds-accent-subtle"]?.hasPrefix("color-mix(") == true
              && lightCSS["--ds-accent-on-solid"] == "#FFFFFF" && lightCSS["--ds-status-needs-solid"] == nil)

        check("theme: applyTheme updates native status tints/fg/solid/onSolid and accentSet while keeping baseAccentSet",
              DS.Palette.bgSurface.dark == 0x102030 && DS.Palette.bgSurface.light == DSPalette.themes[0].palette.bgSurface.light
              && DS.Palette.statusNeedsSolid.dark == 0xFF8800 && DS.Palette.statusNeedsFg.dark == 0xFF8800
              && DS.Palette.statusNeedsBg.dark == mixRGB(0xFF8800, 0x102030, 0.16)
              && DS.Palette.statusNeedsBorder.dark == mixRGB(0xFF8800, 0x102030, 0.45)
              && DS.Palette.statusWorkingSolid.dark == 0xFFFFFF && DS.Palette.statusWorkingFg.dark == 0xFFFFFF
              && DS.Palette.statusWorkingOnSolid.dark == DSPalette.themes[0].palette.fgDefault.light
              && DS.Palette.statusWorkingOnSolid.light == 0xFFFFFF
              && accentSet.solid.dark == 0xFFFFFF && accentSet.onSolid.dark == DSPalette.themes[0].palette.fgDefault.light
              && accentSet.solid.light == 0x001133 && accentSet.onSolid.light == 0xFFFFFF
              && baseAccentSet.solid.dark == DS.AccentTeal.solid.dark
              && themeKeyColor("accent", dark: true) == DS.AccentTeal.solid.ns(dark: true))

        check("theme: contrastRatio is WCAG 2 and safe on grayscale NSColor.black",
              abs(contrastRatio(hex("FFFFFF"), hex("000000")) - 21.0) < 0.01
              && abs(contrastRatio(.white, .black) - 21.0) < 0.01
              && customContrastWarningText() == nil)

        customColors = ["dark": ["fg": "111111", "canvas": "121212"]]
        applyTheme()
        let warnDark = customContrastWarningText()
        customColors["light"] = ["muted": "EEEEEE", "surface": "FFFFFF"]
        applyTheme()
        let warnBoth = customContrastWarningText()
        customColors = [:]; applyTheme()
        check("theme: customContrastWarningText flags low contrast in dark, both, and clears when overrides are removed",
              warnDark?.contains("dark") == true && warnDark?.contains("light") == false
              && warnBoth?.contains("light and dark") == true
              && customContrastWarningText() == nil
              && DS.Palette.bgSurface.dark == DSPalette.themes[0].palette.bgSurface.dark)

        // Settings' theme choices preview the two themes you're not on: their own neutrals and Graphite, your Advanced colours over them
        themeName = "forest"; accentName = "graphite"; customColors = ["dark": ["canvas": "102030"]]; applyTheme()
        let night = DSPalette.themes[1], asNight = themedPalette(night)
        check("theme: themedPalette and themeAccent draw another theme with your colours, leaving the theme you're on alone",
              asNight.bgCanvas.dark == 0x102030 && asNight.bgCanvas.light == night.palette.bgCanvas.light
              && asNight.bgSurface.dark == night.palette.bgSurface.dark
              && themeAccent(night, surface: asNight.bgSurface).solid.dark == night.graphite.solid.dark
              && DS.Palette.bgSurface.dark == DSPalette.themes[0].palette.bgSurface.dark && DS.Palette.bgCanvas.dark == 0x102030
              && themeName == "forest" && accentSet.solid.dark == DSPalette.themes[0].graphite.solid.dark)
        customColors = [:]; applyTheme()

        let appInst = App()
        accentName = "teal"; themeName = "forest"
        darkTheme = themes.first { $0.name == "Dracula" } ?? themes[0]
        lightTheme = themes.first { $0.name == "One Light" } ?? themes[0]
        customColors = ["dark": ["accent": "FFFFFF", "canvas": "102030"], "light": ["accent": "FFFFFF", "canvas": "F0F4FA"]]
        applyTheme()
        let varsCustom = appInst.themeVars()
        customColors = ["dark": ["chrome": "112233"], "light": ["chrome": "EEF2F6"]]; applyTheme()
        let varsChrome = appInst.themeVars()
        customColors = ["dark": ["surface": "102030"], "light": ["surface": "F0F4FA"]]; applyTheme()
        let varsSurface = appInst.themeVars()
        customColors = [:]; themeName = "night"; applyTheme()
        let varsNight = appInst.themeVars()
        check("theme: themeVars suppresses --mc-* whenever custom accent, chrome, surface, canvas, or a non-default theme owns that role",
              varsCustom.contains("s.removeProperty('--mc-accent')") && varsCustom.contains("s.removeProperty('--mc-bg')")
              && varsCustom.contains("s.setProperty('--ds-accent-solid', '#FFFFFF')")
              && varsChrome.contains("s.removeProperty('--mc-surface')") && varsChrome.contains("s.setProperty('--ds-bg-chrome',")
              && varsSurface.contains("s.removeProperty('--mc-bg')") && varsSurface.contains("s.removeProperty('--mc-surface')")
              && varsNight.contains("s.removeProperty('--mc-bg')") && varsNight.contains("dataset.theme = 'night'")
              && varsNight.contains("s.setProperty('--mc-accent',"))
    }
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
          App.appearances.map(\.0) == ["auto", "light", "dark"] && Floors.levels.map(\.1) == ["Runway", "Center", "Basement", "Pipe"])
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
              ModelDiscovery.idle.caption == nil
              && ModelDiscovery.loading.caption == nil
              && ModelDiscovery.failed.caption == "Couldn't refresh the list. These are the built-in models."
              && ModelDiscovery.loaded.caption == nil)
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
        let customCat = buildModelCatalog(from: sampleRaw, current: "mystery-custom")
        let neonMax = neon?.resolve(desiredEffort: "max")
        let neonLow = neon?.resolve(desiredEffort: "low")
        check("config: buildModelCatalog groups by manufacturer, collapses baked-effort variants, and preserves current selection",
              fullCat.map(\.manufacturer) == [.anthropic, .openai, .google, .other]
              && writerCat.map(\.manufacturer) == [.anthropic, .openai, .google]
              && anthropic?.choices.map(\.name) == ["Opus 5.5", "Opus 5.5 · agy", "Haiku 5.5"]  // most expensive first
              && agyOpus?.supportedEfforts == ["low", "high"]
              && neon?.supportedEfforts == ["low", "medium", "high", "xhigh"]
              && neonMax?.modelId == "gemini-4-neon-xhigh" && neonMax?.effort == "xhigh"
              && neonLow?.modelId == "gemini-4-neon-low" && neonLow?.effort == "low"
              && (oss?.supportedEfforts.count ?? 9) <= 1 && oss?.fixedEffort == "medium"
              && gemCli?.supportedEfforts.isEmpty == true && gemCli?.fixedEffort == nil
              && other?.choices.map(\.id) == ["opencode"]
              && neon?.matches(modelId: "gemini-4-neon-high") == true
              && neon.map { currentModelEffort(for: $0, modelId: "gemini-4-neon-high", storedEffort: "low") } == "high"
              && customCat.first { $0.manufacturer == .other }?.choices.contains { $0.id == "mystery-custom" } == true)

        // Cost order: Claude by list price, other providers by codename tier, a harness's own default last.
        let costRaw: [(String, String)] = [
            ("Haiku 5.5", "claude-haiku-5-5"), ("Sonnet 5.6", "claude-sonnet-5-6"), ("Sonnet 5.5", "claude-sonnet-5-5"),
            ("Opus 5.6", "claude-opus-5-6"), ("Opus 5.5", "claude-opus-5-5"), ("Fable 5.2", "claude-fable-5-2"), ("Fable 5.1", "claude-fable-5-1"),
            ("Codex default", "codex"), ("GPT-6-Luna", "gpt-6-luna"), ("GPT-6.2-Astra", "gpt-6.2-astra"),
            ("GPT-6.2-Sol", "gpt-6.2-sol"), ("GPT-6.1-Sol", "gpt-6.1-sol"), ("GPT-OSS 120B (Medium) · agy", "gpt-oss-120b-medium"),
            ("Gemini 3.8 Flash (Medium)", "gemini-3.8-flash-medium"), ("Gemini 4 Argon (Medium)", "gemini-4-argon-medium"),
            ("Antigravity default", "agy"), ("Gemini 4 Neon (High)", "gemini-4-neon-high"),
        ]
        let costCat = buildModelCatalog(from: costRaw, current: "claude-opus-5-5")
        let ids = { (m: ModelManufacturer) in costCat.first { $0.manufacturer == m }?.choices.map(\.id) ?? [] }
        check("config: ModelSelector lists each provider's models most expensive first",
              ids(.anthropic) == ["claude-fable-5-1", "claude-fable-5-2", "claude-opus-5-6", "claude-opus-5-5",
                                  "claude-sonnet-5-6", "claude-sonnet-5-5", "claude-haiku-5-5"]
              && ids(.openai) == ["gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6-luna", "gpt-oss-120b", "codex"]
              && ids(.google) == ["gemini-4-neon", "gemini-4-argon", "gemini-3.8-flash", "agy"]
              && modelCostRank("agy:claude-opus-5-5") == modelCostRank("claude-opus-5-5")
              && modelCostRank("claude-fable-6") < modelCostRank("claude-opus-6")
              && modelCostRank("claude-opus-6") < modelCostRank("claude-sonnet-6")
              && modelCostRank("claude-sonnet-6") < modelCostRank("claude-haiku-6")
              && modelCostRank("claude-opus-6") < modelCostRank("claude-opus-5-5")
              && modelCostRank("claude-mystery-9") > modelCostRank("claude-haiku-5-5"))

        // Favorites: a model and its effort, toggled by the star, saved to ud.
        let favNeon = ModelFavorite(model: neonMax?.modelId ?? "", effort: neonMax?.effort ?? "")
        let favOpus = ModelFavorite(model: "claude-opus-5-5", effort: "high")
        let once = togglingFavorite(favOpus, in: [])
        if let d = try? JSONEncoder().encode([favOpus, favNeon]) { ud.set(d, forKey: "testModelFavorites") }
        ud.set(Data("not json".utf8), forKey: "testBadFavorites")
        check("config: favorites remember model and effort, toggle, and persist",
              once == [favOpus] && togglingFavorite(favOpus, in: once).isEmpty
              && togglingFavorite(ModelFavorite(model: "claude-opus-5-5", effort: "low"), in: once).count == 2
              && favNeon == ModelFavorite(model: "gemini-4-neon-xhigh", effort: "xhigh")
              && savedModelFavorites("testModelFavorites") == [favOpus, favNeon]
              && savedModelFavorites("testBadFavorites").isEmpty && savedModelFavorites("testUnsetFavorites").isEmpty)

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
        checkModelPicker(fbRaw, check: check)
        checkBugReport(check: check)
        checkSetup(check: check)
        checkUpdater(check: check)
        let nowEpoch: TimeInterval = 2_000_000_000
        let sampleUsage: [[String: Any]] = [
            ["id": "claude", "at": nowEpoch - 20, "windows": [["label": "5h", "pct": 100.0, "resets": nowEpoch + 600]]],
            ["id": "codex", "at": nowEpoch - 20, "windows": [["label": "Week", "pct": 100.0, "resets": nowEpoch - 5]]],
            ["id": "agy", "at": nowEpoch - 20, "note": "5h and Week: Claude and GPT", "windows": [["label": "5h", "pct": 100.0, "resets": nowEpoch + 600]]],
        ]
        selCore.modelFallbacks = [ModelFallback(harness: "agy", model: "gemini-4-neon-high", effort: "high")]
        let fbPersisted = savedModelFallbacks("modelFallbacks") == selCore.modelFallbacks
        var fallbackEvents = 0
        let fbSub = selCore.settings.$modelFallbacks.dropFirst().sink { _ in fallbackEvents += 1 }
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
        selCore.localLimitUntil = [:]
        check("config: per-provider model fallbacks auto-default by tier, dedupe, retain previous primary, format CLI args, and detect usage caps",
              autoCapable.map(\.harness) == ["agy", "codex"]
              && autoCapable[0].model == "gemini-4-neon-high" && autoCapable[1].model == "gpt-6.2-sol"
              && autoFast.map(\.harness) == ["agy", "codex"]
              && autoFast[0].model == "gemini-3.8-flash-medium" && autoFast[1].model == "gpt-6-luna" && autoFast[1].effort == "low"
              && resolvedCustom.map(\.harness) == ["codex", "agy", "codex"]
              && savedSameProvider.map(\.model) == ["claude-haiku-5-5", "gpt-6.2-sol", "gemini-4-neon-high", "gpt-6-luna"]
              && afterSwitch?.first?.harness == "claude" && afterSwitch?.first?.model == "claude-opus-5-5"
              && afterEmptySwitch == []
              && autoArgs == ""
              && cliArgs == " --fallback 'gpt-6.2-sol@high' --fallback 'gemini-4-neon-high@high' --fallback 'gpt-6-luna@low'"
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
              && usageWindowApplies("agy", label: "5h", note: "", model: "gpt-6-luna")
              && !usageWindowApplies("agy", label: "5h", note: "Claude and GPT models", model: "gemini-4-neon-low")
              && usageWindowApplies("claude", label: "Opus", note: "", model: "claude-opus-5-5")
              && !usageWindowApplies("claude", label: "Opus", note: "", model: "claude-haiku-5-5"))
        core.updateUsageCaps(nil)
        core.model = "opencode"; core.modelFallbacks = [codex]
        check("an unsupported primary skips to a writer", core.helperChain(.look) == [codex])
    }
    do {  // Settings durations: "NaN" / "∞" typed in the field, or a NaN already saved, never reach the page (a NaN boot dict dropped term.bootstrap)
        let saved = ["sidebarSlide", "rideTime"].map { ($0, ud.object(forKey: $0)) }  // --selftest runs this on the real defaults
        defer { for (k, v) in saved { if let v { ud.set(v, forKey: k) } else { ud.removeObject(forKey: k) } } }
        ud.set(Double.nan, forKey: "sidebarSlide"); ud.set(Double.infinity, forKey: "rideTime")
        let nanLoaded = Core(settings: AppSettings()).sidebarSlide == 0.25 && storedSeconds("sidebarSlide") == nil && storedSeconds("rideTime") == nil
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
        let savedName = ud.object(forKey: "name")
        let savedAppearance = ud.object(forKey: "appearance")
        defer {
            if let savedName { ud.set(savedName, forKey: "name") } else { ud.removeObject(forKey: "name") }
            if let savedAppearance { ud.set(savedAppearance, forKey: "appearance") } else { ud.removeObject(forKey: "appearance") }
        }
        ud.set("", forKey: "name")
        let s = AppSettings()
        let look = ChromeLook()
        let healedOnInit = s.name == "Greenlight" && look.name == "Greenlight" && ud.string(forKey: "name") == "Greenlight"
        var published: [String] = []
        let sub = s.nameDidChange.sink { published.append($0) }
        defer { sub.cancel() }
        // Repair a corrupted empty stored preference even when in-memory name is already "Greenlight"
        ud.set("", forKey: "name")
        let repairCore = Core(settings: s)
        repairCore.editingName = true
        repairCore.doneNaming()
        let repairedOnCommit = ud.string(forKey: "name") == "Greenlight" && !repairCore.editingName && published == ["Greenlight"]
        s.name = "  Jarvis  "
        let trimmed = s.name == "Jarvis" && ud.string(forKey: "name") == "Jarvis" && published == ["Greenlight", "Jarvis"]
        s.name = "Jarvis"
        let noopSilent = published == ["Greenlight", "Jarvis"]
        s.name = "My Bot"
        let spaced = s.name == "My Bot" && ud.string(forKey: "name") == "My Bot" && published == ["Greenlight", "Jarvis", "My Bot"]
        s.name = ""
        let emptyFallback = s.name == "Greenlight" && ud.string(forKey: "name") == "Greenlight" && published == ["Greenlight", "Jarvis", "My Bot", "Greenlight"]
        s.name = "   \t\n  "
        let wsFallback = s.name == "Greenlight" && ud.string(forKey: "name") == "Greenlight" && published.count == 4
        check("assistant name: launch heals empty preference, explicit commit repairs stale ud, and normalization publishes once",
              healedOnInit && repairedOnCommit && trimmed && noopSilent && spaced && emptyFallback && wsFallback)

        // Mount real AssistantNameField and ChatNameField sharing one AppSettings instance across two NSWindows
        struct AssistantFieldHost: View {
            @ObservedObject var s: AppSettings
            var body: some View { AssistantNameField(name: $s.name, look: s.look).padding(12) }
        }
        struct ChatFieldHost: View {
            @ObservedObject var s: AppSettings
            let onDone: () -> Void
            var body: some View { ChatNameField(name: $s.name, font: .system(size: 13), onDone: onDone).padding(12) }
        }
        func allViews(_ v: NSView) -> [NSView] { [v] + v.subviews.flatMap(allViews) }
        func editableField(in h: NSView) -> NSTextField? {
            allViews(h).compactMap { $0 as? NSTextField }.first(where: { $0.isEditable })
        }
        func focusEditor(_ tf: NSTextField, in w: NSWindow) -> NSTextView? {
            if let ed = tf.currentEditor() as? NSTextView, w.firstResponder === ed { return ed }
            guard w.makeFirstResponder(tf) else { return nil }
            return tf.currentEditor() as? NSTextView
        }
        func replaceWithRealEditor(_ tf: NSTextField, in w: NSWindow, _ text: String) -> Bool {
            guard let ed = focusEditor(tf, in: w) else { return false }
            ed.selectAll(nil)
            if text.isEmpty {
                ed.deleteBackward(nil)
            } else {
                ed.insertText(text, replacementRange: ed.selectedRange())
            }
            return true
        }
        func meanLuma(_ v: NSView) -> CGFloat {
            v.layoutSubtreeIfNeeded()
            _ = spin(until: { false }, secs: 0.12)
            guard let rep = v.bitmapImageRepForCachingDisplay(in: v.bounds) else { return -1 }
            v.cacheDisplay(in: v.bounds, to: rep)
            var sum: CGFloat = 0, n = 0
            for y in stride(from: 0, to: rep.pixelsHigh, by: 2) {
                for x in stride(from: 0, to: rep.pixelsWide, by: 2) {
                    if let c = rep.colorAt(x: x, y: y)?.usingColorSpace(.sRGB) {
                        sum += 0.2126 * c.redComponent + 0.7152 * c.greenComponent + 0.0722 * c.blueComponent
                        n += 1
                    }
                }
            }
            return n > 0 ? sum / CGFloat(n) : -1
        }

        // 0) AssistantNameDraft direct check: same-tick external rename after local edit never clobbered on commit
        var draftShared = "Jarvis"
        let directDraft = AssistantNameDraft(draftShared)
        directDraft.text = "Local"
        directDraft.handleTextChange("Local") { draftShared = $0 }
        let localApplied = draftShared == "Local"
        draftShared = "Friday"  // external rename lands before onChange(of: name) runs
        directDraft.commit(currentName: draftShared) { draftShared = $0 }
        let sameTickExternalWon = draftShared == "Friday" && directDraft.text == "Friday"
        check("assistant name draft: same-tick external rename after local edit is never clobbered on commit",
              localApplied && sameTickExternalWon)

        NSApp.finishLaunching()
        // 1) Two-window cross-field sync sharing AppSettings: focused dirty Settings field syncs from Chat rename without clobbering on blur/close
        s.name = "Jarvis"
        var chatDone = 0
        let hSet = NSHostingView(rootView: AssistantFieldHost(s: s))
        let wSet = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 260, height: 64), styleMask: [.titled], backing: .buffered, defer: false)
        wSet.isReleasedWhenClosed = false; wSet.colorSpace = .sRGB; wSet.contentView = hSet; wSet.orderBack(nil)
        let hChat = NSHostingView(rootView: ChatFieldHost(s: s, onDone: { chatDone += 1 }))
        let wChat = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 220, height: 64), styleMask: [.titled], backing: .buffered, defer: false)
        wChat.isReleasedWhenClosed = false; wChat.contentView = hChat; wChat.orderBack(nil)
        defer { wSet.orderOut(nil); wSet.contentView = nil; wChat.orderOut(nil); wChat.contentView = nil }

        var setDirtyOK = false, chatRenamedOK = false, setSyncedOK = false, setCloseNoClobber = false
        var chatDirtyOK = false, setRenamedBackOK = false, chatSyncedOK = false, chatSubmitOK = false
        var chatMultiWordOK = false, chatBlankSubmitOK = false
        if spin(until: { hSet.layoutSubtreeIfNeeded(); return editableField(in: hSet)?.stringValue == "Jarvis" }, secs: 2),
           spin(until: { hChat.layoutSubtreeIfNeeded(); return editableField(in: hChat)?.stringValue == "Jarvis" }, secs: 2),
           let tfSet = editableField(in: hSet), let tfChat = editableField(in: hChat) {
            // Focus Settings field and type a dirty draft with trailing space
            let typedLocal = replaceWithRealEditor(tfSet, in: wSet, "Local ")
            setDirtyOK = typedLocal && tfSet.currentEditor() != nil
                && spin(until: { s.name == "Local" }, secs: 2)
                && (tfSet.currentEditor()?.string ?? tfSet.stringValue) == "Local "
            // While Settings stays mounted and focused in its own window, type in Chat field
            let typedChat = replaceWithRealEditor(tfChat, in: wChat, "Friday")
            chatRenamedOK = typedChat && tfChat.currentEditor() != nil
                && spin(until: { s.name == "Friday" && ud.string(forKey: "name") == "Friday" }, secs: 2)
            setSyncedOK = spin(until: {
                hSet.layoutSubtreeIfNeeded()
                return (tfSet.currentEditor()?.string ?? tfSet.stringValue) == "Friday"
            }, secs: 2)
            // Blur and unmount Settings immediately after Chat's rename; drain runloop so onDisappear runs
            wSet.makeFirstResponder(nil)
            wSet.contentView = nil
            _ = spin(until: { false }, secs: 0.1)
            setCloseNoClobber = s.name == "Friday" && ud.string(forKey: "name") == "Friday"

            // Reverse direction: focus Chat with a dirty draft, rename from a fresh Settings window, and verify Chat syncs & submits cleanly
            let hSet2 = NSHostingView(rootView: AssistantFieldHost(s: s))
            let wSet2 = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 260, height: 64), styleMask: [.titled], backing: .buffered, defer: false)
            wSet2.isReleasedWhenClosed = false; wSet2.contentView = hSet2; wSet2.orderBack(nil)
            defer { wSet2.orderOut(nil); wSet2.contentView = nil }
            let typedChatDirty = replaceWithRealEditor(tfChat, in: wChat, "Draft ")
            chatDirtyOK = typedChatDirty && tfChat.currentEditor() != nil
                && spin(until: { s.name == "Draft" }, secs: 2)
                && (tfChat.currentEditor()?.string ?? tfChat.stringValue) == "Draft "
            if spin(until: { hSet2.layoutSubtreeIfNeeded(); return editableField(in: hSet2) != nil }, secs: 2),
               let tfSet2 = editableField(in: hSet2) {
                let typedSetBack = replaceWithRealEditor(tfSet2, in: wSet2, "Nova")
                setRenamedBackOK = typedSetBack && spin(until: { s.name == "Nova" && ud.string(forKey: "name") == "Nova" }, secs: 2)
                chatSyncedOK = spin(until: {
                    hChat.layoutSubtreeIfNeeded()
                    return (tfChat.currentEditor()?.string ?? tfChat.stringValue) == "Nova"
                }, secs: 2)
                if let edChat = focusEditor(tfChat, in: wChat) {
                    let beforeDone = chatDone
                    edChat.insertNewline(nil)
                    chatSubmitOK = spin(until: { chatDone > beforeDone }, secs: 2) && s.name == "Nova" && ud.string(forKey: "name") == "Nova"
                }
            }
            // ChatNameField multi-word trimming and whitespace-only submission fallback
            chatMultiWordOK = replaceWithRealEditor(tfChat, in: wChat, "  My Bot  ")
                && spin(until: { s.name == "My Bot" && ud.string(forKey: "name") == "My Bot" }, secs: 2)
            let chatWsTyped = replaceWithRealEditor(tfChat, in: wChat, "   ")
                && spin(until: { (tfChat.currentEditor()?.string ?? tfChat.stringValue) == "   " }, secs: 2)
            if chatWsTyped, let edChat = focusEditor(tfChat, in: wChat) {
                let beforeDone = chatDone
                edChat.insertNewline(nil)
                chatBlankSubmitOK = spin(until: {
                    hChat.layoutSubtreeIfNeeded()
                    return chatDone > beforeDone && s.name == "Greenlight" && ud.string(forKey: "name") == "Greenlight"
                        && (tfChat.currentEditor()?.string ?? tfChat.stringValue) == "Greenlight"
                }, secs: 2)
            }
        }
        check("assistant name UI: two mounted fields sharing AppSettings sync focused dirty edits across windows without clobbering on blur/close",
              setDirtyOK && chatRenamedOK && setSyncedOK && setCloseNoClobber && chatDirtyOK && setRenamedBackOK && chatSyncedOK && chatSubmitOK)
        check("assistant name UI: ChatNameField trims multi-word input and falls back to Greenlight on whitespace submit",
              chatMultiWordOK && chatBlankSubmitOK)

        // 2) AssistantNameField: spaces preserved while typing, blank falls back via Return (isolated) and via blur (isolated), and live light/dark re-inking
        s.name = "Jarvis"
        ud.set("light", forKey: "appearance")
        let h2 = NSHostingView(rootView: AssistantFieldHost(s: s))
        let w2 = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 260, height: 64), styleMask: [.titled], backing: .buffered, defer: false)
        w2.isReleasedWhenClosed = false; w2.colorSpace = .sRGB; w2.contentView = h2; w2.orderBack(nil)
        defer { w2.orderOut(nil); w2.contentView = nil }
        var spacePreserved = false, multiWordSaved = false, blankWhileTyping = false, snapOnReturnOnly = false, snapOnBlurOnly = false
        if spin(until: { h2.layoutSubtreeIfNeeded(); return editableField(in: h2)?.stringValue == "Jarvis" }, secs: 2),
           let tf2 = editableField(in: h2) {
            spacePreserved = replaceWithRealEditor(tf2, in: w2, "My ")
                && spin(until: { s.name == "My" }, secs: 2)
                && (tf2.currentEditor()?.string ?? tf2.stringValue) == "My "
            multiWordSaved = replaceWithRealEditor(tf2, in: w2, "My Bot")
                && spin(until: { s.name == "My Bot" && ud.string(forKey: "name") == "My Bot" }, secs: 2)
            blankWhileTyping = replaceWithRealEditor(tf2, in: w2, "")
                && spin(until: { s.name == "Greenlight" && ud.string(forKey: "name") == "Greenlight" }, secs: 2)
                && (tf2.currentEditor()?.string ?? tf2.stringValue) == ""
            // Isolate Return (.onSubmit) without resigning first responder
            if let ed2 = focusEditor(tf2, in: w2) {
                ed2.insertNewline(nil)
                snapOnReturnOnly = spin(until: {
                    h2.layoutSubtreeIfNeeded()
                    return (tf2.currentEditor()?.string ?? tf2.stringValue) == "Greenlight"
                }, secs: 2) && s.name == "Greenlight"
            }
            // Isolate blur/disappear without pressing Return
            if replaceWithRealEditor(tf2, in: w2, "   ") {
                let wsEntered = spin(until: { (tf2.currentEditor()?.string ?? tf2.stringValue) == "   " }, secs: 2)
                w2.makeFirstResponder(nil)
                snapOnBlurOnly = wsEntered
                    && spin(until: { h2.layoutSubtreeIfNeeded(); return tf2.stringValue == "Greenlight" }, secs: 2)
                    && s.name == "Greenlight" && ud.string(forKey: "name") == "Greenlight"
            }
        }
        check("assistant name UI: AssistantNameField preserves spaces while typing and snaps blank back to Greenlight on Return and blur independently",
              spacePreserved && multiWordSaved && blankWhileTyping && snapOnReturnOnly && snapOnBlurOnly)

        let lightLuma = meanLuma(h2)
        ud.set("dark", forKey: "appearance")
        s.look += 1
        let darkLuma = meanLuma(h2)
        check("assistant name UI: AssistantNameField re-inks DSField on live light/dark appearance flip (light=\(String(format: "%.2f", lightLuma)) dark=\(String(format: "%.2f", darkLuma)))",
              lightLuma >= 0 && darkLuma >= 0 && (lightLuma - darkLuma) > 0.15)
    }
    do {
        // lifecycleFlagOn parity with scripts/gl_core/lifecycle.py:flag_on
        let onVals = ["", " ", "true", "TRUE", "yes", "YES", "1", "on", "custom"]
        let offVals: [String?] = [nil, "false", "FALSE", " false ", "no", "NO", "off", "OFF", "0", " 0\n"]
        let flagParity = onVals.allSatisfy { lifecycleFlagOn($0) } && offVals.allSatisfy { !lifecycleFlagOn($0) }

        // optBinding, optChoice & humanApprovalBinding on RulesStore with explicit =false/=no/=off/=0 opt-outs and padded choices
        let optRS = RulesStore()
        optRS.repo = "demo"
        optRS.got([
            "stages": [["key": "merge", "req": "merge", "done": ""]],
            "builtins": ["merge": "Merge"],
            "options": [
                "automerge": "false",
                "solo": "no",
                "merge_any_base": "off",
                "auto_rebase": "0",
                "no_human_approval": "false",
                "merge_method": " SQUASH ",
            ],
            "rules": "", "intro": "", "source": "yours",
        ])
        let autoBind = SettingsView.optBinding("automerge", in: optRS)
        let soloBind = SettingsView.optBinding("solo", in: optRS)
        let anyBaseBind = SettingsView.optBinding("merge_any_base", in: optRS)
        let rebaseBind = SettingsView.optBinding("auto_rebase", in: optRS)
        let methodBind = SettingsView.optChoice("merge_method", in: optRS)
        let haBind = SettingsView.humanApprovalBinding(in: optRS)

        let allStartOff = !autoBind.wrappedValue && !soloBind.wrappedValue
            && !anyBaseBind.wrappedValue && !rebaseBind.wrappedValue
            && methodBind.wrappedValue == "squash" && haBind.wrappedValue == ""

        // optChoice trims whitespace/case, keeps no-ops clean, restores loaded spelling on round-trip, and clears on ""
        methodBind.wrappedValue = "squash"
        let choiceNoopClean = optRS.options["merge_method"] == " SQUASH " && !optRS.lifecycleEdited
        methodBind.wrappedValue = "rebase"
        let choiceChanged = methodBind.wrappedValue == "rebase" && optRS.options["merge_method"] == "rebase" && optRS.lifecycleEdited
        methodBind.wrappedValue = "squash"
        let choiceRestored = methodBind.wrappedValue == "squash" && optRS.options["merge_method"] == " SQUASH " && !optRS.lifecycleEdited
        methodBind.wrappedValue = ""
        let choiceCleared = methodBind.wrappedValue == "" && optRS.options["merge_method"] == nil
        methodBind.wrappedValue = "squash"
        let choiceRestoredAfterClear = optRS.options["merge_method"] == " SQUASH " && !optRS.lifecycleEdited

        // Re-setting false on automerge=false keeps the opt-out (never deletes it to fall back to global auto_merge=true)
        autoBind.wrappedValue = false
        let keptOffOnNoop = optRS.options["automerge"] == "false" && !optRS.lifecycleEdited

        // Toggling automerge ON then back OFF restores the original explicit automerge=false opt-out
        autoBind.wrappedValue = true
        let turnedOn = autoBind.wrappedValue && optRS.options["automerge"] == ""
        autoBind.wrappedValue = false
        let restoredOptOut = !autoBind.wrappedValue && optRS.options["automerge"] == "false" && !optRS.lifecycleEdited

        // Custom truthy value survives an OFF -> ON round-trip without dirtying lifecycleEdited
        let customRS = RulesStore()
        customRS.repo = "custom"
        customRS.got(["stages": [["key": "merge", "req": "merge", "done": ""]], "builtins": ["merge": "Merge"], "options": ["solo": "custom"], "rules": "", "intro": "", "source": "yours"])
        let customSolo = SettingsView.optBinding("solo", in: customRS)
        customSolo.wrappedValue = false
        let customOff = !customSolo.wrappedValue && customRS.options["solo"] == nil && customRS.lifecycleEdited
        customSolo.wrappedValue = true
        let customRestored = customSolo.wrappedValue && customRS.options["solo"] == "custom" && !customRS.lifecycleEdited

        // Fresh unset option toggles ON to "" and OFF back to nil
        let freshRS = RulesStore()
        freshRS.repo = "fresh"
        freshRS.got(["stages": [["key": "merge", "req": "merge", "done": ""]], "builtins": ["merge": "Merge"], "options": [:], "rules": "", "intro": "", "source": "default"])
        let freshAuto = SettingsView.optBinding("automerge", in: freshRS)
        freshAuto.wrappedValue = true
        let freshOn = freshAuto.wrappedValue && freshRS.options["automerge"] == ""
        freshAuto.wrappedValue = false
        let freshOff = !freshAuto.wrappedValue && freshRS.options["automerge"] == nil && !freshRS.lifecycleEdited

        // humanApprovalBinding respects no_human_approval flag_on semantics, round-trips loaded keys, and explicit human_approval precedence
        let haNoopKept = {
            haBind.wrappedValue = ""
            return optRS.options["no_human_approval"] == "false" && !optRS.lifecycleEdited
        }()
        haBind.wrappedValue = "true"
        let haPickedRequired = optRS.options["human_approval"] == "true" && optRS.options["no_human_approval"] == nil && optRS.lifecycleEdited
        haBind.wrappedValue = ""
        let haRoundTripRestored = optRS.options["human_approval"] == nil && optRS.options["no_human_approval"] == "false" && !optRS.lifecycleEdited
        optRS.options["no_human_approval"] = ""
        let legacyBareOff = haBind.wrappedValue == "false"
        optRS.options["no_human_approval"] = "yes"
        let legacyYesOff = haBind.wrappedValue == "false"
        optRS.options["no_human_approval"] = "no"
        let legacyNoDefault = haBind.wrappedValue == ""
        optRS.options["no_human_approval"] = "off"
        let legacyOffDefault = haBind.wrappedValue == ""
        optRS.options["no_human_approval"] = "0"
        let legacyZeroDefault = haBind.wrappedValue == ""
        optRS.options["no_human_approval"] = ""
        optRS.options["human_approval"] = " TRUE "
        let explicitWins = haBind.wrappedValue == "true"
        haBind.wrappedValue = "false"
        let setExplicitFalse = optRS.options["human_approval"] == "false" && optRS.options["no_human_approval"] == nil

        check("lifecycle options: flag_on parity, optBinding/optChoice round-trips, and humanApprovalBinding respect falsy values",
              flagParity && allStartOff && choiceNoopClean && choiceChanged && choiceRestored
              && choiceCleared && choiceRestoredAfterClear && keptOffOnNoop && turnedOn && restoredOptOut
              && customOff && customRestored && freshOn && freshOff && haNoopKept && haPickedRequired
              && haRoundTripRestored && legacyBareOff && legacyYesOff && legacyNoDefault
              && legacyOffDefault && legacyZeroDefault && explicitWins && setExplicitFalse)
    }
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
          && Diag.classify("mux_client_request_session: write packet: Broken pipe") == "ssh_mux"
          && Diag.classify("Control socket connect(/tmp/s): Connection refused") == "ssh_mux"
          && Diag.classify("Connection refused") == "network"
          && Diag.classify("Write failed: Broken pipe") == "network"
          && Diag.classify("command not found") == "not_found"
          && Diag.classify("HTTP 429 rate limit") == "rate_limit"
          && Diag.classify("Traceback (most recent)") == "traceback"
          && Diag.classify("Traceback (most recent call last):\nPermissionError: [Errno 13] Permission denied: '/Users'") == "traceback"
          && Diag.classify("Traceback (most recent call last):\n  File \"scripts/chat_core/fast_entry.py\", line 230\nOSError: [Errno 28] No space left on device: '/tmp/turns/1.in'") == "disk_full"
          && Diag.classify("Traceback (most recent call last):\nOSError: [Errno 122] Disk quota exceeded") == "disk_full"
          && Diag.classify("Traceback (most recent call last):\nOSError: [Errno 69] Disc quota exceeded") == "disk_full"
          && Diag.classify("ENOSPC") == "disk_full"
          && Diag.classify("") == "none" && Diag.classify("weird") == "other"
          && Diag.verb("python3 /x/scripts/dash.py task repos") == "dash.task"
          && Diag.verb("echo hi") == "shell" && Diag.cpu() >= 0 && Diag.rss() > 0)
    if case .bug(let op, let id, let upto, let never, let auto, let form, let ids, let shown)? = DashboardCommand.decode(["cmd": "bug", "op": "file", "id": "gle-a", "upto": 12.5]) {
        check("bridge: a bug report carries its error and what was shown, and is automatic only when it says so",
              op == "file" && id == "gle-a" && upto == 12.5 && !never && !auto && !form && ids.isEmpty && shown.isEmpty)
    } else { check("bridge: a bug report decodes", false) }
    if case .bug(let op, let id, _, _, _, _, let ids, let shown)? = DashboardCommand.decode(["cmd": "bug", "op": "reopen", "id": "gle-a", "shown": "exact"]) {
        check("bridge: reopen carries id and shown text", op == "reopen" && id == "gle-a" && ids.isEmpty && shown == "exact")
    } else { check("bridge: reopen decodes", false) }
    let named = "issue:cbarraford/greenlight#1159@" + String(repeating: "a", count: 40)
    if case .bug(let op, _, _, _, _, _, let ids, _)? = DashboardCommand.decode(["cmd": "bug", "op": "ack_fixes", "ids": ["gle-a", "issue:x/y#1", named, String(repeating: "x", count: 129)]]) {
        check("bridge: ack_fixes carries ids, each with its fix's commit", op == "ack_fixes" && ids == ["gle-a", "issue:x/y#1", named])
    } else { check("bridge: ack_fixes decodes", false) }
    check("bridge: a bug report with no error, or an unknown op, is dropped",
          DashboardCommand.decode(["cmd": "bug", "op": "file"]) == nil && DashboardCommand.decode(["cmd": "bug", "op": "reopen"]) == nil
          && DashboardCommand.decode(["cmd": "bug", "op": "rm"]) == nil)
    check("bug reports: only the setting makes a report automatic",
          bugAllowed("status", auto: false, mode: "ask") && !bugAllowed("status", auto: false, mode: "manual") && bugAllowed("file", auto: false, mode: "manual")
          && bugAllowed("file", auto: true, mode: "auto") && !bugAllowed("file", auto: true, mode: "ask")
          && bugAllowed("notices", auto: false, mode: "manual") && bugAllowed("ack_fixes", auto: false, mode: "manual")
          && bugAllowed("reopen", auto: false, mode: "ask") && !bugAllowed("reopen", auto: true, mode: "auto"))
    let bugSettings = AppSettings()
    bugSettings.bugReports = "ask"; ud.removeObject(forKey: "bugAutoSince")
    bugSettings.bugReports = "auto"
    let autoSince = ud.double(forKey: "bugAutoSince")
    ud.set(1.0, forKey: "bugAutoSince"); bugSettings.bugReports = "auto"
    check("bug reports: turning automatic filing on notes when, and choosing it again doesn't move it",
          abs(Date().timeIntervalSince1970 - autoSince) < 60 && ud.double(forKey: "bugAutoSince") == 1)
    ["bugReports", "bugAutoSince"].forEach { ud.removeObject(forKey: $0) }
    func parkOf(_ b: [String: Any]) -> [String] {
        guard case .park(let name, let on, let h, _)? = DashboardCommand.decode(b) else { return [] }
        return [name, on ? "on" : "off", h ?? "nil"]
    }
    if case .floor(let at)? = DashboardCommand.decode(["cmd": "floor", "at": "runway"]), at == "runway",
       DashboardCommand.decode(["cmd": "floor", "at": "pipe"]) == nil {
        check("Runway: the page reports only its own two floors", true)
    } else { check("Runway: the page reports only its own two floors", false) }
    if case .answer(_, _, _, _, _, let h)? = DashboardCommand.decode(["cmd": "answer", "name": "ws", "text": "yes", "host": "local"]),
       case .ask(_, _, _, _, _, let k)? = DashboardCommand.decode(["cmd": "ask", "name": "ws"]) {
        check("bridge: an answer carries the copy's host, and a question asked of a one-host snapshot none", h == "local" && k == nil)
    } else { check("bridge: an answer and a question decode", false) }
    check("bridge: a park carries the copy's host, and none from a one-host snapshot",
          parkOf(["cmd": "park", "name": "ws", "on": true, "host": "local"]) == ["ws", "on", "local"]
          && parkOf(["cmd": "park", "name": "ws", "on": false]) == ["ws", "off", "nil"] && parkOf(["cmd": "park", "name": "ws"]) == [])
    if case .merge(let path, let mHost, let exp)? = DashboardCommand.decode([
        "cmd": "merge", "path": "/w/land-ws", "host": "local",
        "expected": ["project": "acme/widgets", "forge": "gitlab", "iid": 42, "ref": "!42", "sha": "aaa111", "target": "main", "how": "Squash"],
    ]), let exp {
        let roundTrip = (try? JSONSerialization.jsonObject(with: Data(exp.jsonString().utf8))) as? [String: Any]
        check("bridge: merge carries host and expected MR identity and serializes cleanly for dash.py stdin",
              path == "/w/land-ws" && mHost == "local" && exp.project == "acme/widgets" && exp.forge == "gitlab"
              && exp.iid == 42 && exp.ref == "!42" && exp.sha == "aaa111" && exp.target == "main" && exp.how == "Squash"
              && roundTrip?["sha"] as? String == "aaa111" && (roundTrip?["iid"] as? Int) == 42)
    } else { check("bridge: merge carries host and expected MR identity", false) }
    if case .merge(let p2, let h2, let e2)? = DashboardCommand.decode(["cmd": "merge", "path": "/w/plain"]) {
        check("bridge: merge without host or expected stays compatible, and malformed expected is dropped",
              p2 == "/w/plain" && h2 == nil && e2 == nil
              && DashboardCommand.decode(["cmd": "merge", "path": "/w/x", "expected": "bad"]) == nil
              && DashboardCommand.decode(["cmd": "merge", "path": "/w/x", "expected": ["iid": true]]) == nil
              && DashboardCommand.decode(["cmd": "merge", "path": "/w/x", "expected": ["iid": 0]]) == nil
              && DashboardCommand.decode(["cmd": "merge", "path": "/w/x", "expected": ["forge": "BAD FORGE"]]) == nil
              && DashboardCommand.decode(["cmd": "merge", "path": "/w/x", "expected": ["sha": "abc\ndef"]]) == nil)
    } else { check("bridge: merge without host or expected decodes", false) }
    do {  // two windows: this one's send is taken back in the other, and goes again from there
        let saved = defaultExecutor, app = App(), here = WKWebView(), there = WKWebView()
        let mock = MockExecutor { _, _, _ in RPCResult(stdout: #"{"ok": true, "name": "ws-two"}"#, exitCode: 0) }
        defaultExecutor = mock
        defer { defaultExecutor = saved }
        let say = { (op: String, w: WKWebView, undo: Bool) in app.dashMessage(["cmd": "fullsend", "op": op, "name": "ws-two", "host": "local", "undo": undo], from: w) }
        say("on", here, false); say("off", there, false); say("on", there, false); say("off", here, true)
        let old = mock.calls.count; say("off", there, true)
        check("runway: an old Undo leaves another window's newer send alone, and that one's own Undo works (\(old), \(mock.calls.count))", old == 3 && mock.calls.count == 4)
        // Undone and sent again before the Undo's answer: the new send waits behind it, and its own Undo still works
        var ran = [String](), waiting = [(RPCResult) -> Void]()
        final class Held: RemoteExecutor {  // answers when the test says so, as a slow host would
            let onRun: (String, @escaping (RPCResult) -> Void) -> Void
            init(_ onRun: @escaping (String, @escaping (RPCResult) -> Void) -> Void) { self.onRun = onRun }
            func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process { onRun(remote, onFinish); return Process() }
            func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool, onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                        onFinish: @escaping (RPCResult) -> Void) -> Process { onFinish(RPCResult(stdout: "", exitCode: 0)); return Process() }
        }
        defaultExecutor = Held { cmd, done in ran.append(cmd.contains("fullsend on") ? "on" : "off"); waiting.append(done) }
        let finish = { if !waiting.isEmpty { waiting.removeFirst()(RPCResult(stdout: #"{"ok": true, "name": "ws-two"}"#, exitCode: 0)) } }
        say("on", here, false); finish(); say("off", here, true); say("on", here, false); say("off", here, true)
        finish(); finish(); finish()
        check("runway: an Undo still on its way doesn't count against the send after it (\(ran))", ran == ["on", "off", "on", "off"])
        // Send -> Undo -> resend before first reply: first fails, queued undo is refused, second succeeds; origin gets seq on each reply, peer gets peer:true without seq
        let savedJS = callJSObserver
        defer { callJSObserver = savedJS }
        var originReplies = [[String: Any]](), peerReplies = [[String: Any]]()
        let firstObj: (String) -> [String: Any]? = { ((try? JSONSerialization.jsonObject(with: Data($0.utf8))) as? [Any])?.first as? [String: Any] }
        let origin = app.fluid
        let peerWin = NSWindow(); peerWin.contentView = there
        app.viewWindows["agents"] = peerWin
        app.readyDash.insert(ObjectIdentifier(origin)); app.readyDash.insert(ObjectIdentifier(there))
        callJSObserver = { w, fn, json in
            guard fn.contains("mc.fullsend"), let obj = firstObj(json) else { return }
            if w === origin { originReplies.append(obj) } else if w === there { peerReplies.append(obj) }
        }
        ran = []; waiting = []
        let popRun: (RPCResult) -> Void = { res in if !waiting.isEmpty { waiting.removeFirst()(res) } }
        app.dashMessage(["cmd": "fullsend", "op": "on", "name": "ws-seq", "host": "local", "path": "/w/ws-seq", "seq": 1], from: origin)
        app.dashMessage(["cmd": "fullsend", "op": "off", "name": "ws-seq", "host": "local", "path": "/w/ws-seq", "undo": true, "seq": 2], from: origin)
        app.dashMessage(["cmd": "fullsend", "op": "on", "name": "ws-seq", "host": "local", "path": "/w/ws-seq", "seq": 3], from: origin)
        popRun(RPCResult(stdout: #"{"ok": false, "op": "on", "name": "ws-seq", "error": "network timed out"}"#, exitCode: 1))
        popRun(RPCResult(stdout: #"{"ok": true, "op": "on", "name": "ws-seq", "full_send": true}"#, exitCode: 0))
        app.dashMessage(["cmd": "fullsend", "op": "off", "name": "ws-seq", "host": "local", "path": "/w/ws-seq", "undo": true, "seq": 4], from: origin)
        popRun(RPCResult(stdout: #"{"ok": true, "op": "off", "name": "ws-seq", "full_send": false}"#, exitCode: 0))
        let oSeqs = originReplies.compactMap { $0["seq"] as? Int }
        let pHasSeq = peerReplies.contains { $0["seq"] != nil }
        let pAllPeer = !peerReplies.isEmpty && peerReplies.allSatisfy { ($0["peer"] as? Bool) == true }
        check("runway: fullsend replies echo seq to origin across error/notGone/success and broadcast peer:true without seq (\(oSeqs), ran=\(ran), peers=\(peerReplies.count))",
              oSeqs == [1, 2, 3, 4] && ran == ["on", "on", "off"] && !pHasSeq && pAllPeer && peerReplies.count == 2)
    }
    do {  // the confirmed merge as the pages post it, through to dash.py's stdin: without it the host checks nothing
        let saved = defaultExecutor, savedJS = callJSObserver, app = App(), web = WKWebView()
        let mock = MockExecutor { _, _, _ in RPCResult(stdout: #"{"op": "merge", "path": "/w/a b", "ok": true}"#, exitCode: 0) }
        var replies = [String]()
        defaultExecutor = mock
        callJSObserver = { w, fn, json in if w === web, fn.contains("mc.merged") { replies.append(json) } }
        defer { defaultExecutor = saved; callJSObserver = savedJS }
        let expected: [String: Any] = ["ref": "!42", "sha": "aaa111", "target": String(repeating: "t", count: 255)]
        let refusedObs = callJSObserver; var refused = [String]()
        callJSObserver = { w, fn, json in if fn.contains("fullsend") { refused.append(json) } }
        app.fullSendTo("on", "ws-refused", named: "local", undo: false, page: ObjectIdentifier(web), fallback: "srv")?.over = true
        app.dashMessage(["cmd": "fullsend", "op": "off", "name": "ws-refused", "host": "local", "undo": true], from: web)
        callJSObserver = refusedObs
        check("runway: an Undo with nothing to undo says so for the host it named (\(refused))", refused.count == 1 && refused[0].contains("\"host\":\"local\"") && refused[0].contains("nothing to undo"))
        app.dashMessage(["cmd": "merge", "path": "/w/a b", "host": "local", "expected": expected], from: web)
        let sent = mock.calls.first.flatMap { try? JSONSerialization.jsonObject(with: Data($0.stdin.utf8)) } as? [String: Any]
        check("bridge: a confirmed merge runs on its own host with the MR it was confirmed for on stdin, and answers the page",
              mock.calls.count == 1 && mock.calls[0].host == "local" && mock.calls[0].remote.hasSuffix("/dash.py tree merge '/w/a b'")
              && sent.map { NSDictionary(dictionary: $0).isEqual(to: expected) } == true && replies.count == 1 && replies[0].contains("\"ok\"") && replies[0].contains("\"host\":\"local\""))
        mock.reset(); replies = []
        app.dashMessage(["cmd": "merge", "path": "/w/a b", "host": "a-host-no-longer-shown", "expected": expected], from: web)
        check("bridge: a merge confirmed on a host the app no longer shows is refused, never run on another",
              mock.calls.isEmpty && replies.count == 1 && replies[0].contains("merge target host changed") && replies[0].contains("a-host-no-longer-shown"))
        // undraft, signoff, answer and run also carry host in requests and echo host in replies (#1126, #1128)
        mock.reset()
        var ranReplies = [String](), ansReplies = [String]()
        callJSObserver = { w, fn, json in
            guard w === web else { return }
            if fn.contains("mc.merged") { replies.append(json) }
            else if fn.contains("mc.ran") { ranReplies.append(json) }
            else if fn.contains("mc.answered") { ansReplies.append(json) }
        }
        let firstArg: (String) -> [String: Any]? = { (try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [[String: Any]])?.first }
        replies = []
        app.dashMessage(["cmd": "undraft", "path": "/w/a b", "host": "local"], from: web)
        app.dashMessage(["cmd": "signoff", "path": "/w/a b", "host": "local"], from: web)
        app.dashMessage(["cmd": "run", "name": "twin", "path": "/w/a b", "prompt": "Fix CI", "kind": "ci", "host": "local"], from: web)
        app.dashMessage(["cmd": "run", "name": "twin", "path": "/w/o'brien/fix-ci", "prompt": "Fix CI", "kind": "ci", "host": "local"], from: web)
        app.dashMessage(["cmd": "answer", "name": "twin", "text": "yes", "host": "local"], from: web)
        check("bridge: undraft, signoff, run and answer route to the named host, pass --path on run, and echo host/path in replies",
              mock.calls.count == 5 && mock.calls.allSatisfy { $0.host == "local" }
              && mock.calls[2].remote.contains("--path '/w/a b'")
              && mock.calls[3].remote.contains("--path '/w/o'\\''brien/fix-ci'")
              && replies.count == 2 && replies.allSatisfy { firstArg($0)?["host"] as? String == "local" }
              && ranReplies.count == 2
              && firstArg(ranReplies[0])?["host"] as? String == "local" && firstArg(ranReplies[0])?["path"] as? String == "/w/a b"
              && firstArg(ranReplies[1])?["host"] as? String == "local" && firstArg(ranReplies[1])?["path"] as? String == "/w/o'brien/fix-ci"
              && ansReplies.count == 1 && firstArg(ansReplies[0])?["host"] as? String == "local")
        mock.reset(); replies = []; ranReplies = []; ansReplies = []
        app.dashMessage(["cmd": "run", "name": "twin", "path": "/w/bad\0path", "prompt": "Fix CI", "host": "local"], from: web)
        check("bridge: run refuses a NUL-bearing path instead of falling back to name-only launch",
              mock.calls.isEmpty && ranReplies.count == 1
              && firstArg(ranReplies[0])?["error"] as? String == "invalid workspace path"
              && firstArg(ranReplies[0])?["path"] as? String == "/w/bad\0path")
        mock.reset(); replies = []; ranReplies = []; ansReplies = []
        app.dashMessage(["cmd": "undraft", "path": "/w/a b", "host": "gone-host"], from: web)
        app.dashMessage(["cmd": "run", "name": "twin", "path": "/w/a b", "prompt": "Fix CI", "host": "gone-host"], from: web)
        app.dashMessage(["cmd": "answer", "name": "twin", "text": "yes", "host": "gone-host"], from: web)
        check("bridge: undraft, run and answer on a removed host refuse without falling back to another host",
              mock.calls.isEmpty && replies.count == 1 && firstArg(replies[0])?["host"] as? String == "gone-host"
              && ranReplies.count == 1 && firstArg(ranReplies[0])?["host"] as? String == "gone-host" && firstArg(ranReplies[0])?["path"] as? String == "/w/a b"
              && ansReplies.count == 1 && firstArg(ansReplies[0])?["host"] as? String == "gone-host")
        check("bridge: a confirmation that names nothing still says so, and dash.py refuses it", MergeTarget.decode([:])?.jsonString() == "{}")
        // A button's prompt says it is one, so chat.py never takes it for an answer (decisions.py BUTTON)
        let sshSaved = sshOverride
        var toChief = [String]()
        sshOverride = { remote, _, stdin, onLine, onExit in
            if remote.contains("chat.py send") { toChief.append(stdin); onLine(#"{"e":"done","ok":true,"text":"ok"}"#) }
            onExit(0)
            return Process()
        }
        let heardBy = app.center(for: web).core
        app.dashMessage(["cmd": "askChief", "text": "Why is twin stuck?"], from: web)
        check("bridge: a dashboard button's prompt reaches Chief under the button note, and shows without it",
              toChief.count == 1 && toChief[0].hasSuffix(buttonNote + "Why is twin stuck?")
              && heardBy.msgs.last { $0.role == .you }?.text == "Why is twin stuck?")
        sshOverride = sshSaved
        mock.reset()
        let pane = NSWindow(); pane.isReleasedWhenClosed = false; pane.contentView = web; app.termWins[0] = pane  // the page of a terminal window
        app.termMessage(["cmd": "tree", "op": "merge", "path": "/w/a b", "text": #"{"sha":"aaa111"}"#], from: web)
        check("bridge: the sidebar's merge passes its MR on stdin too",
              mock.calls.first { $0.remote.contains("tree merge") }?.stdin == #"{"sha":"aaa111"}"#)

        // Dual-host twin & duplicate-name routing for steward, park, fullsend, transcript, logextras, logshare, suggest
        mock.reset()
        // Simulate merged snapshot where the second twin overwrites wsHostByName["twin"] = "other-box",
        // while the explicit target copy lives on "local" at "/mac/repoB/twin".
        app.indexSnapshotHosts([
            "pucks": [
                ["name": "twin", "path": "/mac/repoB/twin", "_runHost": "local"],
                ["name": "twin", "path": "/srv/repoB/twin", "_runHost": "other-box"],
            ]
        ], fallbackHost: "other-box")
        var bridgeReplies = [(String, [String: Any])]()
        let firstObj: (String) -> [String: Any]? = { ((try? JSONSerialization.jsonObject(with: Data($0.utf8))) as? [Any])?.first as? [String: Any] }
        callJSObserver = { w, fn, json in
            guard w === web, let arg = firstObj(json) else { return }
            bridgeReplies.append((fn, arg))
        }
        app.readyDash.insert(ObjectIdentifier(web))
        app.dashMessage(["cmd": "steward", "op": "confirm", "name": "twin", "host": "local", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "park", "name": "twin", "on": true, "host": "local", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "fullsend", "op": "on", "name": "twin", "host": "local", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "transcript", "name": "twin", "host": "local", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "logextras", "name": "twin", "req": 3, "host": "local", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "logshare", "name": "twin", "text": "hello", "req": 4, "host": "local", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "suggest", "name": "twin", "host": "local", "path": "/mac/repoB/twin"], from: web)
        check("bridge: steward, park, fullsend, transcript, logextras, logshare, and suggest route to explicit host with --path despite clobbered wsHostByName",
              mock.calls.count == 7
              && mock.calls.allSatisfy { $0.host == "local" && $0.remote.contains("--path '/mac/repoB/twin'") }
              && mock.calls[0].remote.contains("dash.py steward confirm 'twin'")
              && mock.calls[1].remote.contains("dash.py park 'twin' on")
              && mock.calls[2].remote.contains("dash.py fullsend on 'twin'")
              && mock.calls[3].remote.contains("dash.py transcript 'twin'")
              && mock.calls[4].remote.contains("dash.py logextras 'twin'")
              && mock.calls[5].remote.contains("dash.py logshare 'twin'")
              && mock.calls[6].remote.contains("dash.py suggest 'twin'")
              && bridgeReplies.allSatisfy { $0.1["host"] as? String == "local" && $0.1["path"] as? String == "/mac/repoB/twin" })
        mock.reset(); bridgeReplies = []
        var rawSuggestArgs = [[Any]]()
        callJSObserver = { w, fn, json in
            guard w === web else { return }
            if let arg = firstObj(json) { bridgeReplies.append((fn, arg)) }
            if fn.contains("mc.suggest"), let arr = (try? JSONSerialization.jsonObject(with: Data(json.utf8))) as? [Any] {
                rawSuggestArgs.append(arr)
            }
        }
        app.dashMessage(["cmd": "steward", "op": "confirm", "name": "twin", "host": "gone-host", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "park", "name": "twin", "on": true, "host": "gone-host", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "fullsend", "op": "on", "name": "twin", "host": "gone-host", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "transcript", "name": "twin", "host": "gone-host", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "suggest", "name": "twin", "retry": "t-fixci-1", "host": "gone-host", "path": "/mac/repoB/twin"], from: web)
        app.dashMessage(["cmd": "steward", "op": "confirm", "name": "twin", "host": "local", "path": "/mac/bad\0path"], from: web)
        app.dashMessage(["cmd": "steward", "op": "confirm", "name": "twin", "host": "local", "path": "/" + String(repeating: "a", count: 5000)], from: web)
        check("bridge: steward, park, fullsend, transcript, and suggest refuse removed host, NUL path, or over-long path without falling back, and suggest error echoes retry ticket",
              mock.calls.isEmpty && bridgeReplies.count == 7
              && bridgeReplies.allSatisfy { ($0.1["error"] as? String)?.isEmpty == false }
              && rawSuggestArgs.count == 1 && rawSuggestArgs[0].count >= 2 && rawSuggestArgs[0][1] as? String == "t-fixci-1")

        // Background page & suggest queues keep dual-host twins independent by (host, path) and skip removed hosts without falling back
        var twinWork = DashboardWork()
        twinWork.replaceRows([
            ["name": "twin", "path": "/srv/twin", "_runHost": "box", "sig": "s1", "suggest_key": "k1", "built": false, "suggestion": NSNull()],
            ["name": "twin", "path": "/mac/twin", "_runHost": "local", "sig": "s1", "suggest_key": "k2", "built": false, "suggestion": NSNull()],
            ["name": "twin", "path": "/gone/twin", "_runHost": "removed-box", "sig": "s1", "suggest_key": "k3", "built": false, "suggestion": NSNull()],
        ])
        let allowedHosts: Set<String> = ["box", "local"]
        let startedPages = twinWork.startPages(limit: 4) { p in p.host.flatMap { allowedHosts.contains($0) ? $0 : nil } }
        check("bridge: DashboardWork startPages keeps identical-sig twins distinct by host/path, publishes display names, and skips removed hosts",
              startedPages.count == 2
              && startedPages[0].host == "box" && startedPages[0].path == "/srv/twin"
              && startedPages[1].host == "local" && startedPages[1].path == "/mac/twin"
              && twinWork.buildingNames == ["twin", "twin"])
        for p in startedPages { twinWork.finishPage(p) }
        check("bridge: DashboardWork finishPage clears per-target flight keys and prevents redundant rebuilds on same signature",
              twinWork.building.isEmpty
              && twinWork.startPages(limit: 4) { p in p.host.flatMap { allowedHosts.contains($0) ? $0 : nil } }.isEmpty)
        let twinItems = twinWork.dueSuggestionItems(now: Date(timeIntervalSince1970: 1_000_000), limit: 4) { item in
            item.host.flatMap { allowedHosts.contains($0) ? $0 : nil }
        }
        check("bridge: DashboardWork background suggestions keep dual-host twins distinct by host/path and skip removed hosts",
              twinItems.count == 2
              && twinItems[0].host == "box" && twinItems[0].path == "/srv/twin"
              && twinItems[1].host == "local" && twinItems[1].path == "/mac/twin")

        // End-to-end App.kickBackgroundWork routes buildPage and suggest by host + --path, rejects malformed fields, and skips removed hosts
        mock.reset()
        app.indexSnapshotHosts(["pucks": [["name": "stale-inferred", "path": "/stale/ws", "_runHost": "stale-box"]]], fallbackHost: "stale-box")
        app.dashboardWork = DashboardWork()
        app.dashboardWork.replaceRows([
            ["name": "twin", "path": "/srv/twin", "_runHost": host, "sig": "ps1", "suggest_key": "sk1", "built": false, "suggestion": NSNull()],
            ["name": "twin", "path": "/mac/twin", "_runHost": "local", "sig": "ps1", "suggest_key": "sk2", "built": false, "suggestion": NSNull()],
            ["name": "twin", "path": "/old/twin", "_runHost": "removed-host", "sig": "ps1", "suggest_key": "sk3", "built": false, "suggestion": NSNull()],
            ["name": "twin", "path": "/bad\0path", "_runHost": "local", "sig": "ps2", "suggest_key": "sk4", "built": false, "suggestion": NSNull()],
            ["name": "twin", "path": "/" + String(repeating: "z", count: 5000), "_runHost": "local", "sig": "ps3", "suggest_key": "sk5", "built": false, "suggestion": NSNull()],
            ["name": "twin", "path": "/ok/twin", "_runHost": "bad\0host", "sig": "ps4", "suggest_key": "sk6", "built": false, "suggestion": NSNull()],
            ["name": "stale-inferred", "path": "/stale/ws", "sig": "ps5", "suggest_key": "sk7", "built": false, "suggestion": NSNull()],
        ])
        app.kickBackgroundWork(force: true)
        let bgPageCalls = mock.calls.filter { $0.remote.contains("dash.py page ") }
        let bgSuggestCalls = mock.calls.filter { $0.remote.contains("dash.py suggest ") }
        check("bridge: App.kickBackgroundWork executes buildPage and suggest for valid twins and rejects malformed or stale-host rows",
              bgPageCalls.count == 2
              && app.dashboardWork.building.isEmpty
              && bgPageCalls.contains { $0.host == host && $0.remote.contains("dash.py page 'twin' --path '/srv/twin'") }
              && bgPageCalls.contains { $0.host == "local" && $0.remote.contains("dash.py page 'twin' --path '/mac/twin'") }
              && !bgPageCalls.contains { $0.remote.contains("/old/twin") || $0.remote.contains("/ok/twin") || $0.remote.contains("stale-inferred") }
              && bgSuggestCalls.count == 2
              && bgSuggestCalls.contains { $0.host == host && $0.remote.contains("dash.py suggest 'twin' --path '/srv/twin'") }
              && bgSuggestCalls.contains { $0.host == "local" && $0.remote.contains("dash.py suggest 'twin' --path '/mac/twin'") }
              && !bgSuggestCalls.contains { $0.remote.contains("/old/twin") || $0.remote.contains("/ok/twin") || $0.remote.contains("stale-inferred") })

        // Transcript "new" fetches cancel across workspaces while "older" cursors remain distinct per (host, path, name, before)
        final class DeferredExecutor: RemoteExecutor {
            var pending = [(remote: String, finish: (RPCResult) -> Void)]()
            @discardableResult
            func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
                pending.append((remote, onFinish)); return Process()
            }
            @discardableResult
            func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                        onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                        onFinish: @escaping (RPCResult) -> Void) -> Process {
                pending.append((remote, onFinish)); return Process()
            }
        }
        let deferred = DeferredExecutor()
        var trDelivered = [[String: Any]]()
        defaultExecutor = deferred
        callJSObserver = { w, fn, json in
            guard w === web, fn.contains("mc.transcript"), let obj = firstObj(json) else { return }
            trDelivered.append(obj)
        }
        app.dashMessage(["cmd": "transcript", "name": "twin", "host": "local", "path": "/mac/a"], from: web)
        app.dashMessage(["cmd": "transcript", "name": "twin", "host": "local", "path": "/mac/b"], from: web)
        app.dashMessage(["cmd": "transcript", "name": "twin", "before": "s1:10", "host": "local", "path": "/mac/a"], from: web)
        app.dashMessage(["cmd": "transcript", "name": "twin", "before": "s1:10", "host": "local", "path": "/mac/b"], from: web)
        for item in deferred.pending {
            let b = item.remote.contains("--before 's1:10'") ? "\"s1:10\"" : "null"
            item.finish(RPCResult(stdout: "{\"entries\":[],\"before\":\(b)}", exitCode: 0))
        }
        defaultExecutor = mock
        check("bridge: transcript new fetch cancels prior workspace while older cursors deliver independently per path",
              trDelivered.count == 3
              && trDelivered.contains { $0["path"] as? String == "/mac/b" && $0["before"] is NSNull }
              && !trDelivered.contains { $0["path"] as? String == "/mac/a" && $0["before"] is NSNull }
              && trDelivered.contains { $0["path"] as? String == "/mac/a" && $0["before"] as? String == "s1:10" }
              && trDelivered.contains { $0["path"] as? String == "/mac/b" && $0["before"] as? String == "s1:10" })
    }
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
        Diag.event("privacy_check", [
            "cmd": "palette",
            "secret_key": "leaked",
            "reason": "aaaaaaaaaaaaaaaaaaaaaaaaa",  // 25 alnum chars: LONG token rejected
            "op": "ok\n",  // trailing newline must fail \A...\z token validation
            "ws_h": "0123456789",
            "bad key_h": "0123456789",  // malformed key name must fail KEY_RE even with valid _h hash
            "bad_h": "not-a-hash",
            "nl_h": "0123456789\n",  // trailing newline must fail \A...\z hash validation
            "step": "mr_open",
            "count": 3,
        ])
        Diag.q.sync {}
        let raw = (try? String(contentsOf: Diag.url, encoding: .utf8)) ?? ""
        let last = raw.split(separator: "\n").compactMap {
            try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any]
        }.last { $0["kind"] as? String == "privacy_check" }
        check("diag: event enforces TelemetryGen KEYS allowlist, KEY_RE, 25-char LONG rejection, _h hash format, and newline rejection",
              TelemetryGen.isValidToken("palette") && !TelemetryGen.isValidToken("palette\n")
              && TelemetryGen.isValidHash("0123456789") && !TelemetryGen.isValidHash("0123456789\n")
              && last?["cmd"] as? String == "palette"
              && last?["secret_key"] == nil
              && last?["reason"] == nil
              && last?["op"] == nil
              && last?["ws_h"] as? String == "0123456789"
              && last?["bad key_h"] == nil
              && last?["bad_h"] == nil
              && last?["nl_h"] == nil
              && last?["step"] as? String == "mr_open"
              && (last?["count"] as? Int) == 3
              && (last?["dropped"] as? Int) == 6)
    }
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
    let installed = [(cursor, "Cursor"), (vs, "VS Code")].map { TermMetadataCache.EditorInfo(bid: $0.0, url: URL(fileURLWithPath: "/x"), name: $0.1) }
    check("Editor setting: the pick wins, Automatic and an editor since removed take the first installed, none is none",
          TermMetadataCache.pickEditor(installed, vs)?.bid == vs && TermMetadataCache.pickEditor(installed, "")?.bid == cursor
          && TermMetadataCache.pickEditor(installed, zed)?.bid == cursor && TermMetadataCache.pickEditor([], vs) == nil)
    check("Open in editor: a remote host is Zed's ssh:// project, else VS Code's or Cursor's vscode-remote URL, a space in the path encoded",
          editorOpen(bid: zed, host: "devbox", cwd: "/srv/u/w/a") == .zedCLI("ssh://devbox/srv/u/w/a")
          && editorOpen(bid: zed, host: "devbox", cwd: "/srv/w/fix-#1") == .zedCLI("ssh://devbox/srv/w/fix-%231")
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
    let fakeLocalHosts: Set<String> = ["workbox.local"]
    check("Open file URI (.openFile): accepts empty, localhost, local hostname, and remote pane hostname (full, short, or .local); rejects foreign/mismatched FQDNs and malformed/unsafe URIs",
          parseOpenFileURI("file:///srv/gl/README.md", paneHost: "local", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://localhost/srv/gl/README.md", paneHost: "local", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://127.0.0.1/srv/gl/README.md", paneHost: "local", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://workbox.local/srv/gl/README.md", paneHost: "local", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://workbox/srv/gl/README.md", paneHost: "local", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://WORKBOX.LOCAL./srv/gl/my%20file.md", paneHost: "local", localHosts: fakeLocalHosts) == "/srv/gl/my file.md"
          && parseOpenFileURI("file://workbox.local/srv/gl/fix-%231.md", paneHost: "local", localHosts: fakeLocalHosts) == "/srv/gl/fix-#1.md"
          && parseOpenFileURI("file://workbox.local/srv/gl/report%3A42", paneHost: "local", localHosts: fakeLocalHosts) == "/srv/gl/report:42"
          && parseOpenFileURI("file://workbox.local/srv/gl/report)", paneHost: "local", localHosts: fakeLocalHosts) == "/srv/gl/report)"
          && parseOpenFileURI("file://workbox.local/srv/gl/README.md#L10", paneHost: "local", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://other-box.local/srv/gl/README.md", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://devbox/srv/gl/README.md", paneHost: "devbox", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://devbox.local/srv/gl/README.md", paneHost: "devbox", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://devbox.corp.internal/srv/gl/README.md", paneHost: "devbox", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://devbox/srv/gl/README.md", paneHost: "devbox.corp.internal", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://devbox.local/srv/gl/README.md", paneHost: "devbox.corp.internal", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://devbox.staging.example/srv/gl/README.md", paneHost: "devbox.production.example", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://devbox.evil.example/srv/gl/README.md", paneHost: "devbox.corp.internal", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://devbox.staging.local/srv/gl/README.md", paneHost: "devbox.production.local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://devbox/srv/gl/README.md", paneHost: "ops@devbox", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://10.0.0.1/srv/gl/README.md", paneHost: "10.0.0.1", localHosts: fakeLocalHosts) == "/srv/gl/README.md"
          && parseOpenFileURI("file://10.0.0.2/srv/gl/README.md", paneHost: "10.0.0.1", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://evil.example/srv/gl/README.md", paneHost: "devbox", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://_devbox/srv/gl/README.md", paneHost: "_devbox", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://devbox_/srv/gl/README.md", paneHost: "devbox_", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://workbox.local/srv/gl/../etc/passwd", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://workbox.local/srv/gl/%2e%2e/etc/passwd", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://workbox.local/srv/gl/foo%00bar", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://workbox.local/srv/gl/foo%0abar", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://workbox.local/srv/gl/a%2fb", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://workbox.local/srv/gl/a%5cb", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file:////server/share/file.txt", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://workbox.local\\srv\\gl\\README.md", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://workbox.local", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://acct@devbox/srv/gl/README.md", paneHost: "devbox", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("file://workbox.local:8080/srv/gl/README.md", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && parseOpenFileURI("smb://workbox.local/srv/gl/README.md", paneHost: "local", localHosts: fakeLocalHosts) == nil
          && !currentLocalHostNames().isEmpty)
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
    // Chief responsiveness: floatBuf24k (including unaligned slices), mdStreaming
    do {
        let fmt24 = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 24000, channels: 1, interleaved: false)!
        var raw = Data([0xAA])  // 1-byte prefix so the slice starts on an odd (unaligned) address
        for sample: Int16 in [0, 32767, -32768] {
            var le = sample.littleEndian
            raw.append(Data(bytes: &le, count: 2))
        }
        let unalignedSlice = raw[1..<raw.count]
        let buf = floatBuf24k(unalignedSlice, format: fmt24)
        let ch = buf?.floatChannelData?[0]
        check("chief latency: floatBuf24k converts Int16 PCM safely including unaligned slices and rejects empty/1-byte input",
              buf?.frameLength == 3
              && ch != nil && abs(ch![0]) < 1e-6 && abs(ch![1] - Float(32767) / 32768.0) < 1e-5 && abs(ch![2] + 1.0) < 1e-6
              && floatBuf24k(Data(), format: fmt24) == nil
              && floatBuf24k(Data([0x01]), format: fmt24) == nil)
        let mdEmpty = mdStreaming("")
        let mdSingle = mdStreaming("Hello **world**")
        let mdMulti = mdStreaming("Para one\n\nPara **two**")
        let mdTrailing = mdStreaming("Para one\n\n")
        check("chief latency: mdStreaming handles empty, single, multi-paragraph, and trailing double-newline text",
              String(mdEmpty.characters).isEmpty
              && String(mdSingle.characters) == "Hello world"
              && String(mdMulti.characters) == "Para one\n\nPara two"
              && String(mdTrailing.characters) == "Para one\n\n")
    }
}

