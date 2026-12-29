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
          && tabCmd.contains(expectedTabDir)
          && win2Main.contains("chat-2 ")
          && win2Tab.contains("chat-2-tab-1"))

    // 2. Primary Core: add tab via host, pending answer stays in asked tab, badges update, authoritative close
    final class ChatTabsExec: RemoteExecutor {
        var tabCounter = 1
        var rev = 0
        var failClose = false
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

    // Authoritative close: failed close RPC preserves tab-1 locally; stale rev meetTabs never deletes newer tab
    mockExec.failClose = true
    c.closeTab("tab-1")
    check("failed closeTab preserves tab-1 locally instead of destroying state",
          c.tabs.map(\.id) == ["main", "tab-1"] && c.activeTabID == "tab-1")
    mockExec.failClose = false
    let curRev = mockExec.rev
    c.meetTabs([ChatTabInfo.mainDefault()], rev: max(1, curRev - 1), from: "local")
    check("stale lower-rev meetTabs snapshot does not tear down live tab-1",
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

    // 4. Secondary Center window keeps window-local tabs, restores on relaunch, and closeAllSecondaryTabs restores Main
    let win2 = Core(session: 3, executor: mockExec)
    win2.addTab(title: "Window 3 side tab")
    check("secondary Center window keeps window-local tabs without touching primary host tabs",
          win2.tabs.map(\.id) == ["main", "tab-1"] && win2.activeTabID == "tab-1"
          && c.tabs.map(\.id) == ["main"])
    let savedTabs = win2.tabs, savedNext = win2.localNextTab
    let win2Reopened = Core(session: 3, executor: mockExec)
    win2Reopened.restoreSecondaryTabs(savedTabs, nextTab: savedNext, active: "tab-1")
    win2Reopened.addTab(title: "Third tab")
    check("reopened secondary window preserves localNextTab and never reuses tab-1",
          win2Reopened.tabs.map(\.id) == ["main", "tab-1", "tab-2"] && win2Reopened.activeTabID == "tab-2")
    win2Reopened.closeAllSecondaryTabs()
    check("closeAllSecondaryTabs restores Main active before closeL1 stops Main",
          win2Reopened.activeTabID == "main" && win2Reopened.tabs.map(\.id) == ["main"])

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
    c.voice.on = false
    c.voice.isLive = false

    // Clean up test pending turns keys
    ud.removeObject(forKey: c.pendingTurnsKey)
    ud.removeObject(forKey: c.lostTurnsKey)

    // 6. ChatTabStrip renders cleanly in Default (light & dark) and Phosphor
    let origLook = chatLookId
    let origApp = ud.string(forKey: "appearance")
    defer {
        chatLookId = origLook
        if let origApp { ud.set(origApp, forKey: "appearance") } else { ud.removeObject(forKey: "appearance") }
    }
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
    check("ChatTabStrip renders in Default light/dark and Phosphor", renderedAll)
}
