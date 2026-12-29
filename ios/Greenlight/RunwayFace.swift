import SwiftUI
import WidgetKit

/// What the Runway widget knows across all paired hosts: questions, tracks over five stages, and recent merges.
struct RunwayGlance: Codable, Hashable, Sendable {
    static let defaultStages = ["Build", "Review", "Check", "Try it out", "Merge"]
    static let defaultFile = URL.cachesDirectory.appending(path: "runway.json")

    /// One host's last known Runway snapshot and question count.
    struct Known: Codable, Hashable, Sendable {
        var page: RunwayPage
        var questions: Int
        var at: Date
    }

    /// One deduplicated change across paired hosts, positioned on the 5-stage track relative to `since`.
    struct Row: Codable, Identifiable, Hashable, Sendable {
        let id: String
        let device: String
        let workspace: String
        let pr: Int?
        let title: String
        let kind: RunwayPage.Kind
        let stage: String
        let pos: Double
        let was: Double
        let back: Bool
        let status: String
        let at: Int
        let since: Int

        var moved: Bool { pos - was > 0.001 }
        var link: URL {
            workspace.isEmpty ? AppLink.loft.url : AppLink.space(device: device, id: workspace).url
        }
    }

    var paired = true
    var questionCount: Int?          // nil: no host has ever answered
    var stages: [String] = defaultStages
    var rows: [Row] = []             // all deduplicated tracks, in Runway order (earliest stage first)
    var mergedSince: Int = 0
    var fullyCheckedSince: Int = 0
    var since: Date = Date.now.addingTimeInterval(-86_400)
    var asOf: Date?                  // oldest host timestamp when a host didn't answer

    /// Computes where a track stood at `since` and whether it was sent back since then (rwyTrack in app/dashboard.html).
    static func progress(
        moves: [RunwayPage.Move],
        nowPos: Double,
        since: Double,
        kind: RunwayPage.Kind,
        waiting: Bool,
        fallbackBack: Bool
    ) -> (was: Double, back: Bool) {
        guard !moves.isEmpty else { return (nowPos, fallbackBack) }
        var was: Double?
        for mv in moves {
            if Double(mv.at) <= since {
                was = mv.to
            } else if was == nil {
                was = mv.from
            }
        }
        let start = was.map { min($0, nowPos) } ?? nowPos
        let sentBack = kind == .track && !waiting && (was.map { $0 > nowPos + 0.001 } ?? false)
        return (start, sentBack)
    }

    /// Short relative duration matching dashboard.html (`6m`, `2h`, `3d`).
    static func heldDuration(from ts: Int, now: Date) -> String {
        guard ts > 0 else { return "" }
        let delta = now.timeIntervalSince1970 - Double(ts)
        guard delta.isFinite, delta >= 60 else { return "" }
        if delta < 3600 { return "\(Int(delta / 60))m" }
        if delta < 86_400 { return "\(Int(delta / 3600))h" }
        let days = delta / 86_400
        return days < 36_500 ? "\(Int(days))d" : ""
    }

    /// Combines every host's Runway and question count, keeping cached data for hosts that didn't answer.
    static func look(
        _ now: [(host: Host, runway: RunwayPage?, questions: [Question]?)],
        was: [String: Known],
        since: Date,
        at: Date = .now
    ) -> (glance: RunwayGlance, known: [String: Known]) {
        var known: [String: Known] = [:]
        var glance = RunwayGlance(paired: !now.isEmpty, since: since)
        for (host, page, qs) in now {
            if let page {
                let qCount = qs?.count ?? was[host.device]?.questions ?? 0
                known[host.device] = Known(page: page, questions: qCount, at: at)
                if qs == nil, let old = was[host.device] {
                    glance.asOf = min(glance.asOf ?? old.at, old.at)
                }
            } else if let old = was[host.device] {
                known[host.device] = old
                glance.asOf = min(glance.asOf ?? old.at, old.at)
            } else {
                glance.asOf = glance.asOf ?? at
            }
        }
        glance.add(known, since: since, now: at)
        return (glance, known)
    }

    /// Locked Keychain fallback: what was known, with its timestamp.
    static func unread(was: [String: Known], since: Date, at: Date = .now) -> RunwayGlance {
        var glance = RunwayGlance(since: since, asOf: was.values.map(\.at).min())
        glance.add(was, since: since, now: at)
        return glance
    }

