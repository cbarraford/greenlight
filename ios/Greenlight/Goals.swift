import SwiftUI

/// The Loft under its questions: your goals, what shipped lately and what Chief decided. An empty section isn't drawn (DESIGN.md §10.19a).
struct Goals: View {
    @Environment(Store.self) private var store
    let open: (Goal) -> Void
    @State private var quiet = false
    @State private var all = false

    var body: some View {
        let goals = store.filteredGoals, loud = goals.filter { $0.kind != .quiet }, still = goals.filter { $0.kind == .quiet }
        let shipped = store.filteredShipped, decided = store.filteredDecided
        if store.loadingGoals {
            Section("Your goals") { Skeleton() }
        } else if goals.isEmpty && shipped.isEmpty && decided.isEmpty && store.knowsGoals {
            if store.isProjectFiltered {
                if store.filteredAsked.isEmpty {
                    FilteredEmpty(icon: "bolt", title: "Nothing on Loft for \(store.projectFilterLabel)", detail: "Try another project or show all projects.")
                }
            } else {
                Empty()
            }
        } else if !goals.isEmpty {
            Section(store.offline ? store.asOf.map { "Your goals, \(ago($0))" } ?? "Your goals" : "Your goals") {
                Rows(quiet ? loud + still : loud) { goal in
                    Button { open(goal) } label: { StatusRow(title: goal.title, detail: goal.detail, kind: goal.kind).contentShape(.rect) }.buttonStyle(.plain)
                }
                if !still.isEmpty {
                    Button { quiet.toggle() } label: {
                        HStack(spacing: DS.Space.s4) {
                            Text(quiet ? "Hide quiet goals" : still.count == 1 ? "1 quiet goal" : "\(still.count) quiet goals")
                            Icon(quiet ? "chevron-up" : "chevron-down", 12)
                        }
                    }
                    .buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12)
                }
            }
        }
        ForEach(store.hosts.filter { $0.loftPage.failed && $0.trouble == nil }) { h in
            Text("The goals on \(h.host.name) didn't load. Greenlight keeps trying.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
        }
        if !shipped.isEmpty {
            Section("Shipped lately") { Rows(shipped) { ShippedRow(shipped: $0) } }
        }
        if !decided.isEmpty {
            Section("Decided for you in the last day") {
                Rows(all ? decided : Array(decided.prefix(3))) { DecidedRow(host: $0.host, decided: $0.what) }
                if decided.count > 3 {
                    Button(all ? "Show fewer" : "Show all \(decided.count)") { all.toggle() }.buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12)
                }
            }
        }
    }
}

private struct Section<Content: View>: View {
    let name: String
    @ViewBuilder let content: Content
    init(_ name: String, @ViewBuilder _ content: () -> Content) { (self.name, self.content) = (name, content()) }
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(name).type(DS.TypeRole.bodyCopy, 500).foregroundStyle(Color.muted).accessibilityAddTraits(.isHeader)
                .padding(.bottom, DS.Space.s4)
            content
        }
        .padding(.top, DS.Space.s12)
    }
}

private struct Rows<T: Identifiable, Row: View>: View {
    let all: [T]
    @ViewBuilder let row: (T) -> Row
    init(_ all: [T], @ViewBuilder _ row: @escaping (T) -> Row) { (self.all, self.row) = (all, row) }
    var body: some View {
        ForEach(all) { one in
            row(one).padding(.vertical, DS.Space.s12)
            if one.id != all.last?.id { Rectangle().fill(Color.hairline).frame(height: 1) }
        }
    }
}

/// One goal: the questions it waits on, answered here too, and its workspaces.
struct GoalPage: View {
    @Environment(Store.self) private var store
    @Environment(\.dismiss) private var dismiss
    let id: String
    @Binding var path: [Screen]
    @State private var had: Set<Place> = []  // its workspaces when last seen

    var body: some View {
        let goal = store.goal(id, had: had)
        Group {
            if let goal { page(goal) } else { gone }
        }
        .onChange(of: goal.map { store.places($0.id) }, initial: true) { _, now in if let now { had = now } }
        .background(Color.canvas)
        .toolbarTitleDisplayMode(.inline)
    }

