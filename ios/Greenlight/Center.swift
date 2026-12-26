import SwiftUI

/// Every workspace on every host, the most urgent first: hexes, or a list.
struct Center: View {
    @Environment(Store.self) private var store
    @Environment(\.dynamicTypeSize) private var size
    @Environment(\.accessibilityReduceMotion) private var still
    @AppStorage("center-list") private var list = false
    @Binding var path: [Screen]
    let pair: () -> Void
    @AppStorage(Projects.key) private var saved = ""

    var body: some View {
        let project = store.project(saved), spots = store.spots.filter { Projects.shows($0.space.project, in: project) }
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s16) {
                header(spots)
                Projects()
                Troubles(pair: pair)
                ForEach(store.hosts) { h in
                    if h.trouble == nil, h.boardPage.failed {
                        Text("The board on \(h.host.name) didn't load. Greenlight keeps trying.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                    }
                }
                if !spots.isEmpty {
                    if list || size.isAccessibilitySize { rows(spots) } else { board(spots) }  // big words don't fit in a hex
                    if let at = store.hosts.compactMap(\.boardPage.updated).min() { foot(at) }
                } else if store.loadingBoard {
                    ForEach(0..<3, id: \.self) { _ in Skeleton() }
                } else if store.hosts.allSatisfy({ $0.trouble == nil && !$0.boardPage.failed }) {
                    empty
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, DS.Space.s16)
            .padding(.bottom, DS.Space.s32)
        }
        .safeAreaInset(edge: .top, spacing: 0) { Color.clear.frame(height: 0).background(Color.canvas) }  // what scrolls up doesn't run under the clock
        .background(Color.canvas)
        .refreshable { await store.refresh() }
        .toolbarTitleDisplayMode(.inline)
    }

    private func header(_ spots: [Store.Spot]) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s16) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: DS.Space.s2) {
                    Text("Center").type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader).accessibilityIdentifier("title")
                    if store.hosts.contains(where: { $0.boardPage.page != nil }), !store.loadingBoard {  // no board, no claim about agents
                        Text(working(spots)).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted) }
                }
                Spacer()
                if !size.isAccessibilitySize, !spots.isEmpty {
                    Picker("Show as", selection: $list) {
                        Text("Board").tag(false)
                        Text("List").tag(true)
                    }
                    .pickerStyle(.segmented).fixedSize()
                }
            }
            let counts = [Space.State.needs, .crashed, .raised].map { s in (s, spots.count { $0.space.state == s }) }.filter { $0.1 > 0 }
            if !counts.isEmpty {
                let line = size.isAccessibilitySize ? AnyLayout(VStackLayout(alignment: .leading, spacing: DS.Space.s4)) : AnyLayout(HStackLayout(spacing: DS.Space.s16))
                line {
                    ForEach(counts, id: \.0) { state, n in
                        HStack(spacing: DS.Space.s4) {
                            Icon(state.icon, 12).foregroundStyle(state.ink)
                            Text(state == .needs ? n == 1 ? "1 needs you" : "\(n) need you" : state == .crashed ? "\(n) stopped" : "\(n) your move").type(DS.TypeRole.bodyCopy, 500).foregroundStyle(Color.ink)
                        }
                        .accessibilityElement(children: .combine)
                    }
                }
            }
        }
    }

    private func working(_ spots: [Store.Spot]) -> String {
        let busy = spots.filter { $0.space.agent == "working" }, on = Set(busy.map(\.host.name))
        let was = store.offline ? store.asOf : nil  // what it knew then, not what is
        guard !busy.isEmpty else { return was == nil ? "No agent is working" : "No agent was working" }
        return "\(busy.count) \(busy.count == 1 ? "agent" : "agents") \(was == nil ? "" : busy.count == 1 ? "was " : "were ")working on \(on.count == 1 ? on.first ?? "" : "\(on.count) hosts")\(was.map { " " + ago($0) } ?? "")"
    }

    private func board(_ spots: [Store.Spot]) -> some View {
        Comb {
            ForEach(spots) { s in
                Button { path.append(.space(s.place)) } label: { Hex(space: s.space) }.buttonStyle(.plain)
                    .contentShape(.contextMenuPreview, Hexagon())
                    .contextMenu { quick(s) }
            }
        }
        .animation(still ? nil : .easeOut(duration: 0.2), value: spots.map(\.id))  // the most urgent moves up, and the rest make room
    }

    /// What a long press offers.
    @ViewBuilder private func quick(_ s: Store.Spot) -> some View {
        Button { path.append(.space(s.place)) } label: { Label { Text("Open") } icon: { Image(ds: "hex", size: 20) } }
        ForEach((s.space.asks ?? []).map { Store.Asked.id(s.host, $0) }.filter { id in store.asked.contains { $0.id == id } }, id: \.self) { id in
            Button { path.append(.answer(id)) } label: { Label { Text("Answer its question…") } icon: { Image(ds: "question", size: 20) } }
        }
        if s.space.agent != "none" {
            Button { path.append(.terminal(s.place)) } label: { Label { Text("See its terminal") } icon: { Image(ds: "terminal", size: 20) } }
        }
        Button { store.askChief(s.host.id, "About “\(s.space.title)”: ") } label: { Label { Text("Ask Chief about this…") } icon: { Image(ds: "chat", size: 20) } }
        if let link = s.space.link {
            Link(destination: link) { Label { Text("Open \(s.space.ref) on the web") } icon: { Image(ds: "external", size: 20) } }
        }
    }

    private func rows(_ spots: [Store.Spot]) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            ForEach(spots) { s in
                Button { path.append(.space(s.place)) } label: { SpaceRow(spot: s, host: store.hosts.count > 1).contentShape(.rect) }.buttonStyle(.plain)
                    .contextMenu { quick(s) }
                if s.id != spots.last?.id { Rectangle().fill(Color.hairline).frame(height: 1) }
            }
        }
    }

    private func foot(_ at: Date) -> some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: DS.Space.s8) { connected; Spacer(); Text("Updated \(ago(at))").fixedSize() }
            VStack(alignment: .leading, spacing: DS.Space.s4) { connected; Text("Updated \(ago(at))") }
        }
        .type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
    }

    @ViewBuilder private var connected: some View {
        if store.hosts.allSatisfy({ $0.trouble == nil }) {
            HStack(spacing: DS.Space.s8) { Icon("host"); Text("Connected over Tailscale").fixedSize() }
        }
    }

    private var empty: some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            Icon("hex", 20).foregroundStyle(Color(DS.Palette.fgFaint))
            Text(store.hosts.isEmpty ? "No host paired" : store.project(saved).isEmpty ? "No workspaces yet" : "No workspaces in this project").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text(store.hosts.isEmpty ? "Pair a host to see its workspaces here." : "Each task your agents work on gets a hex here.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            if store.hosts.isEmpty { Button("Pair a host…", action: pair).buttonStyle(.ds(.secondary)).padding(.top, DS.Space.s8) }
        }
        .padding(.top, DS.Space.s12)
    }
}

