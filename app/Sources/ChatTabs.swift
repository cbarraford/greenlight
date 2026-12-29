import AppKit
import Foundation
import SwiftUI

/// Metadata for one shared Chief chat tab (persisted on the host in `chat-tabs.json` by `scripts/chat_tabs.py`).
struct ChatTabInfo: Codable, Equatable, Identifiable {
    let id: String
    var title: String
    var created: Double
    var updated: Double

    static let mainID = "main"
    static let maxTabs = 12
    static let maxTitle = 40
    static let autoTitleMax = 24

    static func mainDefault() -> ChatTabInfo {
        let now = Date().timeIntervalSince1970
        return ChatTabInfo(id: mainID, title: "Main", created: now, updated: now)
    }

    static func defaultTitle(for id: String) -> String {
        if id == mainID { return "Main" }
        if id.hasPrefix("tab-"), let n = Int(id.dropFirst(4)) { return "Tab \(n + 1)" }
        return "Main"
    }

    static func autoTitle(from text: String) -> String? {
        let firstLine = text.components(separatedBy: .newlines).first { !$0.trimmingCharacters(in: .whitespaces).isEmpty } ?? ""
        let collapsed = firstLine.unicodeScalars.map { CharacterSet.controlCharacters.contains($0) ? " " : String($0) }.joined()
            .split(whereSeparator: \.isWhitespace).joined(separator: " ")
        guard !collapsed.isEmpty else { return nil }
        if collapsed.count <= autoTitleMax { return collapsed }
        var cut = String(collapsed.prefix(autoTitleMax - 1)).trimmingCharacters(in: .whitespaces)
        if let space = cut.lastIndex(of: " "), cut.distance(from: cut.startIndex, to: space) > 10 {
            cut = String(cut[..<space]).trimmingCharacters(in: .whitespaces)
        }
        return cut + "…"
    }
}

/// Per-tab conversation state held by `Core` while a tab is in the background.
final class ChatTabState {
    let id: String
    let hostKey: String
    var msgs: [Msg]
    var run: Run?
    var proc: Process?
    var queue: [Core.Queued] = []
    var input: String = ""
    var files: [ChatFile] = []
    var refused: [String] = []
    var fileNote: String = ""
    var attached: [Attached] = []
    var context: Int = 0
    var window: Int = 0
    var tps: Double = 0
    var lastTps: Double = 0
    var outTok: Int = 0
    var savedScroll: Core.ChatScrollSnap?
    var focusSent: String = ""
    var doneSince: [String] = []
    var clearingByHost: [String: Int] = [:]
    var chatEpoch: Int = 0
    var unreadAnswer: Bool = false
    var autoTitled: Bool = false
    var dirtyTranscript: Bool = false

    init(id: String, hostKey: String, msgs: [Msg]) {
        self.id = id
        self.hostKey = hostKey
        self.msgs = msgs
    }
}

struct ChatTabSelect: Codable, Equatable { let id: String; let seq: Int }
private struct ChatTabsListReply: Decodable { let tabs: [ChatTabInfo]; let selected: String?; let select_seq: Int? }
private struct ChatTabAddReply: Decodable { let ok: Bool; let tab: ChatTabInfo?; let tabs: [ChatTabInfo]?; let selected: String?; let select_seq: Int?; let error: String? }
private struct ChatTabCloseReply: Decodable { let ok: Bool; let tabs: [ChatTabInfo]?; let selected: String?; let select_seq: Int?; let error: String? }

extension Core {
    func tabStateKey(_ tabID: String, on h: String? = nil) -> String {
        let target = hostNorm(h ?? chatHost)
        return session > 0 ? "l1:\(session):\(tabID)" : "\(target):\(tabID)"
    }

    func tabTranscriptFile(for tabID: String, on h: String? = nil) -> URL {
        let target = h ?? chatHost
        if session > 0 {
            return tabID == ChatTabInfo.mainID ? transcriptFile : support.appendingPathComponent("transcript-\(session)-\(tabID).json")
        }
        if tabID == ChatTabInfo.mainID && sameHost(target, host) { return transcriptFile }
        let safeHost = hostNorm(target).map { $0.isLetter || $0.isNumber || $0 == "-" || $0 == "_" ? String($0) : "_" }.joined()
        return support.appendingPathComponent("transcript-\(safeHost)-\(tabID).json")
    }

