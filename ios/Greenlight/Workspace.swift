import SwiftUI

/// One workspace: what happens next, what its agent said last, and a line to its agent.
struct Workspace: View {
    @Environment(Store.self) private var store
    let place: Place
    @Binding var path: [Screen]
    let pair: () -> Void
    @State private var page: SpacePage?
    @State private var etag: String?
    @State private var trouble: Trouble?
    @State private var fetch = 0               // goes up on each refresh, so an older one ending last is dropped
    @State private var words = ""
    @State private var updated: Date?
    @State private var typedFor: String?       // what its agent was asking when you started typing: "" for nothing
    @State private var note: String?           // why the last message didn't go, or that it did
    @State private var going: Message?         // on its way
    @State private var unsure: Message?        // sent, with no word back: the same again keeps its id

    private var host: Store.HostState? { store.hosts.first { $0.id == place.host } }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s16) {
                if let host {
                    if let trouble { problem(trouble, host) }
                    if let p = page { content(p) } else if trouble == nil { Skeleton(); Skeleton() }
                } else {
                    Note(words: "This host is no longer paired.")
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, DS.Space.s16)
            .padding(.bottom, DS.Space.s16)
        }
        .background(Color.canvas)
        .safeAreaInset(edge: .bottom) { if let p = page, p.terminal, host != nil { line(p) } }
        .onChange(of: words) { old, new in
            if new.isEmpty, unsure?.text != nil { unsure = nil }  // typed afresh, it's another message
        }
        .navigationTitle(page?.name ?? "")
        .toolbarTitleDisplayMode(.inline)
        .toolbar {
            if let link = page?.link {
                ToolbarItem(placement: .topBarTrailing) {
                    Link(destination: link) { Image(ds: "external", size: 20).foregroundStyle(Color.ink) }.accessibilityLabel("Open \(page?.ref ?? "") on the web")
                }
            }
        }
        .task {
            while !Task.isCancelled {
                await refresh()
                try? await Task.sleep(for: store.every)
            }
        }
    }

    private func refresh() async {
        guard let h = host?.host else { return trouble = .unpaired }
        if page == nil, let was = store.known.last(SpacePage.self, "space " + place.id, h) { (page, updated) = was }
        fetch += 1
        let mine = fetch
        do throws(Trouble) {
            let new = try await API.space(h, place.id, etag: etag)
            guard !Task.isCancelled, mine == fetch else { return }
            if let new { (page, etag) = (new.0, new.etag) }
            store.known.keep(new?.0, "space " + place.id, h)
            (trouble, updated) = (nil, .now)
        } catch {
            if !Task.isCancelled, mine == fetch { trouble = error }
        }
    }

    /// A host that's away says so on every screen. One that answers without this workspace no longer has it.
    @ViewBuilder private func problem(_ t: Trouble, _ h: Store.HostState) -> some View {
        if case .refused(let why) = t {
            Note(words: why)
        } else {
            TroubleRow(host: h, trouble: t, from: updated, pair: pair)
        }
    }

    @ViewBuilder private func content(_ p: SpacePage) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                if !p.ref.isEmpty { Text(p.ref).type(DS.TypeRole.titleSm).monospacedDigit().foregroundStyle(Color.muted) }
                Pill(look: p.state.look)
            }
            Text(p.title).type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader).accessibilityIdentifier("title")
            if !p.goal_text.isEmpty, p.goal_text != p.title { Text(p.goal_text).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted).lineLimit(6) }
            if store.hosts.count > 1, let host { Text("On \(host.host.name)").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted) }
        }
        if !p.stages.isEmpty, let stage = p.stage { Stages(names: p.stages, now: stage, at: p.at, state: p.state) }
        next(p)
        agent(p)
    }

    // ---- what happens next

    @ViewBuilder private func next(_ p: SpacePage) -> some View {
        if let ask = p.ask {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                Text("Next: answer its agent").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
                Text(ask.question).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.ink).textSelection(.enabled)
                ForEach(ask.options, id: \.key) { option($0, ask) }
                if let held = ask.typed_held, ask.options.allSatisfy({ $0.held == nil }) { Text(held).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted) }
            }
            .card()
            .accessibilityElement(children: .contain)
        } else if let q = store.asked.first(where: { $0.host.id == place.host && p.asks?.contains($0.q.id) == true }) {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                Text("Next: answer one question").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
                Text(q.q.question).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted)
                Button("Answer…") { path.append(.answer(q.id)) }.buttonStyle(.ds(.primary))
            }
            .card()
        } else if !p.do.isEmpty {
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                Text(p.by.isEmpty ? "Next" : p.by == "you" ? "Next, for you" : "Next, with \(p.by)").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
                Text(p.do).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted)
            }
            .card()
            .accessibilityElement(children: .combine)
        }
    }

    private func option(_ o: SpacePage.Option, _ ask: SpacePage.Ask) -> some View {
        Button { Task { await send(Message(seen: ask.seen, key: o.key, text: nil), said: o.label) } } label: {
            VStack(spacing: DS.Space.s2) {
                HStack(spacing: DS.Space.s8) {
                    if going?.key == o.key { ProgressView() }
                    Text(o.label)
                }
                if let more = o.held ?? (o.does.isEmpty ? nil : o.does) { Text(more).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted) }
            }
        }
        .buttonStyle(.ds(.secondary))
        .disabled(o.held != nil || going != nil)
    }

    // ---- its agent

    private func agent(_ p: SpacePage) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            if p.terminal {
                HStack(spacing: DS.Space.s8) {
                    let (mark, name) = p.agent.mark
                    Icon(mark, 20).foregroundStyle(Color.ink)
                    Text(name).type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
                    Spacer()
                    Text(p.agent.doing).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                }
                .accessibilityElement(children: .combine)
                if !p.said.isEmpty { Text(p.said).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.ink).textSelection(.enabled) }
                Rectangle().fill(Color.hairline).frame(height: 1)
                Button { path.append(.terminal(place)) } label: {
                    HStack(spacing: DS.Space.s8) {
                        Icon("terminal")
                        Text("Watch the terminal").type(DS.TypeRole.titleSm)
                        Spacer()
                        Text("View only").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                        Icon("chevron-right", 12).foregroundStyle(Color.muted)
                    }
                    .foregroundStyle(Color.ink)
                    .frame(minHeight: 44)
                    .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .padding(.vertical, -DS.Space.s8)
            } else {
                Text("No agent is open here").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
                if !p.said.isEmpty { Text("The last one said: \(p.said)").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted) }
            }
        }
        .card()
    }

    private var asking: String { page?.ask?.seen ?? "" }

    private func line(_ p: SpacePage) -> some View {
        let held = p.ask?.typed_held != nil
        let prompt = held ? "Answered on your Mac" : p.ask == nil ? "Tell this agent something" : "Answer in your own words"
        let moved = !words.isEmpty && typedFor != nil && typedFor != asking && unsure?.text != words && going == nil
        return VStack(alignment: .leading, spacing: 0) {
            if moved && !held {
                Moved(words: p.ask == nil ? "Its agent no longer asks what it did when you started typing." : "Its agent asks something else than when you started typing.") { typedFor = asking }
                    .padding([.horizontal, .top], DS.Space.s16)
            }
            Composer(prompt: prompt, words: $words, note: moved ? nil : note, going: going?.text != nil, held: held || going != nil, wait: moved) {
                Task { await send(Message(seen: p.ask?.seen, key: nil, text: words), said: nil) }
            }
        }
        .background(Color.canvas)
        .onChange(of: words) { was, now in
            if now.isEmpty { typedFor = nil } else if was.isEmpty || typedFor == nil { typedFor = asking }
        }
    }

    private func send(_ new: Message, said: String?) async {
        guard going == nil, let h = host?.host else { return }
        let m = unsure.flatMap { $0.same(new) ? $0 : nil } ?? new
        (going, note) = (m, nil)
        defer { going = nil }
        do throws(Trouble) {
            let no = try await API.tell(h, place.id, m)
            unsure = nil
            note = no?.why ?? (said.map { "Answered: \($0)" } ?? "Sent to its agent.")
            if no == nil, m.text != nil, words == m.text { words = "" }
            await refresh()
        } catch {
            unsure = m
            note = switch error {
            case .unreachable, .notRunning: "Couldn't reach \(h.name), so this may not have arrived. Send it again: it's typed once."
            case .unpaired: "\(h.name) no longer knows this iPhone. Pair it again."
            case .refused(let why): why
            }
            await refresh()
            if case .refused = error { return }  // it said why: nothing arrived
            if m.key != nil, trouble == nil, page?.ask?.seen != m.seen { (unsure, note) = (nil, "It isn't asking that any more, so your answer probably arrived.") }
        }
    }
}

