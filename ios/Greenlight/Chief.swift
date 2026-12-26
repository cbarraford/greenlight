import Live
import SwiftUI

/// Chief: this phone's own conversation, one per host. A reply streams in, with its choices as buttons and what needs your OK to allow or deny.
struct Chief: View {
    @Environment(Store.self) private var store
    let pair: () -> Void
    @AppStorage("chief-host") private var chosen = ""
    @State private var words: [URL: String] = [:]   // what you're writing, to each host's Chief
    @State private var unsure: [URL: Saying] = [:]  // sent, with no word back: the same again keeps its id
    @State private var undecided: [URL: Decision] = [:]

    var body: some View {
        let host = store.hosts.first { $0.id.absoluteString == chosen } ?? store.hosts.first
        Group {
            if let host { Talk(host: host, words: Binding { words[host.id] ?? "" } set: { words[host.id] = $0 }, unsure: $unsure[host.id], undecided: $undecided[host.id], chosen: $chosen, pair: pair).id(host.host) } else { none }
        }
        .background(Color.canvas)
        .toolbarTitleDisplayMode(.inline)
        .onChange(of: store.draft, initial: true) {
            guard let d = store.draft else { return }
            let mine = words[d.host] ?? ""
            (chosen, words[d.host], store.draft) = (d.host.absoluteString, mine.isEmpty ? d.text : mine + "\n\n" + d.text, nil)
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

/// Which host's Chief this is. Its own view, equal until the hosts change: a refresh that redraws an open menu can lose the tap on it.
private struct HostMenu: View, Equatable {
    let host: Host, hosts: [Host]
    @Binding var chosen: String

    nonisolated static func == (a: Self, b: Self) -> Bool { a.host == b.host && a.hosts == b.hosts }

    var body: some View {
        Menu {
            Picker("Host", selection: $chosen) { ForEach(hosts) { Text($0.name).tag($0.id.absoluteString) } }
        } label: {
            HStack(spacing: DS.Space.s4) {
                Text("On \(host.name)").type(DS.TypeRole.titleSm, 400)
                Icon("chevron-down", 12)
            }
            .foregroundStyle(Color.muted).frame(minHeight: 44).contentShape(.rect)
        }
        .accessibilityLabel("Host: \(host.name)")
    }
}

/// The conversation on one host.
private struct Talk: View {
    @Environment(Store.self) private var store
    @Environment(\.scenePhase) private var phase
    let host: Store.HostState
    @Binding var words: String
    @Binding var unsure: Saying?
    @Binding var undecided: Decision?
    @Binding var chosen: String
    let pair: () -> Void
    @State private var lines: [ChatLine]?
    @State private var etag: String?
    @State private var updated: Date?      // when they were last known to be right
    @State private var note: String?
    @State private var going: Saying?       // on its way
    @State private var trouble: Trouble?    // why the conversation couldn't be read
    @State private var deciding = false
    @State private var clearing = false
    @State private var beat = 0             // goes up to look at once, not at the next refresh

    @State private var noKey = false
    @State private var voice: String?       // the Live Chat provider this host is set up with
    @State private var call: Call?
    @State private var queued: String?      // said while Chief was still on something else

    /// What `.task` runs for: a new one starts over.
    private struct Beat: Hashable { let phase: ScenePhase, beat: Int }
    private var running: Turn? { lines?.last?.reply.flatMap { $0.over ? nil : $0 } }

    /// The last message once nothing more will come for it: its reply is whole, or it was lost.
    private var settled: String? {
        guard let l = lines?.last, l.reply?.over == true || l.lost != nil else { return nil }
        return l.reply?.turn ?? l.id
    }

    private var busy: Bool { going != nil || deciding }

    /// Said by the message field. The conversation above it is scrolled to its end, so this is also where it's called an old one.
    private var notes: String? {
        guard lines != nil, host.trouble == nil, let trouble else { return note }
        if case .refused(let why) = trouble { return [note, "\(why) This may be out of date."].compactMap(\.self).joined(separator: "\n") }
        return note ?? said(trouble, "this may be out of date.")
    }

    var body: some View {
        Group {
            if let call {
                LiveChat(call: call, line: lines?.last, next: queued, words: $words, note: note, going: going != nil, send: { tell(words) }) { r, l in progress(r, l, last: true) }
                    .toolbar(.hidden, for: .navigationBar, .tabBar)
            } else { chat }
        }
        .task(id: Beat(phase: phase, beat: beat)) {
            guard phase == .active else { return }
            while !Task.isCancelled {
                await refresh()
                if running != nil { await follow() } else { try? await Task.sleep(for: store.every) }
            }
        }
        .task(id: "\(phase) \(host.trouble == nil)") { if phase == .active, voice == nil { voice = try? await API.voice(host.host) } }
        .onChange(of: running == nil) { was, over in
            if !was, over, call == nil, let said = lines?.last?.reply?.text { AccessibilityNotification.Announcement("Chief: \(said)").post() }
        }
        .onChange(of: call?.asked) { if let words = call?.asked?.words { heard(words) } }
        .onChange(of: settled) { if settled != nil { answered() } }
        .onChange(of: call?.phase) {
            guard case .ended(let why) = call?.phase else { return }
            (call, queued, note) = (nil, nil, why ?? note)
            UIApplication.shared.isIdleTimerDisabled = false
        }
        .onChange(of: phase) { if phase == .background { call?.end() } }  // no microphone behind a locked screen
        .onDisappear { call?.end() }
    }

    private var chat: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s24) {
                if let t = host.trouble { TroubleRow(host: host, trouble: t, from: updated, pair: pair) } else if lines == nil, let trouble { Problem(host: host, trouble: trouble, from: updated, pair: pair) }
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
        .id(lines == nil)  // the anchor counts when a scroll view first appears, so the conversation gets one of its own
        .scrollDismissesKeyboard(.interactively)
        .tapHidesKeyboard()
        .safeAreaInset(edge: .bottom) {
            if host.trouble != .unpaired {
                Composer(prompt: "Ask Chief", words: $words, note: notes, going: going != nil, busy: deciding, stop: running == nil ? nil : { act("stop", "Couldn't stop it. Try again.") }) {
                    Task { await send(words) }
                }
            }
        }
        .safeAreaInset(edge: .top) { head }
        .toolbar(.hidden, for: .navigationBar)
        .alert("Live Chat needs a voice key", isPresented: $noKey) { Button("OK") {} } message: {
            Text("Chief talks through OpenAI or Gemini. Add a key for one on \(host.host.name), then tap Live Chat again. The steps are in docs/iphone.md.")
        }
        .confirmationDialog("Start over with Chief?", isPresented: $clearing, titleVisibility: .visible) {
            Button("Start over", role: .destructive) { act("clear", "Couldn't start over. Try again.") }
        } message: { Text("This conversation is forgotten on \(host.host.name). Your goals and workspaces stay as they are.") }
    }

    private var head: some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) {
            ViewThatFits(in: .horizontal) {
                HStack(spacing: DS.Space.s8) { name; Spacer(minLength: 0); actions }
                VStack(alignment: .leading, spacing: DS.Space.s8) { name; actions }
            }
            if store.hosts.count > 1 { HostMenu(host: host.host, hosts: store.hosts.map(\.host), chosen: $chosen).equatable() }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s8)
        .background(Color.canvas)
    }

