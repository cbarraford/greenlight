import Live
import SwiftUI

/// Chief: tabs of Chief conversations per paired host, synced with the Mac app. A reply streams in, with its choices as buttons and what needs your OK to allow or deny.
struct Chief: View {
    @Environment(Store.self) private var store
    let pair: () -> Void
    static let chosenKey = "chief-host"
    @AppStorage(chosenKey) private var chosen = ""
    @State private var words: [URL: [String: String]] = [:]   // what you're writing, per host and tab
    @State private var unsure: [URL: [String: Saying]] = [:]  // sent, with no word back: the same again keeps its id
    @State private var undecided: [URL: [String: Decision]] = [:]
    @State private var selectedTab: [URL: String] = [:]       // selected tab per host

    var body: some View {
        let host = store.chiefHost(chosen)
        Group {
            if let host {
                Talk(
                    host: host,
                    selectedTab: Binding { selectedTab[host.id] ?? "main" } set: { selectedTab[host.id] = $0 },
                    tabWords: Binding { words[host.id] ?? [:] } set: { words[host.id] = $0 },
                    tabUnsure: Binding { unsure[host.id] ?? [:] } set: { unsure[host.id] = $0 },
                    tabUndecided: Binding { undecided[host.id] ?? [:] } set: { undecided[host.id] = $0 },
                    chosen: $chosen,
                    pair: pair
                ).id(host.host)
            } else { none }
        }
        .background(Color.canvas)
        .toolbarTitleDisplayMode(.inline)
        .onChange(of: store.draft, initial: true) {
            guard let d = store.draft else { return }
            chosen = d.host.absoluteString
            let tab = selectedTab[d.host] ?? "main"
            var map = words[d.host] ?? [:]
            map[tab] = [map[tab] ?? "", d.text].filter { !$0.isEmpty }.joined(separator: "\n\n")
            words[d.host] = map
            store.draft = nil
        }
    }

    private var none: some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            Text("Chief").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader).accessibilityIdentifier("title")
            Text("Pair a host to talk to the Chief that runs there.").type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted)
            Button("Pair a host…", action: pair).buttonStyle(.ds(.primary))
        }
        .padding(DS.Space.s16)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
}

/// The conversations on one host, organized into shared tabs.
private struct Talk: View {
    @Environment(Store.self) private var store
    @Environment(\.scenePhase) private var phase
    @Environment(\.dynamicTypeSize) private var size
    let host: Store.HostState
    @Binding var selectedTab: String
    @Binding var tabWords: [String: String]
    @Binding var tabUnsure: [String: Saying]
    @Binding var tabUndecided: [String: Decision]
    @Binding var chosen: String
    let pair: () -> Void
    private struct TabState {
        var lines: [ChatLine]?
        var etag: String?
        var updated: Date?      // when they were last known to be right
        var note: String?
        var going: Saying?      // on its way
        var deciding = false
    }

    @State private var tabs: [ChatTab] = [.main]
    @State private var states: [String: TabState] = [:]
    @State private var seenReplyAt: [String: Double] = [:]
    @State private var lastTabsRev = 0
    @State private var lastSelectSeq = 0
    @State private var tabsBooted = false
    @State private var mutatingTab = false
    @State private var trouble: Trouble?    // why the conversation couldn't be read
    @State private var clearingTab: String? // captured when tapping "Start over" so a mid-dialog remote switch never clears the wrong tab
    @State private var beat = 0             // goes up to look at once, not at the next refresh

    @State private var voice: String?       // the Live Chat provider this host is set up with
    @State private var dialing = false
    @State private var call: Call?
    @State private var queued: String?      // said while Chief was still on something else
    @State private var mine: String?        // what this phone asked last in the call: only its answer is read out
    @State private var mineTab: String?     // which tab `mine` was asked in
    @State private var tries = 0            // goes up with each: the same one sent again may be over before the screen is drawn

    /// What `.task` runs for: a new one starts over.
    private struct Beat: Hashable { let phase: ScenePhase, beat: Int, reached: Bool, tab: String }
    private var lines: [ChatLine]? { states[selectedTab]?.lines }
    private var updated: Date? { states[selectedTab]?.updated }
    private var note: String? { states[selectedTab]?.note }
    private var going: Saying? { states[selectedTab]?.going }
    private var deciding: Bool { states[selectedTab]?.deciding == true }
    private var running: Turn? { lines?.last?.reply.flatMap { $0.over ? nil : $0 } }
    private var wordsBinding: Binding<String> {
        Binding { tabWords[selectedTab] ?? "" } set: { tabWords[selectedTab] = $0 }
    }

    /// What this phone asked last in a call, once nothing more will come for it: its reply is whole, or it was lost.
    private var answer: ChatLine? {
        guard let mine, mineTab == selectedTab else { return nil }
        return lines?.last { $0.id.hasSuffix(mine) && ($0.reply?.over == true || $0.lost != nil) }
    }

    private var busy: Bool { going != nil || deciding }

    private func cacheKey(_ tab: String) -> String { tab == "main" ? "chief" : "chief-\(tab)" }

    private func hasNewAnswer(_ t: ChatTab) -> Bool {
        guard t.id != selectedTab, !t.asking, !t.running, t.reply_at > 0 else { return false }
        return t.reply_at > (seenReplyAt[t.id] ?? 0)
    }

    /// Why the conversation may be an old one, and how old. By the message field: the conversation is scrolled to its end, so nobody would see it above.
    @ViewBuilder private var standing: some View {
        let talk = lines?.isEmpty == false
        Group {
            if let t = host.trouble {
                if talk { away(t) }
            } else if let trouble {
                if lines != nil { Note(words: outdated(trouble, updated.flatMap { isOld($0) ? ": it's from \(ago($0))." : nil } ?? "."), aloud: outdated(trouble, ".")) }
            } else if talk, let updated, isOld(updated) { Aged(at: updated) }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding([.horizontal, .top], DS.Space.s16)
        .background(Color.canvas)
    }

    /// Big words need the room, and so does why a message didn't go: then it's only what's wrong and how old this is.
    private func away(_ t: Trouble) -> some View {
        let roomy = !size.isAccessibilitySize && note == nil, head = t.head(host.host.name)
        return VStack(alignment: .leading, spacing: 0) {
            Note(words: [head + ".", roomy ? t.advice : nil, t.age(updated)].compactMap(\.self).joined(separator: " "), aloud: head)
            if roomy { Button("Try again") { Task { await store.refresh() } }.buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12) }
        }
    }