    func currentTranscriptFile() -> URL { tabTranscriptFile(for: activeTabID, on: chatHost) }

    func currentTabTitle() -> String {
        tabs.first(where: { $0.id == activeTabID })?.title ?? ChatTabInfo.defaultTitle(for: activeTabID)
    }

    func loadTabMsgs(for tabID: String, on h: String) -> [Msg] {
        let url = tabTranscriptFile(for: tabID, on: h)
        if let saved = try? JSONDecoder().decode([Msg.Saved].self, from: Data(contentsOf: url)) {
            return saved.map(Msg.init)
        }
        return [Msg(.note, "Ask me anything about your workspaces.")]
    }

    func saveTabTranscript(_ msgs: [Msg], to url: URL) {
        let snapshot = msgs.suffix(300).map(\.saved)
        if unittest {
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? JSONEncoder().encode(snapshot).write(to: url, options: .atomic)
            return
        }
        persistQ.async {
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? JSONEncoder().encode(snapshot).write(to: url, options: .atomic)
        }
    }

    func ensureTabState(_ tabID: String, on h: String? = nil) -> ChatTabState {
        let target = h ?? chatHost
        let key = tabStateKey(tabID, on: target)
        if let existing = tabStates[key] { return existing }
        let loaded = ChatTabState(id: tabID, hostKey: hostNorm(target), msgs: loadTabMsgs(for: tabID, on: target))
        tabStates[key] = loaded
        return loaded
    }

    func snapshotActiveTab(on h: String? = nil) {
        let target = h ?? chatHost
        let state = ensureTabState(activeTabID, on: target)
        state.msgs = msgs
        state.run = run
        state.proc = proc
        state.queue = queue
        state.input = input
        state.files = files
        state.refused = refused
        state.fileNote = fileNote
        state.attached = attached
        state.context = context
        state.window = window
        state.tps = tps
        state.lastTps = lastTps
        state.outTok = outTok
        state.savedScroll = savedScroll
        state.focusSent = focusSent
        state.doneSince = doneSince
        state.clearingByHost = clearingByHost
        state.chatEpoch = chatEpoch
    }

    func restoreActiveTab(_ tabID: String, on h: String? = nil) {
        let target = h ?? chatHost
        activeTabID = tabID
        let state = ensureTabState(tabID, on: target)
        state.unreadAnswer = false
        switchingTabs = true
        defer { switchingTabs = false }
        msgs = state.msgs
        run = state.run
        proc = state.proc
        queue = state.queue
        input = state.input
        files = state.files
        refused = state.refused
        fileNote = state.fileNote
        attached = state.attached
        context = state.context
        window = state.window
        tps = state.tps
        lastTps = state.lastTps
        outTok = state.outTok
        savedScroll = state.savedScroll
        focusSent = state.focusSent
        doneSince = state.doneSince
        clearingByHost = state.clearingByHost
        chatEpoch = state.chatEpoch
        questionCache = nil
        canvas.reset()
        tabsRev &+= 1
    }

    /// Switch to another Chief chat tab without dropping pending turns or hanging up live voice mode.
    func switchTab(to id: String) {
        guard id != activeTabID, let target = tabs.first(where: { $0.id == id }) else { return }
        let oldHost = chatHost
        flushActiveTabBuffers()
        snapshotActiveTab(on: oldHost)
        restoreActiveTab(id, on: oldHost)
        activeTabByHost[hostNorm(oldHost)] = id
        if voice.on { voice.switchTab(to: target.title) }
    }

    func flushActiveTabBuffers() {
        if let w = transcriptSaveWork {
            w.cancel(); transcriptSaveWork = nil
            saveTabTranscript(msgs, to: currentTranscriptFile())
        }
        if let w = draftSaveWork { w.cancel(); draftSaveWork = nil }
        if let w = scrollSaveWork { w.cancel(); scrollSaveWork = nil }
    }