    /// Asks the hosts and caches what they say for next time.
    static func ask(
        _ hosts: [Host]?,
        file: URL = defaultFile,
        since: Date = LastLooked().since(),
        now: Date = .now,
        fetch: @Sendable ([Host]) async -> [(host: Host, runway: RunwayPage?, questions: [Question]?)] = { await API.runways($0) }
    ) async -> RunwayGlance {
        let was = (try? Data(contentsOf: file)).flatMap { try? JSONDecoder().decode([String: Known].self, from: $0) } ?? [:]
        guard let hosts else { return unread(was: was, since: since, at: now) }
        let (glance, known) = look(await fetch(hosts), was: was, since: since, at: now)
        try? JSONEncoder().encode(known).write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        return glance
    }

    private mutating func add(_ known: [String: Known], since: Date, now: Date) {
        guard !known.isEmpty else { return }
        questionCount = known.values.reduce(0) { $0 + $1.questions }
        if let firstStages = known.values.first(where: { $0.page.stages.count == 5 })?.page.stages {
            stages = firstStages
        }

        // Deduplicate tracks by id (project + ref) across hosts: most urgent kind wins, then highest pos, then newest at.
        var bestTrack: [String: (device: String, track: RunwayPage.Track)] = [:]
        for (device, entry) in known.sorted(by: { $0.key < $1.key }) {
            for t in entry.page.tracks {
                if let cur = bestTrack[t.id] {
                    let curKey = (cur.track.kind.rank, -cur.track.pos, -cur.track.at, cur.device)
                    let newKey = (t.kind.rank, -t.pos, -t.at, device)
                    if newKey < curKey { bestTrack[t.id] = (device, t) }
                } else {
                    bestTrack[t.id] = (device, t)
                }
            }
        }

        let sinceSecs = since.timeIntervalSince1970
        rows = bestTrack.values.map { device, t in
            let (wasPos, sentBack) = Self.progress(
                moves: t.moves, nowPos: t.pos, since: sinceSecs,
                kind: t.kind, waiting: t.waiting, fallbackBack: t.back
            )
            let fromTS = t.kind == .track ? t.at : (t.kind == .needs ? t.asked_at : 0)
            let held = Self.heldDuration(from: fromTS, now: now)
            let base = sentBack ? "Sent back to \(t.stage)" : t.say
            let status = held.isEmpty ? base : "\(base), \(held)"
            return Row(
                id: t.id, device: device, workspace: t.workspace, pr: t.pr, title: t.title,
                kind: t.kind, stage: t.stage, pos: t.pos, was: wasPos, back: sentBack,
                status: status, at: t.at, since: t.since
            )
        }
        .sorted(by: Self.runwayOrder)

        // Deduplicate merged items across hosts by id, keeping richest proof and latest merge timestamp.
        var bestMerged: [String: RunwayPage.Merged] = [:]
        for entry in known.values {
            for m in entry.page.merged {
                if let cur = bestMerged[m.id] {
                    let better = (m.checked, m.part, m.at) > (cur.checked, cur.part, cur.at)
                    if better { bestMerged[m.id] = m }
                } else {
                    bestMerged[m.id] = m
                }
            }
        }
        let recent = bestMerged.values.filter { Double($0.at) > sinceSecs }
        mergedSince = recent.count
        fullyCheckedSince = recent.count { $0.fullyChecked }
    }

    /// Runway's display order: earliest stage first, then highest PR number, then latest activity.
    static func runwayOrder(_ a: Row, _ b: Row) -> Bool {
        if a.pos != b.pos { return a.pos < b.pos }
        let pa = a.pr ?? 0, pb = b.pr ?? 0
        if pa != pb { return pa > pb }
        if a.at != b.at { return a.at > b.at }
        if a.since != b.since { return a.since > b.since }
        return a.id < b.id
    }

    /// Picks up to `limit` rows: urgent changes (`needs`, `off`, `move`) first, then those closest to merging;
    /// returns the chosen rows in Runway's order (earliest stage first).
    func pickedRows(limit: Int) -> [Row] {
        guard rows.count > limit else { return rows.sorted(by: Self.runwayOrder) }
        let selected = rows.sorted { a, b in
            let ua = a.kind.urgent ? a.kind.rank : 10
            let ub = b.kind.urgent ? b.kind.rank : 10
            if ua != ub { return ua < ub }
            if a.pos != b.pos { return a.pos > b.pos }  // closest to merging first
            let pa = a.pr ?? 0, pb = b.pr ?? 0
            if pa != pb { return pa > pb }
            return a.id < b.id
        }.prefix(limit)
        return selected.sorted(by: Self.runwayOrder)
    }