    private func outdated(_ t: Trouble, _ end: String) -> String {
        if case .refused(let why) = t { return "\(why) This may be out of date\(end)" }
        return said(t, "this may be out of date\(end)")
    }

    var body: some View {
        Group {
            if let call {
                LiveChat(call: call, line: lines?.last, next: queued, words: wordsBinding, note: note, going: going != nil, send: typed, tabs: { tabStrip }) { r, l in progress(r, l, last: true) }
                    .toolbar(.hidden, for: .navigationBar, .tabBar)
            } else { chat }
        }
        .task(id: Beat(phase: phase, beat: beat, reached: host.trouble == nil, tab: selectedTab)) {  // a host that's back is asked at once, whatever still waits for its answer
            guard phase == .active else { return }
            let tab = selectedTab
            if !tabsBooted, let keptTabs = store.known.last([ChatTab].self, "chief-tabs", host.host), !keptTabs.page.isEmpty {
                tabs = keptTabs.page
            }
            if states[tab]?.lines == nil, let was = store.known.last([ChatLine].self, cacheKey(tab), host.host) {
                states[tab, default: TabState()].lines = was.page
                states[tab, default: TabState()].updated = was.at
            }
            while !Task.isCancelled {
                await refresh(tab: selectedTab)
                if running != nil, trouble != .unreachable, trouble != .notRunning { await follow(tab: selectedTab) } else { try? await Task.sleep(for: store.every) }
            }
        }
        .task(id: "\(phase) \(host.trouble == nil)") { if phase == .active, voice == nil { voice = try? await API.voice(host.host) } }
        .onChange(of: host.trouble == .unpaired, initial: true) {
            if host.trouble == .unpaired {
                states = [:]; seenReplyAt = [:]; queued = nil; tabs = [.main]; selectedTab = "main"; lastTabsRev = 0; lastSelectSeq = 0; tabsBooted = false; clearingTab = nil
            }
        }  // as the store forgets its pages
        .onChange(of: running == nil) { was, over in
            if !was, over, call == nil, let said = lines?.last?.reply?.text { AccessibilityNotification.Announcement("Chief: \(said)").post() }
        }
        .onChange(of: call?.asked) { if let words = call?.asked?.words { heard(words) } }
        .onChange(of: busy ? nil : answer.map { "\($0.id) \(tries)" }) { answered() }  // a message sent again keeps its id, and may have its answer already
        .onChange(of: busy || running != nil) { next() }
        .task(id: dialing) { if dialing { await dial(); dialing = false } }
        .onChange(of: call?.phase) {
            guard case .ended(let why) = call?.phase else { return }
            if let q = queued { keep(q, inTab: selectedTab); queued = nil }  // it never went
            (call, mine, mineTab) = (nil, nil, nil)
            if let why { states[selectedTab, default: TabState()].note = why }
            UIApplication.shared.isIdleTimerDisabled = false
        }
        .onChange(of: phase) { if phase == .background { dialing = false; call?.end() } }  // no microphone behind a locked screen
        .onDisappear {
            call?.end()
            if let q = queued { keep(q, inTab: selectedTab); queued = nil }
            UIApplication.shared.isIdleTimerDisabled = false
        }
    }