    /// Add a new Chief chat tab (host-shared on primary window, window-local on secondary L1 windows).
    func addTab(title: String? = nil) {
        guard tabs.count < ChatTabInfo.maxTabs, !addingTab else { return }
        if session > 0 {
            let tid = "tab-\(localNextTab)"
            localNextTab += 1
            let now = Date().timeIntervalSince1970
            let label = title?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty ?? ChatTabInfo.defaultTitle(for: tid)
            let info = ChatTabInfo(id: tid, title: String(label.prefix(ChatTabInfo.maxTitle)), created: now, updated: now)
            tabs.append(info)
            tabsRev &+= 1
            switchTab(to: tid)
            return
        }
        let targetHost = chatHost
        addingTab = true
        let titleArg = title.flatMap { $0.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty }.map { " --title \(shellQuote($0))" } ?? ""
        executor.run("\(pyCmd(on: targetHost))/chat_tabs.py add\(titleArg)", on: targetHost) { [weak self] r in
            guard let self else { return }
            self.addingTab = false
            if r.succeeded, let reply = r.decode(ChatTabAddReply.self), reply.ok, let newTab = reply.tab {
                if let list = reply.tabs, !list.isEmpty { self.meetTabs(list, from: targetHost) }
                else if sameHost(targetHost, self.chatHost), !self.tabs.contains(where: { $0.id == newTab.id }) {
                    self.tabs.append(newTab)
                    self.hostTabs[hostNorm(targetHost)] = self.tabs
                }
                if sameHost(targetHost, self.chatHost) { self.switchTab(to: newTab.id) }
            }
        }
    }

    /// Close a Chief chat tab, stopping any running turn and cleaning up its conversation.
    func closeTab(_ id: String) {
        guard tabs.count > 1, let idx = tabs.firstIndex(where: { $0.id == id }) else { return }
        let targetHost = chatHost
        if id == activeTabID {
            let fallback = tabs[idx > 0 ? idx - 1 : 1].id
            switchTab(to: fallback)
        }
        teardownTabState(id, on: targetHost)
        tabs.removeAll { $0.id == id }
        if session == 0 { hostTabs[hostNorm(targetHost)] = tabs }
        tabsRev &+= 1
        if session > 0 {
            let p = hostPaths(for: targetHost)
            let dir = chatDirName(session: session, tab: id)
            executor.run("\(chief(on: targetHost, tab: id)) stop; \(chief(on: targetHost, tab: id)) new; cd \(shellPath(p.home)) && rm -rf \(shellQuote(dir))", on: targetHost)
        } else {
            executor.run("\(pyCmd(on: targetHost))/chat_tabs.py close \(shellQuote(id))", on: targetHost) { [weak self] r in
                guard let self, r.succeeded, let reply = r.decode(ChatTabCloseReply.self), let list = reply.tabs, !list.isEmpty else { return }
                self.meetTabs(list, from: targetHost)
            }
        }
    }

    func teardownTabState(_ id: String, on h: String) {
        let key = tabStateKey(id, on: h)
        if let state = tabStates.removeValue(forKey: key) {
            if let a = state.run?.answering {
                let owner = a.owner ?? self
                if a.recorded || a.owner == nil { owner.settleAnswer(a.q.id) }
                else { owner.answerBack(a.q, a.text, "failed", "tab closed before sending") }
            }
            for q in state.queue {
                if let a = q.answering {
                    let owner = a.owner ?? self
                    if a.recorded || a.owner == nil { owner.settleAnswer(a.q.id) }
                    else { owner.answerBack(a.q, a.text, "failed", "tab closed before sending") }
                }
            }
            state.queue = []
            state.proc?.terminate(); state.proc = nil
            state.run = nil
        }
        let url = tabTranscriptFile(for: id, on: h)
        if url != transcriptFile { try? FileManager.default.removeItem(at: url) }
        let removed = questions.contains { !$0.ping && $0.answer == nil && ($0.tabID ?? ChatTabInfo.mainID) == id && sameHost(askedOn($0), h) }
        questions.removeAll { !$0.ping && $0.answer == nil && ($0.tabID ?? ChatTabInfo.mainID) == id && sameHost(askedOn($0), h) }
        if removed { onQuestionsChanged() }
    }