    // ---- headings and labels

    private static func countWords(_ n: Int, _ one: String, _ many: String) -> String {
        let words = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"]
        return (n < words.count ? words[n] : "\(n)") + " " + (n == 1 ? one : many)
    }

    var heading: String {
        guard paired else { return "Pair a host" }
        guard let questionCount else { return "Can't reach your host" }
        if questionCount > 0 { return Question.count(questionCount) }
        let move = rows.count { $0.kind == .move }
        if move > 0 { return Self.countWords(move, "change ready for you", "changes ready for you") }
        let off = rows.count { $0.kind == .off }
        if off > 0 { return Self.countWords(off, "change off track", "changes off track") }
        let needs = rows.count { $0.kind == .needs }
        if needs > 0 { return Self.countWords(needs, "change needs you", "changes need you") }
        return "Nothing needs you"
    }

    var asOfText: String? {
        asOf.map { "As of \($0.formatted(date: Calendar.current.isDateInToday($0) ? .omitted : .abbreviated, time: .shortened))" }
    }

    var subline: String? {
        if !paired { return "Open Greenlight to start" }
        if questionCount == nil { return "Check that Tailscale is on" }
        if let asOfText { return asOfText }
        if rows.isEmpty { return "Chief isn't driving anything yet." }
        let free = rows.count { !$0.kind.urgent }
        if free == 0 { return nil }
        if free < rows.count { return "Chief has the other \(free == 1 ? "change" : "\(free) changes")." }
        return "Chief has \(rows.count == 1 ? "the one change" : rows.count == 2 ? "both changes" : "all \(rows.count) changes")."
    }

    var sinceClock: String {
        since.formatted(date: Calendar.current.isDateInToday(since) ? .omitted : .abbreviated, time: .shortened)
    }

    var mergedSummary: String { "\(mergedSince) merged since \(sinceClock)" }
    var checkedSummary: String { "\(fullyCheckedSince) fully checked" }

    /// Lock Screen rectangular lines, with shape-distinct markers (`diamond` for needs, `off` for off-track, `dot` for calm).
    enum LockMarker: Hashable, Sendable { case diamond, off, dot, alert, check }

    var lockLines: (top: String, bottom: String, marker: LockMarker) {
        guard paired else { return ("Pair a host", "Open Greenlight", .alert) }
        guard let q = questionCount else { return ("Can't reach host", "Check Tailscale", .alert) }
        let way = rows.isEmpty ? (asOfText ?? "Nothing on the way") : "\(rows.count) on the way"
        if q > 0 {
            return ("\(q) \(q == 1 ? "answer" : "answers") needed", way, .diamond)
        }
        let off = rows.count { $0.kind == .off }
        if off > 0 {
            return ("\(off) off track", way, .off)
        }
        let urgent = rows.count { $0.kind == .needs || $0.kind == .move }
        if urgent > 0 {
            return ("\(urgent) \(urgent == 1 ? "needs" : "need") you", way, .diamond)
        }
        if !rows.isEmpty {
            return ("\(rows.count) on the way", asOfText ?? "Nothing needs you", .dot)
        }
        return ("Nothing needs you", asOfText ?? "Nothing on the way", .check)
    }
}

/// Rotated diamond shape for needs-you markers so shape alone separates them from plain dots without colour.
struct RunwayDiamond: Shape {
    func path(in rect: CGRect) -> Path {
        Path { p in
            p.move(to: CGPoint(x: rect.midX, y: rect.minY))
            p.addLine(to: CGPoint(x: rect.maxX, y: rect.midY))
            p.addLine(to: CGPoint(x: rect.midX, y: rect.maxY))
            p.addLine(to: CGPoint(x: rect.minX, y: rect.midY))
            p.closeSubpath()
        }
    }
}

/// Five-part neutral Runway track with a darker stretch for progress since you last looked, and a status-shaped dot (DESIGN.md §10.19a).
struct RunwayTrackBar: View {
    let pos: Double
    let was: Double
    let kind: RunwayPage.Kind
    let back: Bool

