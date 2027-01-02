import SwiftUI

/// Every workspace on every host, the most urgent first: hexes, or a list.
struct Center: View {
    @Environment(Store.self) private var store
    @Environment(\.dynamicTypeSize) private var size
    @Environment(\.accessibilityReduceMotion) private var still
    @AppStorage("center-list") private var list = false
    @Binding var path: [Screen]
    let pair: () -> Void

    var body: some View {
        let spots = store.filteredSpots
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s16) {
                header(spots)
                Troubles(from: \.boardPage.updated, pair: pair)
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
            ProjectFilterBar()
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
        let was = store.oldest(store.hosts.filter { h in busy.isEmpty || busy.contains { $0.host == h.host } }.map(\.boardPage.updated))  // what they knew then, not what is
        guard !busy.isEmpty else { return was == nil ? "No agent is working" : "No agent was working" }
        return "\(busy.count) \(busy.count == 1 ? "agent" : "agents") \(was == nil ? "" : busy.count == 1 ? "was " : "were ")working on \(on.count == 1 ? on.first ?? "" : "\(on.count) hosts")\(was.map { " " + ago($0) } ?? "")"
    }

    private func board(_ spots: [Store.Spot]) -> some View {
        Comb {
            ForEach(spots) { s in
                Button { path.append(.space(s.place)) } label: { Hex(space: s.space) }.buttonStyle(.plain)
            }
        }
        .animation(still ? nil : .easeOut(duration: 0.2), value: spots.map(\.id))  // the most urgent moves up, and the rest make room
    }

    private func rows(_ spots: [Store.Spot]) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            ForEach(spots) { s in
                Button { path.append(.space(s.place)) } label: { SpaceRow(spot: s, host: store.hosts.count > 1).contentShape(.rect) }.buttonStyle(.plain)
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
        if store.hosts.allSatisfy({ $0.trouble == nil && $0.fresh }) {
            HStack(spacing: DS.Space.s8) { Icon("host"); Text("Connected over Tailscale").fixedSize() }
        }
    }

    @ViewBuilder private var empty: some View {
        if store.isProjectFiltered, !store.hosts.isEmpty {
            FilteredEmpty(icon: "hex", title: "No workspaces in \(store.projectFilterLabel)", detail: "Try another project or show all projects.")
        } else {
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                Icon("hex", 20).foregroundStyle(Color(DS.Palette.fgFaint))
                Text(store.hosts.isEmpty ? "No host paired" : "No workspaces yet").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
                Text(store.hosts.isEmpty ? "Pair a host to see its workspaces here." : "Each task your agents work on gets a hex here.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                if store.hosts.isEmpty { Button("Pair a host…", action: pair).buttonStyle(.ds(.secondary)).padding(.top, DS.Space.s8) }
            }
            .padding(.top, DS.Space.s12)
        }
    }
}

extension Space.State {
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
                Text([s.ref, s.next, host ? "on \(spot.host.name)" : ""].filter { !$0.isEmpty }.joined(separator: " · ")).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                    .lineLimit(size.isAccessibilitySize ? nil : 2)
            }
            .multilineTextAlignment(.leading)
            .frame(maxWidth: .infinity, alignment: .leading)
            Pill(look: s.state.look)
        }
        .padding(.vertical, DS.Space.s12)
        .accessibilityElement(children: .combine)
    }
}