    /// Clean up all extra window-local tabs when a secondary Center window closes (`closeL1`).
    func closeAllSecondaryTabs() {
        guard session > 0 else { return }
        for t in tabs where t.id != ChatTabInfo.mainID {
            teardownTabState(t.id, on: chatHost)
            let p = hostPaths(for: chatHost)
            let dir = chatDirName(session: session, tab: t.id)
            executor.run("\(chief(on: chatHost, tab: t.id)) stop; \(chief(on: chatHost, tab: t.id)) new; cd \(shellPath(p.home)) && rm -rf \(shellQuote(dir))", on: chatHost)
        }
    }

    /// Fetch the host's shared tab list (called on outbox `#start` and host switches, primary window only).
    func syncTabs(with h: String) {
        guard session == 0, !unittest else { return }
        executor.run("\(pyCmd(on: h))/chat_tabs.py list", on: h) { [weak self] r in
            guard let self, r.succeeded, let reply = r.decode(ChatTabsListReply.self), !reply.tabs.isEmpty else { return }
            let hk = hostNorm(h)
            let firstSync = self.tabSelectSeqByHost[hk] == nil
            self.meetTabs(reply.tabs, from: h)
            if let seq = reply.select_seq {
                if firstSync {
                    self.tabSelectSeqByHost[hk] = seq
                } else if let sel = reply.selected {
                    self.meetTabSelection(ChatTabSelect(id: sel, seq: seq), from: h)
                }
            }
        }
    }

    /// Apply a Chief-initiated tab selection (`chat_tabs.py select` / `add --select`) from host `h`.
    func meetTabSelection(_ sel: ChatTabSelect, from h: String) {
        guard session == 0 else { return }
        let hk = hostNorm(h)
        guard sel.seq > (tabSelectSeqByHost[hk] ?? 0) else { return }
        tabSelectSeqByHost[hk] = sel.seq
        activeTabByHost[hk] = sel.id
        guard sameHost(h, chatHost), tabs.contains(where: { $0.id == sel.id }) else { return }
        if sel.id != activeTabID { switchTab(to: sel.id) }
    }

    /// Apply a shared tab list received from host `h` (from `chat_tabs.py list` or outbox `{"chat_tabs": ...}`).
    func meetTabs(_ incoming: [ChatTabInfo], from h: String) {
        guard session == 0, !incoming.isEmpty else { return }
        let hk = hostNorm(h)
        let oldIDs = Set((hostTabs[hk] ?? [ChatTabInfo.mainDefault()]).map(\.id))
        let newIDs = Set(incoming.map(\.id))
        hostTabs[hk] = incoming
        for gone in oldIDs.subtracting(newIDs) where gone != activeTabID || !sameHost(h, chatHost) {
            teardownTabState(gone, on: h)
        }
        guard sameHost(h, chatHost) else { return }
        tabs = incoming
        if !newIDs.contains(activeTabID), let first = incoming.first {
            let gone = activeTabID
            flushActiveTabBuffers()
            snapshotActiveTab(on: h)
            restoreActiveTab(first.id, on: h)
            teardownTabState(gone, on: h)
            activeTabByHost[hk] = first.id
            if voice.on { voice.switchTab(to: first.title) }
        }
        tabsRev &+= 1
    }

    /// Swap the visible tab set when `chatHost` changes (each host keeps its own set of tabs).
    func switchTabsHost(from oldHost: String, to newHost: String) {
        guard session == 0, !sameHost(oldHost, newHost) else { return }
        flushActiveTabBuffers()
        snapshotActiveTab(on: oldHost)
        activeTabByHost[hostNorm(oldHost)] = activeTabID
        let newKey = hostNorm(newHost)
        let list = hostTabs[newKey] ?? [ChatTabInfo.mainDefault()]
        hostTabs[newKey] = list
        tabs = list
        let pick = activeTabByHost[newKey].flatMap { id in list.contains(where: { $0.id == id }) ? id : nil } ?? list[0].id
        restoreActiveTab(pick, on: newHost)
        syncTabs(with: newHost)
    }

