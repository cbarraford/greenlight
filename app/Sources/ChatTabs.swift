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

    static func isValidID(_ id: String) -> Bool {
        id == mainID || id.range(of: #"^tab-[1-9][0-9]{0,9}$"#, options: .regularExpression) != nil
    }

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
    var unreadAnswer: Bool = false

    init(id: String, hostKey: String, msgs: [Msg]) {
        self.id = id
        self.hostKey = hostKey
        self.msgs = msgs
    }
}

struct ChatTabSelect: Codable, Equatable { let id: String; let seq: Int }

struct ChatTabsReply: Decodable {
    let ok: Bool?
    let gone: Bool?
    let tab: ChatTabInfo?
    let tabs: [ChatTabInfo]?
    let rev: Int?
    let selected: String?
    let select_seq: Int?
}

extension Core {
    func tabStateKey(_ tabID: String, on h: String? = nil) -> String {
        let target = hostNorm(h ?? chatHost)
        return session > 0 ? "l1:\(session):\(tabID)" : "\(target):\(tabID)"
    }

    func isActiveTab(_ tabID: String, on originHost: String) -> Bool {
        session > 0 ? tabID == activeTabID : (tabID == activeTabID && sameHost(originHost, chatHost))
    }

    func tabOrigin(_ q: Question) -> String { q.originHost ?? q.host ?? chatHost }

    func tabExists(_ tabID: String, on h: String) -> Bool {
        if session > 0 { return tabs.contains { $0.id == tabID } }
        let list = sameHost(h, chatHost) ? tabs : (hostTabs[hostNorm(h)] ?? [ChatTabInfo.mainDefault()])
        return list.contains { $0.id == tabID }
    }

    func appendTabMsg(_ msg: Msg, tab: String, origin: String, markUnread: Bool = false) {
        if isActiveTab(tab, on: origin) {
            msgs.append(msg)
        } else if !closed, tabExists(tab, on: origin), let bg = tabStates[tabStateKey(tab, on: origin)] {
            bg.msgs.append(msg)
            if markUnread { bg.unreadAnswer = true }
            saveTabTranscript(bg.msgs, to: tabTranscriptFile(for: tab, on: origin))
            tabsRev &+= 1
        }
    }

    func appendTabNote(_ text: String, tab: String, origin: String) {
        appendTabMsg(Msg(.note, text), tab: tab, origin: origin, markUnread: true)
    }

    func isOwningRun(_ r: Run) -> Bool {
        if isActiveTab(r.tabID, on: r.originHost) { return run === r }
        return tabStates[tabStateKey(r.tabID, on: r.originHost)]?.run === r
    }

    func clearingKey(tab: String, runHost: String) -> String {
        let target = hostNorm(runHost)
        return session > 0 ? "l1:\(session):\(target):\(tab)" : "\(target):\(tab)"
    }

    func tabDraftKey(for tabID: String, on h: String) -> String {
        if tabID == ChatTabInfo.mainID && (session > 0 || sameHost(h, host)) { return draftKey }
        let safeHost = hostNorm(h).map { $0.isLetter || $0.isNumber || $0 == "-" || $0 == "_" ? String($0) : "_" }.joined()
        return session > 0 ? "chatDraft-\(session)-\(tabID)" : "chatDraft-\(safeHost)-\(tabID)"
    }

    func tabScrollKey(for tabID: String, on h: String) -> String {
        if tabID == ChatTabInfo.mainID && (session > 0 || sameHost(h, host)) { return scrollKey }
        let safeHost = hostNorm(h).map { $0.isLetter || $0.isNumber || $0 == "-" || $0 == "_" ? String($0) : "_" }.joined()
        return session > 0 ? "chatScroll-\(session)-\(tabID)" : "chatScroll-\(safeHost)-\(tabID)"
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
        loaded.input = ud.string(forKey: tabDraftKey(for: tabID, on: target)) ?? ""
        loaded.savedScroll = ud.data(forKey: tabScrollKey(for: tabID, on: target)).flatMap { try? JSONDecoder().decode(ChatScrollSnap.self, from: $0) }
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
        questionCache = nil
        canvas.reset()
        if !state.fileNote.isEmpty { fileSays(state.fileNote) }
        tabsRev &+= 1
    }

