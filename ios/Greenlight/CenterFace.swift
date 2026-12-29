import SwiftUI
import WidgetKit

/// What the Center widget knows across all paired hosts: workspaces ordered most urgent first, with state counts and staleness.
struct CenterGlance: Codable, Hashable, Sendable {
    static let smallLimit = 8    // 3-2-3 honeycomb
    static let largeLimit = 14   // 4-3-4-3 honeycomb
    static let defaultFile = URL.cachesDirectory.appending(path: "center.json")

    struct Known: Codable, Hashable, Sendable {
        var hostName: String
        var spaces: [Space]
        var at: Date
    }

    struct Item: Codable, Identifiable, Hashable, Sendable {
        let device: String
        let hostName: String
        let space: Space
        var id: String { "\(device)#\(space.id)" }
        var link: URL { AppLink.space(device: device, id: space.id).url }
    }

    var paired = true
    var loaded = false          // false when no host has ever answered
    var items: [Item] = []      // deduplicated across hosts, most urgent first
    var asOf: Date?

    /// Joins every host's board, keeping cached boards for hosts that didn't answer.
    static func look(
        _ now: [(host: Host, board: BoardPage?)],
        was: [String: Known],
        at: Date = .now
    ) -> (glance: CenterGlance, known: [String: Known]) {
        var known: [String: Known] = [:]
        var glance = CenterGlance(paired: !now.isEmpty)
        for (host, board) in now {
            if let board {
                known[host.device] = Known(hostName: host.name, spaces: board.workspaces, at: at)
            } else if let old = was[host.device] {
                known[host.device] = old
                glance.asOf = min(glance.asOf ?? old.at, old.at)
            } else {
                glance.asOf = glance.asOf ?? at
            }
        }
        glance.add(known)
        return (glance, known)
    }

    /// Locked Keychain fallback: shows what was last known with its timestamp.
    static func unread(was: [String: Known]) -> CenterGlance {
        var glance = CenterGlance(asOf: was.values.map(\.at).min())
        glance.add(was)
        return glance
    }

    /// Asks paired hosts and caches their boards for next time.
    static func ask(
        _ hosts: [Host]?,
        file: URL = defaultFile,
        now: Date = .now,
        fetch: @Sendable ([Host]) async -> [(host: Host, board: BoardPage?)] = { await API.boards($0) }
    ) async -> CenterGlance {
        let was = (try? Data(contentsOf: file)).flatMap { try? JSONDecoder().decode([String: Known].self, from: $0) } ?? [:]
        guard let hosts else { return unread(was: was) }
        let (glance, known) = look(await fetch(hosts), was: was, at: now)
        try? JSONEncoder().encode(known).write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        return glance
    }

    /// Deduplicates the same PR across hosts (keeping the more urgent host's copy, matching Store.spots) and sorts most urgent first.
    private mutating func add(_ known: [String: Known]) {
        guard !known.isEmpty else { return }
        loaded = true
        let all = known.sorted { $0.key < $1.key }.flatMap { device, entry in
            entry.spaces.map { Item(device: device, hostName: entry.hostName, space: $0) }
        }
        func prKey(_ item: Item) -> String { item.space.project + item.space.ref }
        var best: [String: Item] = [:]
        var perHostCount: [String: Int] = [:]
        for item in all {
            perHostCount["\(item.device) \(prKey(item))", default: 0] += 1
        }
        for item in all where !item.space.ref.isEmpty {
            let key = prKey(item)
            if let existing = best[key], existing.space.state.rank <= item.space.state.rank { continue }
            best[key] = item
        }
        items = all.filter { item in
            best[prKey(item)].map { $0.device == item.device } ?? true
                || perHostCount["\(item.device) \(prKey(item))", default: 0] > 1
        }
        .sorted { ($0.space.state.rank, $0.space.name, $0.hostName, $0.space.id) < ($1.space.state.rank, $1.space.name, $1.hostName, $1.space.id) }
    }

    /// Count for each present state, in urgency order.
    var stateCounts: [(state: Space.State, count: Int)] {
        Space.State.allCases.compactMap { state in
            let n = items.count { $0.space.state == state }
            return n > 0 ? (state, n) : nil
        }
    }

    func shown(limit: Int) -> [Item] { Array(items.prefix(limit)) }
    func moreCount(limit: Int) -> Int { max(0, items.count - limit) }
    func moreText(limit: Int) -> String? {
        let n = moreCount(limit: limit)
        return n > 0 ? "+\(n) more" : nil
    }

    var asOfText: String? {
        asOf.map { "As of \($0.formatted(date: Calendar.current.isDateInToday($0) ? .omitted : .abbreviated, time: .shortened))" }
    }

    var countsSummary: String {
        guard paired else { return "Pair a host" }
        guard loaded else { return "Can't reach your host" }
        guard !items.isEmpty else { return "Nothing going on" }
        return stateCounts.map { $0.state.countLabel($0.count) }.joined(separator: ", ")
    }

    func accessibilitySummary(limit: Int) -> String {
        var parts = [countsSummary]
        let extra = moreCount(limit: limit)
        if extra > 0 { parts.append("\(extra) more not shown") }
        if let asOfText { parts.append(asOfText) }
        return parts.joined(separator: ". ")
    }
}