    func autoTitleTabIfNeeded(_ tabID: String, message: String, on h: String) {
        guard tabID != ChatTabInfo.mainID, let idx = tabs.firstIndex(where: { $0.id == tabID }),
              tabs[idx].title == ChatTabInfo.defaultTitle(for: tabID),
              let label = ChatTabInfo.autoTitle(from: message) else { return }
        tabs[idx].title = label
        ensureTabState(tabID, on: h).autoTitled = true
        if session == 0 {
            hostTabs[hostNorm(h)] = tabs
            executor.run("\(pyCmd(on: h))/chat_tabs.py auto-title \(shellQuote(tabID)) \(shellQuote(message))", on: h)
        }
        tabsRev &+= 1
    }

    func resetAutoTitleIfNeeded(_ tabID: String, on h: String) {
        guard tabID != ChatTabInfo.mainID, let idx = tabs.firstIndex(where: { $0.id == tabID }) else { return }
        let state = ensureTabState(tabID, on: h)
        guard state.autoTitled else { return }
        state.autoTitled = false
        let def = ChatTabInfo.defaultTitle(for: tabID)
        tabs[idx].title = def
        if session == 0 {
            hostTabs[hostNorm(h)] = tabs
            executor.run("\(pyCmd(on: h))/chat_tabs.py rename \(shellQuote(tabID)) \(shellQuote(def))", on: h)
        }
        tabsRev &+= 1
    }

    // MARK: tab status badges

    func tabIsRunning(_ id: String) -> Bool {
        if id == activeTabID { return run != nil }
        return tabStates[tabStateKey(id)]?.run != nil
    }

    func tabHasOpenQuestion(_ id: String) -> Bool {
        let openQ = questions.contains {
            !$0.ping && $0.answer == nil && ($0.tabID ?? ChatTabInfo.mainID) == id && sameHost(askedOn($0), chatHost)
        }
        if openQ { return true }
        let list = id == activeTabID ? msgs : (tabStates[tabStateKey(id)]?.msgs ?? [])
        if list.contains(where: { $0.decided == nil && canApprove($0) }) { return true }
        return list.last?.asksPlainly == true
    }

    func tabHasNewAnswer(_ id: String) -> Bool {
        guard id != activeTabID else { return false }
        return tabStates[tabStateKey(id)]?.unreadAnswer == true
    }

    // MARK: background tab turn handling

    func sendToBackgroundTab(_ tabID: String, text: String, shown: String? = nil, on target: String? = nil, answering: Answering? = nil) {
        let origin = chatHost
        let h = target ?? origin
        let bg = ensureTabState(tabID, on: origin)
        if bg.run != nil || (bg.clearingByHost[hostNorm(h)] ?? 0) > 0 {
            bg.queue.append(Queued(text: text, shown: shown, on: target, answering: answering))
            return
        }
        let you = shown ?? text
        bg.msgs.append(Msg(.you, you))
        bg.dirtyTranscript = true
        saveTabTranscript(bg.msgs, to: tabTranscriptFile(for: tabID, on: origin))
        let r = Run(you, on: h)
        r.tabID = tabID
        r.originHost = origin
        r.answering = answering
        let onChat = sameHost(h, origin)
        if !onChat { r.meterStale = true }
        startBackgroundRun(r, in: bg, remote: chatSend(on: h, scoped: onChat, tab: tabID), stdin: text)
    }

    func startBackgroundRun(_ r: Run, in bg: ChatTabState, remote: String, stdin: String) {
        bg.run = r
        r.model = model
        tabsRev &+= 1
        bg.proc = executor.stream(remote, on: r.runHost, stdin: stdin, mux: true, onReplace: { [weak self, weak bg] p in
            guard let self else { return }
            if r.tabID == self.activeTabID && self.run === r { self.proc = p }
            else if let bg, bg.run === r { bg.proc = p }
            else if p.isRunning { p.terminate() }
        }, onLine: { [weak self] l in
            self?.routeRunEvent(l, r)
        }, onFinish: { [weak self] result in
            guard let self, !r.gotDone else { return }
            self.routeRunLost(r, result.exitCode, stderrClass: Core.exitStderrClass(result.stderrTail, code: result.exitCode))
        })
    }

