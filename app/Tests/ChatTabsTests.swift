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

    // 2. Primary Core: add tab via host, pending answer stays in asked tab, badges update, close tab
    final class ChatTabsExec: RemoteExecutor {
        var tabCounter = 1
        var hostTabList: [ChatTabInfo] = [ChatTabInfo.mainDefault()]
        var runStreams: [(cmd: String, onLine: (String) -> Void, onFinish: (RPCResult) -> Void)] = []

        @discardableResult
        func run(_ remote: String, on h: String, stdin: String, mux: Bool,
                 onFinish: @escaping (RPCResult) -> Void) -> Process {
            if remote.contains("chat_tabs.py add") {
                let id = "tab-\(tabCounter)"; tabCounter += 1
                let now = Date().timeIntervalSince1970
                let t = ChatTabInfo(id: id, title: ChatTabInfo.defaultTitle(for: id), created: now, updated: now)
                hostTabList.append(t)
                let obj: [String: Any] = [
                    "ok": true,
                    "tab": ["id": t.id, "title": t.title, "created": t.created, "updated": t.updated],
                    "tabs": hostTabList.map { ["id": $0.id, "title": $0.title, "created": $0.created, "updated": $0.updated] },
                ]
                let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data()
                onFinish(RPCResult(stdout: String(decoding: data, as: UTF8.self), stderrTail: "", exitCode: 0))
                return Process()
            }
            if remote.contains("chat_tabs.py close") {
                if let range = remote.range(of: "tab-") {
                    let tail = String(remote[range.lowerBound...]).split(whereSeparator: { !$0.isLetter && !$0.isNumber && $0 != "-" }).first.map(String.init) ?? ""
                    hostTabList.removeAll { $0.id == tail }
                }
                let obj: [String: Any] = [
                    "ok": true,
                    "tabs": hostTabList.map { ["id": $0.id, "title": $0.title, "created": $0.created, "updated": $0.updated] },
                ]
                let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data()
                onFinish(RPCResult(stdout: String(decoding: data, as: UTF8.self), stderrTail: "", exitCode: 0))
                return Process()
            }
            onFinish(RPCResult(stdout: "{}", stderrTail: "", exitCode: 0))
            return Process()
        }

        @discardableResult
        func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                    onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                    onFinish: @escaping (RPCResult) -> Void) -> Process {
            runStreams.append((remote, onLine, onFinish))
            return Process()
        }
    }

    let mockExec = ChatTabsExec()
    let c = Core(session: 0, executor: mockExec)
    c.chatHost = "local"
    c.tabs = [ChatTabInfo.mainDefault()]
    c.hostTabs["local"] = c.tabs
    c.msgs = [Msg(.you, "Existing main prompt"), Msg(.greenlight, "Existing main reply")]

    // Add second tab -> switches to tab-1 while main transcript stays intact
    c.addTab()
    check("addTab adds tab-1 and switches to it while preserving main",
          c.tabs.map(\.id) == ["main", "tab-1"] && c.activeTabID == "tab-1"
          && c.shown.isEmpty && c.tabStates[c.tabStateKey("main")]?.msgs.last?.text == "Existing main reply")

    // Ask Chief in tab-1, then switch back to main BEFORE the reply finishes
    c.send("Check deploy status")
    check("sending in tab-1 auto-titles tab-1 and starts its run",
          c.tabs.first(where: { $0.id == "tab-1" })?.title == "Check deploy status"
          && c.run != nil && mockExec.runStreams.count == 1 && mockExec.runStreams[0].cmd.contains(expectedTabDir))

    c.switchTab(to: "main")
    check("switching to main while tab-1 runs leaves tab-1 running and restores main",
          c.activeTabID == "main" && c.run == nil && c.tabIsRunning("tab-1")
          && c.msgs.last?.text == "Existing main reply")

    // Now tab-1's reply arrives with an open question while user is looking at main!
    mockExec.runStreams[0].onLine(#"{"e":"done","ok":true,"text":"Deploy failed.\nOptions: Retry | Skip","context":120,"window":200000,"question_status":"saved","question_id":"q-tab1"}"#)
    check("pending answer lands in tab-1, never main, and lights up tab-1 badges",
          c.msgs.last?.text == "Existing main reply"
          && c.tabStates[c.tabStateKey("tab-1")]?.msgs.last?.text == "Deploy failed."
          && !c.tabIsRunning("tab-1")
          && c.tabHasOpenQuestion("tab-1")
          && c.tabHasNewAnswer("tab-1")
          && !c.tabHasOpenQuestion("main"))

    // Answering tab-1's open question while main is active routes the answer to tab-1!
    if let qTab1 = c.questions.first(where: { $0.decisionID == "q-tab1" }) {
        c.answer(qTab1, "Retry")
    }
    check("answering a background tab question sends the turn to that tab, not the active tab",
          c.activeTabID == "main"
          && c.msgs.last?.text == "Existing main reply"
          && mockExec.runStreams.count == 2 && mockExec.runStreams[1].cmd.contains(expectedTabDir)
          && c.tabIsRunning("tab-1"))
    mockExec.runStreams[1].onLine(#"{"e":"done","ok":true,"text":"Retried deploy.","context":150,"window":200000}"#)
    check("second background reply lands in tab-1 with new-answer badge and no open question",
          c.tabStates[c.tabStateKey("tab-1")]?.msgs.last?.text == "Retried deploy."
          && !c.tabHasOpenQuestion("tab-1")
          && c.tabHasNewAnswer("tab-1"))

    // Switching to tab-1 clears new-answer badge and shows its replies
    c.switchTab(to: "tab-1")
    check("switching to tab-1 clears new-answer badge and shows its conversation",
          !c.tabHasNewAnswer("tab-1") && c.msgs.last?.text == "Retried deploy.")

    // Close tab-1 -> switches back to main and removes tab-1
    c.closeTab("tab-1")
    check("closeTab switches back to main and removes tab-1",
          c.activeTabID == "main" && c.tabs.map(\.id) == ["main"])

    // 3. Per-host tab sets: host A and host B keep separate tabs
    c.meetTabs([ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-9", title: "Server tab", created: 1, updated: 1)], from: "devbox")
    c.switchTabsHost(from: "local", to: "devbox")
    c.chatHost = "devbox"
    check("each host keeps its own set of tabs",
          c.tabs.map(\.id) == ["main", "tab-9"])
    c.switchTabsHost(from: "devbox", to: "local")
    c.chatHost = "local"
    check("switching back to local restores local's tabs",
          c.tabs.map(\.id) == ["main"])

    // 4. Secondary Center window keeps its own window-local tabs isolated from host shared tabs
    let win2 = Core(session: 3, executor: mockExec)
    win2.addTab(title: "Window 3 side tab")
    check("secondary Center window keeps window-local tabs without touching primary host tabs",
          win2.tabs.map(\.id) == ["main", "tab-1"] && win2.activeTabID == "tab-1"
          && c.tabs.map(\.id) == ["main"])

    // 5. Live voice tab switch protocol payloads (OpenAI GPT-Live & Gemini Live)
    let openAISwitch = LiveAPI.openAI.switchTab("deleg_123", "Deploy check")
    let openAINoDeleg = LiveAPI.openAI.switchTab(nil, "Deploy check")
    let geminiSwitch = LiveAPI.gemini.switchTab(nil, "Deploy check")
    check("LiveAPI.switchTab builds valid protocol notices for OpenAI and Gemini",
          (openAISwitch?["type"] as? String) == "session.instructions.append"
          && (openAISwitch?["delegation_id"] as? String) == "deleg_123"
          && ((openAISwitch?["content"] as? String)?.contains("Deploy check") == true)
          && openAINoDeleg == nil
          && (((geminiSwitch?["clientContent"] as? [String: Any])?["turnComplete"] as? Bool) == false))

    // Switching tabs during an active Voice session keeps Voice connected without hanging up
    c.voice.on = true
    c.voice.isLive = true
    c.voice.live.api = LiveAPI.gemini
    c.voice.calls = ["call-old"]
    c.meetTabs([ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-2", title: "Release", created: 2, updated: 2)], from: "local")
    c.switchTab(to: "tab-2")
    check("switching tabs while Voice is on keeps voice connected and clears old calls",
          c.voice.on && c.voice.calls.isEmpty && c.activeTabID == "tab-2")

    // Chief selecting/renaming/closing tabs via outbox (`chat_tab_select` + `chat_tabs`) switches Mac & live voice too
    c.voice.calls = ["call-tab2"]
    c.meetTabs([ChatTabInfo.mainDefault(), ChatTabInfo(id: "tab-2", title: "Renamed by Chief", created: 2, updated: 3)], from: "local")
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
