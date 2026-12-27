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
    @State private var screen = Screened()
    @State private var fetch = 0               // goes up on each refresh, so an older one ending last is dropped

    private var words: String { get { store.drafts[place]?.words ?? "" } nonmutating set { store.drafts[place, default: Draft()].words = newValue } }
    private var about: String? { get { store.drafts[place]?.about } nonmutating set { store.drafts[place, default: Draft()].about = newValue } }
    private var note: String? { get { store.drafts[place]?.note } nonmutating set { store.drafts[place, default: Draft()].note = newValue } }
    private var going: Message? { get { store.drafts[place]?.going } nonmutating set { store.drafts[place, default: Draft()].going = newValue } }
    private var unsure: Message? { get { store.drafts[place]?.unsure } nonmutating set { store.drafts[place, default: Draft()].unsure = newValue } }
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
            if old.isEmpty { about = page?.ask?.seen }
            if new.isEmpty, unsure?.text != nil { unsure = nil }  // typed afresh, it's another message
        }
        .onAppear { screen.on = true }
        .onDisappear {
            screen.on = false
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
        .task {
            while !Task.isCancelled {
                await refresh()
                try? await Task.sleep(for: store.every)
            }
        }
    }

    private func refresh() async {
        guard let h = host?.host else { return trouble = .unpaired }
        fetch += 1
        let mine = fetch
        do throws(Trouble) {
            let new = try await API.space(h, place.id, etag: etag)
            guard !Task.isCancelled, mine == fetch else { return }
            if page == nil, let u = unsure, u.text == nil, new?.0.ask?.seen != u.seen { (unsure, note) = (nil, nil) }  // opened again, and that choice isn't offered any more
            if let new { (page, etag) = (new.0, new.etag) }
            trouble = nil
        } catch {
            if !Task.isCancelled, mine == fetch { trouble = error }
        }
    }

    /// A host that's away says so on every screen. One that answers without this workspace no longer has it.
    @ViewBuilder private func problem(_ t: Trouble, _ h: Store.HostState) -> some View {
        if case .refused(let why) = t {
            Note(words: why)
        } else {
            TroubleRow(host: h, trouble: t, pair: pair)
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

    private func line(_ p: SpacePage) -> some View {
        let held = p.ask?.typed_held, ready = !words.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && going == nil && held == nil
        let prompt = held != nil ? "Answered on your Mac" : p.ask == nil ? "Tell this agent something" : "Answer in your own words"
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            if let note { Note(words: note) }
            HStack(alignment: .bottom, spacing: 0) {
                WordsField(prompt: prompt, words: Binding { words } set: { words = $0 }).disabled(held != nil)
                Button { Task { await send(Message(seen: about, key: nil, text: words), said: nil) } } label: {
                    Group { if going?.text != nil { ProgressView() } else { Image(ds: "arrow-up", size: 20) } }
                        .foregroundStyle(ready ? Color.goInk : .muted).frame(width: 44, height: 44).contentShape(.rect)
                }
                .buttonStyle(.plain).disabled(!ready).accessibilityLabel("Send")
            }
            .background(Color.surface, in: .rect(cornerRadius: DS.Radius.lg))
            .overlay(RoundedRectangle(cornerRadius: DS.Radius.lg).strokeBorder(Color.edge))
        }
        .padding(DS.Space.s16)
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
            unsure = nil
            note = no?.why ?? (said.map { "Answered: \($0)" } ?? "Sent to its agent.")
            if no == nil, m.text != nil, words == m.text { words = "" }
            await refresh()
            guard going?.id == m.id else { return }
            if m.text != nil, no?.changed == true, screen.on { about = page?.ask?.seen }  // you've been told, and this is what's asked now: sending the words again answers that
        } catch {
            guard going?.id == m.id else { return }
            unsure = m
            note = switch error {
            case .unreachable, .notRunning: "Couldn't reach \(h.name), so this may not have arrived. Send it again: it's typed once."
            case .unpaired: "\(h.name) no longer knows this iPhone. Pair it again."
            case .refused(let why): why
            }
            await refresh()
            guard going?.id == m.id else { return }
            if case .refused = error { return }  // it said why: nothing arrived
            if m.key != nil, trouble == nil, page?.ask?.seen != m.seen { (unsure, note) = (nil, "It isn't asking that any more, so your answer probably arrived.") }
        }
    }
}

/// Whether a workspace's page is on screen. A message still on its way outlives the page, so it holds on to this.
@MainActor private final class Screened { var on = true }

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