    func routeRunEvent(_ l: String, _ r: Run) {
        if r.tabID == activeTabID && sameHost(r.originHost, chatHost) && run === r {
            event(l, r)
            return
        }
        guard let bg = tabStates[tabStateKey(r.tabID, on: r.originHost)], bg.run === r, let j = Core.turnLine(l) else { return }
        if j["e"] as? String != "turn" { r.applied += 1 }
        guard let e = j["e"] as? String else { return }
        if !isLocalHost(r.runHost) { serverConnected = true }
        syncConnected()
        switch e {
        case "turn":
            if let id = j["id"] as? String { r.turnId = id }
        case "status":
            if !r.stopping { r.status = j["text"] as? String ?? r.status; r.thinking = j["thinking"] as? Bool ?? false }
        case "step":
            r.steps.append(Step(id: j["id"] as? String ?? UUID().uuidString, title: j["title"] as? String ?? "", detail: j["detail"] as? String ?? ""))
            r.call = j["call"] as? String ?? ""
            if !r.stopping { r.status = r.steps.last?.title ?? r.status; r.thinking = false }
        case "step_done":
            if let i = r.steps.lastIndex(where: { $0.id == j["id"] as? String }) {
                r.steps[i].ok = j["ok"] as? Bool ?? true
                r.steps[i].out = j["out"] as? String ?? ""
                r.steps[i].end = Date()
                r.steps[i].screens = (j["screens"] as? [[String: Any]])?.compactMap(AgentScreen.init)
            }
        case "approval":
            for i in j["items"] as? [[String: Any]] ?? [] {
                guard let id = i["id"] as? String, id.range(of: "^[0-9a-f]{12}$", options: .regularExpression) != nil else { continue }
                let kind = (i["kind"] as? String).flatMap { ["exec", "rule", "blocked"].contains($0) ? $0 : nil } ?? "rule"
                let always = (i["always"] as? [String] ?? []).filter { $0.hasPrefix("Bash(") && $0.hasSuffix(")") && $0.count <= 4000 }
                r.approvals.append(Approval(id: id, tool: i["tool"] as? String ?? "tool", what: i["what"] as? String ?? "", kind: kind,
                                            always: kind == "exec" && !always.isEmpty ? always : nil, engine: j["engine"] as? String ?? harnessOf(r.model)))
            }
        case "text_reset": r.live = ""
        case "text": r.live += j["delta"] as? String ?? ""; r.textAt = Date()
        case "usage":
            if let c = j["context"] as? Int, c > 0, !r.meterStale { bg.context = c }
        case "done":
            r.gotDone = true
            if let c = j["context"] as? Int, c > 0, !r.meterStale { bg.context = c }
            let ok = j["ok"] as? Bool ?? false, w = j["window"] as? Int ?? 0
            if w > 0 || ok, !r.meterStale { bg.window = w }
            var text = j["text"] as? String ?? ""
            if !ok, let note = staleBackendNote(model: r.model, error: text, host: r.runHost, code: hostPaths(for: r.runHost).code) { text = note }
            finishBackgroundRun(r, in: bg, ok: ok, text: r.stopping ? "Stopped." : text,
                                questionStatus: j["question_status"] as? String,
                                questionID: j["question_id"] as? String,
                                supersededQuestionIDs: j["superseded_question_ids"] as? [String] ?? [])
        default: break
        }
    }

    func routeRunLost(_ r: Run, _ code: Int32, stderrClass: String) {
        if r.tabID == activeTabID && sameHost(r.originHost, chatHost) && run === r {
            lost(r, code, stderrClass: stderrClass)
            return
        }
        guard !Core.quitting, let bg = tabStates[tabStateKey(r.tabID, on: r.originHost)], bg.run === r else { return }
        finishBackgroundRun(r, in: bg, ok: false, text: r.stopping ? "Stopped." : Core.lostText(r.runHost, code, stderrClass: stderrClass))
    }