extension Space.State {
    var icon: String {
        switch self {
        case .needs: "needs-fill"
        case .crashed: "crashed"
        case .raised: "your-move"
        case .working: "working"
        case .ci, .quiet: "waiting"
        case .queued: "queued"
        case .done: "done"
        }
    }
    var words: String {
        switch self {
        case .needs: "Needs you"
        case .crashed: "Crashed"
        case .raised: "Your move"
        case .working: "Working"
        case .ci: "CI"
        case .queued: "Queued"
        case .quiet: "Waiting on others"
        case .done: "Done"
        }
    }
    /// Its glyph's colour on the page.
    var ink: Color {
        switch self {
        case .needs: .needs
        case .crashed: .crashed
        case .raised: Color(DS.Palette.statusYourMoveFg)
        case .working: Color(DS.Palette.statusWorkingFg)
        case .ci: Color(DS.Palette.statusCiFg)
        case .queued, .quiet, .done: .muted
        }
    }
    var look: Look {
        let back: Color = switch self {
        case .needs: Color(DS.Palette.statusNeedsSolid)
        case .crashed: Color(DS.Palette.statusCrashedBg)
        case .raised: Color(DS.Palette.statusYourMoveBg)
        case .working: Color(DS.Palette.statusWorkingBg)
        case .ci: Color(DS.Palette.statusCiBg)
        case .queued, .quiet, .done: Color(DS.Palette.elementRest)
        }
        return Look(icon: icon, words: words, ink: self == .needs ? Color(DS.Palette.statusNeedsOnSolid) : ink, back: back)
    }
    /// DESIGN.md §10.9's hex: what it's filled with, its edge and its words.
    fileprivate var hex: (fill: Color, edge: Color?, ink: Color) {
        switch self {
        case .needs: (Color(DS.Palette.statusNeedsSolid), nil, Color(DS.Palette.statusNeedsOnSolid))
        case .crashed: (Color(DS.Palette.statusCrashedSolid), nil, Color(DS.Palette.statusCrashedOnSolid))
        case .raised: (Color(DS.Palette.statusYourMoveBg), Color(DS.Palette.statusYourMoveBorder), ink)
        case .working: (Color(DS.Palette.statusWorkingBg), Color(DS.Palette.statusWorkingBorder), ink)
        case .ci: (Color(DS.Palette.statusCiBg), Color(DS.Palette.statusCiBorder), ink)
        case .queued, .quiet, .done: (.surface, .hairline, .muted)
        }
    }
}

