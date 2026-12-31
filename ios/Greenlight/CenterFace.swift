import SwiftUI
import WidgetKit

/// What the Center widget knows across all paired hosts: workspaces ordered most urgent first, with state counts and staleness.
struct CenterGlance: Codable, Hashable, Sendable {
    static let widgetKind = "center"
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

    /// Joins every host's board: keeps cached boards for offline hosts, and erases cached boards for revoked (401) hosts.
    static func look(
        _ now: [(host: Host, reply: API.BoardReply)],
        was: [String: Known],
        at: Date = .now
    ) -> (glance: CenterGlance, known: [String: Known]) {
        var known: [String: Known] = [:]
        var glance = CenterGlance(paired: now.contains { $0.reply != .revoked })
        for (host, reply) in now {
            switch reply {
            case .ok(let board):
                known[host.device] = Known(hostName: host.name, spaces: board.workspaces, at: at)
            case .revoked:
                // Phone was revoked by this host: drop its cached workspaces immediately.
                continue
            case .offline:
                if let old = was[host.device] {
                    known[host.device] = old
                    glance.asOf = min(glance.asOf ?? old.at, old.at)
                } else {
                    glance.asOf = glance.asOf ?? at
                }
            }
        }
        glance.add(known, order: now.map(\.host.device))
        return (glance, known)
    }

    /// Locked Keychain fallback: shows what was last known with its timestamp.
    static func unread(was: [String: Known]) -> CenterGlance {
        var glance = CenterGlance(asOf: was.values.map(\.at).min())
        glance.add(was)
        return glance
    }

    /// Serializes cache updates per file so an older in-flight refresh cannot resurrect a revoked or unpaired host.
    private actor Cache {
        static let shared = Cache()

        private struct State {
            var clock: UInt64 = 0
            var revokedTick: [String: UInt64] = [:]
        }

        private var states: [String: State] = [:]

        private func key(_ file: URL) -> String { file.standardizedFileURL.path }

        private func load(_ file: URL) -> [String: Known] {
            (try? Data(contentsOf: file)).flatMap { try? JSONDecoder().decode([String: Known].self, from: $0) } ?? [:]
        }

        func begin(file: URL) -> UInt64 {
            states[key(file), default: State()].clock
        }

        func read(file: URL) -> [String: Known] {
            load(file)
        }

        func commit(
            file: URL,
            startTick: UInt64,
            replies: [(host: Host, reply: API.BoardReply)],
            now: Date,
            currentHosts: (@Sendable () -> [Host]?)?
        ) -> CenterGlance {
            let k = key(file)
            var state = states[k, default: State()]
            let was = load(file)
            let liveTokens: [String: String]? = currentHosts.flatMap { $0() }.map { live in
                Dictionary(live.map { ($0.device, $0.token) }, uniquingKeysWith: { _, latest in latest })
            }

            var effective: [(host: Host, reply: API.BoardReply)] = []
            for (host, reply) in replies {
                if let liveTokens, liveTokens[host.device] != host.token {
                    continue
                }
                if startTick < (state.revokedTick[host.device] ?? 0) {
                    effective.append((host, .revoked))
                    continue
                }
                if case .revoked = reply {
                    state.clock += 1
                    state.revokedTick[host.device] = state.clock
                    effective.append((host, .revoked))
                    continue
                }
                if case .ok = reply, let existing = was[host.device], existing.at > now {
                    effective.append((host, .ok(BoardPage(workspaces: existing.spaces))))
                    continue
                }
                effective.append((host, reply))
            }
            states[k] = state

            let (glance, initialKnown) = CenterGlance.look(effective, was: was, at: now)
            var known = initialKnown
            for (device, entry) in known {
                if let existing = was[device], existing.at > entry.at {
                    known[device] = existing
                }
            }
            try? JSONEncoder().encode(known).write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
            return glance
        }
    }

    /// Asks paired hosts and caches their boards for next time.
    static func ask(
        _ hosts: [Host]?,
        file: URL = defaultFile,
        now: Date = .now,
        currentHosts: (@Sendable () -> [Host]?)? = nil,
        fetch: @Sendable ([Host]) async -> [(host: Host, reply: API.BoardReply)] = { await API.boards($0) }
    ) async -> CenterGlance {
        guard let hosts else { return unread(was: await Cache.shared.read(file: file)) }
        let startTick = await Cache.shared.begin(file: file)
        let replies = await fetch(hosts)
        return await Cache.shared.commit(file: file, startTick: startTick, replies: replies, now: now, currentHosts: currentHosts)
    }