    func finishBackgroundRun(_ r: Run, in bg: ChatTabState, ok: Bool, text: String, questionStatus: String? = nil,
                             questionID: String? = nil, supersededQuestionIDs: [String] = []) {
        if let a = r.answering {
            let owner = a.owner ?? self
            if ok && !r.stopping { owner.answerLanded(a.q, a.text, "done") }
            else if a.recorded { owner.settleAnswer(a.q.id) }
            else { owner.answerBack(a.q, a.text, "failed", String(text.prefix(200))) }
        }
        var st = staged(text)
        if ok && !r.stopping { st.applyQuestionStatus(questionStatus) }
        let parts = st.parts, options = parts.options, count = ok && !r.stopping ? st.count : nil
        let body = st.body(count: count)
        let m = r.reply(body, ok: ok)
        m.options = options
        m.count = count
        m.questionExpired = st.questionExpired
        m.asksPlainly = ok && !r.stopping && questionStatus == "saved" && options.isEmpty
        let onChat = sameHost(r.runHost, r.originHost)
        if !onChat { m.host = r.runHost }
        m.approvals = r.stopping ? [] : r.approvals
        if !m.approvals.isEmpty {
            if !m.approvals.contains(where: \.runnable) { m.decided = "blocked" }
            else { m.approvalsAt = Date(); approvalsRev &+= 1 }
        }
        bg.msgs.append(m)
        bg.dirtyTranscript = true
        saveTabTranscript(bg.msgs, to: tabTranscriptFile(for: r.tabID, on: r.originHost))
        if ok && !options.isEmpty {
            var q = Question(text: body, options: options, ping: false)
            q.host = r.runHost
            q.tabID = r.tabID
            q.decisionID = questionID
            q.kind = r.checkIn ? "check-in" : r.watch ? "watch" : "chat"
            q.deferredToRound = true
            let supersededSet = Set(supersededQuestionIDs)
            if !supersededSet.isEmpty {
                closeSending(where: { !$0.ping && sameHost(askedOn($0), r.runHost) && $0.decisionID.map { supersededSet.contains($0) } == true }, as: "(superseded)")
            }
            _ = supersedeChatDuplicates(matching: q, on: r.runHost, supersededIDs: supersededSet)
            questions.append(q)
            onQuestionsChanged()
        }
        bg.run = nil; bg.proc = nil
        if !r.watch && !r.checkIn { bg.unreadAnswer = true }
        tabsRev &+= 1
        let hasPendingApp = bg.msgs.contains { $0.decided == nil && canApprove($0) }
        if !hasPendingApp, !bg.queue.isEmpty {
            let nextQ = bg.queue.removeFirst()
            sendToBackgroundTab(r.tabID, text: nextQ.text, shown: nextQ.display, on: nextQ.on, answering: nextQ.answering)
        }
    }

    func flushBackgroundTabTranscripts() {
        for state in tabStates.values where state.dirtyTranscript && !(state.id == activeTabID && state.hostKey == hostNorm(chatHost)) {
            state.dirtyTranscript = false
            saveTabTranscript(state.msgs, to: tabTranscriptFile(for: state.id, on: state.hostKey))
        }
    }
}

/// Hover tracker for `ChatTabStrip` (an ObservableObject rather than `@State`, since CLT `swiftc` forbids SwiftUI macros).
final class ChatTabHover: ObservableObject { @Published var id: String? }

/// Chief chat tab strip (§10.6): sits under the chat header in both typed chat and live voice mode so you can add, switch and close tabs without hanging up.
struct ChatTabStrip: View, Looked {
    @ObservedObject var c: Core
    @StateObject private var hover = ChatTabHover()