    func flushActiveTabBuffers(on h: String) {
        if let w = transcriptSaveWork {
            w.cancel(); transcriptSaveWork = nil
            saveTabTranscript(msgs, to: tabTranscriptFile(for: activeTabID, on: h))
        }
        if let w = draftSaveWork {
            w.cancel(); draftSaveWork = nil
            let dk = tabDraftKey(for: activeTabID, on: h)
            if input.isEmpty { ud.removeObject(forKey: dk) } else { ud.set(input, forKey: dk) }
        }
        if let w = scrollSaveWork {
            w.cancel(); scrollSaveWork = nil
            let sk = tabScrollKey(for: activeTabID, on: h)
            if let s = savedScroll, let d = try? JSONEncoder().encode(s) { ud.set(d, forKey: sk) }
            else { ud.removeObject(forKey: sk) }
        }
    }

    /// Switch to another Chief chat tab without dropping pending turns or hanging up live voice mode.
    func switchTab(to id: String, persist: Bool = true) {
        guard id != activeTabID, let target = tabs.first(where: { $0.id == id }) else { return }
        let oldHost = chatHost
        flushActiveTabBuffers(on: oldHost)
        snapshotActiveTab(on: oldHost)
        restoreActiveTab(id, on: oldHost)
        activeTabByHost[hostNorm(oldHost)] = id
        if session > 0 && persist { onSecondaryTabsChanged() }
        if voice.on { voice.switchTab(to: target.title) }
    }

    func cleanupSecondaryTabDir(_ id: String, on h: String) {
        guard ChatTabInfo.isValidID(id) else { return }
        let c = chief(on: h, tab: id)
        var cmd = "\(c) stop; \(c) new"
        if id != ChatTabInfo.mainID {
            let p = hostPaths(for: h), dir = chatDirName(session: session, tab: id)
            cmd += "; cd \(shellPath(p.home)) && rm -rf \(shellQuote(dir))"
        }
        executor.run(cmd, on: h)
    }