    private var name: some View {
        Text("Chief").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).fixedSize().frame(minHeight: 44).accessibilityAddTraits(.isHeader).accessibilityIdentifier("title")
    }

    private var actions: some View {
        HStack(spacing: DS.Space.s8) {
            if lines?.isEmpty == false, running == nil { Button("Start over") { clearing = true }.buttonStyle(.ds(.quiet)).disabled(busy) }
            if host.trouble == nil {
                Button { goLive() } label: { HStack(spacing: DS.Space.s8) { Icon("waveform", 16); Text("Live Chat") } }.buttonStyle(.ds(.secondary)).fixedSize()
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
                .accessibilityLabel("You: \(l.text)")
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
                Button { tell(o) } label: {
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

    // ---- Live Chat

    /// Asks the host again when it had no voice key: one may have been added since.
    private func goLive() {
        if let voice { return dial(voice) }
        Task {
            do throws(Trouble) {
                voice = try await API.voice(host.host)
                if let voice { dial(voice) } else { noKey = true }
            } catch { note = "Couldn't reach \(host.host.name). Try again." }
        }
    }

    private func dial(_ kind: String) {
        let silent = GreenlightApp.argument("live-silent") != nil  // the simulator has no microphone to grant
        guard let c = Call(kind: kind, at: host.host.url.appending(path: "v1/live"), token: host.host.token, silent: silent) else {
            note = "This app doesn't know this host's voice service. Update the app."
            return
        }
        (call, note) = (c, nil)
        UIApplication.shared.isIdleTimerDisabled = true
        Task { await c.start() }
    }

    /// Something you said. While Chief is still on the last thing, it waits its turn, and that reply isn't read out.
    private func heard(_ words: String) {
        if running != nil, ["stop", "cancel", "never mind", "nevermind"].contains(words.lowercased().trimmingCharacters(in: .punctuationCharacters)) {
            queued = nil
            call?.answer("")
            act("stop", "Couldn't stop it. Try again.")
        } else if running != nil || busy {
            queued = [queued, words].compactMap(\.self).joined(separator: " ")
        } else { tell(words) }
    }

    /// Said, tapped or typed: Chief gets it the same way. In a call, what went wrong is read out too.
    private func tell(_ words: String) {
        guard !busy else { return queued = [queued, words].compactMap(\.self).joined(separator: " ") }
        call?.wait()
        Task {
            await send(words)
            if let note { call?.answer(note) }
        }
    }

    private func answered() {
        guard let call, let l = lines?.last else { return }
        if let next = queued { queued = nil; return tell(next) }
        guard let r = l.reply else { return call.answer("That may not have reached Chief. Say it again.") }
        var say = [r.text]
        if r.approvals.contains(where: { !$0.held }), l.decided == nil { say.append("I need your OK for something. It's on the screen.") }
        if !r.options.isEmpty { say.append("You could say: \(r.options.joined(separator: ", or ")).") }
        call.answer(say.joined(separator: "\n"))
    }

    // ---- talking to the host

    private func refresh() async {
        if lines == nil, let was = store.known.last([ChatLine].self, "chief", host.host) { (lines, updated) = was }
        do throws(Trouble) {
            let new = try await API.chief(host.host, etag: etag)
            guard !Task.isCancelled else { return }
            store.known.keep(new?.0.messages, "chief", host.host)
            if let new {
                (lines, etag) = (new.0.messages, new.etag)
                if let d = undecided, lines?.first(where: { $0.id == d.asked })?.decided != nil {  // it did arrive
                    undecided = nil
                    if note?.hasSuffix(Self.unheard) == true { note = nil }
                }
            }
            (trouble, updated) = (nil, .now)
        } catch {
            if !Task.isCancelled { trouble = error }
        }
    }

    /// The reply as it's written: the host answers each time there's more.
    private func follow() async {
        while let r = running, !Task.isCancelled {
            let got: Turn?
            do throws(Trouble) { got = try await API.turn(host.host, r.turn, after: r.rev) } catch {
                try? await Task.sleep(for: .seconds(1))
                return
            }
            guard let got, !Task.isCancelled, let i = lines?.lastIndex(where: { $0.reply?.turn == got.turn }) else { return }
            lines?[i].reply = got
            etag = nil
        }
    }

    private func send(_ text: String, lost: String? = nil) async {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !busy, !text.isEmpty else { return }
        let m = Saying.next(text, after: unsure, lost: lost)
        (going, note) = (m, nil)
        defer { going = nil }
        do throws(Trouble) {
            note = try await API.chief(host.host, "send", m)
            unsure = nil
            if note == nil, words.trimmingCharacters(in: .whitespacesAndNewlines) == text { words = "" }
        } catch {
            unsure = m
            note = said(error, "this may not have arrived. Send it again: Chief gets it once.")
        }
        beat += 1
    }

    private static let unheard = "your answer may not have arrived. This shows it once it has."

    private func decide(_ l: ChatLine, _ open: [Turn.Approval], _ yes: Bool) {
        let d = Decision(asked: l.id, ids: open.map(\.id), allow: yes).after(undecided)
        deciding = true
        Task {
            do throws(Trouble) {
                note = try await API.chief(host.host, "decide", d)
                undecided = nil
            } catch {
                undecided = d
                note = said(error, Self.unheard)
            }
            await refresh()
            deciding = false
            if running == nil, let next = queued { queued = nil; tell(next) }  // said meanwhile
            beat += 1
        }
    }

    /// "stop" or "clear".
    private func act(_ op: String, _ otherwise: String) {
        Task {
            do throws(Trouble) { note = try await API.chief(host.host, op) } catch { note = otherwise }
            etag = nil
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
    nonisolated static func blocks(_ text: String) -> [Block] {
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
    nonisolated static func inline(_ s: String) -> AttributedString {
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
    var held = false
    var busy = false  // the words stay and can be changed, but can't be sent yet
    var stop: (() -> Void)?
    let send: () -> Void

    var body: some View {
        let ready = !words.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && !going && !busy && !held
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

extension View {
    /// A tap on what you were reading puts the keyboard away. Not around a text field: a tap in one is for typing.
    func tapHidesKeyboard() -> some View {
        contentShape(.rect).gesture(TapGesture().onEnded { UIApplication.shared.sendAction(#selector(UIResponder.resignFirstResponder), to: nil, from: nil, for: nil) })
    }
}