    var body: some View {
        GeometryReader { geo in
            let w = max(1, geo.size.width)
            let gap = DS.Space.s2
            let segW = max(1, (w - gap * 4) / 5)
            let clampedPos = min(max(pos, 0.04), 0.96)
            let clampedWas = min(max(was, 0), clampedPos)
            let dotX = clampedPos * w

            ZStack(alignment: .leading) {
                HStack(spacing: gap) {
                    ForEach(0..<5, id: \.self) { i in
                        segment(index: i, width: segW, pos: clampedPos, was: clampedWas)
                    }
                }
                marker
                    .position(x: dotX, y: geo.size.height / 2)
            }
        }
        .frame(height: 14)
    }

    private func segment(index i: Int, width: CGFloat, pos: Double, was: Double) -> some View {
        let lo = Double(i) * 0.2
        let priorFrac = min(max((was - lo) / 0.2, 0), 1)
        let nowFrac = min(max((pos - lo) / 0.2, 0), 1)
        let movedStart = priorFrac
        let movedWidth = max(0, nowFrac - priorFrac)

        return ZStack(alignment: .leading) {
            Capsule().fill(Color(DS.Palette.elementHover))
            if priorFrac > 0 {
                Capsule().fill(Color(DS.Palette.borderDefault))
                    .frame(width: width * priorFrac)
            }
            if movedWidth > 0.001 {
                Capsule().fill(Color(DS.Palette.fgMuted))
                    .frame(width: width * movedWidth)
                    .offset(x: width * movedStart)
            }
        }
        .frame(width: width, height: 4)
        .clipShape(Capsule())
    }

    @ViewBuilder private var marker: some View {
        switch kind {
        case .needs:
            RunwayDiamond()
                .fill(Color(DS.Palette.statusNeedsSolid))
                .frame(width: 11, height: 11)
                .overlay(RunwayDiamond().stroke(Color.canvas, lineWidth: 2))
        case .move:
            RunwayDiamond()
                .fill(Color(DS.Palette.statusYourMoveSolid))
                .frame(width: 11, height: 11)
                .overlay(RunwayDiamond().stroke(Color.canvas, lineWidth: 2))
        case .off:
            Circle()
                .fill(Color(DS.Palette.statusCrashedSolid))
                .frame(width: 10, height: 10)
                .overlay(Circle().stroke(Color.canvas, lineWidth: 2))
        default:
            if back {
                Circle()
                    .fill(Color.canvas)
                    .frame(width: 10, height: 10)
                    .overlay(Circle().stroke(Color.muted, lineWidth: 2.5))
            } else {
                Circle()
                    .fill(Color.muted)
                    .frame(width: 10, height: 10)
                    .overlay(Circle().stroke(Color.canvas, lineWidth: 2))
            }
        }
    }
}

/// The Runway widget at medium, large, and Lock Screen rectangular sizes.
struct RunwayFace: View {
    @Environment(\.dynamicTypeSize) private var textSize
    let glance: RunwayGlance
    let family: WidgetFamily

    var body: some View {
        switch family {
        case .accessoryRectangular: lockFace
        case .systemLarge: largeFace
        default: mediumFace
        }
    }