private extension SpacePage.Agent {
    var mark: (icon: String, name: String) {
        switch type {
        case "claude": ("claude", "Claude")
        case "codex": ("openai", "Codex")
        case "agy": ("agy", "Antigravity")
        default: ("terminal", type.isEmpty ? "Agent" : type.capitalized)
        }
    }
    var doing: String {
        let word = switch state {
        case "working": "Working"
        case "waiting": "Paused"
        case "done": "Finished"
        default: "Idle"
        }
        return since.map { "\(word) \(ago(Date(timeIntervalSince1970: $0)).replacingOccurrences(of: " ago", with: ""))" } ?? word
    }
}

/// How far along the change is, as the lifecycle names its stages.
private struct Stages: View {
    @Environment(\.dynamicTypeSize) private var size
    let names: [String], now: String, at: String, state: Space.State

    var body: some View {
        let here = names.firstIndex { $0.lowercased() == now } ?? 0
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            HStack(spacing: DS.Space.s4) {
                ForEach(names.indices, id: \.self) { i in
                    VStack(alignment: .leading, spacing: DS.Space.s8) {
                        Capsule().fill(i < here ? Color.muted : i == here ? state.ink : Color(DS.Palette.elementActive)).frame(height: 3)
                        if !size.isAccessibilitySize {
                            Text(names[i]).type(DS.TypeRole.label, i == here ? 600 : 400).foregroundStyle(i == here ? Color.ink : .muted).lineLimit(1).minimumScaleFactor(0.8)
                        }
                    }
                }
            }
            if size.isAccessibilitySize { Text(names[here]).type(DS.TypeRole.titleSm).foregroundStyle(Color.ink) }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Stage \(here + 1) of \(names.count): \(names[here])\(at.isEmpty ? "" : ", \(at)")")
    }
}