    var body: some View {
        let _ = (c.look, c.tabsRev, c.questionsRev, c.approvalsRev)  // re-ink on light/dark or look flip and badge updates
        HStack(spacing: DS.Space.s4) {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: DS.Space.s4) {
                    ForEach(c.tabs) { tab in
                        tabButton(tab)
                    }
                }
                .padding(.vertical, DS.Space.s4)
            }
            addButton
        }
        .padding(.horizontal, DS.Space.s12)
        .frame(height: DS.Layout.controlHeightMd + DS.Space.s8)
        .background(chrome)
    }

    private func tabButton(_ tab: ChatTabInfo) -> some View {
        let selected = tab.id == c.activeTabID
        let hovered = hover.id == tab.id
        let asking = c.tabHasOpenQuestion(tab.id)
        let working = c.tabIsRunning(tab.id)
        let fresh = c.tabHasNewAnswer(tab.id)
        let canClose = c.tabs.count > 1
        let showClose = canClose && (selected || hovered)
        let fill: Color = selected
            ? (mono ? card : (lk.dark ? Color(DS.Palette.elementActive, dark: true) : bg))
            : (hovered ? card : .clear)
        let strokeColor: Color = selected ? (mono ? fg : (lk.dark ? .clear : line)) : (mono && hovered ? line : .clear)
        let badgeDesc = asking ? ", has open question" : working ? ", working" : fresh ? ", new answer" : ""

        return HStack(spacing: DS.Space.s4) {
            Button { c.switchTab(to: tab.id) } label: {
                HStack(spacing: DS.Space.s4) {
                    if asking {
                        Image(ds: "needs", size: iconSize(DS.TypeRole.caption.size))
                            .foregroundColor(needsInk)
                            .accessibilityHidden(true)
                    } else if working {
                        Image(ds: "working", size: iconSize(DS.TypeRole.caption.size))
                            .modifier(Spin(active: true))
                            .foregroundColor(self.working)
                            .accessibilityHidden(true)
                    } else if fresh {
                        Circle()
                            .fill(accent)
                            .frame(width: 6, height: 6)
                            .accessibilityHidden(true)
                    }
                    Text(tab.title)
                        .font(ui(DS.TypeRole.label, selected ? .semibold : .medium))
                        .foregroundColor(selected ? fg : (hovered ? fg : dim))
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
                .frame(maxWidth: 140, alignment: .leading)
                .frame(height: DS.Layout.controlHeightSm)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .background(UITestTag(id: "chat-tab-\(tab.id)"))
            .accessibilityLabel("\(tab.title)\(badgeDesc)")
            .accessibilityAddTraits(selected ? [.isButton, .isSelected] : .isButton)
            .accessibilityIdentifier("chat-tab-\(tab.id)")

            if showClose {
                Button { c.closeTab(tab.id) } label: {
                    Image(ds: "close", size: iconSize(9), medium: true)
                        .foregroundColor(dim)
                        .frame(width: 16, height: 16)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .background(UITestTag(id: "chat-tab-close-\(tab.id)"))
                .accessibilityLabel("Close \(tab.title)")
                .accessibilityIdentifier("chat-tab-close-\(tab.id)")
                .help("Close tab")
            }
        }
        .padding(.leading, DS.Space.s8)
        .padding(.trailing, showClose ? DS.Space.s4 : DS.Space.s8)
        .frame(height: DS.Layout.controlHeightSm)
        .background(RoundedRectangle(cornerRadius: corner).fill(fill))
        .overlay(RoundedRectangle(cornerRadius: corner).stroke(strokeColor, lineWidth: 1))
        .onHover { over in hover.id = over ? tab.id : (hover.id == tab.id ? nil : hover.id) }
    }

    private var addButton: some View {
        let disabled = c.tabs.count >= ChatTabInfo.maxTabs || c.addingTab
        return Button { c.addTab() } label: {
            Group {
                if mono { Text("[+]").font(ui(DS.TypeRole.caption)) }
                else { Image(ds: "plus", size: iconSize(DS.TypeRole.label.size)) }
            }
            .foregroundColor(disabled ? faint : (mono ? fg : dim))
            .frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .background(UITestTag(id: "chat-tab-add"))
        .disabled(disabled)
        .accessibilityLabel("New chat tab")
        .accessibilityIdentifier("chat-tab-add")
        .modifier(Tip(c: c, text: "New chat tab"))
    }
}