    /// Deduplicates the same PR across hosts (keeping the more urgent host's copy, breaking ties in pairing order like Store.spots) and sorts most urgent first.
    private mutating func add(_ known: [String: Known], order: [String] = []) {
        guard !known.isEmpty else { return }
        loaded = true
        let rankOf = Dictionary(order.enumerated().map { ($1, $0) }, uniquingKeysWith: { first, _ in first })
        let ordered = known.sorted { a, b in
            let ra = rankOf[a.key] ?? Int.max
            let rb = rankOf[b.key] ?? Int.max
            return ra != rb ? ra < rb : a.key < b.key
        }
        let all = ordered.flatMap { device, entry in
            entry.spaces.map { Item(device: device, hostName: entry.hostName, space: $0) }
        }
        func prKey(_ item: Item) -> String { item.space.project + item.space.ref }
        var best: [String: Item] = [:]
        var perHostCount: [String: Int] = [:]
        for item in all {
            perHostCount["\(item.device) \(prKey(item))", default: 0] += 1
        }
        for item in all where !item.space.project.isEmpty && !item.space.ref.isEmpty {
            let key = prKey(item)
            if let existing = best[key], existing.space.state.rank <= item.space.state.rank { continue }
            best[key] = item
        }
        items = all.filter { item in
            guard !item.space.project.isEmpty && !item.space.ref.isEmpty else { return true }
            return best[prKey(item)]?.device == item.device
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
        asOf.map { Self.formatAsOf($0) }
    }

    static func formatAsOf(_ date: Date, now: Date = .now) -> String {
        let cal = Calendar.current
        if cal.isDate(date, inSameDayAs: now) {
            return "As of \(date.formatted(date: .omitted, time: .shortened))"
        }
        if cal.isDate(date, equalTo: now, toGranularity: .year) {
            return "As of \(date.formatted(.dateTime.month(.abbreviated).day().hour().minute()))"
        }
        return "As of \(date.formatted(.dateTime.month(.abbreviated).day().year().hour().minute()))"
    }

    var countsSummary: String {
        guard paired else { return "Pair a host" }
        guard loaded else { return "Can't reach your host" }
        guard !items.isEmpty else { return "Nothing going on" }
        return stateCounts.map { $0.state.countLabel($0.count) }.joined(separator: ", ")
    }

    func accessibilitySummary(limit: Int) -> String {
        guard paired, loaded, !items.isEmpty else {
            return [countsSummary, asOfText].compactMap(\.self).joined(separator: ". ")
        }
        var parts: [String] = []
        if moreCount(limit: limit) > 0 {
            parts.append("Showing \(limit) of \(items.count)")
        }
        parts.append(countsSummary)
        if let asOfText { parts.append(asOfText) }
        return parts.joined(separator: ". ")
    }
}

/// Wrapping horizontal layout for compact state count chips on the large Center widget.
private struct ChipFlow: Layout {
    var spacing: CGFloat = DS.Space.s8
    var lineSpacing: CGFloat = DS.Space.s4

    private func layout(for subviews: Subviews, maxWidth: CGFloat) -> (frames: [CGRect], height: CGFloat) {
        var frames: [CGRect] = []
        frames.reserveCapacity(subviews.count)
        var x: CGFloat = 0, y: CGFloat = 0, lineH: CGFloat = 0
        for v in subviews {
            let s = v.sizeThatFits(.unspecified)
            if x > 0, x + s.width > maxWidth {
                x = 0
                y += lineH + lineSpacing
                lineH = 0
            }
            frames.append(CGRect(origin: CGPoint(x: x, y: y), size: s))
            x += s.width + spacing
            lineH = max(lineH, s.height)
        }
        return (frames, y + lineH)
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache _: inout ()) -> CGSize {
        let maxW = proposal.replacingUnspecifiedDimensions().width
        return CGSize(width: maxW, height: layout(for: subviews, maxWidth: maxW).height)
    }

    func placeSubviews(in bounds: CGRect, proposal _: ProposedViewSize, subviews: Subviews, cache _: inout ()) {
        let (frames, _) = layout(for: subviews, maxWidth: bounds.width)
        for (v, f) in zip(subviews, frames) {
            v.place(at: CGPoint(x: bounds.minX + f.minX, y: bounds.minY + f.minY), proposal: ProposedViewSize(f.size))
        }
    }
}

/// The Center widget as hexes, in small (up to 8 hexes) and large (up to 14 hexes with state counts).
struct CenterFace: View {
    @Environment(\.widgetRenderingMode) private var renderingMode
    @Environment(\.widgetMonochrome) private var monochrome
    @Environment(\.dynamicTypeSize) private var textSize
    @Environment(\.redactionReasons) private var redactions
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
            Image(ds: icon, size: 20).accessibilityHidden(true).foregroundStyle(fullColor ? Color.muted : .primary)
            Text(title).type(DS.TypeRole.titleSm).foregroundStyle(fullColor ? Color.ink : .primary)
            Text(detail).type(DS.TypeRole.bodyCopy).foregroundStyle(fullColor ? Color.muted : .secondary).lineLimit(3)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .accessibilityElement(children: .combine)
    }