private struct Hex: View {
    @Environment(\.accessibilityReduceMotion) private var still
    @State private var pulses = 0
    let space: Space
    var body: some View {
        let look = space.state.hex, bare = space.ref.isEmpty
        VStack(spacing: DS.Space.s2) {
            Icon(space.state.icon, 12)
            Text(space.name).type(DS.TypeRole.strong).lineLimit(2).minimumScaleFactor(0.75)
            Text(bare ? "No PR" : space.ref).type(DS.TypeRole.label).monospacedDigit().lineLimit(1)
        }
        .multilineTextAlignment(.center)
        .foregroundStyle(look.ink)
        .padding(.horizontal, DS.Space.s8)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(look.fill, in: Hexagon())
        .overlay { if look.edge != nil || bare { Hexagon().stroke(look.edge ?? .edge, style: StrokeStyle(lineWidth: 1.5, dash: bare ? [4, 3] : [])) } }
        .contentShape(Hexagon())
        .animation(.easeOut(duration: 0.15), value: space.state)
        .phaseAnimator(0...6, trigger: pulses) { $0.scaleEffect($1.isMultiple(of: 2) ? 1 : 1.06) } animation: { _ in .easeOut(duration: 1.2) }  // §10.9: three pulses, then rest
        .onChange(of: space.state) { _, new in if new == .needs, !still { pulses += 1 } }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(space.name), \(bare ? "no PR" : space.ref), \(space.state.words). \(space.title)")
    }
}

private struct Hexagon: Shape {
    func path(in r: CGRect) -> Path {
        Path { p in
            p.addLines([(0.5, 0), (1, 0.25), (1, 0.75), (0.5, 1), (0, 0.75), (0, 0.25)].map { CGPoint(x: r.minX + r.width * $0.0, y: r.minY + r.height * $0.1) })
            p.closeSubpath()
        }
    }
}

/// Rows of three and two hexes, each row tucked into the one above.
private struct Comb: Layout {
    private let gap = DS.Space.s4

    private func cell(_ i: Int, _ width: CGFloat) -> CGRect {
        let w = (width - 2 * gap) / 3, h = w * 2 / 3.squareRoot(), k = i % 5, short = k > 2
        return CGRect(x: CGFloat(short ? k - 3 : k) * (w + gap) + (short ? (w + gap) / 2 : 0), y: CGFloat(i / 5 * 2 + (short ? 1 : 0)) * (h * 0.75 + gap), width: w, height: h)
    }
    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache _: inout ()) -> CGSize {
        let width = proposal.replacingUnspecifiedDimensions().width
        return CGSize(width: width, height: subviews.isEmpty ? 0 : cell(subviews.count - 1, width).maxY)
    }
    func placeSubviews(in bounds: CGRect, proposal _: ProposedViewSize, subviews: Subviews, cache _: inout ()) {
        for (i, v) in subviews.enumerated() {
            let c = cell(i, bounds.width)
            v.place(at: CGPoint(x: bounds.minX + c.minX, y: bounds.minY + c.minY), proposal: ProposedViewSize(c.size))
        }
    }
}

private struct SpaceRow: View {
    @Environment(\.dynamicTypeSize) private var size
    let spot: Store.Spot, host: Bool

    var body: some View {
        let s = spot.space
        let stack = size.isAccessibilitySize ? AnyLayout(VStackLayout(alignment: .leading, spacing: DS.Space.s8)) : AnyLayout(HStackLayout(alignment: .top, spacing: DS.Space.s12))
        stack {
            VStack(alignment: .leading, spacing: DS.Space.s2) {
                Text(s.title).type(DS.TypeRole.titleSm, 500).foregroundStyle(Color.ink).lineLimit(size.isAccessibilitySize ? nil : 2)
                let more = [s.ref, s.next, host ? "on \(spot.host.name)" : ""].filter { !$0.isEmpty }.joined(separator: " · ")
                if !more.isEmpty {
                    Text(more).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted).lineLimit(size.isAccessibilitySize ? nil : 2)
                }
            }
            .multilineTextAlignment(.leading)
            .frame(maxWidth: .infinity, alignment: .leading)
            Pill(look: s.state.look)
        }
        .padding(.vertical, DS.Space.s12)
        .accessibilityElement(children: .combine)
    }
}
