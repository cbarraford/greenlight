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
    @State private var tabs: [ChatTab] = [.main]
    @State private var tabLines: [String: [ChatLine]] = [:]
    @State private var tabEtags: [String: String] = [:]
    @State private var tabUpdated: [String: Date] = [:]
    @State private var tabNote: [String: String] = [:]
    @State private var tabGoing: [String: Saying] = [:]
    @State private var tabDeciding: [String: Bool] = [:]
    @State private var tabQueued: [String: String] = [:]
    @State private var seenReplyAt: [String: Double] = [:]
    @State private var lastSelectSeq = 0
    @State private var tabsBooted = false
    @State private var mutatingTab = false
    @State private var trouble: Trouble?    // why the conversation couldn't be read
    @State private var clearing = false
    @State private var beat = 0             // goes up to look at once, not at the next refresh

    @State private var voice: String?       // the Live Chat provider this host is set up with
    @State private var dialing = false
    @State private var call: Call?
    @State private var mine: String?        // what this phone asked last in the call: only its answer is read out
    @State private var mineTab: String?     // which tab `mine` was asked in
    @State private var tries = 0            // goes up with each: the same one sent again may be over before the screen is drawn

    /// What `.task` runs for: a new one starts over.
    private struct Beat: Hashable { let phase: ScenePhase, beat: Int, reached: Bool, tab: String }
    private var lines: [ChatLine]? { tabLines[selectedTab] }
    private var updated: Date? { tabUpdated[selectedTab] }
    private var note: String? { tabNote[selectedTab] }
    private var going: Saying? { tabGoing[selectedTab] }
    private var deciding: Bool { tabDeciding[selectedTab] == true }
    private var queued: String? { tabQueued[selectedTab] }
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
            if tabLines[tab] == nil, let was = store.known.last([ChatLine].self, cacheKey(tab), host.host) {
                tabLines[tab] = was.page
                tabUpdated[tab] = was.at
            }
            while !Task.isCancelled {
                await refresh(tab: selectedTab)
                if running != nil, trouble != .unreachable, trouble != .notRunning { await follow(tab: selectedTab) } else { try? await Task.sleep(for: store.every) }
            }
        }
        .task(id: "\(phase) \(host.trouble == nil)") { if phase == .active, voice == nil { voice = try? await API.voice(host.host) } }
        .onChange(of: host.trouble == .unpaired, initial: true) {
            if host.trouble == .unpaired {
                tabLines = [:]; tabEtags = [:]; tabUpdated = [:]; tabs = [.main]; selectedTab = "main"; lastSelectSeq = 0; tabsBooted = false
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
            if let q = tabQueued.removeValue(forKey: selectedTab) { keep(q, inTab: selectedTab) }  // it never went
            (call, mine, mineTab) = (nil, nil, nil)
            if let why { tabNote[selectedTab] = why }
            UIApplication.shared.isIdleTimerDisabled = false
        }
        .onChange(of: phase) { if phase == .background { dialing = false; call?.end() } }  // no microphone behind a locked screen
        .onDisappear {
            call?.end()
            for (tab, q) in tabQueued { keep(q, inTab: tab) }
            tabQueued = [:]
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
        .confirmationDialog("Start over with Chief?", isPresented: $clearing, titleVisibility: .visible) {
            Button("Start over", role: .destructive) { act("clear", "Couldn't start over. Try again.", inTab: selectedTab) }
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
            hasNewAnswer: hasNewAnswer,
            canMutate: host.trouble == nil && !mutatingTab,
            select: { selectTab($0) },
            add: { addTab() },
            close: { closeTab($0) }
        )
    }

    private var name: some View {
        Text("Chief").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).fixedSize().frame(minHeight: 44).accessibilityAddTraits(.isHeader).accessibilityIdentifier("title")
    }

    private var actions: some View {
        HStack(spacing: DS.Space.s8) {
            if lines?.isEmpty == false { Button("Start over") { clearing = true }.buttonStyle(.ds(.quiet)).disabled(running != nil || busy) }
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

    private func selectTab(_ id: String) {
        guard id != selectedTab, let target = tabs.first(where: { $0.id == id }) else { return }
        let oldTab = selectedTab
        if let call {
            if let q = tabQueued.removeValue(forKey: oldTab) { keep(q, inTab: oldTab) }
            (mine, mineTab) = (nil, nil)
            call.switchTab(to: target.title)
        }
        selectedTab = id
        seenReplyAt[id] = max(seenReplyAt[id] ?? 0, target.reply_at)
        if tabLines[id] == nil, let was = store.known.last([ChatLine].self, cacheKey(id), host.host) {
            tabLines[id] = was.page
            tabUpdated[id] = was.at
        }
        beat += 1
    }

    private func addTab() {
        guard !mutatingTab else { return }
        mutatingTab = true
        Task {
            defer { mutatingTab = false }
            do throws(Trouble) {
                let res = try await API.addChatTab(host.host)
                guard store.paired(host.host) else { return }
                let existing = Dictionary(uniqueKeysWithValues: tabs.map { ($0.id, $0) })
                tabs = res.tabs.map { existing[$0.id] ?? $0 }
                store.keep(tabs, "chief-tabs", host.host)
                seenReplyAt[res.tab.id] = 0
                selectTab(res.tab.id)
            } catch {
                tabNote[selectedTab] = said(error, "couldn't add a tab.")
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
                let remaining = try await API.closeChatTab(host.host, id)
                guard store.paired(host.host) else { return }
                let existing = Dictionary(uniqueKeysWithValues: tabs.map { ($0.id, $0) })
                tabs = remaining.map { existing[$0.id] ?? $0 }
                store.keep(tabs, "chief-tabs", host.host)
                if id == selectedTab {
                    let pick = tabs.contains(where: { $0.id == nextTab }) ? nextTab : (tabs.first?.id ?? "main")
                    selectTab(pick)
                }
                tabLines.removeValue(forKey: id)
                tabEtags.removeValue(forKey: id)
                tabUpdated.removeValue(forKey: id)
                tabNote.removeValue(forKey: id)
                tabGoing.removeValue(forKey: id)
                tabDeciding.removeValue(forKey: id)
                tabQueued.removeValue(forKey: id)
                tabWords.removeValue(forKey: id)
                tabUnsure.removeValue(forKey: id)
                tabUndecided.removeValue(forKey: id)
                seenReplyAt.removeValue(forKey: id)
                beat += 1
            } catch {
                tabNote[selectedTab] = said(error, "couldn't close that tab.")
            }
        }
    }

    // ---- Live Chat

    /// The host is asked again which service it has: that can have changed since this screen opened.
    private func dial() async {
        do throws(Trouble) { voice = try await API.voice(host.host) } catch {
            if !Task.isCancelled { tabNote[selectedTab] = said(error, "Live Chat didn't start.") }
            return
        }
        guard !Task.isCancelled else { return }
        guard let voice else { tabNote[selectedTab] = "Live Chat is no longer set up on \(host.host.name)."; return }
        let silent = GreenlightApp.argument("live-silent") != nil  // the simulator has no microphone to grant
        guard let c = Call(kind: voice, at: host.host.url.appending(path: "v1/live"), token: host.host.token, silent: silent) else {
            tabNote[selectedTab] = "This app doesn't know this host's voice service. Update the app."
            return
        }
        call = c
        tabNote[selectedTab] = nil
        UIApplication.shared.isIdleTimerDisabled = true
        Task { await c.start() }
    }

    /// Something you said or typed in a call. While Chief is still on the last thing, it waits its turn, and that reply isn't read out.
    private func heard(_ words: String) {
        let tab = selectedTab
        let word = words.lowercased().trimmingCharacters(in: .punctuationCharacters.union(.whitespacesAndNewlines))
        let choice = running == nil && lines?.last?.reply?.options.contains { $0.lowercased() == word } == true
        if ["stop", "stop it", "stop that", "cancel", "cancel that", "never mind", "nevermind"].contains(word), !choice {
            tabQueued[tab] = nil
            call?.hush()
            guard busy else {
                if running != nil { stop(lines?.last?.id, inTab: tab) }
                return
            }
            let sent = mine
            Task {
                while tabGoing[tab] != nil || tabDeciding[tab] == true { try? await Task.sleep(for: .milliseconds(50)) }  // a message on its way has to arrive to be stopped
                await refresh(tab: tab)
                // one that never arrived needs no stop, and what came after it isn't what you meant
                if trouble == nil, let sent, tabLines[tab]?.last?.id.hasSuffix(sent) != true { return }
                stop(sent, inTab: tab)
            }
        } else if running != nil || busy {
            tabQueued[tab] = [tabQueued[tab], words].compactMap(\.self).joined(separator: " ")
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
                call?.answer(why, last: tabQueued[tab] == nil && call?.asked == asked)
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
        guard call != nil, let text = tabQueued[tab], !busy, running == nil else { return }
        tabQueued[tab] = nil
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
            let new = try await API.chief(host.host, tab: tab, etag: tabEtags[tab])
            guard !Task.isCancelled, store.paired(host.host) else { return }
            if let new {
                let actualTab = new.0.tab ?? tab
                if let hostTabs = new.0.tabs, !hostTabs.isEmpty {
                    let wasBooted = tabsBooted
                    if !wasBooted {
                        tabsBooted = true
                        for t in hostTabs { seenReplyAt[t.id] = t.reply_at }
                        lastSelectSeq = new.0.select_seq ?? 0
                    }
                    tabs = hostTabs
                    store.keep(hostTabs, "chief-tabs", host.host)
                    if let active = hostTabs.first(where: { $0.id == actualTab }), actualTab == selectedTab {
                        seenReplyAt[actualTab] = max(seenReplyAt[actualTab] ?? 0, active.reply_at)
                    }
                    if wasBooted, let seq = new.0.select_seq, seq > lastSelectSeq, let wanted = new.0.selected,
                       hostTabs.contains(where: { $0.id == wanted }) {
                        lastSelectSeq = seq
                        if wanted != selectedTab { selectTab(wanted) }
                    }
                }
                if actualTab != tab, tab == selectedTab {
                    let fallbackTitle = tabs.first(where: { $0.id == actualTab })?.title ?? "Main"
                    if let call { call.switchTab(to: fallbackTitle) }
                    selectedTab = actualTab
                }
                tabLines[actualTab] = new.0.messages
                tabEtags[actualTab] = new.etag
                store.keep(new.0.messages, cacheKey(actualTab), host.host)
                if let d = tabUndecided[actualTab], tabLines[actualTab]?.first(where: { $0.id == d.asked })?.decided != nil {  // it did arrive
                    tabUndecided[actualTab] = nil
                    if tabNote[actualTab]?.hasSuffix(Self.unheard) == true { tabNote[actualTab] = nil }
                }
            } else {
                store.keep(nil as [ChatLine]?, cacheKey(tab), host.host)
            }
            trouble = nil
            tabUpdated[selectedTab] = .now
            tabUpdated[tab] = .now
        } catch {
            if !Task.isCancelled { trouble = error }
        }
    }

    /// The reply as it's written: the host answers each time there's more.
    private func follow(tab: String) async {
        while selectedTab == tab, let r = tabLines[tab]?.last?.reply, !r.over, !Task.isCancelled {
            let got: Turn?
            do throws(Trouble) { got = try await API.turn(host.host, r.turn, tab: tab, after: r.rev) } catch {
                try? await Task.sleep(for: .seconds(1))
                return
            }
            guard let got, !Task.isCancelled, let i = tabLines[tab]?.lastIndex(where: { $0.reply?.turn == got.turn }) else { return }
            tabLines[tab]?[i].reply = got
            tabEtags[tab] = nil
            tabUpdated[tab] = .now
            if got.over { store.keep(tabLines[tab], cacheKey(tab), host.host) }  // the next look may never come
        }
    }

    private func send(_ text: String, lost: String? = nil, inTab targetTab: String? = nil) async {
        let tab = targetTab ?? selectedTab
        if let m = begin(text, lost: lost, inTab: tab) { _ = await post(m, inTab: tab) }
    }

    /// Takes the one place there is for a message on its way, at once: a second tap finds it taken.
    private func begin(_ text: String, lost: String? = nil, inTab tab: String) -> Saying? {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard tabGoing[tab] == nil, tabDeciding[tab] != true, !text.isEmpty else { return nil }
        let m = Saying.next(text, after: tabUnsure[tab], lost: lost, tab: tab)
        tabGoing[tab] = m
        tabNote[tab] = nil
        (mine, mineTab, tries) = (m.id, tab, tries + 1)
        return m
    }

    /// Why it didn't go, or may not have.
    private func post(_ m: Saying, inTab tab: String) async -> String? {
        let why: String?
        defer { tabGoing[tab] = nil }
        do throws(Trouble) {
            why = try await API.chief(host.host, "send", m)
            tabNote[tab] = why
            tabUnsure[tab] = nil
            if why == nil, (tabWords[tab] ?? "").trimmingCharacters(in: .whitespacesAndNewlines) == m.text { tabWords[tab] = "" }
            await refresh(tab: tab)  // so what waits for this reply sees that there is one
        } catch {
            tabUnsure[tab] = m
            why = said(error, "this may not have arrived. Send it again: Chief gets it once.")
            tabNote[tab] = why
        }
        beat += 1
        return why
    }

    private static let unheard = "your answer may not have arrived. This shows it once it has."

    private func decide(_ l: ChatLine, _ open: [Turn.Approval], _ yes: Bool) {
        let tab = selectedTab
        guard tabGoing[tab] == nil, tabDeciding[tab] != true else { return }
        let d = Decision(asked: l.id, ids: open.map(\.id), allow: yes, tab: tab).after(tabUndecided[tab])
        tabDeciding[tab] = true
        (mine, mineTab, tries) = (d.id, tab, tries + 1)
        Task {
            do throws(Trouble) {
                tabNote[tab] = try await API.chief(host.host, "decide", d)
                tabUndecided[tab] = nil
            } catch {
                tabUndecided[tab] = d
                tabNote[tab] = said(error, Self.unheard)
            }
            await refresh(tab: tab)
            tabDeciding[tab] = false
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
            do throws(Trouble) { tabNote[tab] = try await API.chief(host.host, op, payload) } catch { tabNote[tab] = otherwise }
            tabEtags[tab] = nil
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
private struct ChiefTabStrip: View {
    let tabs: [ChatTab]
    let selected: String
    let hasNewAnswer: (ChatTab) -> Bool
    let canMutate: Bool
    let select: (String) -> Void
    let add: () -> Void
    let close: (String) -> Void

    var body: some View {
        HStack(spacing: DS.Space.s4) {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: DS.Space.s8) {
                    ForEach(tabs) { tab in
                        pill(tab)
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

    private func pill(_ tab: ChatTab) -> some View {
        let isSelected = tab.id == selected
        let fresh = hasNewAnswer(tab)
        let badge = tab.asking ? ", has open question" : tab.running ? ", working" : fresh ? ", new answer" : ""
        return HStack(spacing: 0) {
            Button { select(tab.id) } label: {
                HStack(spacing: DS.Space.s4) {
                    if tab.asking {
                        Icon("needs", 12).foregroundStyle(Color.needs)
                    } else if tab.running {
                        Icon("working", 12).foregroundStyle(Color(DS.Palette.statusWorkingFg))
                    } else if fresh {
                        Circle().fill(Color.go).frame(width: 7, height: 7).accessibilityHidden(true)
                    }
                    Text(tab.title)
                        .type(DS.TypeRole.label, isSelected ? 600 : 500)
                        .foregroundStyle(isSelected ? Color.ink : Color.muted)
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

            if isSelected, tabs.count > 1, canMutate {
                Button { close(tab.id) } label: {
                    Icon("close", 12)
                        .foregroundStyle(Color.muted)
                        .frame(minWidth: 44, minHeight: 44)
                        .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Close \(tab.title)")
                .accessibilityIdentifier("chief-tab-close-\(tab.id)")
            }
        }
        .background(isSelected ? Color.surface : Color.clear, in: .rect(cornerRadius: DS.Radius.sm))
        .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(isSelected ? Color.edge : Color.hairline))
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