    private func page(_ goal: Goal) -> some View {
        let parts = store.parts(goal.id)
        return ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                VStack(alignment: .leading, spacing: DS.Space.s8) {
                    Text(goal.title).type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader).accessibilityIdentifier("title")
                    Pill(look: goal.kind.look)
                    Text(goal.detail).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted)
                }
                if let done = store.done { Done(notice: done) }
                ForEach(store.asked(about: goal.id)) { a in QuestionCard(asked: a) { path.append(.answer(a.id)) } }
                if !parts.isEmpty {
                    Section("Workspaces") {
                        Rows(parts) { part in
                            let row = StatusRow(title: part.title, detail: part.say, kind: part.kind)
                            if let place = store.place(part, of: goal.id) {
                                Button { path.append(.space(place)) } label: { row.contentShape(.rect) }.buttonStyle(.plain)
                            } else { row }
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, DS.Space.s16)
            .padding(.bottom, DS.Space.s32)
        }
        .refreshable { await store.refresh() }
    }

    private var gone: some View {
        VStack(spacing: DS.Space.s8) {
            Icon("done", 20).foregroundStyle(Color.muted)
            Text("This goal isn't on your Loft any more").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text("It may be finished, or its host may no longer know this iPhone.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            Button("Back to Loft") { dismiss() }.buttonStyle(.ds(.quiet))
        }
        .multilineTextAlignment(.center)
        .padding(DS.Space.s32)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

private struct Empty: View {
    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            Text("No goals yet").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text("What you ask Chief to get done on your hosts shows up here.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
        }
        .padding(.top, DS.Space.s12)
        .accessibilityElement(children: .combine)
    }
}

/// A goal, or one of its workspaces, and how it stands.
private struct StatusRow: View {
    @Environment(Store.self) private var store
    @Environment(\.dynamicTypeSize) private var size
    let title: String, detail: String, kind: Goal.Kind

    var body: some View {
        let stack = size.isAccessibilitySize ? AnyLayout(VStackLayout(alignment: .leading, spacing: DS.Space.s8)) : AnyLayout(HStackLayout(alignment: .top, spacing: DS.Space.s12))
        stack {
            VStack(alignment: .leading, spacing: DS.Space.s2) {
                Text(title).type(DS.TypeRole.titleSm, 500).foregroundStyle(Color.ink)
                Text(detail).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            Pill(look: store.offline ? kind.look.past : kind.look)
        }
        .accessibilityElement(children: .combine)
    }
}

/// How a state is told: a glyph, a word and a colour, never the colour alone.
struct Look {
    let icon: String, words: String, ink: Color, back: Color
    /// What was so when the host was last reached: nothing to act on now.
    var past: Look { Look(icon: icon, words: words, ink: .muted, back: Color(DS.Palette.elementRest)) }
}

/// DESIGN.md §10.5's status pill. Only what wants you has colour.
struct Pill: View {
    let look: Look
    var body: some View {
        HStack(spacing: DS.Space.s4) {
            Icon(look.icon, 12)
            Text(look.words).type(DS.TypeRole.labelSm).fixedSize()
        }
        .foregroundStyle(look.ink)
        .padding(.horizontal, DS.Space.s8)
        .padding(.vertical, 3)
        .background(look.back, in: .capsule)
    }
}

private extension Goal.Kind {
    var look: Look {
        switch self {
        case .needs: Look(icon: "needs-fill", words: "Needs you", ink: Color(DS.Palette.statusNeedsOnSolid), back: Color(DS.Palette.statusNeedsSolid))
        case .off: Look(icon: "crashed", words: "Off track", ink: .crashed, back: Color(DS.Palette.statusCrashedBg))
        case .move: Look(icon: "your-move", words: "Your move", ink: Color(DS.Palette.statusYourMoveFg), back: Color(DS.Palette.statusYourMoveBg))
        case .track: Look(icon: "working", words: "On track", ink: .muted, back: Color(DS.Palette.elementRest))
        case .quiet: Look(icon: "waiting", words: "Quiet", ink: .muted, back: Color(DS.Palette.elementRest))
        case .done: Look(icon: "done", words: "Done", ink: .muted, back: Color(DS.Palette.elementRest))
        }
    }
}

private struct ShippedRow: View {
    let shipped: LoftPage.Shipped
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
            Icon("check").foregroundStyle(Color.goInk)
            Text(shipped.title).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.ink).frame(maxWidth: .infinity, alignment: .leading)
            Text(day(shipped.at)).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
        }
        .accessibilityElement(children: .combine)
    }
}

private struct DecidedRow: View {
    @Environment(Store.self) private var store
    let host: URL, decided: LoftPage.Decided
    @State private var open = false
    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            row
            if open {
                Button("Change…") { store.askChief(host, "You decided “\(decided.what)” for \(decided.goal). Change that: ") }
                    .buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12).accessibilityLabel("Change “\(decided.what)”")
            }
        }
    }

    private var row: some View {
        Button { open.toggle() } label: {
            VStack(alignment: .leading, spacing: DS.Space.s2) {
                Text(decided.what).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.ink)
                if open && !decided.why.isEmpty { Text(decided.why).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.ink).padding(.vertical, DS.Space.s4) }
                Text("\(ago(Date(timeIntervalSince1970: decided.at))) for \(decided.goal)").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            }
            .multilineTextAlignment(.leading)
            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
            .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .accessibilityHint(open ? "Shows less" : "Shows why, and lets you change it")
    }
}

/// "Today", "Yesterday" or the weekday. A week ago is the oldest there is.
func day(_ at: Double, now: Date = .now, in calendar: Calendar = .current) -> String {
    let then = Date(timeIntervalSince1970: at)
    let days = calendar.dateComponents([.day], from: calendar.startOfDay(for: then), to: calendar.startOfDay(for: now)).day ?? 0
    return days < 1 ? "Today" : days == 1 ? "Yesterday" : days > 6 ? "A week ago" : calendar.weekdaySymbols[calendar.component(.weekday, from: then) - 1]
}
