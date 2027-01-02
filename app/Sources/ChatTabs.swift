import AppKit
import Foundation
import SwiftUI

/// Metadata for one shared Chief chat tab (persisted on the host in `chat-tabs.json` by `scripts/chat_tabs.py`).
struct ChatTabInfo: Codable, Equatable, Identifiable {
    let id: String
    var title: String
    var created: Double
    var updated: Double
    var forked_from: String? = nil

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
        sendAsking = nil; sendOpen = nil  // a "send …" the page is still reading stays in the previous tab's draft, never landing in the new tab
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

    func secondaryTabDirCleanupCmd(_ id: String, on h: String) -> String? {
        guard ChatTabInfo.isValidID(id) else { return nil }
        let c = chief(on: h, tab: id)
        var cmd = "\(c) stop; \(c) new"
        if id != ChatTabInfo.mainID {
            let p = hostPaths(for: h), dir = chatDirName(session: session, tab: id)
            cmd += "; cd \(shellPath(p.home)) && rm -rf \(shellQuote(dir))"
        }
        return cmd
    }

    func cleanupSecondaryTabDir(_ id: String, on h: String) {
        guard let cmd = secondaryTabDirCleanupCmd(id, on: h) else { return }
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
        preloadBackgroundTabStates(for: tabs, on: chatHost)
    }

    static func reorderedTabs(_ tabs: [ChatTabInfo], moving id: String, to destinationIndex: Int) -> [ChatTabInfo]? {
        guard tabs.count > 1, let from = tabs.firstIndex(where: { $0.id == id }) else { return nil }
        let to = min(max(0, destinationIndex), tabs.count - 1)
        guard from != to else { return nil }
        var out = tabs
        let item = out.remove(at: from)
        out.insert(item, at: to)
        return out
    }

    func moveTab(_ id: String, by delta: Int) {
        guard let idx = tabs.firstIndex(where: { $0.id == id }) else { return }
        moveTab(id, to: idx + delta)
    }

    /// Rearrange Chief chat tabs locally and (for primary host tabs) persist the shared order on the host.
    func moveTab(_ id: String, to destinationIndex: Int) {
        guard let reordered = Self.reorderedTabs(tabs, moving: id, to: destinationIndex) else { return }
        let previous = tabs
        let targetHost = chatHost
        let hk = hostNorm(targetHost)
        let revAtStart = tabsRevByHost[hk] ?? 0
        tabs = reordered
        tabsRev &+= 1
        if session > 0 {
            onSecondaryTabsChanged()
            return
        }
        hostTabs[hk] = reordered
        if reorderInFlightByHost.contains(hk) {
            let origPrev = pendingReorderByHost[hk]?.1 ?? previous
            let origRev = pendingReorderByHost[hk]?.2 ?? revAtStart
            pendingReorderByHost[hk] = (reordered, origPrev, origRev)
            return
        }
        sendReorder(reordered, previous: previous, revAtStart: revAtStart, on: targetHost)
    }

    private func sendReorder(_ order: [ChatTabInfo], previous: [ChatTabInfo], revAtStart: Int, on targetHost: String) {
        let hk = hostNorm(targetHost)
        reorderInFlightByHost.insert(hk)
        let args = order.map { shellQuote($0.id) }.joined(separator: " ")
        executor.run("\(pyCmd(on: targetHost))/chat_tabs.py reorder \(args)", on: targetHost) { [weak self] r in
            guard let self else { return }
            self.reorderInFlightByHost.remove(hk)
            if let next = self.pendingReorderByHost.removeValue(forKey: hk) {
                let committed = r.succeeded && (r.decode(ChatTabsReply.self)?.ok == true)
                self.sendReorder(next.0, previous: committed ? next.1 : previous, revAtStart: committed ? next.2 : revAtStart, on: targetHost)
                return
            }
            if r.succeeded, let reply = r.decode(ChatTabsReply.self), reply.ok == true,
               let list = reply.tabs, !list.isEmpty {
                self.meetTabs(list, rev: reply.rev ?? 0, from: targetHost)
            } else {
                if (self.tabsRevByHost[hk] ?? 0) == revAtStart {
                    self.hostTabs[hk] = previous
                    if sameHost(targetHost, self.chatHost) { self.tabs = previous; self.tabsRev &+= 1 }
                }
                self.syncTabs(with: targetHost)
            }
        }
    }