    private var chat: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s24) {
                if lines?.isEmpty != false {  // else it's said over the message box
                    if let t = host.trouble {
                        TroubleRow(host: host, trouble: t, from: updated, pair: pair)
                    } else if let trouble {
                        if lines == nil { Problem(host: host, trouble: trouble, from: nil, pair: pair) }
                    } else { Aged(at: updated) }
                }
                if let lines {
                    if lines.isEmpty { empty }
                    ForEach(lines) { l in line(l, last: l.id == lines.last?.id) }
                } else if host.trouble == nil, trouble == nil { Skeleton() }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(DS.Space.s16)
        }
        .defaultScrollAnchor(lines?.isEmpty == false ? .bottom : .top)
        .defaultScrollAnchor(.top, for: .alignment)  // a short conversation starts under the title
        .id("\(selectedTab)-\(lines?.isEmpty != false)")  // the anchor counts when a scroll view first appears, so each tab and non-empty chat gets its own
        .scrollDismissesKeyboard(.interactively)
        .safeAreaInset(edge: .bottom) {
            if host.trouble != .unpaired {
                VStack(spacing: 0) {
                    standing
                    Composer(prompt: "Ask Chief", words: wordsBinding, note: note, going: going != nil, busy: deciding, stop: running == nil ? nil : { stop(lines?.last?.id) }) {
                        Task { await send(tabWords[selectedTab] ?? "") }
                    }
                }
            }
        }
        .safeAreaInset(edge: .top) { head }
        .toolbar(.hidden, for: .navigationBar)
        .confirmationDialog("Start over with Chief?", isPresented: Binding(get: { clearingTab != nil }, set: { if !$0 { clearingTab = nil } }), titleVisibility: .visible) {
            Button("Start over", role: .destructive) {
                if let target = clearingTab, tabs.contains(where: { $0.id == target }) {
                    act("clear", "Couldn't start over. Try again.", inTab: target)
                }
                clearingTab = nil
            }
        } message: { Text("This conversation is forgotten on \(host.host.name). Your goals and workspaces stay as they are.") }
    }

    private var head: some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) {
            ViewThatFits(in: .horizontal) {
                HStack(spacing: DS.Space.s8) { name; Spacer(minLength: 0); actions }
                VStack(alignment: .leading, spacing: DS.Space.s8) { name; actions }
            }
            if store.hosts.count > 1 { HostMenu(hosts: store.hosts.map(\.host), at: host.host, picked: chosen, chosen: $chosen).equatable() }
            if host.trouble != .unpaired { tabStrip }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s8)
        .background(Color.canvas)
    }

    private var tabStrip: some View {
        ChiefTabStrip(
            tabs: tabs,
            selected: selectedTab,
            freshIDs: Set(tabs.filter(hasNewAnswer).map(\.id)),
            canMutate: host.trouble == nil && !mutatingTab,
            select: { selectTab($0) },
            add: { addTab() },
            fork: { forkTab($0) },
            close: { closeTab($0) },
            move: { moveTab($0, to: $1) }
        ).equatable()
    }

    private var name: some View {
        Text("Chief").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).fixedSize().frame(minHeight: 44).accessibilityAddTraits(.isHeader).accessibilityIdentifier("title")
    }

    private var actions: some View {
        HStack(spacing: DS.Space.s8) {
            if lines?.isEmpty == false { Button("Start over") { clearingTab = selectedTab }.buttonStyle(.ds(.quiet)).fixedSize(horizontal: false, vertical: true).disabled(running != nil || busy) }  // big words wrap: the tab strip below must not take their second line
            if voice != nil, host.trouble == nil {
                Button { dialing = true } label: { HStack(spacing: DS.Space.s8) { Icon("waveform", 16); Text("Live Chat") } }.buttonStyle(.ds(.secondary)).fixedSize().disabled(dialing)
            }
        }
    }

    private var empty: some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            Icon("chat", 20).foregroundStyle(Color.muted).padding(.bottom, DS.Space.s4)
            Text("Ask about your goals, or say what you want done").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text("This conversation is your phone's own. Chief asks here before it does anything that needs your OK. Merges and sign-offs stay on your Mac.")
                .type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
        }
        .padding(.top, DS.Space.s32)
        .accessibilityElement(children: .combine)
    }

    // ---- one message and its reply

    private func line(_ l: ChatLine, last: Bool) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            if l.kind == "allowed" {
                Fact(icon: "check", words: "You allowed \(l.text)")
            } else {
                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    if !l.about.isEmpty { Text("Your answer to “\(l.about)”").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted) }
                    Text(l.text).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.ink).textSelection(.enabled)
                }
                .padding(DS.Space.s12)
                .background(Color(DS.Palette.elementRest), in: .rect(cornerRadius: DS.Radius.lg))
                .frame(maxWidth: .infinity, alignment: .trailing)
                .padding(.leading, DS.Space.s48)
                .accessibilityElement(children: .combine)
                .accessibilityLabel((l.about.isEmpty ? "" : "Your answer to “\(l.about)”. ") + "You: \(l.text)")
            }
            if l.lost != nil { missing(l, last: last) }
            if let r = l.reply { reply(r, l, last: last) }
        }
    }

    private func missing(_ l: ChatLine, last: Bool) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            Fact(icon: "alert", words: "\(host.host.name) stopped before Chief confirmed this, so it may not have arrived.")
            if last, l.kind != "allowed" {
                Button("Send again") { Task { await send(Saying.again(l), lost: l.id) } }.buttonStyle(.ds(.secondary)).disabled(busy)
            }
        }
    }

    @ViewBuilder private func reply(_ r: Turn, _ l: ChatLine, last: Bool) -> some View {
        if !r.steps.isEmpty { Steps(steps: r.steps, live: !r.over) }
        if !r.text.isEmpty { Prose(text: r.text).accessibilityIdentifier("reply") }
        progress(r, l, last: last)
    }

    /// What Chief is doing, what it needs your OK for, and its choices.
    @ViewBuilder private func progress(_ r: Turn, _ l: ChatLine, last: Bool) -> some View {
        if !r.over {
            HStack(spacing: DS.Space.s8) {
                ProgressView()
                Text(r.status.isEmpty ? "Thinking" : r.status).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            }
            .accessibilityElement(children: .combine)
        }
        if !r.approvals.isEmpty { approvals(r.approvals, l, last: last) }
        if last, r.over {
            ForEach(r.options, id: \.self) { o in
                Button { if !busy { tell(o) } } label: {
                    HStack(spacing: DS.Space.s8) {
                        if going?.text == o { ProgressView() }
                        Text(o)
                    }
                }
                .buttonStyle(.ds(.secondary)).disabled(busy)
            }
        }
    }

    /// What Chief was refused. Allowing runs a command once, and covers a read or a site for that one reply.
    @ViewBuilder private func approvals(_ all: [Turn.Approval], _ l: ChatLine, last: Bool) -> some View {
        let open = all.filter { !$0.held }
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            Text(open.isEmpty ? "Chief can't do this from your phone" : "Chief needs your OK").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            ForEach(all, id: \.id) { a in
                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    Text(a.tool == "Bash" ? "Run a command" : a.tool).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                    Text(a.what).type(DS.TypeRole.code).monospaced().foregroundStyle(Color.ink).textSelection(.enabled)
                        .padding(DS.Space.s8).frame(maxWidth: .infinity, alignment: .leading).background(Color.sunken, in: .rect(cornerRadius: DS.Radius.sm))
                    if a.held { Text("This stays on your Mac: ask Chief there.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted) }
                }
            }
            if let why = l.why { Note(words: why) }
            if let d = l.decided {
                Fact(icon: d == "allowed" ? "check" : "close", words: d == "allowed" ? "Allowed once" : "Denied")
            } else if last, !open.isEmpty {
                HStack(spacing: DS.Space.s8) {
                    Button("Deny") { decide(l, open, false) }.buttonStyle(.ds(.secondary))
                    Button(open.count == 1 ? "Allow once" : "Allow all \(open.count) once") { decide(l, open, true) }.buttonStyle(.ds(.secondary))
                }
                .disabled(busy)
            }
        }
        .card()
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("approval")
    }

    // ---- Tabs

    private func selectTab(_ id: String, saveOldDraft: Bool = true) {
        guard id != selectedTab, let target = tabs.first(where: { $0.id == id }) else { return }
        let oldTab = selectedTab
        if let call {
            if let q = queued {
                if saveOldDraft { keep(q, inTab: oldTab) }
                queued = nil
            }
            (mine, mineTab) = (nil, nil)
            call.switchTab(to: target.title)
        }
        selectedTab = id
        seenReplyAt[id] = max(seenReplyAt[id] ?? 0, target.reply_at)
        if states[id]?.lines == nil, let was = store.known.last([ChatLine].self, cacheKey(id), host.host) {
            states[id, default: TabState()].lines = was.page
            states[id, default: TabState()].updated = was.at
        }
        beat += 1
    }

    private func applyTabMeta(_ hostTabs: [ChatTab], rev: Int?, selected: String?, selectSeq: Int?, activeTab: String) {
        guard let outcome = ChiefTabMetaSync.apply(
            hostTabs: hostTabs, rev: rev, selected: selected, selectSeq: selectSeq,
            activeTab: activeTab, selectedTab: selectedTab,
            lastTabsRev: &lastTabsRev, tabsBooted: &tabsBooted, lastSelectSeq: &lastSelectSeq,
            seenReplyAt: &seenReplyAt,
            trackedKeys: Set(states.keys).union(seenReplyAt.keys).union(tabWords.keys).union(tabUnsure.keys).union(tabUndecided.keys)
        ) else { return }
        for gone in outcome.prunedIDs {
            states.removeValue(forKey: gone)
            tabWords.removeValue(forKey: gone)
            tabUnsure.removeValue(forKey: gone)
            tabUndecided.removeValue(forKey: gone)
        }
        if let ct = clearingTab, !outcome.validIDs.contains(ct) { clearingTab = nil }
        tabs = hostTabs
        store.keep(hostTabs, "chief-tabs", host.host)
        if let switchTo = outcome.selectTabID {
            selectTab(switchTo, saveOldDraft: outcome.validIDs.contains(selectedTab))
        }
    }

    private func mergeMutatedTabs(_ incoming: [ChatTab]) -> [ChatTab] {
        let existing = Dictionary(uniqueKeysWithValues: tabs.map { ($0.id, $0) })
        return incoming.map { t in
            let prev = existing[t.id]
            return ChatTab(id: t.id, title: t.title, running: prev?.running ?? t.running, asking: prev?.asking ?? t.asking, reply_at: prev?.reply_at ?? t.reply_at)
        }
    }

    private func addTab() {
        guard !mutatingTab else { return }
        mutatingTab = true
        Task {
            defer { mutatingTab = false }
            do throws(Trouble) {
                let res = try await API.addChatTab(host.host)
                guard store.paired(host.host) else { return }
                applyTabMeta(mergeMutatedTabs(res.tabs), rev: res.rev, selected: nil, selectSeq: nil, activeTab: selectedTab)
                seenReplyAt[res.tab.id] = 0
                selectTab(res.tab.id)
            } catch {
                states[selectedTab, default: TabState()].note = said(error, "couldn't add a tab.")
            }
        }
    }

    private func forkTab(_ sourceID: String) {
        guard !mutatingTab, tabs.count < 12 else { return }
        mutatingTab = true
        Task {
            defer { mutatingTab = false }
            do throws(Trouble) {
                let res = try await API.forkChatTab(host.host, from: sourceID)
                guard store.paired(host.host) else { return }
                applyTabMeta(mergeMutatedTabs(res.tabs), rev: res.rev, selected: nil, selectSeq: nil, activeTab: selectedTab)
                seenReplyAt[res.tab.id] = 0
                selectTab(res.tab.id)
                beat += 1
            } catch {
                states[selectedTab, default: TabState()].note = said(error, "couldn't fork that tab.")
            }
        }
    }

    private func closeTab(_ id: String) {
        guard !mutatingTab, tabs.count > 1, let idx = tabs.firstIndex(where: { $0.id == id }) else { return }
        mutatingTab = true
        let nextTab = id == selectedTab ? tabs[idx > 0 ? idx - 1 : 1].id : selectedTab
        Task {
            defer { mutatingTab = false }
            do throws(Trouble) {
                let res = try await API.closeChatTab(host.host, id)
                guard store.paired(host.host) else { return }
                applyTabMeta(mergeMutatedTabs(res.tabs), rev: res.rev, selected: nil, selectSeq: nil, activeTab: selectedTab)
                if id == selectedTab, !tabs.contains(where: { $0.id == id }) {
                    let pick = tabs.contains(where: { $0.id == nextTab }) ? nextTab : (tabs.first?.id ?? "main")
                    selectTab(pick, saveOldDraft: false)
                } else {
                    beat += 1
                }
            } catch {
                states[selectedTab, default: TabState()].note = said(error, "couldn't close that tab.")
            }
        }
    }

    private func moveTab(_ id: String, to destinationIndex: Int) {
        guard !mutatingTab, let reordered = ChiefTabMetaSync.reordered(tabs, moving: id, to: destinationIndex) else { return }
        let previous = tabs
        let revAtStart = lastTabsRev
        tabs = reordered
        store.keep(reordered, "chief-tabs", host.host)
        mutatingTab = true
        Task {
            defer { mutatingTab = false }
            do throws(Trouble) {
                let res = try await API.reorderChatTabs(host.host, order: reordered.map(\.id))
                guard store.paired(host.host) else { return }
                applyTabMeta(mergeMutatedTabs(res.tabs), rev: res.rev, selected: nil, selectSeq: nil, activeTab: selectedTab)
            } catch {
                guard store.paired(host.host) else { return }
                if lastTabsRev == revAtStart {
                    tabs = previous
                    store.keep(previous, "chief-tabs", host.host)
                    states[selectedTab]?.etag = nil
                    beat += 1
                }
                states[selectedTab, default: TabState()].note = said(error, "couldn't reorder tabs.")
            }
        }
    }

    // ---- Live Chat

    /// The host is asked again which service it has: that can have changed since this screen opened.
    private func dial() async {
        do throws(Trouble) { voice = try await API.voice(host.host) } catch {
            if !Task.isCancelled { states[selectedTab, default: TabState()].note = said(error, "Live Chat didn't start.") }
            return
        }
        guard !Task.isCancelled else { return }
        guard let voice else { states[selectedTab, default: TabState()].note = "Live Chat is no longer set up on \(host.host.name)."; return }
        let silent = GreenlightApp.argument("live-silent") != nil  // the simulator has no microphone to grant
        guard let c = Call(kind: voice, at: host.host.url.appending(path: "v1/live"), token: host.host.token, silent: silent) else {
            states[selectedTab, default: TabState()].note = "This app doesn't know this host's voice service. Update the app."
            return
        }
        call = c
        states[selectedTab, default: TabState()].note = nil
        UIApplication.shared.isIdleTimerDisabled = true
        Task { await c.start() }
    }

    /// Something you said or typed in a call. While Chief is still on the last thing, it waits its turn, and that reply isn't read out.
    private func heard(_ words: String) {
        let tab = selectedTab
        let word = words.lowercased().trimmingCharacters(in: .punctuationCharacters.union(.whitespacesAndNewlines))
        let choice = running == nil && lines?.last?.reply?.options.contains { $0.lowercased() == word } == true
        if ["stop", "stop it", "stop that", "cancel", "cancel that", "never mind", "nevermind"].contains(word), !choice {
            queued = nil
            call?.hush()
            guard busy else {
                if running != nil { stop(lines?.last?.id, inTab: tab) }
                return
            }
            let sent = mine
            Task {
                while states[tab]?.going != nil || states[tab]?.deciding == true { try? await Task.sleep(for: .milliseconds(50)) }  // a message on its way has to arrive to be stopped
                await refresh(tab: tab)
                // one that never arrived needs no stop, and what came after it isn't what you meant
                if trouble == nil, let sent, states[tab]?.lines?.last?.id.hasSuffix(sent) != true { return }
                stop(sent, inTab: tab)
            }
        } else if running != nil || busy {
            queued = [queued, words].compactMap(\.self).joined(separator: " ")
        } else { tell(words, inTab: tab) }
    }

    private func typed() {
        let tab = selectedTab
        let said = tabWords[tab] ?? ""
        tabWords[tab] = ""
        heard(said)
    }

    /// Said, tapped or typed: Chief gets it the same way. In a call, what went wrong is read out too, and the words are kept.
    private func tell(_ text: String, inTab targetTab: String? = nil) {
        let tab = targetTab ?? selectedTab
        guard let m = begin(text, inTab: tab) else { return }
        let inCall = call != nil, asked = call?.asked  // it may be over before the host has answered, or you may have asked for more
        call?.wait()
        Task {
            guard let why = await post(m, inTab: tab), inCall else { return }  // not `note`: a stop that came through meanwhile clears that
            keep(text, inTab: tab)
            if selectedTab == tab {
                call?.answer(why, last: queued == nil && call?.asked == asked)
            }
        }
    }

    /// Back in the message field, after what's there: it's yours to send.
    private func keep(_ text: String, inTab tab: String) {
        let cur = tabWords[tab] ?? ""
        if cur != text { tabWords[tab] = cur.isEmpty ? text : cur + "\n\n" + text }
    }

    /// What waited goes once Chief is free.
    private func next() {
        let tab = selectedTab
        guard call != nil, let text = queued, !busy, running == nil else { return }
        queued = nil
        tell(text, inTab: tab)
    }

    private func answered() {
        guard let call, !busy, let l = answer, queued == nil else { return }
        guard let r = l.reply else { return call.answer("That may not have reached Chief. Say it again.") }
        var say = [r.text]
        if r.approvals.contains(where: { !$0.held }), l.decided == nil { say.append("I need your OK for something. It's on the screen.") }
        if !r.options.isEmpty { say.append("You could say: \(r.options.joined(separator: ", or ")).") }
        call.answer(say.joined(separator: "\n"))
    }

    // ---- talking to the host

    private func refresh(tab targetTab: String? = nil) async {
        let tab = targetTab ?? selectedTab
        do throws(Trouble) {
            let new = try await API.chief(host.host, tab: tab, etag: states[tab]?.etag)
            guard !Task.isCancelled, store.paired(host.host) else { return }
            if let new {
                let actualTab = new.0.tab ?? tab
                if let hostTabs = new.0.tabs {
                    applyTabMeta(hostTabs, rev: new.0.tabs_rev, selected: new.0.selected, selectSeq: new.0.select_seq, activeTab: actualTab)
                }
                if actualTab != tab, tab == selectedTab {
                    selectTab(actualTab, saveOldDraft: tabs.contains(where: { $0.id == tab }))
                }
                states[actualTab, default: TabState()].lines = new.0.messages
                states[actualTab, default: TabState()].etag = new.etag
                states[actualTab, default: TabState()].updated = .now
                store.keep(new.0.messages, cacheKey(actualTab), host.host)
                if let d = tabUndecided[actualTab], states[actualTab]?.lines?.first(where: { $0.id == d.asked })?.decided != nil {  // it did arrive
                    tabUndecided[actualTab] = nil
                    if states[actualTab]?.note?.hasSuffix(Self.unheard) == true { states[actualTab]?.note = nil }
                }
            } else {
                store.keep(nil as [ChatLine]?, cacheKey(tab), host.host)
                states[tab, default: TabState()].updated = .now
            }
            trouble = nil
        } catch {
            if !Task.isCancelled { trouble = error }
        }
    }

    /// The reply as it's written: the host answers each time there's more, or when Chief switches/renames tabs mid-turn.
    private func follow(tab: String) async {
        while selectedTab == tab, let r = states[tab]?.lines?.last?.reply, !r.over, !Task.isCancelled {
            let got: Turn?
            do throws(Trouble) { got = try await API.turn(host.host, r.turn, tab: tab, after: r.rev, tabsRev: lastTabsRev) } catch {
                try? await Task.sleep(for: .seconds(1))
                return
            }
            guard let got, !Task.isCancelled else { return }
            if let hostTabs = got.tabs {
                applyTabMeta(hostTabs, rev: got.tabs_rev, selected: got.selected, selectSeq: got.select_seq, activeTab: selectedTab)
            }
            guard let i = states[tab]?.lines?.lastIndex(where: { $0.reply?.turn == got.turn }) else { return }
            states[tab]?.lines?[i].reply = got
            states[tab]?.etag = nil
            states[tab]?.updated = .now
            if got.over { store.keep(states[tab]?.lines, cacheKey(tab), host.host) }  // the next look may never come
        }
    }

    private func send(_ text: String, lost: String? = nil, inTab targetTab: String? = nil) async {
        let tab = targetTab ?? selectedTab
        if let m = begin(text, lost: lost, inTab: tab) { _ = await post(m, inTab: tab) }
    }

    /// Takes the one place there is for a message on its way, at once: a second tap finds it taken.
    private func begin(_ text: String, lost: String? = nil, inTab tab: String) -> Saying? {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard states[tab]?.going == nil, states[tab]?.deciding != true, !text.isEmpty else { return nil }
        let m = Saying.next(text, after: tabUnsure[tab], lost: lost, tab: tab)
        states[tab, default: TabState()].going = m
        states[tab, default: TabState()].note = nil
        (mine, mineTab, tries) = (m.id, tab, tries + 1)
        return m
    }

    /// Why it didn't go, or may not have.
    private func post(_ m: Saying, inTab tab: String) async -> String? {
        let why: String?
        defer { states[tab]?.going = nil }
        do throws(Trouble) {
            why = try await API.chief(host.host, "send", m)
            states[tab, default: TabState()].note = why
            tabUnsure[tab] = nil
            if why == nil, (tabWords[tab] ?? "").trimmingCharacters(in: .whitespacesAndNewlines) == m.text { tabWords[tab] = "" }
            await refresh(tab: tab)  // so what waits for this reply sees that there is one
        } catch {
            tabUnsure[tab] = m
            why = said(error, "this may not have arrived. Send it again: Chief gets it once.")
            states[tab, default: TabState()].note = why
        }
        beat += 1
        return why
    }

    private static let unheard = "your answer may not have arrived. This shows it once it has."

    private func decide(_ l: ChatLine, _ open: [Turn.Approval], _ yes: Bool) {
        let tab = selectedTab
        guard states[tab]?.going == nil, states[tab]?.deciding != true else { return }
        let d = Decision(asked: l.id, ids: open.map(\.id), allow: yes, tab: tab).after(tabUndecided[tab])
        states[tab, default: TabState()].deciding = true
        (mine, mineTab, tries) = (d.id, tab, tries + 1)
        Task {
            do throws(Trouble) {
                states[tab, default: TabState()].note = try await API.chief(host.host, "decide", d)
                tabUndecided[tab] = nil
            } catch {
                tabUndecided[tab] = d
                states[tab, default: TabState()].note = said(error, Self.unheard)
            }
            await refresh(tab: tab)
            states[tab]?.deciding = false
            beat += 1
        }
    }

    /// Only that message: what was asked since goes on.
    private func stop(_ id: String?, inTab targetTab: String? = nil) {
        let tab = targetTab ?? selectedTab
        var body: [String: String] = ["tab": tab]
        if let id { body["of"] = id }
        act("stop", "Couldn't stop it. Try again.", body, inTab: tab)
    }

    /// "stop" or "clear".
    private func act(_ op: String, _ otherwise: String, _ body: [String: String] = [:], inTab tab: String) {
        var payload = body
        if payload["tab"] == nil { payload["tab"] = tab }
        Task {
            do throws(Trouble) { states[tab, default: TabState()].note = try await API.chief(host.host, op, payload) } catch { states[tab, default: TabState()].note = otherwise }
            states[tab]?.etag = nil
            beat += 1
        }
    }

    private func said(_ t: Trouble, _ after: String) -> String {
        switch t {
        case .unreachable, .notRunning: "Couldn't reach \(host.host.name), so \(after)"
        case .unpaired: "\(host.host.name) no longer knows this iPhone. Pair it again."
        case .refused(let why): why
        }
    }
}

