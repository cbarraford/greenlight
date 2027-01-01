import SwiftUI

/// One workspace: what happens next, what its agent said last, and a line to its agent.
struct Workspace: View {
    @Environment(Store.self) private var store
    let place: Place
    @Binding var path: [Screen]
    let pair: () -> Void
    @State private var page: SpacePage?
    @State private var etag: String?
    @State private var updated: Date?          // when the page was last known to be right
    @State private var trouble: Trouble?
    @State private var fetch = 0               // goes up on each refresh, so an older one ending last is dropped

    private var words: String { get { store.drafts[place]?.words ?? "" } nonmutating set { store.drafts[place, default: Draft()].words = newValue } }
    private var about: String? { get { store.drafts[place]?.about } nonmutating set { store.drafts[place, default: Draft()].about = newValue } }
    private var note: String? { get { store.drafts[place]?.note } nonmutating set { store.drafts[place, default: Draft()].note = newValue } }
    private var going: Message? { get { store.drafts[place]?.going } nonmutating set { store.drafts[place, default: Draft()].going = newValue } }
    private var unsure: Message? { get { store.drafts[place]?.unsure } nonmutating set { store.drafts[place, default: Draft()].unsure = newValue } }
    private var mayHaveArrived: Bool { get { store.drafts[place]?.mayHaveArrived ?? false } nonmutating set { store.drafts[place, default: Draft()].mayHaveArrived = newValue } }
    private var host: Store.HostState? { store.hosts.first { $0.id == place.host } }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s16) {
                if let host {
                    if let trouble { Problem(host: host, trouble: trouble, from: updated, pair: pair) } else { Aged(at: updated) }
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
            if old.isEmpty { about = page?.ask?.seen }
            if new.isEmpty, unsure?.text != nil { (unsure, mayHaveArrived) = (nil, false) }  // typed afresh, it's another message
        }
        .onDisappear {
            if words.isEmpty, unsure == nil, note != nil { note = nil }  // nothing left here that it explains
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
        .task(id: host?.host) {
            etag = nil  // paired again: what was stored went with the old pairing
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
            let wasEtag = etag
            if wasEtag == nil, let u = unsure, u.text == nil, new?.0.ask?.seen != u.seen { (unsure, note, mayHaveArrived) = (nil, nil, false) }  // opened again, and that choice isn't offered any more
            if let new { (page, etag) = (new.0, new.etag) }
            store.keep(new?.0.kept, "space " + place.id, h)
            (trouble, updated) = (nil, .now)
            // A concurrent background poll can supersede send()'s post-error refresh; promote an uncertain choice once the prompt clears.
            if wasEtag != nil { store.drafts[place]?.resolveIfPromptMoved(askSeen: page?.ask?.seen) }
        } catch {
            if !Task.isCancelled, mine == fetch { trouble = error }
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
        } else if let q = store.asked.first(where: { $0.host.id == place.host && (p.asks?.contains($0.q.id) ?? ($0.q.workspace == p.name)) }) {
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

    private func line(_ p: SpacePage) -> some View {
        let held = p.ask?.typed_held != nil
        let prompt = held ? "Answered on your Mac" : p.ask == nil ? "Tell this agent something" : "Answer in your own words"
        let asks = p.ask?.seen
        // what was kept from last time says nothing of what's asked now, and words with no word back are the same message whatever is
        let moved = etag != nil && !words.isEmpty && about != asks && unsure?.text != words && going == nil
        return VStack(alignment: .leading, spacing: 0) {
            if moved && !held {
                Moved(words: asks == nil ? "Its agent no longer asks what it did when you started typing." : "Its agent asks something else than when you started typing.") { about = asks }
                    .padding([.horizontal, .top], DS.Space.s16)
            }
            Composer(prompt: prompt, words: Binding { words } set: { words = $0 }, note: moved ? nil : note, going: going?.text != nil, held: held, busy: going != nil, wait: moved) {
                Task { await send(Message(seen: about, key: nil, text: words), said: nil) }
            }
        }
        .background(Color.canvas)
    }

    private func send(_ new: Message, said: String?) async {
        guard going == nil, let h = host?.host else { return }
        let m = unsure.flatMap { $0.same(new) ? $0 : nil } ?? new
        (going, note) = (m, nil)
        defer { if going?.id == m.id { going = nil } }
        do throws(Trouble) {
            let no = try await API.tell(h, place.id, m)
            guard going?.id == m.id else { return }  // its host was unpaired meanwhile, and what's here now was begun after
            (unsure, mayHaveArrived) = (nil, false)
            note = no ?? (said.map { "Answered: \($0)" } ?? "Sent to its agent.")
            if no == nil, m.text != nil, words == m.text { words = "" }
            await refresh()
        } catch {
            guard going?.id == m.id else { return }
            unsure = m
            switch error {
            case .unreachable, .notRunning:
                mayHaveArrived = true
                note = "Couldn't reach \(h.name), so this may not have arrived. Send it again: it's typed once."
            case .unpaired:
                mayHaveArrived = false
                note = "\(h.name) no longer knows this iPhone. Pair it again."
            case .refused(let why):
                mayHaveArrived = false
                note = why
            }
            await refresh()
            guard going?.id == m.id else { return }
            if trouble == nil { store.drafts[place]?.resolveIfPromptMoved(askSeen: page?.ask?.seen) }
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
                    Text(lines.joined(separator: "\n")).type(DS.TypeRole.code).monospaced().foregroundStyle(Color.ink).textSelection(.enabled)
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
