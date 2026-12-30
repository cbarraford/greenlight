import AppKit
import Foundation
import SwiftUI

/// Unit tests for Mac Chief chat tabs: CHAT_DIR routing, pending answers staying in their tab,
/// new-answer / open-question badges, host sync, secondary window isolation, live voice switch,
/// and light/dark/Phosphor rendering.
func runChatTabsUnitTests(check: (String, Bool) -> Void) {
    // 1. CHAT_DIR / chatDirName preserves main and secondary Center windows while isolating extra tabs
    check("chatDirName preserves main and secondary Center windows",
          chatDirName(session: 0, tab: "main") == ""
          && chatDirName(session: 0, tab: "tab-1") == "chat-tab-1"
          && chatDirName(session: 2, tab: "main") == "chat-2"
          && chatDirName(session: 2, tab: "tab-1") == "chat-2-tab-1")
    let expectedTabDir = selftest ? "chat-test-tab-1" : "chat-tab-1"
    let mainCmd = chatCmdFor(session: 0, tab: "main", on: "local")
    let tabCmd = chatCmdFor(session: 0, tab: "tab-1", on: "local")
    let win2Main = chatCmdFor(session: 2, tab: "main", on: "local")
    let win2Tab = chatCmdFor(session: 2, tab: "tab-1", on: "local")
    check("chatCmdFor routes each tab and secondary window to its own CHAT_DIR",
          !mainCmd.contains(expectedTabDir)
          && tabCmd.contains("'\(expectedTabDir)'")
          && win2Main.contains("'chat-2'")
          && win2Tab.contains("'chat-2-tab-1'")
          && chatDirName(session: 2, tab: "../evil;rm") == "chat-2")

    // 2. Primary Core: add tab via host, pending answer stays in asked tab, badges update, authoritative close
    final class ChatTabsExec: RemoteExecutor {
        var tabCounter = 1
        var rev = 0
        var failClose = false
        var failReorder = false
        var failForkDir = false
        var deferReorders = false
        var deferredReorderFinishes: [() -> Void] = []
        var deferForkDir = false
        var deferredForkDirFinishes: [() -> Void] = []
        var hostTabList: [ChatTabInfo] = [ChatTabInfo.mainDefault()]
        var manualTitles: Set<String> = []
        var runCalls: [(cmd: String, host: String)] = []
        var runStreams: [(cmd: String, host: String, stdin: String, onLine: (String) -> Void, onFinish: (RPCResult) -> Void)] = []
        var deferredClearFinishes: [() -> Void] = []

        @discardableResult
        func run(_ remote: String, on h: String, stdin: String, mux: Bool,
                 onFinish: @escaping (RPCResult) -> Void) -> Process {
            runCalls.append((remote, h))
            if remote.contains("chat_tabs.py add") {
                let id = "tab-\(tabCounter)"; tabCounter += 1; rev += 1
                let now = Date().timeIntervalSince1970
                let t = ChatTabInfo(id: id, title: ChatTabInfo.defaultTitle(for: id), created: now, updated: now)
                hostTabList.append(t)
                let obj: [String: Any] = [
                    "ok": true, "rev": rev,
                    "tab": ["id": t.id, "title": t.title, "created": t.created, "updated": t.updated],
                    "tabs": hostTabList.map { ["id": $0.id, "title": $0.title, "created": $0.created, "updated": $0.updated] },
                ]
                let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data()
                onFinish(RPCResult(stdout: String(decoding: data, as: UTF8.self), stderrTail: "", exitCode: 0))
                return Process()
            }
            if remote.contains("chat_tabs.py fork ") {
                let id = "tab-\(tabCounter)"; tabCounter += 1; rev += 1
                let now = Date().timeIntervalSince1970
                let tokens = remote.split(whereSeparator: { $0.isWhitespace }).map { $0.trimmingCharacters(in: CharacterSet(charactersIn: "'\"")) }
                let srcID = tokens.firstIndex(of: "fork").flatMap { $0 + 1 < tokens.count ? tokens[$0 + 1] : nil } ?? "main"
                let srcIdx = hostTabList.firstIndex(where: { $0.id == srcID }) ?? (hostTabList.count - 1)
                let t = ChatTabInfo(id: id, title: Core.forkTitle(from: hostTabList[srcIdx].title), created: now, updated: now)
                hostTabList.insert(t, at: srcIdx + 1)
                let obj: [String: Any] = [
                    "ok": true, "rev": rev,
                    "tab": ["id": t.id, "title": t.title, "created": t.created, "updated": t.updated],
                    "tabs": hostTabList.map { ["id": $0.id, "title": $0.title, "created": $0.created, "updated": $0.updated] },
                ]
                let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data()
                onFinish(RPCResult(stdout: String(decoding: data, as: UTF8.self), stderrTail: "", exitCode: 0))
                return Process()
            }
            if remote.contains("chat_tabs.py fork-dir ") {
                let complete = {
                    if self.failForkDir {
                        onFinish(RPCResult(stdout: "{\"ok\":false}", stderrTail: "offline", exitCode: 1))
                    } else {
                        onFinish(RPCResult(stdout: "{\"ok\":true}", stderrTail: "", exitCode: 0))
                    }
                }
                if deferForkDir {
                    deferredForkDirFinishes.append(complete)
                } else {
                    complete()
                }
                return Process()
            }
            if remote.contains("chat_tabs.py reorder") {
                let complete = {
                    if self.failReorder {
                        onFinish(RPCResult(stdout: "{\"ok\":false}", stderrTail: "offline", exitCode: 255))
                        return
                    }
                    self.rev += 1
                    let tokens = remote.split(whereSeparator: { $0.isWhitespace }).map { $0.trimmingCharacters(in: CharacterSet(charactersIn: "'\"")) }
                    if let idx = tokens.firstIndex(of: "reorder") {
                        let wanted = Array(tokens[(idx + 1)...])
                        let byId = Dictionary(uniqueKeysWithValues: self.hostTabList.map { ($0.id, $0) })
                        let placed = wanted.compactMap { byId[$0] }
                        let placedIDs = Set(placed.map(\.id))
                        self.hostTabList = placed + self.hostTabList.filter { !placedIDs.contains($0.id) }
                    }
                    let obj: [String: Any] = [
                        "ok": true, "rev": self.rev,
                        "tabs": self.hostTabList.map { ["id": $0.id, "title": $0.title, "created": $0.created, "updated": $0.updated] },
                    ]
                    let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data()
                    onFinish(RPCResult(stdout: String(decoding: data, as: UTF8.self), stderrTail: "", exitCode: 0))
                }
                if deferReorders {
                    deferredReorderFinishes.append(complete)
                } else {
                    complete()
                }
                return Process()
            }
            if remote.contains("chat_tabs.py close") {
                if failClose {
                    onFinish(RPCResult(stdout: "{\"ok\":false}", stderrTail: "offline", exitCode: 255))
                    return Process()
                }
                rev += 1
                if let range = remote.range(of: "tab-") {
                    let tail = String(remote[range.lowerBound...]).split(whereSeparator: { !$0.isLetter && !$0.isNumber && $0 != "-" }).first.map(String.init) ?? ""
                    hostTabList.removeAll { $0.id == tail }
                }
                let obj: [String: Any] = [
                    "ok": true, "rev": rev,
                    "tabs": hostTabList.map { ["id": $0.id, "title": $0.title, "created": $0.created, "updated": $0.updated] },
                ]
                let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data()
                onFinish(RPCResult(stdout: String(decoding: data, as: UTF8.self), stderrTail: "", exitCode: 0))
                return Process()
            }
            if remote.contains("chat_tabs.py reset-auto-title") {
                rev += 1
                if let range = remote.range(of: "tab-") {
                    let tail = String(remote[range.lowerBound...]).split(whereSeparator: { !$0.isLetter && !$0.isNumber && $0 != "-" }).first.map(String.init) ?? ""
                    if !manualTitles.contains(tail), let idx = hostTabList.firstIndex(where: { $0.id == tail }) {
                        hostTabList[idx].title = ChatTabInfo.defaultTitle(for: tail)
                    }
                }
                let obj: [String: Any] = [
                    "ok": true, "rev": rev,
                    "tabs": hostTabList.map { ["id": $0.id, "title": $0.title, "created": $0.created, "updated": $0.updated] },
                ]
                let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data()
                onFinish(RPCResult(stdout: String(decoding: data, as: UTF8.self), stderrTail: "", exitCode: 0))
                return Process()
            }
            if remote.contains("chat.py new") && !deferredClearFinishes.isEmpty {
                let finish = { onFinish(RPCResult(stdout: "", stderrTail: "", exitCode: 0)) }
                deferredClearFinishes.append(finish)
                return Process()
            }
            onFinish(RPCResult(stdout: "{}", stderrTail: "", exitCode: 0))
            return Process()
        }

        @discardableResult
        func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                    onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                    onFinish: @escaping (RPCResult) -> Void) -> Process {
            runStreams.append((remote, h, stdin, onLine, onFinish))
            return Process()
        }
    }

    let mockExec = ChatTabsExec()
    let c = Core(session: 0, executor: mockExec)
    c.chatHost = "local"
    c.tabs = [ChatTabInfo.mainDefault()]
    c.hostTabs["local"] = c.tabs
    c.msgs = [Msg(.you, "Existing main prompt"), Msg(.greenlight, "Existing main reply")]
    c.input = "Unsent main draft"
    c.context = 4200

    // Add second tab -> switches to tab-1 while main transcript, draft, and context meter stay intact
    c.addTab()
    check("addTab adds tab-1 and switches to it while preserving main",
          c.tabs.map(\.id) == ["main", "tab-1"] && c.activeTabID == "tab-1"
          && c.shown.isEmpty && c.tabStates[c.tabStateKey("main")]?.msgs.last?.text == "Existing main reply")
    check("switching to tab-1 preserves Main draft and does not overwrite Main meter",
          c.input.isEmpty && c.tabStates[c.tabStateKey("main")]?.input == "Unsent main draft"
          && c.tabStates[c.tabStateKey("main")]?.context == 4200)

    // Ask Chief in tab-1, queue a message WITH an attachment behind it, then switch back to main BEFORE the reply finishes
    c.send("Check deploy status")
    check("sending in tab-1 auto-titles tab-1 and starts its run",
          c.tabs.first(where: { $0.id == "tab-1" })?.title == "Check deploy status"
          && c.run != nil && mockExec.runStreams.count == 1 && mockExec.runStreams[0].cmd.contains(expectedTabDir))
    let attFile = ChatFile(name: "log.txt", kind: "text", data: Data("err".utf8), thumb: nil)
    c.send("Inspect attached log", files: [attFile])

    c.switchTab(to: "main")
    check("switching to main while tab-1 runs leaves tab-1 running and restores main draft",
          c.activeTabID == "main" && c.run == nil && c.tabIsRunning("tab-1")
          && c.msgs.last?.text == "Existing main reply" && c.input == "Unsent main draft")

    // Background turn gets its turn ID -> persisted in pendingTurnsKey (not main's pendingKey)
    let bgTurnID = String(repeating: "a", count: 32)
    mockExec.runStreams[0].onLine(#"{"e":"turn","id":""# + bgTurnID + #""}"#)
    let savedPending = ud.dictionary(forKey: c.pendingTurnsKey) as? [String: [String: Any]]
    check("background turn saves its own pendingTurns record with tab and origin",
          (savedPending?[c.tabStateKey("tab-1")]?["id"] as? String) == bgTurnID
          && (savedPending?[c.tabStateKey("tab-1")]?["tab"] as? String) == "tab-1")

    // Background turn drops SSH -> reconnects via followTurn instead of failing immediately
    let origDelay = Core.refollowDelay
    Core.refollowDelay = 0.01
    defer { Core.refollowDelay = origDelay }
    mockExec.runStreams[0].onFinish(RPCResult(stdout: "", stderrTail: "Connection reset by peer", exitCode: 255))
    RunLoop.main.run(until: Date().addingTimeInterval(0.06))
    check("background turn reconnects via followTurn after SSH drop",
          mockExec.runStreams.count == 2 && mockExec.runStreams[1].cmd.contains("follow '\(bgTurnID)'") && c.tabIsRunning("tab-1"))

    // Reply arrives via followTurn with an open question -> lands in tab-1 AND drains queued attachment with --attach!
    mockExec.runStreams[1].onLine(#"{"e":"done","ok":true,"text":"Deploy failed.\nOptions: Retry | Skip","context":120,"window":200000,"question_status":"saved","question_id":"q-tab1"}"#)
    check("pending answer lands in tab-1, lights badges, and drains queued attachment with --attach",
          c.msgs.last?.text == "Existing main reply"
          && c.tabStates[c.tabStateKey("tab-1")]?.msgs.contains(where: { $0.text == "Deploy failed." }) == true
          && mockExec.runStreams.count == 3 && mockExec.runStreams[2].cmd.contains("--attach")
          && mockExec.runStreams[2].stdin.contains("log.txt")
          && c.tabHasOpenQuestion("tab-1")
          && !c.tabHasOpenQuestion("main"))
    // Finish the drained attachment turn
    mockExec.runStreams[2].onLine(#"{"e":"done","ok":true,"text":"Checked log.","context":140,"window":200000}"#)

    // Duplicate question in main does NOT supersede tab-1's identical question, and openChatQuestion respects activeTabID
    c.send("Check main")
    mockExec.runStreams[3].onLine(#"{"e":"done","ok":true,"text":"Deploy failed.\nOptions: Retry | Skip","context":160,"window":200000,"question_status":"saved","question_id":"q-main"}"#)
    check("identical questions in separate tabs do not supersede each other and openChatQuestion is tab-scoped",
          c.tabHasOpenQuestion("tab-1") && c.tabHasOpenQuestion("main")
          && c.openChatQuestion?.decisionID == "q-main")

    // Answering tab-1's open question while main is active routes to tab-1
    if let qTab1 = c.questions.first(where: { $0.decisionID == "q-tab1" }) {
        c.answer(qTab1, "Retry")
    }
    check("answering a background tab question sends the turn to that tab, not the active tab",
          c.activeTabID == "main"
          && mockExec.runStreams.count == 5 && mockExec.runStreams[4].cmd.contains(expectedTabDir)
          && c.tabIsRunning("tab-1"))
    mockExec.runStreams[4].onLine(#"{"e":"done","ok":true,"text":"Retried deploy.","context":150,"window":200000}"#)
    check("second background reply lands in tab-1 with new-answer badge and no open question",
          c.tabStates[c.tabStateKey("tab-1")]?.msgs.last?.text == "Retried deploy."
          && !c.tabHasOpenQuestion("tab-1")
          && c.tabHasNewAnswer("tab-1"))

    // Clear in tab-1 then switch away before `chat.py new` returns -> never permanently wedges tab-1, and preserves Chief's manual rename
    c.switchTab(to: "tab-1")
    check("switching to tab-1 clears new-answer badge and shows its conversation",
          !c.tabHasNewAnswer("tab-1") && c.msgs.last?.text == "Retried deploy.")
    mockExec.manualTitles.insert("tab-1")
    mockExec.hostTabList[1].title = "Chief Manual Title"
    c.meetTabs(mockExec.hostTabList, rev: mockExec.rev + 1, from: "local")
    mockExec.rev += 1
    mockExec.deferredClearFinishes = [{}]  // enable deferral
    c.clear()
    c.switchTab(to: "main")
    // Complete deferred `chat.py new` while looking at main
    let pendingClear = mockExec.deferredClearFinishes.removeLast()
    mockExec.deferredClearFinishes = []
    pendingClear()
    c.switchTab(to: "tab-1")
    check("Clear + switch away never wedges tab-1 and reset-auto-title preserves manual Chief rename",
          c.clearing == 0 && c.tabs.first(where: { $0.id == "tab-1" })?.title == "Chief Manual Title")

    // Authoritative close: failed close RPC preserves tab-1 locally; stale rev (including rev 0) never deletes newer tab
    mockExec.failClose = true
    c.closeTab("tab-1")
    check("failed closeTab preserves tab-1 locally instead of destroying state",
          c.tabs.map(\.id) == ["main", "tab-1"] && c.activeTabID == "tab-1")
    mockExec.failClose = false
    let curRev = mockExec.rev
    c.meetTabs([ChatTabInfo.mainDefault()], rev: max(1, curRev - 1), from: "local")
    c.meetTabs([ChatTabInfo.mainDefault()], rev: 0, from: "local")
    check("stale lower-rev and rev-0 meetTabs snapshots do not tear down live tab-1",
          c.tabs.map(\.id) == ["main", "tab-1"])

    // Close tab-1 cleanly -> host accepts, switches back to main and removes tab-1
    c.closeTab("tab-1")
    check("closeTab switches back to main and removes tab-1",
          c.activeTabID == "main" && c.tabs.map(\.id) == ["main"])

    // 3. Per-host tab sets via real syncChatHost order (flushing old host BEFORE updating chatHost)
    c.meetTabs([ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-9", title: "Server tab", created: 1, updated: 1)], rev: 1, from: "devbox")
    c.syncChatHost("devbox")
    check("each host keeps its own set of tabs via syncChatHost",
          c.chatHost == "devbox" && c.tabs.map(\.id) == ["main", "tab-9"])
    c.syncChatHost("local")
    check("switching back to local restores local's tabs",
          c.chatHost == "local" && c.tabs.map(\.id) == ["main"])

    // 4. Secondary Center window keeps window-local tabs, persists manual switches, validates restored IDs, and tears down cleanly on close
    let win2 = Core(session: 3, executor: mockExec)
    var secSaves = 0
    win2.onSecondaryTabsChanged = { secSaves += 1 }
    win2.addTab(title: "Window 3 side tab")
    let savesAfterAdd = secSaves
    win2.switchTab(to: "main")
    check("secondary Center window keeps window-local tabs and persists manual switchTab",
          win2.tabs.map(\.id) == ["main", "tab-1"] && win2.activeTabID == "main"
          && secSaves == savesAfterAdd + 1 && c.tabs.map(\.id) == ["main"])
    let serializedL1 = App.serializeL1Window(id: 3, only: ["repo-a"], core: win2)
    let win2Reopened = Core(session: 3, executor: mockExec)
    var reopenSaves = 0
    win2Reopened.onSecondaryTabsChanged = { reopenSaves += 1 }
    App.applySavedL1Tabs(from: serializedL1, to: win2Reopened)
    check("L1 save/reopen round-trip restores tabs and activeTab without triggering save during reopen",
          win2Reopened.tabs.map(\.id) == ["main", "tab-1"] && win2Reopened.activeTabID == "main" && reopenSaves == 0)
    // Restoring malformed/duplicate IDs rejects invalid entries and derives safe localNextTab
    let badTabs = [
        ChatTabInfo.mainDefault(),
        ChatTabInfo(id: "tab-5", title: "Valid", created: 1, updated: 1),
        ChatTabInfo(id: "tab-5", title: "Duplicate", created: 2, updated: 2),
        ChatTabInfo(id: "../evil;rm", title: "Injected", created: 3, updated: 3),
    ]
    let win3 = Core(session: 4, executor: mockExec)
    win3.restoreSecondaryTabs(badTabs, nextTab: 2, active: "tab-5")
    win3.addTab(title: "Next safe tab")
    check("restoreSecondaryTabs validates/deduplicates IDs and advances localNextTab past max existing",
          win3.tabs.map(\.id) == ["main", "tab-5", "tab-6"] && win3.activeTabID == "tab-6")
    // Secondary window isActiveTab survives cross-host project switch (B3)
    win3.chatHost = "local"
    win3.switchTab(to: "main")
    win3.send("Main turn before switch")
    let mainRunBeforeSwitch = win3.run
    win3.switchTab(to: "tab-5")
    win3.switchProject(to: "devbox", label: "remote")
    win3.switchTab(to: "main")
    let win3Stream = mockExec.runStreams.last!
    win3Stream.onLine(#"{"e":"done","ok":true,"text":"Finished after host switch"}"#)
    check("secondary window background turn finishes cleanly after cross-host switchProject",
          mainRunBeforeSwitch != nil && win3.run == nil && win3.msgs.last?.text == "Finished after host switch")
    // closeAllSecondaryTabs tears down Main's live run instead of resurrecting it (Agy #2)
    win3.send("Main still running")
    win3.switchTab(to: "tab-5")
    win3.closeAllSecondaryTabs()
    check("closeAllSecondaryTabs tears down Main's run/queue and resets activeTabID to main",
          win3.activeTabID == "main" && win3.run == nil && win3.tabStates.isEmpty && win3.tabs.map(\.id) == ["main"])

    // 4b. Re-review Round 1 Mac regressions:
    // - Cross-host follow-up Options question keeps originHost separate from runHost (Claude B2)
    // - Multi-tab cross-host switchProject clears all distinct (host, tab) pairs (Claude B5)
    // - Background [chat: reset] invokes clearBackgroundTab cleanly (Claude B7)
    // - resumeTurn resumes multiple pendingTurns/lostTurns records without wiping unprocessed entries (Codex #6, B7)
    // - Background async file attach wakes waits:true spoken turn and never resurrects closed tabs (Codex #5, Agy #4, B7)
    // - Background failed send with full tray reports omitted files accurately and persists draft (Codex #7)
    // - migrateLegacyMain preserves existing main transcript on first syncChatHost (B7)
    // - Late DWIM note lands in originating tab via appendTabNote instead of active tab (Claude B6)
    let r1Exec = ChatTabsExec()
    r1Exec.hostTabList = [ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-3", title: "Local tab", created: 1, updated: 1)]
    let r1 = Core(session: 0, executor: r1Exec)
    r1.chatHost = "local"
    r1.tabs = r1Exec.hostTabList
    r1.hostTabs["local"] = r1.tabs
    r1.syncedTabHosts.insert("devbox")
    r1.hostTabs["devbox"] = [ChatTabInfo.mainDefault()]
    r1.switchTab(to: "tab-3")
    var xhPing = Question(text: "devbox deploy?", options: ["go", "no"], ping: true, key: "db-1")
    xhPing.host = "devbox"
    r1.questions.append(xhPing)
    let streamsBeforeXH = r1Exec.runStreams.count
    r1.send("(Replying to your question: \"devbox deploy?\")\ngo", shown: "go", on: "devbox", answering: Answering(q: xhPing, text: "go"))
    r1Exec.runStreams[streamsBeforeXH].onLine(#"{"e":"done","ok":true,"text":"Also tag?\nOptions: Tag | Skip","question_status":"saved","question_id":"q-xh-follow"}"#)
    let xhFollowQ = r1.questions.first(where: { $0.decisionID == "q-xh-follow" })
    // devbox tab update without tab-3 must NOT prune the local:tab-3 follow-up question
    r1.meetTabs([ChatTabInfo.mainDefault()], rev: 5, from: "devbox")
    let keptAfterDevboxSync = r1.questions.contains(where: { $0.decisionID == "q-xh-follow" && $0.answer == nil })
    if let fq = xhFollowQ { r1.answer(fq, "Tag") }
    let xhFollowStream = r1Exec.runStreams.last!
    xhFollowStream.onLine(#"{"e":"done","ok":true,"text":"Tagged on devbox."}"#)
    check("cross-host follow-up Options keeps originHost, survives remote meetTabs, and renders reply in local tab-3",
          xhFollowQ?.host == "devbox" && xhFollowQ?.originHost == "local" && xhFollowQ?.tabID == "tab-3"
          && keptAfterDevboxSync && r1.activeTabID == "tab-3" && r1.msgs.last?.text == "Tagged on devbox.")

    // Multi-tab cross-host switchProject clears prevChatHost:prevTab and targetHost:activeTab,
    // without wiping an unrelated host's Main conversation (Claude #3, Codex #4)
    let r5 = Core(session: 0, executor: mockExec)
    r5.chatHost = "devbox"
    r5.tabs = [ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-2", title: "Work", created: 1, updated: 1)]
    r5.hostTabs["devbox"] = r5.tabs
    r5.hostTabs["local"] = [ChatTabInfo.mainDefault()]
    r5.hostTabs["gamma"] = [ChatTabInfo.mainDefault()]
    r5.switchTab(to: "tab-2")
    r5.send("Cross-host ping running on local", on: "local")
    let callsBeforeSP = mockExec.runCalls.count
    r5.switchProject(to: "gamma", label: "gamma-proj")
    let newCalls = mockExec.runCalls[callsBeforeSP...].filter { $0.cmd.contains("chat.py new") }
    let stopCalls = mockExec.runCalls[callsBeforeSP...].filter { $0.cmd.contains("chat.py stop") }
    check("cross-host switchProject stops unrelated host run without wiping its Main conversation",
          stopCalls.contains(where: { $0.host == "local" })
          && !newCalls.contains(where: { $0.host == "local" })
          && newCalls.contains(where: { $0.host == "devbox" && $0.cmd.contains("tab-2") })
          && newCalls.contains(where: { $0.host == "gamma" }))

    // Background [chat: reset] invokes clearBackgroundTab cleanly (B7)
    r1.switchTab(to: "tab-3")
    r1.send("Trigger background reset")
    let resetStream = r1Exec.runStreams.last!
    r1.switchTab(to: "main")
    resetStream.onLine(#"{"e":"done","ok":true,"text":"Resetting now.\n[chat: reset]"}"#)
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    check("background [chat: reset] clears tab-3 without disturbing active main tab",
          r1.activeTabID == "main"
          && r1.tabStates[r1.tabStateKey("tab-3", on: "local")]?.msgs.last?.text.contains("Context cleared") == true)

    // resumeTurn restores both pendingTurnsKey and lostTurnsKey across tabs (B7, Codex #6)
    let rRes = Core(session: 0, executor: mockExec)
    rRes.chatHost = "local"
    rRes.tabs = [ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-1", title: "T1", created: 1, updated: 1), ChatTabInfo(id: "tab-2", title: "T2", created: 2, updated: 2)]
    rRes.hostTabs["local"] = rRes.tabs
    let pendRun = Run("Pending bg", on: "local"); pendRun.tabID = "tab-1"; pendRun.originHost = "local"
    let lostRun = Run("Lost bg", on: "local"); lostRun.tabID = "tab-2"; lostRun.originHost = "local"
    let id1 = String(repeating: "1", count: 32), id2 = String(repeating: "2", count: 32)
    rRes.savePendingTurn(pendRun, id1, lost: false)
    rRes.savePendingTurn(lostRun, id2, lost: true)
    let streamsBeforeRes = mockExec.runStreams.count
    rRes.resumeTurn()
    let resStreams = mockExec.runStreams[streamsBeforeRes...]
    let savedPendAfter = ud.dictionary(forKey: rRes.pendingTurnsKey) as? [String: [String: Any]]
    let savedLostAfter = ud.dictionary(forKey: rRes.lostTurnsKey) as? [String: [String: Any]]
    check("resumeTurn follows pendingTurns & lostTurns, keeps canonical pending slot, and moves lostTurns",
          rRes.tabIsRunning("tab-1") && rRes.tabIsRunning("tab-2")
          && resStreams.contains(where: { $0.cmd.contains(id1) })
          && resStreams.contains(where: { $0.cmd.contains(id2) })
          && (savedPendAfter?[rRes.tabStateKey("tab-1", on: "local")]?["id"] as? String) == id1
          && (savedPendAfter?[rRes.tabStateKey("tab-2", on: "local")]?["id"] as? String) == id2
          && savedLostAfter?[rRes.tabStateKey("tab-2", on: "local")] == nil)
    rRes.removePendingTurn(tabID: "tab-1", originHost: "local", lost: false)
    rRes.removePendingTurn(tabID: "tab-2", originHost: "local", lost: false)
    rRes.removePendingTurn(tabID: "tab-2", originHost: "local", lost: true)

    // Background async file attach wakes waits:true spoken turn in owning tab and never resurrects closed tab (Codex #5, Agy #4)
    let rAtt = Core(session: 0, executor: mockExec)
    rAtt.chatHost = "local"
    rAtt.tabs = [ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-1", title: "AttachTab", created: 1, updated: 1)]
    rAtt.hostTabs["local"] = rAtt.tabs
    rAtt.switchTab(to: "tab-1")
    let streamsBeforeAtt = mockExec.runStreams.count
    rAtt.attach(Data("hello attachment".utf8), name: "note.txt")
    rAtt.spoken("Describe the file")
    rAtt.switchTab(to: "main")
    RunLoop.main.run(until: Date().addingTimeInterval(0.15))
    check("background async file read drains waits:true spoken turn in tab-1 after switching to main",
          mockExec.runStreams.count == streamsBeforeAtt + 1
          && mockExec.runStreams.last?.cmd.contains("--attach") == true
          && rAtt.tabIsRunning("tab-1"))
    // Async file attach completing after tab-2 is closed must NOT resurrect tab-2 in tabStates (Agy #4)
    rAtt.tabs.append(ChatTabInfo(id: "tab-2", title: "ClosingSoon", created: 2, updated: 2))
    rAtt.hostTabs["local"] = rAtt.tabs
    rAtt.switchTab(to: "tab-2")
    rAtt.attach(Data("late file".utf8), name: "late.txt")
    rAtt.meetTabs(rAtt.tabs.filter { $0.id != "tab-2" }, rev: 99, from: "local")
    RunLoop.main.run(until: Date().addingTimeInterval(0.15))
    check("late async file attach never resurrects a closed tab in tabStates",
          rAtt.tabStates[rAtt.tabStateKey("tab-2", on: "local")] == nil && rAtt.activeTabID == "tab-1")
    rAtt.switchTab(to: "main")
    // Background failed send with full tray reports omitted files accurately and persists restored draft (Codex #7)
    let bgAttState = rAtt.tabStates[rAtt.tabStateKey("tab-1", on: "local")]!
    bgAttState.files = (0..<ChatFile.maxFiles).map { i in ChatFile(name: "full-\(i).txt", kind: "text", data: Data("x".utf8), thumb: nil) }
    bgAttState.input = ""
    let failRun = Run("Fail attach", on: "local")
    failRun.tabID = "tab-1"; failRun.originHost = "local"; failRun.text = "Restored draft text"
    failRun.files = [ChatFile(name: "dropped.txt", kind: "text", data: Data("y".utf8), thumb: nil)]
    rAtt.finish(failRun, ok: false, text: "network error")
    check("background failed attachment recovery reports omitted files and persists restored draft",
          bgAttState.fileNote.contains("dropped.txt") && bgAttState.input == "Restored draft text"
          && ud.string(forKey: rAtt.tabDraftKey(for: "tab-1", on: "local")) == "Restored draft text")
    ud.removeObject(forKey: rAtt.tabDraftKey(for: "tab-1", on: "local"))

    // Late DWIM note targets originating tab via appendTabNote (Claude B6)
    rAtt.appendTabNote("Parked ws-1", tab: "tab-1", origin: "local")
    check("appendTabNote delivers late DWIM result to originating background tab, not active main tab",
          rAtt.msgs.last?.text != "Parked ws-1"
          && rAtt.tabStates[rAtt.tabStateKey("tab-1", on: "local")]?.msgs.last?.text == "Parked ws-1")

    // migrateLegacyMain preserves existing main conversation on first syncChatHost (B7)
    let rMig = Core(session: 0, executor: mockExec)
    rMig.chatHost = host
    let migTarget = "mig-host-\(UUID().uuidString.prefix(8))"
    let migURL = rMig.tabTranscriptFile(for: "main", on: migTarget)
    try? FileManager.default.removeItem(at: migURL)
    rMig.msgs = [Msg(.you, "Legacy question"), Msg(.greenlight, "Legacy answer")]
    rMig.syncChatHost(migTarget)
    check("migrateLegacyMain preserves existing Main transcript on first syncChatHost to another host",
          rMig.msgs.contains(where: { $0.text == "Legacy answer" }))
    try? FileManager.default.removeItem(at: migURL)

    // 4c. Re-review Round 2 Mac regressions:
    // - Closing Main in a secondary Center window runs chat.py stop & new (Claude #1)
    let secMainExec = ChatTabsExec()
    let secWin = Core(session: 7, executor: secMainExec)
    secWin.addTab(title: "Keep")
    secWin.switchTab(to: "main")
    ud.set("stale main draft", forKey: secWin.draftKey)
    if let snapData = try? JSONEncoder().encode(Core.ChatScrollSnap(top: 42, frac: 0.5)) {
        ud.set(snapData, forKey: secWin.scrollKey)
    }
    try? FileManager.default.createDirectory(at: secWin.transcriptFile.deletingLastPathComponent(), withIntermediateDirectories: true)
    try? Data("[]".utf8).write(to: secWin.transcriptFile)
    let callsBeforeCloseMain = secMainExec.runCalls.count
    secWin.closeTab("main")
    let closeMainCalls = secMainExec.runCalls[callsBeforeCloseMain...]
    check("closing Main in secondary Center window runs chat.py stop/new and removes Main draft, scroll, and transcript",
          secWin.tabs.map(\.id) == ["tab-1"] && secWin.activeTabID == "tab-1"
          && ud.string(forKey: secWin.draftKey) == nil && ud.data(forKey: secWin.scrollKey) == nil
          && !FileManager.default.fileExists(atPath: secWin.transcriptFile.path)
          && closeMainCalls.contains(where: { $0.cmd.contains("chat.py stop") && $0.cmd.contains("chat.py new") && !$0.cmd.contains("rm -rf") }))

    // - Restoring secondary window with closed Main and 12 non-Main tabs preserves all 12 without resurrecting Main (Claude #2, Codex #2)
    let twelveNonMain = (1...ChatTabInfo.maxTabs).map { n in
        ChatTabInfo(id: "tab-\(n)", title: "T\(n)", created: Double(n), updated: Double(n))
    }
    let secTwelve = Core(session: 8, executor: secMainExec)
    secTwelve.restoreSecondaryTabs(twelveNonMain, nextTab: 13, active: "tab-12")
    check("restoreSecondaryTabs preserves 12 non-Main tabs without resurrecting Main or dropping tab-12",
          secTwelve.tabs.count == ChatTabInfo.maxTabs && !secTwelve.tabs.contains(where: { $0.id == "main" })
          && secTwelve.activeTabID == "tab-12" && secTwelve.localNextTab == 13)

    // - Background send auto-titles destOrigin's tab without corrupting chatHost's tabs or hostTabs (Codex #3, Agy #1)
    let bgTitleExec = ChatTabsExec()
    let bgTitleCore = Core(session: 0, executor: bgTitleExec)
    bgTitleCore.chatHost = "hostb"
    bgTitleCore.tabs = [ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-1", title: "Tab 2", created: 1, updated: 1)]
    bgTitleCore.hostTabs["hostb"] = bgTitleCore.tabs
    bgTitleCore.hostTabs["hosta"] = [
        ChatTabInfo.mainDefault(),
        ChatTabInfo(id: "tab-1", title: "Tab 2", created: 1, updated: 1),
        ChatTabInfo(id: "tab-9", title: "HostA Extra", created: 2, updated: 2),
    ]
    bgTitleCore.send("HostA first message", shown: "HostA first message", tab: "tab-1", origin: "hosta")
    check("background send auto-titles hostA tab-1 without mutating hostB visible tabs or overwriting hostTabs[hostA]",
          bgTitleCore.tabs.first(where: { $0.id == "tab-1" })?.title == "Tab 2"
          && bgTitleCore.hostTabs["hosta"]?.first(where: { $0.id == "tab-1" })?.title == "HostA first message"
          && bgTitleCore.hostTabs["hosta"]?.map(\.id) == ["main", "tab-1", "tab-9"])

    // - Real DwimStore.dwim() direct launch switched during grace delivers result to originating tab, AND closed-tab fallback never resurrects closed tab (Claude #4/#5, Codex #5/#6)
    final class DwimTabExec: RemoteExecutor {
        var planHandler: ((String, @escaping (RPCResult) -> Void) -> Void)?
        var applyHandler: ((@escaping (RPCResult) -> Void) -> Void)?
        var chatSends = 0
        @discardableResult
        func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
            if remote.contains("dwim.py plan") { planHandler?(stdin, onFinish); return Process() }
            if remote.contains("dwim.py apply") { applyHandler?(onFinish); return Process() }
            onFinish(RPCResult(stdout: "{}", stderrTail: "", exitCode: 0))
            return Process()
        }
        @discardableResult
        func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                    onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                    onFinish: @escaping (RPCResult) -> Void) -> Process {
            if remote.contains("chat.py send") { chatSends += 1 }
            return Process()
        }
    }
    let dwimExec = DwimTabExec()
    let dwimCore = Core(session: 9, executor: dwimExec)
    dwimCore.addTab(title: "DwimTab")  // activeTabID = tab-1
    var applyCalls = 0
    var delayedPlanDone: ((RPCResult) -> Void)?
    dwimExec.planHandler = { _, done in delayedPlanDone = done }
    dwimExec.applyHandler = { done in
        applyCalls += 1
        done(RPCResult(stdout: #"{"done":["ws-1"],"errors":[],"unchanged":[]}"#, stderrTail: "", exitCode: 0))
    }
    dwimCore.dwim("start ws-1", source: "chat") { _ in }
    dwimCore.switchTab(to: "main")  // switch away BEFORE plan returns and during launch grace
    delayedPlanDone?(RPCResult(stdout: #"{"route":"direct","verb":"launch","launch":true,"toast":"Launched ws-1","actions":[{"verb":"launch"}]}"#, stderrTail: "", exitCode: 0))
    let graceEnd = Date().addingTimeInterval(DwimStore.launchGrace + 5)
    while applyCalls == 0 && Date() < graceEnd { RunLoop.main.run(until: Date().addingTimeInterval(0.05)) }
    RunLoop.main.run(until: Date().addingTimeInterval(0.1))
    let tab1Msgs = dwimCore.tabStates[dwimCore.tabStateKey("tab-1", on: dwimCore.chatHost)]?.msgs ?? []
    check("DWIM delayed plan + launch after tab switch runs apply once and delivers exact completion to tab-1, not main",
          applyCalls == 1
          && !dwimCore.msgs.contains(where: { $0.text.contains("Launched ws-1") })
          && tab1Msgs.contains(where: { $0.text == "Launched ws-1" }))
    // Delayed DWIM fallback after originating tab closes must NOT send into or resurrect closed tab
    dwimCore.addTab(title: "ClosingDwim")  // activeTabID = tab-2
    var deferredPlan: ((RPCResult) -> Void)?
    dwimExec.planHandler = { _, done in deferredPlan = done }
    dwimCore.input = "park ws-1"
    dwimCore.submit()
    dwimCore.closeTab("tab-2")
    deferredPlan?(RPCResult(stdout: #"{"route":"chief","why":"ambiguous"}"#, stderrTail: "", exitCode: 0))
    check("delayed DWIM fallback after originating tab closes does not send into or resurrect closed tab",
          dwimExec.chatSends == 0 && dwimCore.tabStates[dwimCore.tabStateKey("tab-2", on: dwimCore.chatHost)] == nil)

    // - resumeTurn() removes legacy pendingKey/lostKey when chatHost != host and prunes remapped invalid-tab map entries (Agy #2, Claude Nit 3)
    let rLeak = Core(session: 0, executor: mockExec)
    rLeak.chatHost = "other-host"
    let legID = String(repeating: "c", count: 32)
    let badMapID = String(repeating: "d", count: 32)
    ud.set(["id": legID, "question": "Legacy main", "host": host], forKey: rLeak.lostKey)
    ud.set(["host-bad:../bad": ["id": badMapID, "question": "Bad tab", "tab": "../bad", "origin": "host-bad", "host": "host-bad"]], forKey: rLeak.pendingTurnsKey)
    rLeak.resumeTurn()
    let leakedMap = ud.dictionary(forKey: rLeak.pendingTurnsKey) as? [String: [String: Any]]
    check("resumeTurn clears legacy lostKey when chatHost != host and prunes remapped invalid-tab map entries",
          ud.dictionary(forKey: rLeak.lostKey) == nil && leakedMap?["host-bad:../bad"] == nil)
    ud.removeObject(forKey: rLeak.pendingKey)
    ud.removeObject(forKey: rLeak.lostKey)
    ud.removeObject(forKey: rLeak.pendingTurnsKey)
    ud.removeObject(forKey: rLeak.lostTurnsKey)

    // 4d. Re-review Round 3 Mac regressions:
    // - F2: Cross-host answer queued in background tab behind another host's Main clear wakes when clear finishes
    let f2Exec = ChatTabsExec()
    f2Exec.deferredClearFinishes = [{}]  // hold hostB `chat.py new`
    let f2 = Core(session: 0, executor: f2Exec)
    f2.chatHost = "hostb"
    f2.tabs = [ChatTabInfo.mainDefault()]
    f2.hostTabs["hostb"] = f2.tabs
    f2.hostTabs["hosta"] = [ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-2", title: "A2", created: 1, updated: 1)]
    f2.clear()  // starts deferred `chat.py new` on hostb:main
    let bgStreamsBefore = f2Exec.runStreams.count
    f2.send("Answer for hostB from background hostA:tab-2", shown: "Yes", on: "hostb", tab: "tab-2", origin: "hosta")
    let heldWhileClearing = f2Exec.runStreams.count == bgStreamsBefore
        && f2.tabStates[f2.tabStateKey("tab-2", on: "hosta")]?.queue.count == 1
    let finishHostBClear = f2Exec.deferredClearFinishes.removeLast()
    f2Exec.deferredClearFinishes = []
    finishHostBClear()
    check("background cross-host answer queued behind another host's Main clear drains once clear finishes",
          heldWhileClearing && f2Exec.runStreams.count == bgStreamsBefore + 1
          && f2.tabStates[f2.tabStateKey("tab-2", on: "hosta")]?.queue.isEmpty == true)

    // - F3: Delayed stale close response does NOT remove a tab present in a newer authoritative snapshot
    final class StaleCloseExec: RemoteExecutor {
        var finishClose: ((RPCResult) -> Void)?
        @discardableResult
        func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
            if remote.contains("chat_tabs.py close") { finishClose = onFinish; return Process() }
            onFinish(RPCResult(stdout: "{}", stderrTail: "", exitCode: 0))
            return Process()
        }
        @discardableResult
        func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                    onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                    onFinish: @escaping (RPCResult) -> Void) -> Process { Process() }
    }
    let staleCloseExec = StaleCloseExec()
    let f3 = Core(session: 0, executor: staleCloseExec)
    f3.chatHost = "local"
    let t1Info = ChatTabInfo(id: "tab-1", title: "Recovered", created: 1, updated: 1)
    f3.meetTabs([ChatTabInfo.mainDefault(), t1Info], rev: 10, from: "local")
    f3.closeTab("tab-1")
    // Newer authoritative snapshot arrives (e.g. rev 20 containing tab-1) BEFORE delayed close reply (rev 11 or rev 0 gone)
    f3.meetTabs([ChatTabInfo.mainDefault(), t1Info], rev: 20, from: "local")
    staleCloseExec.finishClose?(RPCResult(stdout: #"{"ok":true,"rev":11,"tabs":[{"id":"main","title":"Main","created":1,"updated":1}]}"#, stderrTail: "", exitCode: 0))
    f3.closeTab("tab-1")
    staleCloseExec.finishClose?(RPCResult(stdout: #"{"ok":false,"gone":true,"rev":0,"tabs":[{"id":"main","title":"Main","created":1,"updated":1}]}"#, stderrTail: "", exitCode: 1))
    check("delayed lower-rev and rev-0 gone closeTab replies do not remove tab-1 after newer snapshot includes it",
          f3.tabs.map(\.id) == ["main", "tab-1"])

    // - Clearing Main does NOT drain a background tab's held queue or void its pending runnable approval (Claude #1)
    let apprExec = ChatTabsExec()
    let apprCore = Core(session: 0, executor: apprExec)
    apprCore.chatHost = "local"
    apprCore.tabs = [ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-1", title: "ApprTab", created: 1, updated: 1)]
    apprCore.hostTabs["local"] = apprCore.tabs
    apprCore.switchTab(to: "tab-1")
    let apprMsg = Msg(.greenlight, "Allow Bash?")
    apprMsg.approvals = [Approval(id: "aabbccddeeff", tool: "Bash", what: "echo hi", kind: "exec", always: nil, engine: "claude")]
    apprMsg.approvalsAt = Date()
    apprCore.msgs.append(apprMsg)
    apprCore.queue.append(Core.Queued(text: "Held follow-up"))
    apprCore.switchTab(to: "main")
    let apprStreamsBefore = apprExec.runStreams.count
    apprCore.clear()
    let bgAppr = apprCore.tabStates[apprCore.tabStateKey("tab-1", on: "local")]
    check("clearing Main does not drain background tab queue held behind a runnable approval or void that approval",
          apprExec.runStreams.count == apprStreamsBefore
          && bgAppr?.queue.count == 1
          && apprMsg.decided == nil)

    // - Secondary window restoreSecondaryTabs preserves Main's context and asksPlainly badge when Main is kept
    let secKeep = Core(session: 10, executor: mockExec)
    let plainQ = Msg(.greenlight, "Should I deploy?")
    plainQ.asksPlainly = true
    secKeep.msgs = [plainQ]
    secKeep.context = 8800
    secKeep.restoreSecondaryTabs([ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-1", title: "T1", created: 1, updated: 1)], nextTab: 2, active: "tab-1")
    check("restoreSecondaryTabs preserves Main's context and open-question badge when switching to saved active tab",
          secKeep.activeTabID == "tab-1" && secKeep.tabHasOpenQuestion("main")
          && secKeep.tabStates[secKeep.tabStateKey("main", on: secKeep.chatHost)]?.context == 8800)

    // 5. Live voice tab switch protocol payloads + tabSwitchGen guard against delayed hand-offs
    let openAISwitch = LiveAPI.openAI.switchTab("deleg_123", "Deploy check")
    let openAINoDeleg = LiveAPI.openAI.switchTab(nil, "Deploy check")
    let geminiSwitch = LiveAPI.gemini.switchTab(nil, "Deploy check")
    check("LiveAPI.switchTab builds valid protocol notices for OpenAI and Gemini",
          (openAISwitch?["type"] as? String) == "session.instructions.append"
          && (openAISwitch?["delegation_id"] as? String) == "deleg_123"
          && ((openAISwitch?["content"] as? String)?.contains("Deploy check") == true)
          && openAINoDeleg == nil
          && (((geminiSwitch?["clientContent"] as? [String: Any])?["turnComplete"] as? Bool) == false))

    c.voice.on = true
    c.voice.isLive = true
    c.voice.live.api = LiveAPI.gemini
    c.voice.calls = ["call-old"]
    let genBefore = c.voice.tabSwitchGen
    c.meetTabs([ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-2", title: "Release", created: 2, updated: 2)], rev: mockExec.rev + 1, from: "local")
    mockExec.rev += 1
    c.switchTab(to: "tab-2")
    check("switching tabs while Voice is on keeps voice connected, clears old calls, and bumps tabSwitchGen",
          c.voice.on && c.voice.calls.isEmpty && c.activeTabID == "tab-2" && c.voice.tabSwitchGen == genBefore + 1)

    // Chief selecting/renaming/closing tabs via outbox (`chat_tab_select` + `chat_tabs`) switches Mac & live voice too
    c.voice.calls = ["call-tab2"]
    c.meetTabs([ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-2", title: "Renamed by Chief", created: 2, updated: 3)], rev: mockExec.rev + 1, from: "local")
    mockExec.rev += 1
    c.meetTabSelection(ChatTabSelect(id: "main", seq: 1), from: "local")
    check("Chief outbox rename and select updates title, switches active tab, and notifies live voice without hanging up",
          c.tabs.first(where: { $0.id == "tab-2" })?.title == "Renamed by Chief"
          && c.activeTabID == "main" && c.voice.on && c.voice.calls.isEmpty)
    // Duplicate / older select_seq is ignored
    c.switchTab(to: "tab-2")
    c.meetTabSelection(ChatTabSelect(id: "main", seq: 1), from: "local")
    check("stale chat_tab_select seq does not override user tab choice",
          c.activeTabID == "tab-2")
    // Closing an inactive background tab (tab-1) with no chat_tab_select preserves tab-2 and routes the next Live utterance to tab-2
    c.meetTabs([ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-1", title: "Bg", created: 1, updated: 1), ChatTabInfo(id: "tab-2", title: "Renamed by Chief", created: 2, updated: 3)], rev: mockExec.rev + 1, from: "local")
    mockExec.rev += 1
    let genBeforeBgClose = c.voice.tabSwitchGen
    c.voice.calls = ["call-keep"]
    c.meetTabs([ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-2", title: "Renamed by Chief", created: 2, updated: 3)], rev: mockExec.rev + 1, from: "local")
    mockExec.rev += 1
    let streamsBeforeLive = mockExec.runStreams.count
    let savedHandOffDelay = c.voice.handOffDelay
    c.voice.handOffDelay = 0.01
    c.voice.liveUp = true
    c.voice.onLive(.heard("Check deploy status"))
    c.voice.onLive(.asked("call-after-bg-close", "Check deploy status"))
    let liveDeadline = Date().addingTimeInterval(1.0)
    while mockExec.runStreams.count <= streamsBeforeLive && Date() < liveDeadline {
        RunLoop.main.run(until: Date().addingTimeInterval(0.01))
    }
    let expectedTab2Dir = selftest ? "chat-test-tab-2" : "chat-tab-2"
    let liveRoutedToTab2 = mockExec.runStreams.count > streamsBeforeLive
        && mockExec.runStreams.last?.cmd.contains(expectedTab2Dir) == true
    check("closing inactive background tab keeps active tab-2, live tabSwitchGen, and routes the next Live utterance to tab-2",
          c.activeTabID == "tab-2" && c.voice.on && c.voice.tabSwitchGen == genBeforeBgClose
          && liveRoutedToTab2)
    c.voice.handOffDelay = savedHandOffDelay
    c.run = nil
    c.voice.liveUp = false
    c.voice.on = false
    c.voice.isLive = false

    // Clean up test pending turns keys
    ud.removeObject(forKey: c.pendingTurnsKey)
    ud.removeObject(forKey: c.lostTurnsKey)

    // 5b. Switching tabs while a "send …" is in flight cancels sendAsking/sendOpen so a late reply never lands in the new tab,
    //     and sentBack removes offer replies / routes typed-send Undo notes to their originating tab.
    c.switchTab(to: "main", persist: false)
    c.input = "send alpha"
    c.sendAsking = "req-tab-switch"
    c.sendOpen = UUID()
    c.sendRaw = "send alpha"
    let tab2MsgsBefore = c.tabStates[c.tabStateKey("tab-2", on: "local")]?.msgs.count ?? 0
    c.switchTab(to: "tab-2", persist: false)
    let clearedOnSwitch = c.sendAsking == nil && c.sendOpen == nil
    c.sendRead("send alpha", "req-tab-switch", "Sent alpha to the Runway.")
    let noLeakToTab2 = c.msgs.count == tab2MsgsBefore
    c.switchTab(to: "main", persist: false)
    let draftKeptInMain = c.input == "send alpha"
    c.input = ""
    check("switching tabs cancels in-flight sendAsking/sendOpen without leaking into the new tab",
          clearedOnSwitch && noLeakToTab2 && draftKeptInMain)

    let offerMsg = Msg(.greenlight, "Sent beta to the Runway.")
    c.msgs.append(offerMsg)
    c.offerSaid["offer-bg"] = offerMsg.id
    c.runwaySendTab["offer-bg"] = ("main", "local")
    c.sendAsking = "typed-bg"
    c.sendRead("send gamma", "typed-bg", "Sent gamma to the Runway.")
    c.switchTab(to: "tab-2", persist: false)
    let tab2CountBeforeUndo = c.msgs.count
    c.sentBack("offer-bg")
    c.sentBack("typed-bg")
    let tab2UntouchedByUndo = c.msgs.count == tab2CountBeforeUndo
    c.switchTab(to: "main", persist: false)
    let offerRemovedFromMain = !c.msgs.contains { $0.id == offerMsg.id }
    let undoNoteInMain = c.msgs.last?.role == .note && c.msgs.last?.text == "Undone: back on the board."
    check("sentBack updates originating background tab for both offer and typed Runway sends",
          tab2UntouchedByUndo && offerRemovedFromMain && undoNoteInMain)

    // Closing the originating tab before Undo must not leak the Undo note into the active tab.
    c.addTab()
    let closedTabID = c.activeTabID
    let closedOfferMsg = Msg(.greenlight, "Sent delta-offer to the Runway.")
    c.msgs.append(closedOfferMsg)
    c.offerSaid["offer-closed"] = closedOfferMsg.id
    c.runwaySendTab["offer-closed"] = (closedTabID, "local")
    c.sendAsking = "typed-closed"
    c.sendRead("send delta", "typed-closed", "Sent delta to the Runway.")
    c.closeTab(closedTabID)
    let activeCountAfterClose = c.msgs.count
    c.sentBack("offer-closed")
    c.sentBack("typed-closed")
    check("sentBack after closing originating tab does not leak Undo note into active tab",
          c.activeTabID != closedTabID && !c.tabExists(closedTabID, on: "local") && c.msgs.count == activeCountAfterClose)

    // 6. Tab reordering (primary host persistence, failure resync, secondary window local persistence, drag geometry)
    let reExec = ChatTabsExec()
    let reCore = Core(session: 0, executor: reExec)
    reCore.chatHost = "local"
    reCore.addTab(title: "Alpha")
    reCore.addTab(title: "Beta")
    check("setup creates three tabs in creation order", reCore.tabs.map(\.id) == ["main", "tab-1", "tab-2"])
    reCore.moveTab("tab-2", to: 0)
    check("primary moveTab reorders optimistically and persists shared order via chat_tabs.py reorder",
          reCore.tabs.map(\.id) == ["tab-2", "main", "tab-1"]
          && reExec.hostTabList.map(\.id) == ["tab-2", "main", "tab-1"]
          && reExec.runCalls.last?.cmd.contains("chat_tabs.py reorder 'tab-2' 'main' 'tab-1'") == true)
    reCore.moveTab("tab-2", by: 1)
    check("moveTab(by:) shifts tab one slot right and persists",
          reCore.tabs.map(\.id) == ["main", "tab-2", "tab-1"])
    // Failure on reorder rolls back to previous authoritative host order (even while offline)
    reExec.failReorder = true
    reCore.moveTab("tab-1", to: 0)
    check("failed host reorder rolls back to previous authoritative order",
          reCore.tabs.map(\.id) == ["main", "tab-2", "tab-1"]
          && reCore.hostTabs["local"]?.map(\.id) == ["main", "tab-2", "tab-1"])
    reExec.failReorder = false

    // Secondary window reorder stays local and fires onSecondaryTabsChanged
    var secReordered = 0
    let secRe = Core(session: 11, executor: reExec)
    secRe.onSecondaryTabsChanged = { secReordered += 1 }
    secRe.addTab(title: "Local A")
    secRe.addTab(title: "Local B")
    let callsBeforeSecReorder = reExec.runCalls.count
    secRe.moveTab("tab-2", to: 0)
    check("secondary window moveTab persists locally without calling host chat_tabs.py reorder",
          secRe.tabs.map(\.id) == ["tab-2", "main", "tab-1"]
          && reExec.runCalls.count == callsBeforeSecReorder
          && secReordered == 3)

    // Drag geometry helpers: targetIndex, siblingOffset, clampedTranslation
    let dragTabs = [
        ChatTabInfo.mainDefault(),
        ChatTabInfo(id: "tab-1", title: "Alpha", created: 1, updated: 1),
        ChatTabInfo(id: "tab-2", title: "Beta", created: 2, updated: 2),
    ]
    let dragFrames: [String: CGRect] = [
        "main": CGRect(x: 0, y: 0, width: 60, height: 24),
        "tab-1": CGRect(x: 64, y: 0, width: 60, height: 24),
        "tab-2": CGRect(x: 128, y: 0, width: 60, height: 24),
    ]
    check("ChatTabDrag computes targetIndex, siblingOffset, and clampedTranslation accurately",
          ChatTabDrag.targetIndex(for: "main", translationX: 70, tabs: dragTabs, frames: dragFrames) == 1
          && ChatTabDrag.targetIndex(for: "main", translationX: 140, tabs: dragTabs, frames: dragFrames) == 2
          && ChatTabDrag.targetIndex(for: "tab-2", translationX: -140, tabs: dragTabs, frames: dragFrames) == 0
          && ChatTabDrag.siblingOffset(at: 1, from: 0, target: 2, dragWidth: 60, spacing: 4) == -64
          && ChatTabDrag.siblingOffset(at: 0, from: 2, target: 0, dragWidth: 60, spacing: 4) == 64
          && ChatTabDrag.clampedTranslation(for: "main", raw: -999, tabs: dragTabs, frames: dragFrames) == -12
          && ChatTabDrag.clampedTranslation(for: "tab-2", raw: 999, tabs: dragTabs, frames: dragFrames) == 12)

    // Variable-width drag geometry: wide tab reaches narrow end tab, wellX aligns on rightward drag, cancel() sets latch
    let varFrames: [String: CGRect] = [
        "main": CGRect(x: 0, y: 0, width: 60, height: 24),
        "tab-1": CGRect(x: 64, y: 0, width: 160, height: 24),
    ]
    let varTabs = Array(dragTabs.prefix(2))
    let maxLeftDx = ChatTabDrag.clampedTranslation(for: "tab-1", raw: -999, tabs: varTabs, frames: varFrames)
    let dragState = ChatTabDrag()
    let startA = CGPoint(x: 20, y: 12)
    let startB = CGPoint(x: 90, y: 12)
    dragState.dragStart = startA
    dragState.draggingID = "main"
    dragState.cancel()
    check("variable-width ChatTabDrag reaches narrow ends, aligns rightward wellX, suppresses cancelled gesture, and recovers on next drag",
          ChatTabDrag.targetIndex(for: "tab-1", translationX: maxLeftDx, tabs: varTabs, frames: varFrames) == 0
          && ChatTabDrag.wellX(from: 0, target: 1, dragWidth: 60, targetFrame: varFrames["tab-1"]!) == 164
          && ChatTabDrag.wellX(from: 1, target: 0, dragWidth: 160, targetFrame: varFrames["main"]!) == 0
          && dragState.draggingID == nil
          && dragState.isCancelledGesture(startA)
          && !dragState.isCancelledGesture(startB)
          && dragState.cancelledStart == nil)
    dragState.dragStart = startA
    dragState.draggingID = "main"
    dragState.cancel()
    dragState.clearCancelledIfReleased(pressedMouseButtons: 1)
    let keptWhileHeld = dragState.cancelledStart == startA && dragState.isCancelledGesture(startA)
    dragState.clearCancelledIfReleased(pressedMouseButtons: 0)
    let clearedWhenReleased = dragState.cancelledStart == nil && !dragState.isCancelledGesture(startA)
    dragState.dragStart = startA
    dragState.draggingID = "main"
    dragState.cancel()
    dragState.clearCancelledIfReleased(pressedMouseButtons: 2)
    check("clearCancelledIfReleased preserves cancel latch while primary button is held and clears it once released",
          keptWhileHeld && clearedWhenReleased && dragState.cancelledStart == nil)

    // Overlapping Mac reorders serialize per host, roll back to last acknowledged order on double failure, and keep committed order on success+failure
    let serExec = ChatTabsExec()
    let serCore = Core(session: 0, executor: serExec)
    serCore.chatHost = "local"
    serCore.addTab(title: "One")
    serCore.addTab(title: "Two")
    serExec.deferReorders = true
    let reorderCountBefore = serExec.runCalls.count
    serCore.moveTab("tab-2", to: 0)
    serCore.moveTab("tab-1", to: 0)
    check("overlapping moveTab queues second reorder until first finishes",
          serExec.runCalls.count == reorderCountBefore + 1
          && serExec.deferredReorderFinishes.count == 1)
    serExec.deferredReorderFinishes.removeFirst()()
    check("second queued reorder dispatches after first completes and persists latest order",
          serExec.runCalls.count == reorderCountBefore + 2
          && serExec.deferredReorderFinishes.count == 1)
    serExec.deferredReorderFinishes.removeFirst()()
    check("serialized reorders settle on latest order",
          serCore.tabs.map(\.id) == ["tab-1", "tab-2", "main"])
    // Double failure: A -> B -> C where both fail rolls back to A (last acknowledged)
    serExec.failReorder = true
    serCore.moveTab("main", to: 0)     // B: [main, tab-1, tab-2]
    serCore.moveTab("tab-2", to: 0)    // C: [tab-2, main, tab-1]
    serExec.deferredReorderFinishes.removeFirst()()
    serExec.deferredReorderFinishes.removeFirst()()
    check("consecutive failed overlapping reorders roll back to last acknowledged order",
          serCore.tabs.map(\.id) == ["tab-1", "tab-2", "main"])
    // Success followed by failure: A -> B succeeds, B -> C fails -> rolls back to B
    serExec.failReorder = false
    serCore.moveTab("main", to: 0)     // B: [main, tab-1, tab-2]
    serCore.moveTab("tab-2", to: 0)    // C: [tab-2, main, tab-1]
    serExec.deferredReorderFinishes.removeFirst()()  // B succeeds
    serExec.failReorder = true
    serExec.deferredReorderFinishes.removeFirst()()  // C fails
    serExec.failReorder = false
    check("success then failed overlapping reorder rolls back to the committed intermediate order",
          serCore.tabs.map(\.id) == ["main", "tab-1", "tab-2"])

    // 7. Fork tab: copies visible history (sanitized) beside source tab and runs host fork / secondary fork-dir
    let fkExec = ChatTabsExec()
    let fkCore = Core(session: 0, executor: fkExec)
    fkCore.chatHost = "local"
    let fkUser = Msg(.you, "Investigate auth bug")
    let fkReply = Msg(.greenlight, "Should we patch token refresh?")
    fkReply.asksPlainly = true
    fkReply.options = ["Patch", "Skip"]
    fkCore.msgs = [fkUser, fkReply]
    fkCore.forkTab("main")
    check("primary forkTab inserts forked tab beside source, copies history without stale options/asksPlainly, and switches to it",
          fkCore.tabs.map(\.id) == ["main", "tab-1"]
          && fkCore.tabs[1].title == "Main (fork)"
          && fkCore.activeTabID == "tab-1"
          && fkCore.msgs.map(\.text) == ["Investigate auth bug", "Should we patch token refresh?"]
          && fkCore.msgs.last?.asksPlainly == false && fkCore.msgs.last?.options.isEmpty == true
          && !fkCore.tabHasOpenQuestion("tab-1") && fkCore.tabHasOpenQuestion("main")
          && fkExec.runCalls.last?.cmd.contains("chat_tabs.py fork 'main'") == true)
    // Secondary window forkTab waits for fork-dir, copies history locally, and refuses on failure
    var secForkSaved = 0
    let secFk = Core(session: 12, executor: fkExec)
    secFk.onSecondaryTabsChanged = { secForkSaved += 1 }
    secFk.msgs = [Msg(.you, "Secondary context"), Msg(.greenlight, "Secondary reply")]
    secFk.forkTab("main")
    check("secondary window forkTab copies visible history, places beside main, and calls chat_tabs.py fork-dir",
          secFk.tabs.map(\.id) == ["main", "tab-1"]
          && secFk.activeTabID == "tab-1"
          && secFk.msgs.map(\.text) == ["Secondary context", "Secondary reply"]
          && secForkSaved == 1
          && fkExec.runCalls.last?.cmd.contains("chat_tabs.py fork-dir 'chat-12' 'chat-12-tab-1'") == true)
    fkExec.failForkDir = true
    secFk.forkTab("main")
    fkExec.failForkDir = false
    check("secondary window forkTab does not create tab when fork-dir fails",
          secFk.tabs.map(\.id) == ["main", "tab-1"] && secFk.msgs.last?.role == .note)
    // Closing secondary window while fork-dir is in flight cleans up the copied host directory (even after Core deallocates)
    fkExec.deferForkDir = true
    let callsBeforeCloseFork = fkExec.runCalls.count
    secFk.forkTab("main")
    secFk.closed = true
    fkExec.deferredForkDirFinishes.removeFirst()()
    check("closing secondary window during fork-dir cleans up the copied host directory",
          fkExec.runCalls[callsBeforeCloseFork...].contains(where: { $0.cmd.contains("chat-12-tab-3") && $0.cmd.contains("rm -rf") }))
    let callsBeforeDeallocFork = fkExec.runCalls.count
    do {
        let ephemeralSec = Core(session: 13, executor: fkExec)
        ephemeralSec.forkTab("main")
    }
    fkExec.deferredForkDirFinishes.removeFirst()()
    fkExec.deferForkDir = false
    check("deallocating secondary Core mid fork-dir still cleans up the copied host directory",
          fkExec.runCalls[callsBeforeDeallocFork...].contains(where: { $0.cmd.contains("chat-13-tab-1") && $0.cmd.contains("rm -rf") }))

    // Cross-device fork: meetTabs with forked_from copies local Mac transcript even for reordered nested forks,
    // and rejects malformed snapshots with duplicate tab IDs without crashing or advancing tabsRevByHost
    let xdCore = Core(session: 0, executor: ChatTabsExec())
    xdCore.chatHost = "local"
    xdCore.msgs = [Msg(.you, "From Mac"), Msg(.greenlight, "Mac answer")]
    xdCore.meetTabs([
        ChatTabInfo.mainDefault(),
        ChatTabInfo(id: "main", title: "Dup", created: 1, updated: 1),
    ], rev: 99, from: "local")
    check("meetTabs rejects duplicate tab IDs without crashing or advancing revision",
          xdCore.tabs.map(\.id) == ["main"] && (xdCore.tabsRevByHost["local"] ?? 0) == 0)
    xdCore.meetTabs([
        ChatTabInfo(id: "tab-8", title: "Nested (fork)", created: 2, updated: 2, forked_from: "tab-7"),
        ChatTabInfo(id: "tab-7", title: "Main (fork)", created: 1, updated: 1, forked_from: "main"),
        ChatTabInfo.mainDefault(),
    ], rev: 2, from: "local")
    xdCore.switchTab(to: "tab-7")
    let t7Msgs = xdCore.msgs.map(\.text)
    xdCore.switchTab(to: "tab-8")
    let t8Msgs = xdCore.msgs.map(\.text)
    check("meetTabs with forked_from copies local Mac transcript in parent-first order for reordered nested forks",
          t7Msgs == ["From Mac", "Mac answer"] && t8Msgs == ["From Mac", "Mac answer"])
    xdCore.persistQ.sync {}
    try? FileManager.default.removeItem(at: xdCore.tabTranscriptFile(for: "tab-7", on: "local"))
    try? FileManager.default.removeItem(at: xdCore.tabTranscriptFile(for: "tab-8", on: "local"))

    // 8. Background tab with unanswered plain question highlights immediately after relaunch / host switch (before opening it)
    let bgQExec = ChatTabsExec()
    let bgQ = Core(session: 0, executor: bgQExec)
    bgQ.chatHost = "local"
    let savedPlain = Msg(.greenlight, "Should I merge now?")
    savedPlain.asksPlainly = true
    let savedUrl = bgQ.tabTranscriptFile(for: "tab-9", on: "local")
    bgQ.saveTabTranscript([savedPlain], to: savedUrl)
    bgQ.persistQ.sync {}
    bgQ.meetTabs([ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-9", title: "Saved Q", created: 1, updated: 1)], rev: 1, from: "local")
    check("background tab with saved plain question highlights immediately after meetTabs without opening it",
          bgQ.activeTabID == "main" && bgQ.tabHasOpenQuestion("tab-9"))
    // Trailing informational note does NOT clear unanswered plain-question highlight
    bgQ.switchTab(to: "tab-9")
    bgQ.msgs.append(Msg(.note, "Switched model"))
    check("informational note does not clear unanswered plain-question highlight",
          bgQ.tabHasOpenQuestion("tab-9"))
    // Answering/clearing removes highlight
    bgQ.msgs.append(Msg(.you, "Yes, merge it"))
    check("answering plain question clears open-question highlight on tab",
          !bgQ.tabHasOpenQuestion("tab-9"))
    bgQ.persistQ.sync {}
    try? FileManager.default.removeItem(at: savedUrl)

    // 9. ChatTabStrip renders cleanly in Default (light & dark) and Phosphor, including highlighted asking tabs
    let origLook = chatLookId
    let origApp = ud.string(forKey: "appearance")
    defer {
        chatLookId = origLook
        if let origApp { ud.set(origApp, forKey: "appearance") } else { ud.removeObject(forKey: "appearance") }
    }
    let askRender = Msg(.greenlight, "Pick a branch?")
    askRender.asksPlainly = true
    c.msgs.append(askRender)
    var renderedAll = true
    for (look, appMode) in [("default", "light"), ("default", "dark"), ("phosphor", "dark")] {
        chatLookId = look
        ud.set(appMode, forKey: "appearance")
        c.look += 1
        let hosting = NSHostingView(rootView: ChatTabStrip(c: c).frame(width: 360, height: 36))
        hosting.frame = NSRect(x: 0, y: 0, width: 360, height: 36)
        hosting.layoutSubtreeIfNeeded()
        if hosting.fittingSize.width <= 0 { renderedAll = false }
    }
    check("ChatTabStrip renders highlighted asking tabs in Default light/dark and Phosphor", renderedAll)
}