/// Shared horizontal tab strip for Chief typed chat and Live Chat (DESIGN.md §10.6, 44pt iOS touch targets).
/// Conforms to `Equatable` so periodic conversation refreshes do not redraw an open tab context menu and drop taps.
private struct ChiefTabStrip: View, Equatable {
    let tabs: [ChatTab]
    let selected: String
    let freshIDs: Set<String>
    let canMutate: Bool
    let select: (String) -> Void
    let add: () -> Void
    let fork: (String) -> Void
    let close: (String) -> Void
    let move: (String, Int) -> Void

    nonisolated static func == (a: Self, b: Self) -> Bool {
        a.tabs == b.tabs && a.selected == b.selected && a.freshIDs == b.freshIDs && a.canMutate == b.canMutate
    }

    var body: some View {
        HStack(spacing: DS.Space.s4) {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: DS.Space.s8) {
                    ForEach(Array(tabs.enumerated()), id: \.element.id) { idx, tab in
                        pill(tab, index: idx)
                    }
                }
            }
            if canMutate, tabs.count < 12 {
                Button(action: add) {
                    Icon("plus", 16)
                        .foregroundStyle(Color.ink)
                        .frame(minWidth: 44, minHeight: 44)
                        .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("New tab")
                .accessibilityIdentifier("chief-tab-add")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("chief-tab-strip")
    }

    @ViewBuilder
    private func pillBadge(_ tab: ChatTab, fresh: Bool) -> some View {
        if tab.asking {
            Icon("needs-fill", 12).foregroundStyle(Color.needs)
        } else if tab.running {
            Icon("working", 12).foregroundStyle(Color(DS.Palette.statusWorkingFg))
        } else if fresh {
            Circle().fill(Color.go).frame(width: 7, height: 7).accessibilityHidden(true)
        }
    }

    @ViewBuilder
    private func pillMenu(_ tab: ChatTab, index: Int, canFork: Bool, canMoveLeft: Bool, canMoveRight: Bool) -> some View {
        if canFork { Button("Fork Tab") { fork(tab.id) } }
        if canMoveLeft { Button("Move Left") { move(tab.id, index - 1) } }
        if canMoveRight { Button("Move Right") { move(tab.id, index + 1) } }
        if tabs.count > 1, canMutate { Button("Close Tab", role: .destructive) { close(tab.id) } }
    }

    private func pillButton(_ tab: ChatTab, index: Int, isSelected: Bool, fresh: Bool, canFork: Bool, canMoveLeft: Bool, canMoveRight: Bool) -> some View {
        let badge = tab.asking ? ", has open question" : tab.running ? ", working" : fresh ? ", new answer" : ""
        let titleInk: Color = tab.asking ? (isSelected ? Color.ink : Color.needs) : (isSelected ? Color.ink : Color.muted)
        let titleWeight = (isSelected || tab.asking) ? 600 : 500
        return Button { select(tab.id) } label: {
            HStack(spacing: DS.Space.s4) {
                pillBadge(tab, fresh: fresh)
                Text(tab.title)
                    .type(DS.TypeRole.label, titleWeight)
                    .foregroundStyle(titleInk)
                    .lineLimit(1)
            }
            .padding(.horizontal, DS.Space.s12)
            .frame(minWidth: 44, minHeight: 44)
            .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .accessibilityLabel("\(tab.title)\(badge)")
        .accessibilityAddTraits(isSelected ? .isSelected : [])
        .accessibilityIdentifier("chief-tab-\(tab.id)")
        .accessibilityAction(named: "Move Left") { if canMoveLeft { move(tab.id, index - 1) } }
        .accessibilityAction(named: "Move Right") { if canMoveRight { move(tab.id, index + 1) } }
        .accessibilityAction(named: "Fork Tab") { if canFork { fork(tab.id) } }
    }

    private func pill(_ tab: ChatTab, index: Int) -> some View {
        let isSelected = tab.id == selected
        let fresh = freshIDs.contains(tab.id)
        let canMoveLeft = canMutate && index > 0
        let canMoveRight = canMutate && index < tabs.count - 1
        let canFork = canMutate && tabs.count < 12
        let fill: Color = tab.asking ? Color(DS.Palette.statusNeedsBg) : (isSelected ? Color.surface : Color.clear)
        let border: Color = tab.asking
            ? (isSelected ? Color(DS.Palette.statusNeedsSolid) : Color(DS.Palette.statusNeedsBorder))
            : (isSelected ? Color.edge : Color.hairline)
        let borderWidth: CGFloat = (tab.asking && isSelected) ? 1.5 : 1

        return HStack(spacing: 0) {
            pillButton(tab, index: index, isSelected: isSelected, fresh: fresh, canFork: canFork, canMoveLeft: canMoveLeft, canMoveRight: canMoveRight)

            if isSelected, tabs.count > 1, canMutate {
                Button { close(tab.id) } label: {
                    Icon("close", 12)
                        .foregroundStyle(tab.asking ? Color.needs : Color.muted)
                        .frame(minWidth: 44, minHeight: 44)
                        .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Close \(tab.title)")
                .accessibilityIdentifier("chief-tab-close-\(tab.id)")
            }
        }
        .background(fill, in: .rect(cornerRadius: DS.Radius.sm))
        .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(border, lineWidth: borderWidth))
        .contextMenu {
            pillMenu(tab, index: index, canFork: canFork, canMoveLeft: canMoveLeft, canMoveRight: canMoveRight)
        }
        .draggable(tab.id)
        .dropDestination(for: String.self) { items, _ in
            guard canMutate, let draggedID = items.first, draggedID != tab.id else { return false }
            move(draggedID, index)
            return true
        }
    }
}

/// One line about what happened, with its glyph.
private struct Fact: View {
    let icon: String, words: String
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
            Icon(icon, 12)
            Text(words).type(DS.TypeRole.bodyCopy)
        }
        .foregroundStyle(Color.muted)
        .accessibilityElement(children: .combine)
    }
}