    private var lockFace: some View {
        let lines = glance.lockLines
        return VStack(alignment: .leading, spacing: DS.Space.s2) {
            HStack(spacing: DS.Space.s4) {
                lockGlyph(lines.marker)
                Text(lines.top)
                    .type(DS.TypeRole.titleSm)
                    .monospacedDigit()
                    .lineLimit(1)
            }
            Text(lines.bottom)
                .type(DS.TypeRole.bodyCopy)
                .foregroundStyle(.secondary)
                .monospacedDigit()
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        .accessibilityElement(children: .combine)
    }

    @ViewBuilder private func lockGlyph(_ marker: RunwayGlance.LockMarker) -> some View {
        switch marker {
        case .diamond:
            RunwayDiamond().fill(.primary).frame(width: 9, height: 9)
        case .off:
            Icon("crashed", 12)
        case .dot:
            Circle().fill(.primary).frame(width: 7, height: 7)
        case .alert:
            Icon("alert", 12)
        case .check:
            Icon("check", 12)
        }
    }

    private var mediumFace: some View {
        let shown = glance.pickedRows(limit: textSize.isAccessibilitySize ? 2 : 3)
        return VStack(alignment: .leading, spacing: DS.Space.s4) {
            header
            if shown.isEmpty {
                Spacer(minLength: DS.Space.s4)
            } else {
                Spacer(minLength: DS.Space.s4)
                VStack(alignment: .leading, spacing: DS.Space.s8) {
                    ForEach(shown) { row in
                        Link(destination: row.link) {
                            HStack(spacing: DS.Space.s8) {
                                Text(row.title)
                                    .type(DS.TypeRole.label, 500)
                                    .foregroundStyle(Color.ink)
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                                    .privacySensitive()
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                RunwayTrackBar(pos: row.pos, was: row.was, kind: row.kind, back: row.back)
                                    .frame(width: textSize.isAccessibilitySize ? 96 : 136)
                            }
                        }
                        .accessibilityElement(children: .combine)
                        .accessibilityLabel("\(row.title), \(row.stage), \(row.status)")
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private var largeFace: some View {
        let shown = glance.pickedRows(limit: textSize.isAccessibilitySize ? 3 : 5)
        let hasData = glance.paired && glance.questionCount != nil
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            header
            if !shown.isEmpty {
                if !textSize.isAccessibilitySize {
                    HStack(spacing: DS.Space.s2) {
                        ForEach(glance.stages, id: \.self) { stage in
                            Text(stage)
                                .type(DS.TypeRole.caption)
                                .foregroundStyle(Color.muted)
                                .lineLimit(1)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                    .accessibilityHidden(true)
                }
                VStack(alignment: .leading, spacing: DS.Space.s12) {
                    ForEach(shown) { row in
                        Link(destination: row.link) {
                            VStack(alignment: .leading, spacing: DS.Space.s4) {
                                HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                                    Text(row.title)
                                        .type(DS.TypeRole.label, 600)
                                        .foregroundStyle(Color.ink)
                                        .lineLimit(1)
                                        .truncationMode(.tail)
                                        .privacySensitive()
                                    Spacer(minLength: DS.Space.s4)
                                    if !textSize.isAccessibilitySize {
                                        Text(row.status)
                                            .type(DS.TypeRole.caption)
                                            .foregroundStyle(Color.muted)
                                            .monospacedDigit()
                                            .lineLimit(1)
                                            .truncationMode(.tail)
                                    }
                                }
                                RunwayTrackBar(pos: row.pos, was: row.was, kind: row.kind, back: row.back)
                            }
                        }
                        .accessibilityElement(children: .combine)
                        .accessibilityLabel("\(row.title), \(row.stage), \(row.status)")
                    }
                }
            }
            Spacer(minLength: DS.Space.s4)
            if hasData, glance.mergedSince > 0 || !shown.isEmpty {
                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    Rectangle().fill(Color.hairline).frame(height: 1)
                    if textSize.isAccessibilitySize {
                        Text(glance.mergedSummary)
                            .type(DS.TypeRole.caption)
                            .foregroundStyle(Color.muted)
                            .monospacedDigit()
                            .lineLimit(1)
                    } else {
                        HStack(spacing: DS.Space.s8) {
                            Text(glance.mergedSummary)
                                .type(DS.TypeRole.caption)
                                .foregroundStyle(Color.muted)
                                .monospacedDigit()
                                .lineLimit(1)
                            Spacer(minLength: DS.Space.s4)
                            if glance.mergedSince > 0 {
                                Text(glance.checkedSummary)
                                    .type(DS.TypeRole.caption)
                                    .foregroundStyle(Color.muted)
                                    .monospacedDigit()
                                    .lineLimit(1)
                            }
                        }
                    }
                }
                .accessibilityElement(children: .combine)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private var header: some View {
        let calm = glance.paired && glance.questionCount == 0 && !glance.rows.contains(where: { $0.kind.urgent })
        return VStack(alignment: .leading, spacing: DS.Space.s2) {
            HStack(spacing: DS.Space.s8) {
                if !glance.paired || glance.questionCount == nil {
                    Icon("alert", 14).foregroundStyle(Color.muted)
                } else if calm {
                    Icon("check", 14).foregroundStyle(Color.goInk)
                } else if glance.rows.contains(where: { $0.kind == .off }), (glance.questionCount ?? 0) == 0 {
                    Icon("crashed", 14).foregroundStyle(Color.crashed)
                } else {
                    Icon("needs-fill", 14).foregroundStyle(Color.needs)
                }
                Text(glance.heading)
                    .type(DS.TypeRole.titleSm)
                    .foregroundStyle(Color.ink)
                    .lineLimit(1)
            }
            if let sub = glance.subline {
                Text(sub)
                    .type(DS.TypeRole.caption)
                    .foregroundStyle(Color.muted)
                    .lineLimit(1)
            }
        }
        .accessibilityElement(children: .combine)
    }
}