/// Wrapping horizontal layout for compact state count chips on the large Center widget.
private struct ChipFlow: Layout {
    var spacing: CGFloat = DS.Space.s8
    var lineSpacing: CGFloat = DS.Space.s4

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache _: inout ()) -> CGSize {
        let maxW = proposal.replacingUnspecifiedDimensions().width
        var x: CGFloat = 0, y: CGFloat = 0, lineH: CGFloat = 0
        for v in subviews {
            let s = v.sizeThatFits(.unspecified)
            if x > 0, x + s.width > maxW {
                x = 0
                y += lineH + lineSpacing
                lineH = 0
            }
            x += s.width + spacing
            lineH = max(lineH, s.height)
        }
        return CGSize(width: maxW, height: y + lineH)
    }

    func placeSubviews(in bounds: CGRect, proposal _: ProposedViewSize, subviews: Subviews, cache _: inout ()) {
        var x = bounds.minX, y = bounds.minY, lineH: CGFloat = 0
        for v in subviews {
            let s = v.sizeThatFits(.unspecified)
            if x > bounds.minX, x + s.width > bounds.maxX {
                x = bounds.minX
                y += lineH + lineSpacing
                lineH = 0
            }
            v.place(at: CGPoint(x: x, y: y), proposal: ProposedViewSize(s))
            x += s.width + spacing
            lineH = max(lineH, s.height)
        }
    }
}

/// The Center widget as hexes, in small (up to 8 hexes) and large (up to 14 hexes with state counts).
struct CenterFace: View {
    @Environment(\.widgetRenderingMode) private var renderingMode
    @Environment(\.widgetMonochrome) private var monochrome
    @Environment(\.dynamicTypeSize) private var textSize
    let glance: CenterGlance
    let family: WidgetFamily

    private var fullColor: Bool { renderingMode == .fullColor && !monochrome }

    var body: some View {
        if !glance.paired {
            calm(icon: "alert", title: "Pair a host", detail: "Open Greenlight to start")
        } else if !glance.loaded {
            calm(icon: "alert", title: "Can't reach your host", detail: "Check that Tailscale is on")
        } else if glance.items.isEmpty {
            calm(icon: "hex", title: "Nothing going on", detail: glance.asOfText ?? "Workspaces show up here as hexes.")
        } else if family == .systemLarge {
            largeFace
        } else {
            smallFace
        }
    }

    private func calm(icon: String, title: String, detail: String) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            Icon(icon, 20).foregroundStyle(fullColor ? Color.muted : .primary)
            Text(title).type(DS.TypeRole.titleSm).foregroundStyle(fullColor ? Color.ink : .primary)
            Text(detail).type(DS.TypeRole.bodyCopy).foregroundStyle(fullColor ? Color.muted : .secondary).lineLimit(3)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .accessibilityElement(children: .combine)
    }

    private var smallFace: some View {
        let shown = glance.shown(limit: CenterGlance.smallLimit)
        let footer = [glance.moreText(limit: CenterGlance.smallLimit), glance.asOfText].compactMap(\.self).joined(separator: " · ")

        return VStack(spacing: DS.Space.s4) {
            Comb(columns: 3, gap: DS.Space.s2, fitHeight: true) {
                ForEach(shown) { item in
                    Hex(space: item.space, style: .widgetCompact)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .center)
            if !footer.isEmpty {
                Text(footer)
                    .type(DS.TypeRole.caption)
                    .foregroundStyle(fullColor ? Color.muted : .secondary)
                    .monospacedDigit()
                    .lineLimit(1)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .accessibilityElement(children: .combine)
        .accessibilityLabel(glance.accessibilitySummary(limit: CenterGlance.smallLimit))
    }

    private var largeFace: some View {
        let limit = textSize.isAccessibilitySize ? 8 : CenterGlance.largeLimit
        let columns = textSize.isAccessibilitySize ? 3 : 4
        let shown = glance.shown(limit: limit)
        let extra = glance.moreCount(limit: limit)

        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                ChipFlow(spacing: DS.Space.s8, lineSpacing: DS.Space.s4) {
                    ForEach(glance.stateCounts, id: \.state) { entry in
                        HStack(spacing: DS.Space.s2) {
                            Icon(entry.state.icon, 12).foregroundStyle(fullColor ? entry.state.ink : .primary)
                            Text(entry.state.countLabel(entry.count))
                                .type(DS.TypeRole.caption, 500)
                                .foregroundStyle(fullColor ? Color.ink : .primary)
                                .monospacedDigit()
                                .lineLimit(1)
                        }
                    }
                }
                if let asOf = glance.asOfText {
                    Text(asOf)
                        .type(DS.TypeRole.caption)
                        .foregroundStyle(fullColor ? Color.muted : .secondary)
                        .lineLimit(1)
                }
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(glance.accessibilitySummary(limit: limit))

            Comb(columns: columns, gap: DS.Space.s4, fitHeight: true) {
                ForEach(shown) { item in
                    Link(destination: item.link) {
                        Hex(space: item.space, style: .widgetNamed)
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .center)

            if extra > 0 {
                Text("+\(extra) more in Center")
                    .type(DS.TypeRole.caption)
                    .foregroundStyle(fullColor ? Color.muted : .secondary)
                    .monospacedDigit()
                    .lineLimit(1)
                    .frame(maxWidth: .infinity, alignment: .center)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
}