/// What Chief did on the way to its reply: the last few while it works, then folded away.
private struct Steps: View {
    let steps: [Turn.Step], live: Bool
    @State private var open = false

    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            if live || open {
                ForEach(Array((live ? steps.suffix(3) : steps[...]).enumerated()), id: \.offset) { _, s in
                    Fact(icon: s.ok == nil ? "ring" : s.ok == true ? "check" : "close", words: s.title)
                }
            }
            if !live {
                Button { open.toggle() } label: {
                    HStack(spacing: DS.Space.s4) {
                        Text(open ? "Hide steps" : steps.count == 1 ? "1 step" : "\(steps.count) steps")
                        Icon(open ? "chevron-up" : "chevron-down", 12)
                    }
                }
                .buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12).padding(.vertical, -DS.Space.s8)
            }
        }
    }
}

/// Chief's words. Markdown is read for its structure: paragraphs, headings, lists and code.
struct Prose: View {
    let text: String

    enum Block: Hashable { case words(String), heading(String), item(String, String), code(String) }

    /// Line by line, as Chief writes it. Anything else is a paragraph.
    static func blocks(_ text: String) -> [Block] {
        var out: [Block] = [], para: [String] = [], code: [String]?
        func flush() { if !para.isEmpty { out.append(.words(para.joined(separator: "\n"))) }; para = [] }
        for raw in text.components(separatedBy: "\n") {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.hasPrefix("```") {
                if let c = code { out.append(.code(c.joined(separator: "\n"))); code = nil } else { flush(); code = [] }
            } else if code != nil {
                code?.append(raw)
            } else if line.isEmpty {
                flush()
            } else if let m = line.wholeMatch(of: /#{1,6}\s+(.+)/) {
                flush(); out.append(.heading(String(m.1)))
            } else if let m = line.wholeMatch(of: /([-*•]|\d{1,3}[.)])\s+(.+)/) {
                flush(); out.append(.item(m.1.first?.isNumber == true ? String(m.1) : "•", String(m.2)))
            } else {
                para.append(line)
            }
        }
        if let c = code { out.append(.code(c.joined(separator: "\n"))) }
        flush()
        return out
    }

    /// Bold, code and links inside a line. Only a web link stays one.
    static func inline(_ s: String) -> AttributedString {
        guard var a = try? AttributedString(markdown: s, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)) else { return AttributedString(s) }
        for run in a.runs where run.link != nil && run.link?.scheme != "https" { a[run.range].link = nil }
        return a
    }

    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            ForEach(Array(Prose.blocks(text).enumerated()), id: \.offset) { _, b in
                switch b {
                case .words(let s): Text(Prose.inline(s)).type(DS.TypeRole.titleSm, 400)
                case .heading(let s): Text(Prose.inline(s)).type(DS.TypeRole.titleSm).accessibilityAddTraits(.isHeader)
                case .item(let mark, let s):
                    HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                        Text(mark).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted)
                        Text(Prose.inline(s)).type(DS.TypeRole.titleSm, 400)
                    }
                    .accessibilityElement(children: .combine)
                case .code(let s):
                    Text(s).type(DS.TypeRole.code).monospaced().padding(DS.Space.s8).frame(maxWidth: .infinity, alignment: .leading)
                        .background(Color.sunken, in: .rect(cornerRadius: DS.Radius.sm))
                }
            }
        }
        .foregroundStyle(Color.ink)
        .tint(.goInk)
        .textSelection(.enabled)
        .accessibilityElement(children: .contain)
    }
}