    /// Load saved transcripts for unopened tabs on `h` so unanswered plain questions / approvals highlight after relaunch or host switch.
    func preloadBackgroundTabStates(for list: [ChatTabInfo], on h: String) {
        let target = h
        let missing = list.compactMap { tab -> (String, String, URL)? in
            if tab.id == activeTabID && sameHost(target, chatHost) { return nil }
            let key = tabStateKey(tab.id, on: target)
            guard tabStates[key] == nil else { return nil }
            return (tab.id, key, tabTranscriptFile(for: tab.id, on: target))
        }
        guard !missing.isEmpty else { return }
        let apply: ([(String, String, [Msg])]) -> Void = { [weak self] loaded in
            guard let self, !self.closed else { return }
            var changed = false
            for (tid, key, savedMsgs) in loaded where self.tabStates[key] == nil && self.tabExists(tid, on: target) {
                let st = ChatTabState(id: tid, hostKey: hostNorm(target), msgs: savedMsgs)
                st.input = ud.string(forKey: self.tabDraftKey(for: tid, on: target)) ?? ""
                st.savedScroll = ud.data(forKey: self.tabScrollKey(for: tid, on: target)).flatMap { try? JSONDecoder().decode(ChatScrollSnap.self, from: $0) }
                self.tabStates[key] = st
                changed = true
            }
            if changed { self.tabsRev &+= 1 }
        }
        let readFiles: () -> [(String, String, [Msg])] = {
            missing.compactMap { tid, key, url in
                guard FileManager.default.fileExists(atPath: url.path),
                      let data = try? Data(contentsOf: url),
                      let saved = try? JSONDecoder().decode([Msg.Saved].self, from: data) else { return nil }
                return (tid, key, saved.map(Msg.init))
            }
        }
        if unittest {
            apply(readFiles())
            return
        }
        persistQ.async {
            let loaded = readFiles()
            guard !loaded.isEmpty else { return }
            DispatchQueue.main.async { apply(loaded) }
        }
    }

    static func forkTitle(from sourceTitle: String) -> String {
        let base = sourceTitle.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: #"\s*\(fork\)$"#, with: "", options: .regularExpression)
            .nilIfEmpty ?? "Main"
        let suffix = " (fork)"
        let head = String(base.prefix(max(1, ChatTabInfo.maxTitle - suffix.count))).trimmingCharacters(in: .whitespaces)
        return head + suffix
    }

    func clonedMessagesForFork(from sourceID: String, on h: String) -> [Msg] {
        let raw = isActiveTab(sourceID, on: h) ? msgs : ensureTabState(sourceID, on: h).msgs
        return raw.map { m in
            let copy = Msg(m.role, m.text)
            copy.steps = m.steps
            copy.duration = m.duration
            copy.failed = m.failed
            copy.canvas = m.canvas
            copy.host = m.host
            copy.count = m.count
            return copy
        }
    }

