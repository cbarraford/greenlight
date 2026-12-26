import SwiftUI

/// The Loft under its questions: your goals, what shipped lately and what Chief decided. An empty section isn't drawn (DESIGN.md §10.19a).
struct Goals: View {
    @Environment(Store.self) private var store
    let project: String
    let open: (Place) -> Void
    @State private var quiet = false
    @State private var all = false

    var body: some View {
        let goals = store.goals.filter { Projects.shows($0.projects, in: project) }, loud = goals.filter { $0.kind != .quiet }, still = goals.filter { $0.kind == .quiet }
        let shipped = store.shipped.filter { Projects.shows($0.project, in: project) }, decided = store.decided.filter { Projects.shows($0.what.project, in: project) }
        if store.loadingGoals {
            section("Your goals") { Skeleton() }
        } else if goals.isEmpty && shipped.isEmpty && store.hosts.contains(where: { $0.loft != nil }) {
            Empty(all: project.isEmpty)
        } else if !goals.isEmpty {
            section(store.offline ? store.asOf.map { "Your goals, \(ago($0))" } ?? "Your goals" : "Your goals") {
                rows(quiet ? loud + still : loud) { goal in
                    if let place = store.place(goal) {
                        Button { open(place) } label: { GoalRow(goal: goal).contentShape(.rect) }.buttonStyle(.plain)
                    } else { GoalRow(goal: goal) }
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
            section("Shipped lately") { rows(shipped) { ShippedRow(shipped: $0) } }
        }
        if !decided.isEmpty {
            section("Decided for you in the last day") {
                rows(all ? decided : Array(decided.prefix(3))) { DecidedRow(host: $0.host, decided: $0.what) }
                if decided.count > 3 {
                    Button(all ? "Show fewer" : "Show all \(decided.count)") { all.toggle() }.buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12)
                }
            }
        }
    }

    private func section(_ name: String, @ViewBuilder _ body: () -> some View) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(name).type(DS.TypeRole.bodyCopy, 500).foregroundStyle(Color.muted).accessibilityAddTraits(.isHeader)
                .padding(.bottom, DS.Space.s4)
            body()
        }
        .padding(.top, DS.Space.s12)
    }

    private func rows<T: Identifiable>(_ all: [T], @ViewBuilder _ row: @escaping (T) -> some View) -> some View {
        ForEach(all) { one in
            row(one).padding(.vertical, DS.Space.s12)
            if one.id != all.last?.id { Rectangle().fill(Color.hairline).frame(height: 1) }
        }
    }
}

private struct Empty: View {
    let all: Bool
    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            Text(all ? "No goals yet" : "No goals in this project").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text("What you ask Chief to get done on your hosts shows up here.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
        }
        .padding(.top, DS.Space.s12)
        .accessibilityElement(children: .combine)
    }
}

private struct GoalRow: View {
    @Environment(Store.self) private var store
    @Environment(\.dynamicTypeSize) private var size
    let goal: Goal

    var body: some View {
        let stack = size.isAccessibilitySize ? AnyLayout(VStackLayout(alignment: .leading, spacing: DS.Space.s8)) : AnyLayout(HStackLayout(alignment: .top, spacing: DS.Space.s12))
        stack {
            VStack(alignment: .leading, spacing: DS.Space.s2) {
                Text(goal.title).type(DS.TypeRole.titleSm, 500).foregroundStyle(Color.ink)
                Text(goal.detail).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            Pill(look: store.offline ? goal.kind.look.past : goal.kind.look)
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

/// "Today", "Yesterday" or the weekday: these are never more than a week old.
func day(_ at: Double, now: Date = .now, in calendar: Calendar = .current) -> String {
    let then = Date(timeIntervalSince1970: at)
    let days = calendar.dateComponents([.day], from: calendar.startOfDay(for: then), to: calendar.startOfDay(for: now)).day ?? 0
    return days < 1 ? "Today" : days == 1 ? "Yesterday" : calendar.weekdaySymbols[calendar.component(.weekday, from: then) - 1]
}