/// The end of its agent's terminal. Nothing typed here goes anywhere: there is nowhere to type.
struct Terminal: View {
    @Environment(Store.self) private var store
    let place: Place
    @State private var lines: [String]?
    @State private var etag: String?
    @State private var why: String?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                if let why { Note(words: why) }
                if let lines {
                    Text(lines.map { Self.rule($0) }.joined(separator: "\n")).type(DS.TypeRole.code).monospaced().foregroundStyle(Color.ink).textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading).accessibilityIdentifier("terminal")
                } else if why == nil { Skeleton() }
            }
            .padding(DS.Space.s16)
        }
        .defaultScrollAnchor(.bottom)
        .background(Color.sunken)
        .navigationTitle("Terminal, view only")
        .toolbarTitleDisplayMode(.inline)
        .task {
            while !Task.isCancelled {
                await refresh()
                try? await Task.sleep(for: store.every)
            }
        }
    }

    /// A line drawn across a wide terminal, short enough not to wrap on a phone.
    nonisolated static func rule(_ line: String) -> String {
        line.count > 20 && Set(line).isSubset(of: ["─", "━", "═", "-", "="]) ? String(line.prefix(20)) : line
    }

    private func refresh() async {
        guard let h = store.hosts.first(where: { $0.id == place.host })?.host else { return why = "This host is no longer paired." }
        do throws(Trouble) {
            if let new = try await API.terminal(h, place.id, etag: etag) { (lines, etag) = (new.lines, new.etag) }
            why = nil
        } catch {
            why = switch error {
            case .refused(let w): w
            case .unpaired: "\(h.name) no longer knows this iPhone. Pair it again."
            case .notRunning: "Greenlight isn't running on \(h.name)."
            default: "Can't reach \(h.name). \(lines == nil ? "" : "This is what it showed last.")"
            }
        }
    }
}