/// The field at the bottom of a screen that talks to someone. With `stop`, it stops what's running instead of sending.
struct Composer: View {
    let prompt: String
    @Binding var words: String
    let note: String?, going: Bool
    var held = false, busy = false  // busy: something else is on its way
    var wait = false  // the words stay and can be changed, but can't be sent yet
    var stop: (() -> Void)?
    let send: () -> Void

    var body: some View {
        let ready = !words.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && !going && !busy && !held && !wait
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            if let note { Note(words: note) }
            HStack(alignment: .bottom, spacing: 0) {
                WordsField(prompt: prompt, words: $words).disabled(held)
                Button(action: stop ?? send) {
                    Group { if going { ProgressView() } else { Image(ds: stop == nil ? "arrow-up" : "stop", size: 20) } }
                        .foregroundStyle(stop != nil ? Color.ink : ready ? .goInk : .muted).frame(width: 44, height: 44).contentShape(.rect)
                }
                .buttonStyle(.plain).disabled(stop == nil && !ready).accessibilityLabel(stop == nil ? "Send" : "Stop")
            }
            .background(Color.surface, in: .rect(cornerRadius: DS.Radius.lg))
            .overlay(RoundedRectangle(cornerRadius: DS.Radius.lg).strokeBorder(Color.edge))
        }
        .padding(DS.Space.s16)
        .background(Color.canvas)
    }
}