    /// Restore persisted secondary window tab list and counter on relaunch, validating IDs and deduplicating.
    func restoreSecondaryTabs(_ savedTabs: [ChatTabInfo], nextTab: Int, active: String?) {
        guard session > 0, !savedTabs.isEmpty else { return }
        var seen = Set<String>()
        var clean: [ChatTabInfo] = []
        for t in savedTabs where ChatTabInfo.isValidID(t.id) && seen.insert(t.id).inserted {
            clean.append(t)
        }
        if clean.isEmpty { clean.append(ChatTabInfo.mainDefault()) }
        tabs = Array(clean.prefix(ChatTabInfo.maxTabs))
        let maxNum = tabs.compactMap { $0.id.hasPrefix("tab-") ? Int($0.id.dropFirst(4)) : nil }.max() ?? 0
        localNextTab = max(nextTab, maxNum + 1, 1)
        let target = active.flatMap { id in tabs.contains(where: { $0.id == id }) ? id : nil } ?? tabs[0].id
        if target != activeTabID {
            if tabs.contains(where: { $0.id == activeTabID }) { snapshotActiveTab(on: chatHost) }
            restoreActiveTab(target, on: chatHost)
            activeTabByHost[hostNorm(chatHost)] = target
        }
        tabsRev &+= 1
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
            switchTab(to: tid, persist: false)
            onSecondaryTabsChanged()
            return
        }
        let targetHost = chatHost
        addingTab = true
        let titleArg = title.flatMap { $0.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty }.map { " --title \(shellQuote($0))" } ?? ""
        executor.run("\(pyCmd(on: targetHost))/chat_tabs.py add\(titleArg)", on: targetHost) { [weak self] r in
            guard let self else { return }
            self.addingTab = false
            if r.succeeded, let reply = r.decode(ChatTabsReply.self), reply.ok == true, let newTab = reply.tab {
                if let list = reply.tabs, !list.isEmpty { self.meetTabs(list, rev: reply.rev ?? 0, from: targetHost) }
                else if sameHost(targetHost, self.chatHost), !self.tabs.contains(where: { $0.id == newTab.id }) {
                    self.tabs.append(newTab)
                    self.hostTabs[hostNorm(targetHost)] = self.tabs
                }
                if sameHost(targetHost, self.chatHost) { self.switchTab(to: newTab.id) }
            }
        }
    }

    /// Close a Chief chat tab. For primary host tabs, waits for authoritative host close before tearing down local state.
    func closeTab(_ id: String) {
        let targetHost = chatHost
        let closeKey = tabStateKey(id, on: targetHost)
        let closingHere = tabs.filter { closingTabIDs.contains(tabStateKey($0.id, on: targetHost)) }.count
        guard tabs.count - closingHere > 1, !closingTabIDs.contains(closeKey), let idx = tabs.firstIndex(where: { $0.id == id }) else { return }
        if session > 0 {
            if id == activeTabID {
                let fallback = tabs[idx > 0 ? idx - 1 : 1].id
                switchTab(to: fallback, persist: false)
            }
            teardownTabState(id, on: targetHost)
            tabs.removeAll { $0.id == id }
            tabsRev &+= 1
            cleanupSecondaryTabDir(id, on: targetHost)
            onSecondaryTabsChanged()
            return
        }
        closingTabIDs.insert(closeKey)
        tabsRev &+= 1
        executor.run("\(pyCmd(on: targetHost))/chat_tabs.py close \(shellQuote(id))", on: targetHost) { [weak self] r in
            guard let self else { return }
            self.closingTabIDs.remove(closeKey)
            let reply = r.decode(ChatTabsReply.self)
            if (r.succeeded && reply?.ok == true) || reply?.gone == true {
                let hk = hostNorm(targetHost)
                let incomingRev = reply?.rev ?? 0
                let prevRev = self.tabsRevByHost[hk] ?? 0
                let revAccepted = prevRev == 0 || incomingRev >= prevRev
                if let list = reply?.tabs, !list.isEmpty {
                    self.meetTabs(list, rev: incomingRev, from: targetHost)
                    // Only force local removal on a rev-0 `gone` response (wiped registry) where the host confirmed `id` is absent.
                    if reply?.gone == true && !revAccepted && incomingRev == 0 && !list.contains(where: { $0.id == id }) {
                        self.removeClosedTabLocally(id, on: targetHost)
                    }
                } else if revAccepted {
                    self.removeClosedTabLocally(id, on: targetHost)
                }
                self.tabsRev &+= 1
            } else {
                self.tabsRev &+= 1
                self.syncTabs(with: targetHost)
            }
        }
    }

    private func removeClosedTabLocally(_ id: String, on targetHost: String) {
        let hk = hostNorm(targetHost)
        if sameHost(targetHost, chatHost) {
            if id == activeTabID, let idx = tabs.firstIndex(where: { $0.id == id }), tabs.count > 1 {
                switchTab(to: tabs[idx > 0 ? idx - 1 : 1].id)
            }
            tabs.removeAll { $0.id == id }
            hostTabs[hk] = tabs
        } else {
            hostTabs[hk]?.removeAll { $0.id == id }
        }
        teardownTabState(id, on: targetHost)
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
            if let p = state.proc, p.isRunning { p.terminate() }
            state.proc = nil
            state.run = nil
        }
        removePendingTurn(tabID: id, originHost: h, lost: false)
        removePendingTurn(tabID: id, originHost: h, lost: true)
        let dk = tabDraftKey(for: id, on: h), sk = tabScrollKey(for: id, on: h)
        if session > 0 || dk != draftKey { ud.removeObject(forKey: dk) }
        if session > 0 || sk != scrollKey { ud.removeObject(forKey: sk) }
        let url = tabTranscriptFile(for: id, on: h)
        if session > 0 || url != transcriptFile { try? FileManager.default.removeItem(at: url) }
        let removed = questions.contains { !$0.ping && $0.answer == nil && ($0.tabID ?? ChatTabInfo.mainID) == id && sameHost(tabOrigin($0), h) }
        questions.removeAll { !$0.ping && $0.answer == nil && ($0.tabID ?? ChatTabInfo.mainID) == id && sameHost(tabOrigin($0), h) }
        if removed { onQuestionsChanged() }
    }

    /// Clean up every tab state (including Main) when a secondary Center window closes (`closeL1`),
    /// leaving `run`/`proc`/`queue` nil and `activeTabID == "main"` so `closeL1` stops Main's `chat-<n>` cleanly.
    func closeAllSecondaryTabs() {
        guard session > 0 else { return }
        let allIDs = Set(tabs.map(\.id)).union([ChatTabInfo.mainID, activeTabID])
        for id in allIDs {
            teardownTabState(id, on: chatHost)
            if id != ChatTabInfo.mainID { cleanupSecondaryTabDir(id, on: chatHost) }
        }
        tabStates.removeAll()
        queue = []; if let p = proc, p.isRunning { p.terminate() }; proc = nil; run = nil
        activeTabID = ChatTabInfo.mainID
        tabs = [ChatTabInfo.mainDefault()]
    }

    /// Fetch the host's shared tab list (called on outbox `#start` and host switches, primary window only).
    func syncTabs(with h: String) {
        guard session == 0, !unittest else { return }
        executor.run("\(pyCmd(on: h))/chat_tabs.py list", on: h) { [weak self] r in
            guard let self, r.succeeded, let reply = r.decode(ChatTabsReply.self), let list = reply.tabs, !list.isEmpty else { return }
            let hk = hostNorm(h)
            let firstSync = self.tabSelectSeqByHost[hk] == nil
            self.meetTabs(list, rev: reply.rev ?? 0, from: h)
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

    /// Apply a shared tab list received from host `h` (rejecting stale out-of-order snapshots, including rev 0 after a positive rev).
    func meetTabs(_ incoming: [ChatTabInfo], rev: Int = 0, from h: String) {
        guard session == 0, !incoming.isEmpty else { return }
        let hk = hostNorm(h)
        let prevRev = tabsRevByHost[hk] ?? 0
        if prevRev > 0, rev < prevRev { return }
        if rev > 0 { tabsRevByHost[hk] = rev }
        syncedTabHosts.insert(hk)
        let oldTabs = hostTabs[hk] ?? [ChatTabInfo.mainDefault()]
        let oldIDs = Set(oldTabs.map(\.id))
        let newIDs = Set(incoming.map(\.id))
        hostTabs[hk] = incoming
        for gone in oldIDs.subtracting(newIDs) where gone != activeTabID || !sameHost(h, chatHost) {
            teardownTabState(gone, on: h)
        }
        // Also prune open questions belonging to tabs that were closed while the app was off
        let staleQ = questions.contains { !$0.ping && $0.answer == nil && sameHost(tabOrigin($0), h) && !newIDs.contains($0.tabID ?? ChatTabInfo.mainID) }
        if staleQ {
            questions.removeAll { !$0.ping && $0.answer == nil && sameHost(tabOrigin($0), h) && !newIDs.contains($0.tabID ?? ChatTabInfo.mainID) }
            onQuestionsChanged()
        }
        guard sameHost(h, chatHost) else { return }
        let oldIdx = oldTabs.firstIndex(where: { $0.id == activeTabID }) ?? 0
        tabs = incoming
        if !newIDs.contains(activeTabID) {
            let pick = incoming[min(max(0, oldIdx - 1), incoming.count - 1)]
            let gone = activeTabID
            flushActiveTabBuffers(on: h)
            snapshotActiveTab(on: h)
            restoreActiveTab(pick.id, on: h)
            teardownTabState(gone, on: h)
            activeTabByHost[hk] = pick.id
            if voice.on { voice.switchTab(to: pick.title) }
        }
        tabsRev &+= 1
    }

    /// Swap the visible tab set when `chatHost` changes (flushing oldHost BEFORE changing chatHost).
    func switchTabsHost(from oldHost: String, to newHost: String, migrateLegacyMain: Bool = false) {
        if session > 0 {
            chatHost = newHost
            return
        }
        guard !sameHost(oldHost, newHost) else { chatHost = newHost; return }
        flushActiveTabBuffers(on: oldHost)
        snapshotActiveTab(on: oldHost)
        activeTabByHost[hostNorm(oldHost)] = activeTabID
        if migrateLegacyMain && activeTabID == ChatTabInfo.mainID && sameHost(oldHost, host) {
            let dst = tabTranscriptFile(for: ChatTabInfo.mainID, on: newHost)
            if !FileManager.default.fileExists(atPath: dst.path),
               let legacyMsgs = tabStates[tabStateKey(ChatTabInfo.mainID, on: oldHost)]?.msgs, legacyMsgs.count > 1 {
                let migrated = ensureTabState(ChatTabInfo.mainID, on: newHost)
                migrated.msgs = legacyMsgs
                saveTabTranscript(legacyMsgs, to: dst)
            }
        }
        chatHost = newHost
        let newKey = hostNorm(newHost)
        let list = hostTabs[newKey] ?? [ChatTabInfo.mainDefault()]
        hostTabs[newKey] = list
        tabs = list
        let pick = activeTabByHost[newKey].flatMap { id in list.contains(where: { $0.id == id }) ? id : nil } ?? list[0].id
        restoreActiveTab(pick, on: newHost)
        syncTabs(with: newHost)
    }

    func autoTitleTabIfNeeded(_ tabID: String, message: String, on h: String) {
        guard tabID != ChatTabInfo.mainID, let label = ChatTabInfo.autoTitle(from: message) else { return }
        let isVisible = session > 0 || sameHost(h, chatHost)
        let hk = hostNorm(h)
        guard var list = isVisible ? tabs : hostTabs[hk],
              let idx = list.firstIndex(where: { $0.id == tabID }),
              list[idx].title == ChatTabInfo.defaultTitle(for: tabID) else { return }
        list[idx].title = label
        if isVisible { tabs = list; tabsRev &+= 1 }
        if session == 0 {
            hostTabs[hk] = list
            executor.run("\(pyCmd(on: h))/chat_tabs.py auto-title \(shellQuote(tabID)) \(shellQuote(label))", on: h)
        } else {
            onSecondaryTabsChanged()
        }
    }

    func resetAutoTitleIfNeeded(_ tabID: String, on h: String) {
        guard tabID != ChatTabInfo.mainID else { return }
        if session == 0 {
            executor.run("\(pyCmd(on: h))/chat_tabs.py reset-auto-title \(shellQuote(tabID))", on: h) { [weak self] r in
                guard let self, r.succeeded, let reply = r.decode(ChatTabsReply.self), let list = reply.tabs, !list.isEmpty else { return }
                self.meetTabs(list, rev: reply.rev ?? 0, from: h)
            }
            return
        }
        if let idx = tabs.firstIndex(where: { $0.id == tabID }) {
            tabs[idx].title = ChatTabInfo.defaultTitle(for: tabID)
            onSecondaryTabsChanged()
            tabsRev &+= 1
        }
    }

    // MARK: tab status badges

    func tabIsRunning(_ id: String) -> Bool {
        if id == activeTabID { return run != nil }
        return tabStates[tabStateKey(id)]?.run != nil
    }

    func tabHasOpenQuestion(_ id: String) -> Bool {
        let openQ = questions.contains {
            !$0.ping && $0.answer == nil && ($0.tabID ?? ChatTabInfo.mainID) == id && sameHost(tabOrigin($0), chatHost)
        }
        if openQ { return true }
        let now = Date()
        let list = id == activeTabID ? msgs : (tabStates[tabStateKey(id)]?.msgs ?? [])
        if list.contains(where: { isPendingApproval($0, at: now) && canApprove($0) }) { return true }
        return list.last?.asksPlainly == true
    }

    func tabHasNewAnswer(_ id: String) -> Bool {
        guard id != activeTabID else { return false }
        return tabStates[tabStateKey(id)]?.unreadAnswer == true
    }

    // MARK: per-tab pending turns persistence

    func savePendingTurn(_ r: Run, _ id: String, lost: Bool = false) {
        let rec: [String: Any] = ["id": id, "question": r.question, "watch": r.watch, "checkIn": r.checkIn,
                                  "host": r.runHost, "tab": r.tabID, "origin": r.originHost]
        if r.tabID == ChatTabInfo.mainID && (session > 0 || sameHost(r.originHost, host)) {
            ud.set(rec, forKey: lost ? lostKey : pendingKey)
            return
        }
        let mapKey = lost ? lostTurnsKey : pendingTurnsKey
        var map = (ud.dictionary(forKey: mapKey) as? [String: [String: Any]]) ?? [:]
        map[tabStateKey(r.tabID, on: r.originHost)] = rec
        ud.set(map, forKey: mapKey)
    }

    func removePendingTurn(tabID: String, originHost: String, lost: Bool = false) {
        if tabID == ChatTabInfo.mainID && (session > 0 || sameHost(originHost, host)) {
            ud.removeObject(forKey: lost ? lostKey : pendingKey)
            return
        }
        let mapKey = lost ? lostTurnsKey : pendingTurnsKey
        guard var map = ud.dictionary(forKey: mapKey) as? [String: [String: Any]] else { return }
        map.removeValue(forKey: tabStateKey(tabID, on: originHost))
        if map.isEmpty { ud.removeObject(forKey: mapKey) } else { ud.set(map, forKey: mapKey) }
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
        let closing = c.closingTabIDs.contains(c.tabStateKey(tab.id))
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
                        .foregroundColor(closing ? faint : dim)
                        .frame(width: 16, height: 16)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .disabled(closing)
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
