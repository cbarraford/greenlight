import SwiftUI

/// One question in full: what each answer does, chosen first and then sent.
struct Answer: View {
    @Environment(Store.self) private var store
    let id: String
    let close: () -> Void
    @State private var chosen: String?

    var body: some View {
        let asked = store.asked.first { $0.id == id }
        Group {
            if let a = asked { question(a) } else { gone }
        }
        .background(Color.canvas)
        .toolbarTitleDisplayMode(.inline)
        .onChange(of: asked?.q.seen) { was, now in
            if was != nil, now != nil { chosen = nil }  // its answers may mean something else now
        }
    }

    private var gone: some View {
        VStack(spacing: DS.Space.s8) {
            Icon("done", 20).foregroundStyle(Color.muted)
            Text("This one is settled").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text("It was answered somewhere else, or it no longer matters.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            Button("Back to Loft", action: close).buttonStyle(.ds(.quiet))
        }
        .multilineTextAlignment(.center)
        .padding(DS.Space.s32)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private func question(_ a: Store.Asked) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                About(asked: a)
                Text(a.q.question).type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader).textSelection(.enabled)
                Text("Asked \(ago(a.q.askedAt)) on \(a.host.name).").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                if let note = store.notes[a.id] { Note(words: note) }
                ForEach(a.q.options, id: \.self) { o in choice(o) }
            }
            .padding(DS.Space.s16)
        }
        .safeAreaInset(edge: .bottom) {
            if a.q.options.contains(where: { $0.held == nil }) { send(a) }
        }
    }

    @ViewBuilder private func choice(_ o: Question.Option) -> some View {
        let on = chosen == o.label
        if o.held != nil {
            card(o, "lock").accessibilityElement(children: .combine)  // nothing to press, so its reason isn't dimmed like a button that's off
        } else {
            Button { chosen = o.label } label: { card(o, on ? "done-fill" : "ring", on) }
                .buttonStyle(.plain)
                .accessibilityElement(children: .combine)
                .accessibilityAddTraits(on ? [.isButton, .isSelected] : .isButton)
        }
    }

    private func card(_ o: Question.Option, _ icon: String, _ on: Bool = false) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s12) {
            Icon(icon).foregroundStyle(on ? Color.goInk : .muted)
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

    private func send(_ a: Store.Asked) -> some View {
        Button {
            guard let chosen else { return }
            Task { if await store.answer(a, chosen) { close() } }
        } label: {
            HStack(spacing: DS.Space.s8) {
                if store.sending[a.id] != nil { ProgressView() }
                Text(chosen ?? "Choose an answer").lineLimit(2)
            }
        }
        .buttonStyle(.ds(.primary))
        .disabled(chosen == nil || store.sending[a.id] != nil)
        .accessibilityIdentifier("send")
        .padding(DS.Space.s16)
        .background(Color.canvas)
    }
}