/// Whose Chief this is. Its own view, drawn again only when the hosts or the choice change: a refresh that redraws an open menu can take the tap that chose a host.
private struct HostMenu: View, Equatable {
    let hosts: [Host]
    let at: Host
    let picked: String  // what `chosen` says: a binding can't be compared
    @Binding var chosen: String

    nonisolated static func == (a: Self, b: Self) -> Bool { a.hosts == b.hosts && a.at == b.at && a.picked == b.picked }

    var body: some View {
        Menu {
            Picker("Host", selection: $chosen) { ForEach(hosts) { Text($0.name).tag($0.id.absoluteString) } }
        } label: {
            HStack(spacing: DS.Space.s4) {
                Text("On \(at.name)").type(DS.TypeRole.titleSm, 400)
                Icon("chevron-down", 12)
            }
            .foregroundStyle(Color.muted).frame(minHeight: 44).contentShape(.rect)
        }
        .accessibilityLabel("Host: \(at.name)")
    }
}

/// Pure tab-metadata reconciliation used by `Talk.applyTabMeta` (and unit-tested in `GreenlightTests`).
enum ChiefTabMetaSync {
    struct Outcome: Equatable, Sendable {
        let validIDs: Set<String>
        let prunedIDs: Set<String>
        let selectTabID: String?
    }