    private var smallFace: some View {
        let a11y = textSize.isAccessibilitySize
        let limit = a11y ? 3 : CenterGlance.smallLimit
        let columns = a11y ? 2 : 3
        let shown = glance.shown(limit: limit)
        let more = glance.moreText(limit: limit)

        return VStack(spacing: DS.Space.s4) {
            Comb(columns: columns, gap: DS.Space.s2, fitHeight: true) {
                ForEach(shown) { item in
                    Hex(space: item.space, style: .widgetCompact)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .center)

            if more != nil || glance.asOfText != nil {
                VStack(spacing: DS.Space.s2) {
                    if let more {
                        Text(more)
                            .type(DS.TypeRole.caption)
                            .foregroundStyle(fullColor ? Color.muted : .secondary)
                            .monospacedDigit()
                            .lineLimit(1)
                    }
                    if let asOf = glance.asOfText {
                        Text(asOf)
                            .type(DS.TypeRole.caption)
                            .foregroundStyle(fullColor ? Color.muted : .secondary)
                            .monospacedDigit()
                            .lineLimit(2)
                            .multilineTextAlignment(.center)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .dynamicTypeSize(...DynamicTypeSize.accessibility1)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .accessibilityElement(children: .combine)
        .accessibilityLabel(glance.accessibilitySummary(limit: limit))
    }

    @ViewBuilder private var largeFace: some View {
        if textSize.isAccessibilitySize {
            largeAccessibleFace
        } else {
            largeBoardFace
        }
    }

    private var largeBoardFace: some View {
        let limit = CenterGlance.largeLimit
        let shown = glance.shown(limit: limit)

        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                ChipFlow {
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

            Comb(columns: 4, gap: DS.Space.s4, fitHeight: true) {
                ForEach(shown) { item in
                    Link(destination: item.link) {
                        Hex(space: item.space, style: .widgetNamed)
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .center)

            if let more = glance.moreText(limit: limit) {
                Text("\(more) in Center")
                    .type(DS.TypeRole.caption)
                    .foregroundStyle(fullColor ? Color.muted : .secondary)
                    .monospacedDigit()
                    .lineLimit(1)
                    .frame(maxWidth: .infinity, alignment: .center)
                    .accessibilityHidden(true)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    /// Accessible large widget: switches to compact hex-badged rows at accessibility text sizes (matching Center.swift) so large words never collapse the board.
    private var largeAccessibleFace: some View {
        let limit = textSize >= .accessibility3 ? (glance.asOf == nil ? 3 : 2) : 4
        let shown = glance.shown(limit: limit)

        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            VStack(alignment: .leading, spacing: DS.Space.s2) {
                Text(glance.countsSummary)
                    .type(DS.TypeRole.caption, 500)
                    .foregroundStyle(fullColor ? Color.ink : .primary)
                    .monospacedDigit()
                    .lineLimit(2)
                if let asOf = glance.asOfText {
                    Text(asOf)
                        .type(DS.TypeRole.caption)
                        .foregroundStyle(fullColor ? Color.muted : .secondary)
                        .monospacedDigit()
                        .lineLimit(2)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(glance.accessibilitySummary(limit: limit))

            VStack(alignment: .leading, spacing: DS.Space.s8) {
                ForEach(shown) { item in
                    Link(destination: item.link) {
                        HStack(spacing: DS.Space.s8) {
                            Hex(space: item.space, style: .widgetBadge)
                                .frame(width: 24, height: 28)
                            VStack(alignment: .leading, spacing: 0) {
                                Text(item.space.name)
                                    .type(DS.TypeRole.bodyCopy, 500)
                                    .foregroundStyle(fullColor ? Color.ink : .primary)
                                    .lineLimit(1)
                                    .privacySensitive()
                                Text(item.space.state.words)
                                    .type(DS.TypeRole.caption, 500)
                                    .foregroundStyle(fullColor ? item.space.state.ink : .secondary)
                                    .lineLimit(1)
                            }
                            Spacer(minLength: 0)
                        }
                        .accessibilityElement(children: .ignore)
                        .accessibilityLabel(item.space.widgetLabel(redacted: redactions.contains(.privacy)))
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)

            if let more = glance.moreText(limit: limit) {
                Text("\(more) in Center")
                    .type(DS.TypeRole.caption)
                    .foregroundStyle(fullColor ? Color.muted : .secondary)
                    .monospacedDigit()
                    .lineLimit(1)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityHidden(true)
            }
        }
        .dynamicTypeSize(...DynamicTypeSize.accessibility3)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
}