    /// Fork an existing Chief chat tab, copying its visible history and session context into a new tab placed beside it.
    func forkTab(_ sourceID: String, title: String? = nil) {
        guard tabs.count < ChatTabInfo.maxTabs, !addingTab,
              let srcIdx = tabs.firstIndex(where: { $0.id == sourceID }) else { return }
        let targetHost = chatHost
        let copied = clonedMessagesForFork(from: sourceID, on: targetHost)
        let srcTitle = tabs[srcIdx].title
        if session > 0 {
            let tid = "tab-\(localNextTab)"
            localNextTab += 1
            let now = Date().timeIntervalSince1970
            let label = title?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty ?? Self.forkTitle(from: srcTitle)
            let info = ChatTabInfo(id: tid, title: String(label.prefix(ChatTabInfo.maxTitle)), created: now, updated: now, forked_from: sourceID)
            let srcDir = chatDirName(session: session, tab: sourceID)
            let dstDir = chatDirName(session: session, tab: tid)
            let finish: () -> Void = { [weak self] in
                guard let self, !self.closed else { return }
                let insertAt = (self.tabs.firstIndex(where: { $0.id == sourceID }).map { $0 + 1 }) ?? self.tabs.count
                self.tabs.insert(info, at: insertAt)
                let st = ChatTabState(id: tid, hostKey: hostNorm(targetHost), msgs: copied)
                self.tabStates[self.tabStateKey(tid, on: targetHost)] = st
                self.saveTabTranscript(copied, to: self.tabTranscriptFile(for: tid, on: targetHost))
                self.tabsRev &+= 1
                self.switchTab(to: tid, persist: false)
                self.onSecondaryTabsChanged()
            }
            guard !srcDir.isEmpty, !dstDir.isEmpty else {
                finish()
                return
            }
            addingTab = true
            let cleanupExec = executor
            let cleanupCmd = secondaryTabDirCleanupCmd(tid, on: targetHost)
            executor.run("\(pyCmd(on: targetHost))/chat_tabs.py fork-dir \(shellQuote(srcDir)) \(shellQuote(dstDir))", on: targetHost) { [weak self] r in
                let succeeded = r.succeeded && (r.decode(ChatTabsReply.self)?.ok == true)
                guard let self else {
                    if succeeded, let cleanupCmd { cleanupExec.run(cleanupCmd, on: targetHost) }
                    return
                }
                self.addingTab = false
                if succeeded {
                    if self.closed {
                        if let cleanupCmd { cleanupExec.run(cleanupCmd, on: targetHost) }
                    } else {
                        finish()
                    }
                } else if !self.closed {
                    self.msgs.append(Msg(.note, "Couldn't fork tab on host."))
                }
            }
            return
        }
        addingTab = true
        let titleArg = title.flatMap { $0.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty }.map { " --title \(shellQuote($0))" } ?? ""
        executor.run("\(pyCmd(on: targetHost))/chat_tabs.py fork \(shellQuote(sourceID))\(titleArg)", on: targetHost) { [weak self] r in
            guard let self else { return }
            self.addingTab = false
            if r.succeeded, let reply = r.decode(ChatTabsReply.self), reply.ok == true, let newTab = reply.tab {
                let st = ChatTabState(id: newTab.id, hostKey: hostNorm(targetHost), msgs: copied)
                self.tabStates[self.tabStateKey(newTab.id, on: targetHost)] = st
                self.saveTabTranscript(copied, to: self.tabTranscriptFile(for: newTab.id, on: targetHost))
                if let list = reply.tabs, !list.isEmpty { self.meetTabs(list, rev: reply.rev ?? 0, from: targetHost) }
                else if sameHost(targetHost, self.chatHost), !self.tabs.contains(where: { $0.id == newTab.id }) {
                    let insertAt = (self.tabs.firstIndex(where: { $0.id == sourceID }).map { $0 + 1 }) ?? self.tabs.count
                    self.tabs.insert(newTab, at: insertAt)
                    self.hostTabs[hostNorm(targetHost)] = self.tabs
                }
                if sameHost(targetHost, self.chatHost) { self.switchTab(to: newTab.id) }
            }
        }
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
            if ((r.succeeded && reply?.ok == true) || reply?.gone == true),
               let list = reply?.tabs, !list.isEmpty {
                self.meetTabs(list, rev: reply?.rev ?? 0, from: targetHost)
                self.tabsRev &+= 1
            } else {
                self.tabsRev &+= 1
                self.syncTabs(with: targetHost)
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
        guard session == 0 else { return }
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
        let newIDs = Set(incoming.map(\.id))
        guard newIDs.count == incoming.count else { return }
        let hk = hostNorm(h)
        let prevRev = tabsRevByHost[hk] ?? 0
        if prevRev > 0, rev < prevRev { return }
        if rev > 0 { tabsRevByHost[hk] = rev }
        syncedTabHosts.insert(hk)
        let oldTabs = hostTabs[hk] ?? [ChatTabInfo.mainDefault()]
        let oldIDs = Set(oldTabs.map(\.id))
        let incomingByID = Dictionary(incoming.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        var visited = Set<String>()
        var orderedNew: [ChatTabInfo] = []
        func visitNew(_ tab: ChatTabInfo) {
            guard !oldIDs.contains(tab.id), visited.insert(tab.id).inserted else { return }
            if let srcID = tab.forked_from, let parent = incomingByID[srcID], !oldIDs.contains(srcID) {
                visitNew(parent)
            }
            orderedNew.append(tab)
        }
        for tab in incoming { visitNew(tab) }
        for tab in orderedNew {
            if let srcID = tab.forked_from, newIDs.contains(srcID) || oldIDs.contains(srcID) {
                let key = tabStateKey(tab.id, on: h)
                let dstFile = tabTranscriptFile(for: tab.id, on: h)
                if tabStates[key] == nil, !FileManager.default.fileExists(atPath: dstFile.path) {
                    let copied = clonedMessagesForFork(from: srcID, on: h)
                    if !copied.isEmpty {
                        tabStates[key] = ChatTabState(id: tab.id, hostKey: hk, msgs: copied)
                        saveTabTranscript(copied, to: dstFile)
                    }
                }
            }
        }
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
        preloadBackgroundTabStates(for: incoming, on: h)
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
        let list = hostTabs[newKey].flatMap { $0.isEmpty ? nil : $0 } ?? [ChatTabInfo.mainDefault()]
        hostTabs[newKey] = list
        tabs = list
        let pick = activeTabByHost[newKey].flatMap { id in list.contains(where: { $0.id == id }) ? id : nil } ?? list[0].id
        restoreActiveTab(pick, on: newHost)
        preloadBackgroundTabStates(for: list, on: newHost)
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
        return list.last(where: { $0.role != .note })?.asksPlainly == true
    }

    func tabHasNewAnswer(_ id: String) -> Bool {
        guard id != activeTabID else { return false }
        return tabStates[tabStateKey(id)]?.unreadAnswer == true
    }

    // MARK: per-tab pending turns persistence

    func usesLegacyPendingSlot(tabID: String, originHost: String) -> Bool {
        tabID == ChatTabInfo.mainID && (session > 0 || sameHost(originHost, host))
    }

    func savePendingTurn(_ r: Run, _ id: String, lost: Bool = false) {
        let rec: [String: Any] = ["id": id, "question": r.question, "watch": r.watch, "checkIn": r.checkIn,
                                  "host": r.runHost, "tab": r.tabID, "origin": r.originHost]
        if usesLegacyPendingSlot(tabID: r.tabID, originHost: r.originHost) {
            ud.set(rec, forKey: lost ? lostKey : pendingKey)
            return
        }
        let mapKey = lost ? lostTurnsKey : pendingTurnsKey
        var map = (ud.dictionary(forKey: mapKey) as? [String: [String: Any]]) ?? [:]
        map[tabStateKey(r.tabID, on: r.originHost)] = rec
        ud.set(map, forKey: mapKey)
    }

    func removePendingTurn(tabID: String, originHost: String, lost: Bool = false) {
        if usesLegacyPendingSlot(tabID: tabID, originHost: originHost) {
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

private struct ChatTabFrameKey: PreferenceKey {
    static let defaultValue: [String: CGRect] = [:]
    static func reduce(value: inout [String: CGRect], nextValue: () -> [String: CGRect]) {
        value.merge(nextValue(), uniquingKeysWith: { _, new in new })
    }
}

/// Drag state & pure geometry for rearranging Chief chat tabs (§10.6).
final class ChatTabDrag: ObservableObject {
    @Published var draggingID: String?
    @Published var translationX: CGFloat = 0
    @Published var targetIndex: Int?
    var dragStart: CGPoint?
    var cancelledStart: CGPoint?
    var frames: [String: CGRect] = [:]

    func reset() {
        draggingID = nil
        translationX = 0
        targetIndex = nil
        dragStart = nil
    }

    func cancel() {
        cancelledStart = dragStart
        reset()
    }

    /// True if a drag event with `startLocation` belongs to a gesture that was cancelled mid-flight.
    func isCancelledGesture(_ startLocation: CGPoint) -> Bool {
        if let cs = cancelledStart, cs == startLocation { return true }
        cancelledStart = nil
        return false
    }

    /// Clear a stale cancel latch on window focus only when the primary mouse button is no longer held.
    func clearCancelledIfReleased(pressedMouseButtons: Int = NSEvent.pressedMouseButtons) {
        if pressedMouseButtons & 1 == 0 { cancelledStart = nil }
    }

    /// Compute the landing index for `draggingID` shifted by `translationX` across `tabs` using measured strip frames.
    /// Compares the dragged tab's leading/trailing edge against sibling midpoints so wide tabs can reach narrow end tabs.
    static func targetIndex(for draggingID: String, translationX: CGFloat, tabs: [ChatTabInfo], frames: [String: CGRect]) -> Int? {
        guard tabs.count > 1,
              let from = tabs.firstIndex(where: { $0.id == draggingID }),
              let origin = frames[draggingID] else { return nil }
        let leading = origin.minX + translationX
        let trailing = origin.maxX + translationX
        var dest = from
        for (i, tab) in tabs.enumerated() where i != from {
            guard let f = frames[tab.id] else { continue }
            if i < from, translationX < 0, leading < f.midX {
                dest = min(dest, i)
            } else if i > from, translationX > 0, trailing > f.midX {
                dest = max(dest, i)
            }
        }
        return dest
    }

    /// Horizontal offset for the sunken landing well at `target`, accounting for variable-width siblings shifting aside.
    static func wellX(from: Int, target: Int, dragWidth: CGFloat, targetFrame: CGRect) -> CGFloat {
        from < target ? (targetFrame.maxX - dragWidth) : targetFrame.minX
    }

    /// Horizontal displacement for a non-dragged sibling at `index` while `draggingID` hovers over `targetIndex`.
    static func siblingOffset(at index: Int, from: Int, target: Int, dragWidth: CGFloat, spacing: CGFloat) -> CGFloat {
        let shift = dragWidth + spacing
        if from < target, index > from, index <= target { return -shift }
        if from > target, index >= target, index < from { return shift }
        return 0
    }

    /// Clamp dragged tab offset to 12pt past either end of the strip (§10.6).
    static func clampedTranslation(for draggingID: String, raw: CGFloat, tabs: [ChatTabInfo], frames: [String: CGRect]) -> CGFloat {
        guard let origin = frames[draggingID],
              let firstID = tabs.first?.id, let lastID = tabs.last?.id,
              let firstFrame = frames[firstID], let lastFrame = frames[lastID] else { return raw }
        let minDx = (firstFrame.minX - 12) - origin.minX
        let maxDx = (lastFrame.maxX + 12) - origin.maxX
        return min(max(raw, minDx), maxDx)
    }
}

/// Chief chat tab strip (§10.6): sits under the chat header in both typed chat and live voice mode so you can add, switch, rearrange and close tabs without hanging up.
struct ChatTabStrip: View, Looked {
    @ObservedObject var c: Core
    @StateObject private var hover = ChatTabHover()
    @StateObject private var drag = ChatTabDrag()

    var body: some View {
        let _ = (c.look, c.tabsRev, c.questionsRev, c.approvalsRev)  // re-ink on light/dark or look flip and badge updates
        let reduceMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
        let dragFrom = drag.draggingID.flatMap { id in c.tabs.firstIndex(where: { $0.id == id }) }
        let dragWidth = drag.draggingID.flatMap { drag.frames[$0]?.width } ?? 0
        HStack(spacing: DS.Space.s4) {
            ScrollView(.horizontal, showsIndicators: false) {
                ZStack(alignment: .leading) {
                    if let dragFrom, let target = drag.targetIndex, target < c.tabs.count,
                       let wellFrame = drag.frames[c.tabs[target].id], dragWidth > 0 {
                        let wx = ChatTabDrag.wellX(from: dragFrom, target: target, dragWidth: dragWidth, targetFrame: wellFrame)
                        RoundedRectangle(cornerRadius: corner)
                            .fill(state(DS.Palette.bgSunken))
                            .overlay(RoundedRectangle(cornerRadius: corner).stroke(line.opacity(0.6), lineWidth: 1))
                            .frame(width: dragWidth, height: DS.Layout.controlHeightSm)
                            .offset(x: wx)
                            .animation(reduceMotion ? nil : .easeOut(duration: 0.15), value: target)
                    }
                    HStack(spacing: DS.Space.s4) {
                        ForEach(Array(c.tabs.enumerated()), id: \.element.id) { idx, tab in
                            tabButton(tab, index: idx, dragFrom: dragFrom, dragWidth: dragWidth, reduceMotion: reduceMotion)
                        }
                    }
                    .padding(.vertical, DS.Space.s4)
                }
                .coordinateSpace(name: "chat-tab-strip")
                .onPreferenceChange(ChatTabFrameKey.self) { next in
                    if drag.frames != next { drag.frames = next }
                }
            }
            addButton
        }
        .padding(.horizontal, DS.Space.s12)
        .frame(height: DS.Layout.controlHeightMd + DS.Space.s8)
        .background(chrome)
        .onChange(of: c.tabs.map(\.id)) { _, ids in
            if let activeDrag = drag.draggingID, !ids.contains(activeDrag) { drag.reset() }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didResignKeyNotification)) { _ in
            if drag.draggingID != nil { drag.cancel() }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didBecomeKeyNotification)) { _ in
            drag.clearCancelledIfReleased()
        }
        .onExitCommand {
            if drag.draggingID != nil { drag.cancel() }
        }
    }

    @ViewBuilder
    private func tabBadge(asking: Bool, working: Bool, fresh: Bool) -> some View {
        if asking {
            Image(ds: "needs-fill", size: iconSize(DS.TypeRole.caption.size))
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
    }

    @ViewBuilder
    private func tabContextMenu(_ tab: ChatTabInfo, canFork: Bool, canMoveLeft: Bool, canMoveRight: Bool, canClose: Bool, closing: Bool) -> some View {
        Button { c.forkTab(tab.id) } label: {
            Label { Text("Fork Tab") } icon: { Image(ds: "branch", size: iconSize(DS.TypeRole.caption.size)) }
        }
        .disabled(!canFork)
        if canMoveLeft || canMoveRight { Divider() }
        if canMoveLeft {
            Button { c.moveTab(tab.id, by: -1) } label: {
                Label { Text("Move Tab Left") } icon: { Image(ds: "chevron-left", size: iconSize(DS.TypeRole.caption.size)) }
            }
        }
        if canMoveRight {
            Button { c.moveTab(tab.id, by: 1) } label: {
                Label { Text("Move Tab Right") } icon: { Image(ds: "chevron-right", size: iconSize(DS.TypeRole.caption.size)) }
            }
        }
        if canClose {
            Divider()
            Button(role: .destructive) { c.closeTab(tab.id) } label: { Text("Close Tab") }
                .disabled(closing)
        }
    }

    private func tabButton(_ tab: ChatTabInfo, index: Int, dragFrom: Int?, dragWidth: CGFloat, reduceMotion: Bool) -> some View {
        let selected = tab.id == c.activeTabID
        let hovered = hover.id == tab.id && drag.draggingID == nil
        let asking = c.tabHasOpenQuestion(tab.id)
        let working = c.tabIsRunning(tab.id)
        let fresh = c.tabHasNewAnswer(tab.id)
        let canClose = c.tabs.count > 1
        let canFork = c.tabs.count < ChatTabInfo.maxTabs && !c.addingTab
        let canMoveLeft = index > 0
        let canMoveRight = index < c.tabs.count - 1
        let closing = c.closingTabIDs.contains(c.tabStateKey(tab.id))
        let showClose = canClose && (selected || hovered)
        let isDragging = drag.draggingID == tab.id
        let siblingShift: CGFloat = (!isDragging && dragFrom != nil && drag.targetIndex != nil)
            ? ChatTabDrag.siblingOffset(at: index, from: dragFrom!, target: drag.targetIndex!, dragWidth: dragWidth, spacing: DS.Space.s4)
            : 0
        let fill: Color = asking
            ? state(DS.Palette.statusNeedsBg)
            : selected
                ? (mono ? card : (lk.dark ? Color(DS.Palette.elementActive, dark: true) : bg))
                : (hovered ? card : .clear)
        let strokeColor: Color = asking
            ? (selected || hovered ? needs : state(DS.Palette.statusNeedsBorder))
            : selected
                ? (mono ? fg : (lk.dark ? .clear : line))
                : (mono && hovered ? line : .clear)
        let strokeWidth: CGFloat = (asking && selected) ? 1.5 : 1
        let titleColor: Color = asking
            ? (selected ? fg : needsInk)
            : (selected ? fg : (hovered ? fg : dim))
        let titleWeight: Font.Weight = (selected || asking) ? .semibold : .medium
        let badgeDesc = asking ? ", has open question" : working ? ", working" : fresh ? ", new answer" : ""

        return HStack(spacing: DS.Space.s4) {
            Button { c.switchTab(to: tab.id) } label: {
                HStack(spacing: DS.Space.s4) {
                    tabBadge(asking: asking, working: working, fresh: fresh)
                    Text(tab.title)
                        .font(ui(DS.TypeRole.label, titleWeight))
                        .foregroundColor(titleColor)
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
            .accessibilityAction(named: "Move Left") { if canMoveLeft { c.moveTab(tab.id, by: -1) } }
            .accessibilityAction(named: "Move Right") { if canMoveRight { c.moveTab(tab.id, by: 1) } }
            .accessibilityAction(named: "Fork Tab") { if canFork { c.forkTab(tab.id) } }

            if showClose {
                Button { c.closeTab(tab.id) } label: {
                    Image(ds: "close", size: iconSize(9), medium: true)
                        .foregroundColor(closing ? faint : (asking ? needsInk : dim))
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
        .overlay(RoundedRectangle(cornerRadius: corner).stroke(strokeColor, lineWidth: strokeWidth))
        .scaleEffect(isDragging ? 1.04 : 1.0)
        .offset(x: isDragging ? drag.translationX : siblingShift, y: isDragging ? -3 : 0)
        .background(GeometryReader { g in
            Color.clear.preference(key: ChatTabFrameKey.self, value: [tab.id: g.frame(in: .named("chat-tab-strip"))])
        })
        .shadow(color: isDragging ? Color.black.opacity(lk.dark ? 0.45 : 0.14) : .clear, radius: isDragging ? 8 : 0, y: isDragging ? 4 : 0)
        .zIndex(isDragging ? 10 : 0)
        .animation(isDragging || reduceMotion ? nil : .easeOut(duration: 0.15), value: siblingShift)
        .onHover { over in hover.id = over ? tab.id : (hover.id == tab.id ? nil : hover.id) }
        .simultaneousGesture(tabDragGesture(for: tab))
        .contextMenu {
            tabContextMenu(tab, canFork: canFork, canMoveLeft: canMoveLeft, canMoveRight: canMoveRight, canClose: canClose, closing: closing)
        }
    }

    private func tabDragGesture(for tab: ChatTabInfo) -> some Gesture {
        DragGesture(minimumDistance: 4, coordinateSpace: .named("chat-tab-strip"))
            .onChanged { val in
                guard c.tabs.count > 1, !drag.isCancelledGesture(val.startLocation) else { return }
                if drag.draggingID == nil {
                    drag.dragStart = val.startLocation
                    drag.draggingID = tab.id
                    if c.activeTabID != tab.id { c.switchTab(to: tab.id) }
                }
                guard drag.draggingID == tab.id else { return }
                let dx = ChatTabDrag.clampedTranslation(for: tab.id, raw: val.translation.width, tabs: c.tabs, frames: drag.frames)
                drag.translationX = dx
                drag.targetIndex = ChatTabDrag.targetIndex(for: tab.id, translationX: dx, tabs: c.tabs, frames: drag.frames)
            }
            .onEnded { val in
                if let cs = drag.cancelledStart, cs == val.startLocation {
                    drag.cancelledStart = nil
                    return
                }
                guard drag.draggingID == tab.id else { return }
                let dest = drag.targetIndex
                drag.reset()
                if let dest { c.moveTab(tab.id, to: dest) }
            }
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