    static func apply(
        hostTabs: [ChatTab], rev: Int?, selected: String?, selectSeq: Int?,
        activeTab: String, selectedTab: String,
        lastTabsRev: inout Int, tabsBooted: inout Bool, lastSelectSeq: inout Int,
        seenReplyAt: inout [String: Double], trackedKeys: Set<String>
    ) -> Outcome? {
        guard !hostTabs.isEmpty else { return nil }
        let incomingRev = rev ?? 0
        if lastTabsRev > 0, incomingRev < lastTabsRev { return nil }
        if incomingRev > 0 { lastTabsRev = incomingRev }
        let wasBooted = tabsBooted
        if !wasBooted, let seq = selectSeq {
            tabsBooted = true
            for t in hostTabs { seenReplyAt[t.id] = max(seenReplyAt[t.id] ?? 0, t.reply_at) }
            lastSelectSeq = seq
        }
        let validIDs = Set(hostTabs.map(\.id))
        let prunedIDs = trackedKeys.subtracting(validIDs)
        for gone in prunedIDs { seenReplyAt.removeValue(forKey: gone) }
        if let active = hostTabs.first(where: { $0.id == activeTab }), activeTab == selectedTab {
            seenReplyAt[activeTab] = max(seenReplyAt[activeTab] ?? 0, active.reply_at)
        }
        var selectTabID: String?
        if wasBooted, let seq = selectSeq, seq > lastSelectSeq, let wanted = selected, validIDs.contains(wanted) {
            lastSelectSeq = seq
            if wanted != selectedTab { selectTabID = wanted }
        }
        return Outcome(validIDs: validIDs, prunedIDs: prunedIDs, selectTabID: selectTabID)
    }

    /// Reorder `tabs` by moving `id` to `destinationIndex` (clamped). Returns nil if no-op or missing.
    static func reordered(_ tabs: [ChatTab], moving id: String, to destinationIndex: Int) -> [ChatTab]? {
        guard tabs.count > 1, let from = tabs.firstIndex(where: { $0.id == id }) else { return nil }
        let to = min(max(0, destinationIndex), tabs.count - 1)
        guard from != to else { return nil }
        var out = tabs
        let item = out.remove(at: from)
        out.insert(item, at: to)
        return out
    }
}
