import SwiftUI
import WidgetKit

extension RunwayPage.Kind {
    /// Counts as yours on the widget: a parked change waits for you too, though it sorts after the ones that move.
    var pressing: Bool { urgent || self == .parked }
}

extension RunwayPage.Merged {
    var fullyChecked: Bool { of > 0 && checked == of && part == 0 }
}

/// What the Runway widget knows across all paired hosts: questions, tracks over five stages, and recent merges.
struct RunwayGlance: Codable, Hashable, Sendable {
    static let defaultStages = ["Build", "Review", "Check", "Try it out", "Merge"]
    static let defaultFile = URL.cachesDirectory.appending(path: "runway.json")

    /// One host's last known Runway snapshot and question count, tracked independently so a partial failure never hides staleness.
    struct Known: Codable, Hashable, Sendable {
        var page: RunwayPage?
        var runwayAt: Date?
        var questions: Int?
        var questionsAt: Date?

        var oldestAt: Date? { [runwayAt, questionsAt].compactMap { $0 }.min() }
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
        let at: Double
        let since: Double

        var moved: Bool { pos - was > 0.001 }
        var link: URL {
            AppLink.safeID(workspace) ? AppLink.space(device: device, id: workspace).url : AppLink.loft.url
        }
    }

    /// Single source of truth for the Runway widget's attention priority across Home Screen and Lock Screen.
    enum Attention: Hashable, Sendable {
        case unpaired
        case unreachable
        case questions(Int)
        case move(Int)
        case off(Int)
        case needs(Int)
        case stale
        case calm
    }

