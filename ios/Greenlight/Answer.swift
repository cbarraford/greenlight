import SwiftUI

/// One question in full: what each answer does, chosen first and then sent.
struct Answer: View {
    @Environment(Store.self) private var store
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var size
    let id: String
    @Binding var path: [Screen]
    @State private var chosen: String?
    @State private var visible = false
    @State private var words = ""
    @State private var typedFor: String?  // the question's `seen` when you started typing

    var body: some View {
        let asked = store.asked.first { $0.id == id }
        let stale = asked.map(store.isStale) ?? false
        Group {
            if let a = asked {
                question(a, stale: stale)
            } else if let h = store.held.first(where: { $0.id == id }) {
                ScrollView { NotSent(held: h).padding(DS.Space.s16) }
            } else if let h = store.hostState(forAskedID: id), h.trouble != .unpaired, h.trouble != nil || !h.fresh {
                unknown(h)
            } else {
                gone
            }
        }
        .background(Color.canvas)
        .toolbarTitleDisplayMode(.inline)
        .navigationTitle(size.isAccessibilitySize ? "" : count ?? "")  // a bar's title doesn't grow, so big words go on the page
        .toolbar {
            if let place {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("Later") {
                        let rest = store.asked.dropFirst(place + 1)
                        if let next = rest.first, !path.isEmpty { path[path.count - 1] = .answer(next.id) } else { dismiss() }
                    }
                }
                .sharedBackgroundVisibility(.hidden)  // plain words on the page's own colour, not on glass
            }
        }
        .onAppear { visible = true }
        .onDisappear { visible = false }
        .onChange(of: asked?.q.seen) { was, now in
            if was != nil, now != nil { chosen = nil }  // its answers may mean something else now
        }
        .onChange(of: stale) { _, now in
            if now { chosen = nil }
        }
    }

    /// Where it stands among the open questions, when there's more than one.
    private var place: Int? { store.asked.count > 1 ? store.asked.firstIndex { $0.id == id } : nil }

    private var count: String? { place.map { "\($0 + 1) of \(store.asked.count)" } }

    /// Your words are for what it asked before.
    private func moved(_ a: Store.Asked) -> Bool { !words.isEmpty && typedFor != nil && typedFor != a.q.seen }

    /// Opened from a notification before its host has answered.
    private func unknown(_ h: Store.HostState) -> some View {
        VStack {
            if let t = h.trouble { TroubleRow(host: h, trouble: t, from: nil) { dismiss() } } else { Skeleton() }
            Spacer()
        }
        .padding(DS.Space.s16)
    }

    private var gone: some View {
        let unpaired = store.hostState(forAskedID: id)?.trouble == .unpaired
        return VStack(spacing: DS.Space.s8) {
            Icon(unpaired ? "alert" : "done", 20).foregroundStyle(Color.muted)
            Text(unpaired ? "This host no longer knows this iPhone" : "This one is settled").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text(unpaired ? "Pair it again from Loft to see its questions." : "It was answered somewhere else, or it no longer matters.")
                .type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            Button("Back to Loft") { dismiss() }.buttonStyle(.ds(.quiet))
        }
        .multilineTextAlignment(.center)
        .padding(DS.Space.s32)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private func question(_ a: Store.Asked, stale: Bool) -> some View {
        let busy = store.sending[a.id] != nil
        return ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                if size.isAccessibilitySize, let count { Text(count).type(DS.TypeRole.titleSm).foregroundStyle(Color.ink) }
                About(asked: a)
                Text(a.q.question).type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader).textSelection(.enabled)
                Text("Asked \(ago(a.q.askedAt)) on \(a.host.name).").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                if let s = a.q.suggest { Text(s.words).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted) }
                if let note = store.notes[a.id] { Note(words: note) }
                if stale {
                    Button("Try again") { Task { await store.refresh() } }.buttonStyle(.ds(.secondary))
                }
                if a.q.kind == "goal" { own(a).disabled(busy || stale) }
                ForEach(a.q.options, id: \.self) { o in choice(o, disabled: busy || stale) }
                if a.q.typed_held == nil, a.q.kind != "goal" {
                    own(a).disabled(busy || stale)
                }
                Button("Ask Chief about this…") { store.askChief(a.host.id, "About “\(a.q.question)”: ") }.buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12)
            }
            .padding(DS.Space.s16)
        }
        .scrollDismissesKeyboard(.interactively)
        .safeAreaInset(edge: .bottom) {
            if a.q.typed_held == nil || a.q.options.contains(where: { $0.held == nil }) {
                VStack(spacing: DS.Space.s12) {
                    if a.q.typed_held == nil, moved(a), !stale {  // here, so the keyboard doesn't cover it
                        Moved(words: "The question changed after you started typing.") { typedFor = a.q.seen }
                    }
                    send(a, stale: stale)
                }
                .padding(DS.Space.s16)
                .background(Color.canvas)
            }
        }
    }

    private func own(_ a: Store.Asked) -> some View {
        WordsField(prompt: a.q.kind == "goal" ? "What should it get done?" : "Or answer in your own words", words: $words)
            .background(Color.surface, in: .rect(cornerRadius: DS.Radius.lg))
            .overlay(RoundedRectangle(cornerRadius: DS.Radius.lg).strokeBorder(Color.edge))
            .onChange(of: words) { was, now in
                if !now.isEmpty { chosen = nil }
                if now.isEmpty { typedFor = nil } else if was.isEmpty || typedFor == nil { typedFor = a.q.seen }
            }
    }

    @ViewBuilder private func choice(_ o: Question.Option, disabled: Bool) -> some View {
        let on = chosen == o.label
        if o.held != nil {
            card(o, Icon("lock")).accessibilityElement(children: .combine)  // nothing to press, so its reason isn't dimmed like a button that's off
        } else {
            Button { chosen = o.label } label: { card(o, Icon(on ? "done-fill" : "ring"), on) }
                .buttonStyle(.plain)
                .disabled(disabled)
                .accessibilityElement(children: .combine)
                .accessibilityAddTraits(on ? [.isButton, .isSelected] : .isButton)
        }
    }

    private func card(_ o: Question.Option, _ icon: Icon, _ on: Bool = false) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s12) {
            icon.foregroundStyle(on ? Color.goInk : .muted)
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                Text(o.label).type(DS.TypeRole.titleSm).foregroundStyle(o.held == nil ? Color.ink : .muted)
                if let more = o.held ?? (o.does.isEmpty ? nil : o.does) { Text(more).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted) }
            }
            .multilineTextAlignment(.leading)
            Spacer(minLength: 0)
        }
        .padding(DS.Space.s16)
        .background(on ? Color.goTint : .surface, in: .rect(cornerRadius: DS.Radius.lg))
        .overlay(RoundedRectangle(cornerRadius: DS.Radius.lg).strokeBorder(on ? Color.go : .hairline))
        .contentShape(.rect)
    }

    private func send(_ a: Store.Asked, stale: Bool) -> some View {
        let going = store.sending[a.id]?.text, typed = a.q.typed_held == nil ? words.trimmingCharacters(in: .whitespacesAndNewlines) : ""
        let text = chosen ?? (typed.isEmpty ? nil : typed)
        return Button {
            guard let text else { return }
            Task { if await store.answer(a, text), visible { dismiss() } }
        } label: {
            HStack(spacing: DS.Space.s8) {
                if going != nil { ProgressView() }
                Text(going ?? chosen ?? (text == nil ? a.q.kind == "goal" ? "Set the goal" : "Choose an answer" : a.q.kind == "goal" ? "Set this goal" : "Send your answer")).lineLimit(2)
            }
        }
        .buttonStyle(.ds(.primary))
        .disabled(text == nil || going != nil || stale || chosen == nil && moved(a))
        .accessibilityIdentifier("send")
    }
}

/// Words typed for one question while it turned into another: they stay, and go only once you say they still fit.
struct Moved: View {
    let words: String, fits: () -> Void
    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            Note(words: words)
            Button("My words still fit", action: fits).buttonStyle(.ds(.secondary))
        }
    }
}