    var paired = true
    var questionCount: Int?          // nil: no host has answered questions yet
    var stages: [String] = defaultStages
    var rows: [Row] = []             // all deduplicated tracks, in Runway order (earliest stage first)
    var mergedSince: Int = 0
    var fullyCheckedSince: Int = 0
    var since: Date = Date.now.addingTimeInterval(-86_400)
    var asOf: Date?                  // oldest host timestamp when a host didn't answer
    var at: Date = .now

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
            if mv.at <= since {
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
    static func heldDuration(from ts: Double, now: Date) -> String {
        guard ts > 0 else { return "" }
        let delta = now.timeIntervalSince1970 - ts
        guard delta.isFinite, delta >= 60 else { return "" }
        if delta < 3600 { return "\(Int(delta / 60))m" }
        if delta < 86_400 { return "\(Int(delta / 3600))h" }
        let days = delta / 86_400
        return days < 36_500 ? "\(Int(days))d" : ""
    }

    /// Combines every host's Runway and question count, keeping cached data and timestamps independently for hosts that didn't answer.
    static func look(
        _ now: [(host: Host, runway: RunwayPage?, questions: [Question]?)],
        was: [String: Known],
        since: Date,
        at: Date = .now
    ) -> (glance: RunwayGlance, known: [String: Known]) {
        var known: [String: Known] = [:]
        var glance = RunwayGlance(paired: !now.isEmpty, since: since, at: at)
        var oldestStale: Date?
        var missing = false

        for (host, page, qs) in now {
            let old = was[host.device]
            let resolvedPage: RunwayPage?
            let resolvedRunwayAt: Date?
            if let page {
                resolvedPage = page
                resolvedRunwayAt = at
            } else if let oldPage = old?.page {
                resolvedPage = oldPage
                resolvedRunwayAt = old?.runwayAt
                if let ts = old?.runwayAt { oldestStale = min(oldestStale ?? ts, ts) } else { missing = true }
            } else {
                resolvedPage = nil
                resolvedRunwayAt = nil
                missing = true
            }

            let resolvedQuestions: Int?
            let resolvedQuestionsAt: Date?
            if let qs {
                resolvedQuestions = qs.count
                resolvedQuestionsAt = at
            } else if let oldQ = old?.questions {
                resolvedQuestions = oldQ
                resolvedQuestionsAt = old?.questionsAt
                if let ts = old?.questionsAt { oldestStale = min(oldestStale ?? ts, ts) } else { missing = true }
            } else {
                resolvedQuestions = nil
                resolvedQuestionsAt = nil
                missing = true
            }

            if resolvedPage != nil || resolvedQuestions != nil {
                known[host.device] = Known(
                    page: resolvedPage, runwayAt: resolvedRunwayAt,
                    questions: resolvedQuestions, questionsAt: resolvedQuestionsAt
                )
            }
        }

        if let oldestStale {
            glance.asOf = oldestStale
        } else if missing {
            glance.asOf = at
        }
        glance.add(known, since: since, now: at)
        return (glance, known)
    }

    /// Locked Keychain fallback: what was known, with its oldest timestamp.
    static func unread(was: [String: Known], since: Date, at: Date = .now) -> RunwayGlance {
        let oldest = was.values.compactMap(\.oldestAt).min() ?? (was.isEmpty ? nil : at)
        var glance = RunwayGlance(since: since, asOf: oldest, at: at)
        glance.add(was, since: since, now: at)
        return glance
    }

    /// Merges newly fetched per-host snapshots with any newer entries written concurrently by another widget family.
    static func mergeKnown(_ onDisk: [String: Known], _ fresh: [String: Known], activeDevices: Set<String>) -> [String: Known] {
        var out = fresh
        for (device, disk) in onDisk where activeDevices.contains(device) {
            guard var cur = out[device] else {
                out[device] = disk
                continue
            }
            if let diskAt = disk.runwayAt, disk.page != nil, cur.runwayAt.map({ diskAt > $0 }) ?? true {
                cur.page = disk.page
                cur.runwayAt = diskAt
            }
            if let diskAt = disk.questionsAt, disk.questions != nil, cur.questionsAt.map({ diskAt > $0 }) ?? true {
                cur.questions = disk.questions
                cur.questionsAt = diskAt
            }
            out[device] = cur
        }
        return out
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
        let latestOnDisk = (try? Data(contentsOf: file)).flatMap { try? JSONDecoder().decode([String: Known].self, from: $0) } ?? [:]
        let merged = mergeKnown(latestOnDisk, known, activeDevices: Set(hosts.map(\.device)))
        try? JSONEncoder().encode(merged).write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        return glance
    }

    private mutating func add(_ known: [String: Known], since: Date, now: Date) {
        guard !known.isEmpty else { return }
        let sorted = known.sorted { $0.key < $1.key }
        let counts = sorted.compactMap(\.value.questions)
        questionCount = counts.isEmpty ? nil : counts.reduce(0, +)
        if let firstStages = sorted.compactMap(\.value.page).first(where: { $0.stages.count == 5 })?.stages {
            stages = firstStages
        }

        // Deduplicate merged items across hosts by id, keeping richest proof and latest merge timestamp independently.
        var bestMerged: [String: RunwayPage.Merged] = [:]
        for (_, entry) in sorted {
            guard let page = entry.page else { continue }
            for m in page.merged {
                if let cur = bestMerged[m.id] {
                    let bestAt = max(cur.at, m.at)
                    let pick = (m.checked, m.part, m.at) > (cur.checked, cur.part, cur.at) ? m : cur
                    let other = pick == m ? cur : m
                    bestMerged[m.id] = RunwayPage.Merged(
                        id: pick.id,
                        pr: pick.pr ?? other.pr,
                        ref: pick.ref.isEmpty ? other.ref : pick.ref,
                        title: pick.title.isEmpty ? other.title : pick.title,
                        at: bestAt,
                        checked: pick.checked,
                        part: pick.part,
                        of: pick.of,
                        summary: pick.summary
                    )
                } else {
                    bestMerged[m.id] = m
                }
            }
        }

        // Deduplicate tracks by id (project + ref) across hosts: most urgent kind wins, then highest pos, then newest at.
        // Drop tracks whose PR is already merged on another host (unless the track is strictly newer than a dated merge).
        var bestTrack: [String: (device: String, track: RunwayPage.Track)] = [:]
        for (device, entry) in sorted {
            guard let page = entry.page else { continue }
            for t in page.tracks {
                if let merged = bestMerged[t.id], t.pr != nil || merged.at == 0 || t.at <= merged.at { continue }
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

        let recent = bestMerged.values.filter { $0.at > sinceSecs }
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

    /// Picks up to `limit` rows: urgent changes (`needs`, `off`, `move`, `parked`) first, then those closest to merging;
    /// returns the chosen rows in Runway's order (earliest stage first).
    func pickedRows(limit: Int) -> [Row] {
        guard rows.count > limit else { return rows.sorted(by: Self.runwayOrder) }
        let selected = rows.sorted { a, b in
            let ua = a.kind.pressing ? a.kind.rank : 10
            let ub = b.kind.pressing ? b.kind.rank : 10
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

    var attention: Attention {
        guard paired else { return .unpaired }
        guard let questionCount else { return .unreachable }
        if questionCount > 0 { return .questions(questionCount) }
        let move = rows.count { $0.kind == .move }
        if move > 0 { return .move(move) }
        let off = rows.count { $0.kind == .off }
        if off > 0 { return .off(off) }
        let needs = rows.count { $0.kind == .needs || $0.kind == .parked }
        if needs > 0 { return .needs(needs) }
        if asOf != nil { return .stale }
        return .calm
    }

    var heading: String {
        switch attention {
        case .unpaired: "Pair a host"
        case .unreachable, .stale: "Can't reach your host"
        case .questions(let n): Question.count(n)
        case .move(let n): Self.countWords(n, "change ready for you", "changes ready for you")
        case .off(let n): Self.countWords(n, "change off track", "changes off track")
        case .needs(let n): Self.countWords(n, "change needs you", "changes need you")
        case .calm: "Nothing needs you"
        }
    }

    var asOfText: String? {
        asOf.map { "As of \(Self.shortClock($0, relativeTo: at))" }
    }

    var subline: String? {
        if !paired { return "Open Greenlight to start" }
        if questionCount == nil, rows.isEmpty { return "Check that Tailscale is on" }
        if let asOfText { return asOfText }
        if rows.isEmpty { return "Chief isn't driving anything yet." }
        let free = rows.count { !$0.kind.pressing }
        if free == 0 { return nil }
        if free < rows.count { return "Chief has the other \(free == 1 ? "change" : "\(free) changes")." }
        return "Chief has \(rows.count == 1 ? "the one change" : rows.count == 2 ? "both changes" : "all \(rows.count) changes")."
    }

    /// Formats a timestamp as time-only when within the past 24 hours (including overnight, e.g. "11:30 PM"),
    /// or short month/day + time without year when older.
    static func shortClock(_ date: Date, relativeTo now: Date) -> String {
        let age = now.timeIntervalSince(date)
        if age >= 0, age < 86_400 {
            return date.formatted(date: .omitted, time: .shortened)
        }
        return date.formatted(.dateTime.month(.abbreviated).day().hour().minute())
    }

    func sinceClock(now: Date? = nil) -> String {
        Self.shortClock(since, relativeTo: now ?? at)
    }

    var sinceClock: String { sinceClock(now: at) }

    var mergedSummary: String { "\(mergedSince) merged since \(sinceClock)" }
    var checkedSummary: String { "\(fullyCheckedSince) fully checked" }

    /// Lock Screen rectangular lines, with shape-distinct markers (`diamond` for needs/move, `off` for off-track, `dot` for calm).
    enum LockMarker: Hashable, Sendable { case diamond, off, dot, alert, check }

    var lockLines: (top: String, bottom: String, marker: LockMarker) {
        let way = asOfText ?? (rows.isEmpty ? "Nothing on the way" : "\(rows.count) on the way")
        switch attention {
        case .unpaired:
            return ("Pair a host", "Open Greenlight", .alert)
        case .unreachable:
            return ("Can't reach host", rows.isEmpty ? "Check Tailscale" : way, .alert)
        case .stale:
            return ("Can't reach host", way, .alert)
        case .questions(let q):
            return ("\(q) \(q == 1 ? "answer" : "answers") needed", way, .diamond)
        case .move(let n):
            return ("\(n) ready for you", way, .diamond)
        case .off(let n):
            return ("\(n) off track", way, .off)
        case .needs(let n):
            return ("\(n) \(n == 1 ? "needs" : "need") you", way, .diamond)
        case .calm:
            if !rows.isEmpty {
                return ("\(rows.count) on the way", "Nothing needs you", .dot)
            }
            return ("Nothing needs you", "Nothing on the way", .check)
        }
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
            let segPos = min(max(pos, 0), 1)
            let segWas = min(max(was, 0), segPos)
            let dotX = min(max(pos, 0.04), 0.96) * w

            ZStack(alignment: .leading) {
                HStack(spacing: gap) {
                    ForEach(0..<5, id: \.self) { i in
                        segment(index: i, width: segW, pos: segPos, was: segWas)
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
        case .needs, .parked:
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
    @Environment(\.redactionReasons) private var redaction
    let glance: RunwayGlance
    let family: WidgetFamily

    /// VoiceOver label for a change row, omitting the title when privacy redaction is active on a locked screen.
    static func rowLabel(_ row: RunwayGlance.Row, redacted: Bool) -> String {
        let name = redacted ? "Change" : row.title
        return "\(name), \(row.stage), \(row.status)"
    }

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
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            header
            if glance.rows.isEmpty {
                Spacer(minLength: DS.Space.s4)
            } else {
                Spacer(minLength: DS.Space.s4)
                if textSize.isAccessibilitySize {
                    ViewThatFits(in: .vertical) {
                        mediumRows(glance.pickedRows(limit: 2))
                        mediumRows(glance.pickedRows(limit: 1))
                    }
                } else {
                    ViewThatFits(in: .vertical) {
                        mediumRows(glance.pickedRows(limit: 3))
                        mediumRows(glance.pickedRows(limit: 2))
                        mediumRows(glance.pickedRows(limit: 1))
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private func mediumRows(_ shown: [RunwayGlance.Row]) -> some View {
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
                .accessibilityLabel(Self.rowLabel(row, redacted: redaction.contains(.privacy)))
            }
        }
    }

    private var largeFace: some View {
        let hasData = glance.paired && (glance.questionCount != nil || !glance.rows.isEmpty)
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            header
            if !glance.rows.isEmpty {
                if textSize.isAccessibilitySize {
                    ViewThatFits(in: .vertical) {
                        largeRows(glance.pickedRows(limit: 3), showStages: false)
                        largeRows(glance.pickedRows(limit: 2), showStages: false)
                        largeRows(glance.pickedRows(limit: 1), showStages: false)
                    }
                } else {
                    ViewThatFits(in: .vertical) {
                        largeRows(glance.pickedRows(limit: 5), showStages: true)
                        largeRows(glance.pickedRows(limit: 4), showStages: true)
                        largeRows(glance.pickedRows(limit: 3), showStages: true)
                        largeRows(glance.pickedRows(limit: 2), showStages: false)
                        largeRows(glance.pickedRows(limit: 1), showStages: false)
                    }
                }
            }
            Spacer(minLength: DS.Space.s4)
            if hasData, glance.mergedSince > 0 || !glance.rows.isEmpty {
                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    Rectangle().fill(Color.hairline).frame(height: 1)
                    if textSize.isAccessibilitySize {
                        VStack(alignment: .leading, spacing: DS.Space.s2) {
                            Text(glance.mergedSummary)
                                .type(DS.TypeRole.caption)
                                .foregroundStyle(Color.muted)
                                .monospacedDigit()
                                .lineLimit(1)
                            if glance.mergedSince > 0 {
                                Text(glance.checkedSummary)
                                    .type(DS.TypeRole.caption)
                                    .foregroundStyle(Color.muted)
                                    .monospacedDigit()
                                    .lineLimit(1)
                            }
                        }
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

    private func largeRows(_ shown: [RunwayGlance.Row], showStages: Bool) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            if showStages {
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
            ForEach(shown) { row in
                Link(destination: row.link) {
                    VStack(alignment: .leading, spacing: DS.Space.s4) {
                        if textSize.isAccessibilitySize {
                            VStack(alignment: .leading, spacing: DS.Space.s2) {
                                Text(row.title)
                                    .type(DS.TypeRole.label, 600)
                                    .foregroundStyle(Color.ink)
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                                    .privacySensitive()
                                Text(row.status)
                                    .type(DS.TypeRole.caption)
                                    .foregroundStyle(Color.muted)
                                    .monospacedDigit()
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                            }
                        } else {
                            HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                                Text(row.title)
                                    .type(DS.TypeRole.label, 600)
                                    .foregroundStyle(Color.ink)
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                                    .privacySensitive()
                                Spacer(minLength: DS.Space.s4)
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
                .accessibilityLabel(Self.rowLabel(row, redacted: redaction.contains(.privacy)))
            }
        }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) {
            HStack(spacing: DS.Space.s8) {
                headerGlyph
                Text(glance.heading)
                    .type(DS.TypeRole.titleSm)
                    .foregroundStyle(Color.ink)
                    .monospacedDigit()
                    .lineLimit(1)
            }
            if let sub = glance.subline {
                Text(sub)
                    .type(DS.TypeRole.caption)
                    .foregroundStyle(Color.muted)
                    .monospacedDigit()
                    .lineLimit(1)
            }
        }
        .accessibilityElement(children: .combine)
    }

    @ViewBuilder private var headerGlyph: some View {
        switch glance.attention {
        case .unpaired, .unreachable, .stale:
            Icon("alert", 14).foregroundStyle(Color.muted)
        case .calm:
            Icon("check", 14).foregroundStyle(Color.goInk)
        case .off:
            Icon("crashed", 14).foregroundStyle(Color.crashed)
        case .move:
            Icon("needs-fill", 14).foregroundStyle(Color(DS.Palette.statusYourMoveFg))
        case .questions, .needs:
            Icon("needs-fill", 14).foregroundStyle(Color.needs)
        }
    }
}
