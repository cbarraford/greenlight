import SwiftUI

/// Runway (view only): what needs you on top, a 5-stage track per change Chief is driving, and recent merges with recorded proof.
struct Runway: View {
    @Environment(Store.self) private var store
    @Environment(\.scenePhase) private var phase
    @Environment(\.dynamicTypeSize) private var size
    @Binding var path: [Screen]
    let pair: () -> Void

    @AppStorage("runway-merged-hidden", store: GreenlightApp.runwayDefaults) private var mergedHidden = false
    @AppStorage("runway-seen", store: GreenlightApp.runwayDefaults) private var lastSeen: Double = 0
    @AppStorage("runway-since", store: GreenlightApp.runwayDefaults) private var lastSince: Double = 0
    @State private var lookedSince: Double = 0
    @State private var query = ""
    @State private var expandedMerged: Set<String> = []
    @State private var showAllMerged = false
    @State private var showAllMergedMatches = false

    private var trimmedQuery: String { query.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var searching: Bool { !trimmedQuery.isEmpty }
    private var liveVisit: Bool { phase == .active && store.floor == .runway && store.hasFreshRunway }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                if let err = store.vaultError, store.hosts.isEmpty {
                    VaultTrouble(error: err)
                } else if store.hosts.isEmpty {
                    unpaired
                } else {
                    content
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, DS.Space.s16)
            .padding(.bottom, DS.Space.s32)
        }
        .background(Color.canvas)
        .refreshable { await store.refresh() }
        .toolbarTitleDisplayMode(.inline)
        .onAppear { recordVisit() }
        .task(id: liveVisit) {
            guard liveVisit else { return }
            recordVisit()
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(60))
                if !Task.isCancelled, liveVisit { recordVisit() }
            }
        }
        .onChange(of: trimmedQuery) { _, _ in showAllMergedMatches = false }
    }

    private func recordVisit() {
        let now = Date.now.timeIntervalSince1970
        let visit = Self.looked(now: now, seen: lastSeen, since: lastSince, fresh: store.hasFreshRunway)
        lookedSince = visit.since
        if visit.save {
            lastSince = visit.since
            lastSeen = visit.seen
        }
    }

    @ViewBuilder private var content: some View {
        let now = Date.now
        let allAsked = store.filteredAsked
        let allTracks = store.filteredRunwayTracks
        let allMerged = store.filteredRunwayMerged
        let allGoals = store.filteredGoals
        let since = lookedSince > 0 ? lookedSince : now.timeIntervalSince1970 - 86400
        let resolver = searching ? store.makeProjectResolver() : nil
        let mergedHosts = searching ? store.runwayMergedHosts : [:]
        let asked = searching ? allAsked.filter { Self.matchesQuestion($0, headline: store.headline($0), query: trimmedQuery, projects: resolver?.searchTerms(for: $0.q.allProjects, on: $0.host.id) ?? []) } : allAsked
        let tracks = searching ? allTracks.filter { Self.matchesTrack($0, since: since, query: trimmedQuery, projects: resolver?.searchTerms(for: [$0.track.project], on: $0.host.id) ?? []) } : allTracks
        let merged = searching ? allMerged.filter { Self.matchesMerged($0, query: trimmedQuery, projects: resolver?.searchTerms(for: [$0.project], onAny: mergedHosts[$0.id] ?? []) ?? []) } : allMerged
        let hasAny = !allAsked.isEmpty || !allTracks.isEmpty || !allMerged.isEmpty
        let loading = allTracks.isEmpty && allMerged.isEmpty && store.awaitingRunway

        HStack(alignment: .top, spacing: DS.Space.s8) {
            heading(asked: allAsked, tracks: allTracks, merged: allMerged, goals: allGoals, since: since)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button { path.append(.hosts) } label: { Image(ds: "server", size: 20).foregroundStyle(Color.ink).frame(width: 44, height: 44).contentShape(.rect) }
                .buttonStyle(.plain).accessibilityLabel("Hosts").padding(.trailing, -DS.Space.s12).padding(.top, -DS.Space.s8)
        }
        .padding(.bottom, DS.Space.s4)

        ProjectFilterBar()

        if hasAny || searching {
            SearchField(query: $query)
        }
        if searching {
            let hits = asked.count + tracks.count + merged.count
            if hits > 0 {
                Text(hits == 1 ? "1 match" : "\(hits) matches").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                    .accessibilityIdentifier("runway-matches")
            }
        }

        if let done = store.done { Done(notice: done) }
        Troubles(from: \.runwaySince, pair: pair)
        ForEach(store.hosts.filter { ($0.runwayPage.failed || $0.loftPage.failed) && $0.trouble == nil }) { h in
            Text(h.runwayPage.failed ? "Runway on \(h.host.name) didn't load. Greenlight keeps trying." : "The goals on \(h.host.name) didn't load. Greenlight keeps trying.")
                .type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
        }
        if !searching {
            ForEach(store.held) { NotSent(held: $0) }
        }
        if store.unheard && allAsked.isEmpty && allTracks.isEmpty && allMerged.isEmpty {
            ForEach(0..<2, id: \.self) { _ in Skeleton() }
        }

        ForEach(asked) { a in QuestionCard(asked: a) { path.append(.answer(a.id)) } }

        if !searching && loading {
            RunwaySection("On the way") { Skeleton() }
        } else if searching && asked.isEmpty && tracks.isEmpty && merged.isEmpty {
            searchEmpty
        } else if !searching && allAsked.isEmpty && allTracks.isEmpty && allMerged.isEmpty && store.knowsRunway {
            if store.isProjectFiltered {
                FilteredEmpty(icon: "ci", title: "Nothing on Runway for \(store.projectFilterLabel)", detail: "Try another project or show all projects.")
            } else {
                empty
            }
        } else {
            if !tracks.isEmpty {
                tracksSection(tracks, since: since, now: now)
            }
            if !merged.isEmpty {
                mergedSection(merged, now: now)
            }
        }
    }

    private func heading(asked: [Store.Asked], tracks: [Store.RunwayItem], merged: [RunwayPage.Merged], goals: [Goal], since: Double) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) {
            Text(Self.title(store, asked: asked, tracks: tracks, goals: goals))
                .type(DS.TypeRole.titleLg).foregroundStyle(Color.ink)
                .accessibilityAddTraits(.isHeader).accessibilityIdentifier("title")
            if let at = store.runwayAsOf {
                Text(store.offline ? "Showing what \(store.hosts.count == 1 ? "it" : "they") knew \(ago(at))" : store.loading ? "This is from \(ago(at)). Checking now." : "Some of this is from \(ago(at))")
                    .type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted)
            } else if !searching, let sub = Self.subtitle(tracks: tracks, merged: merged, goals: goals, knowsRunway: store.knowsRunway, since: since) {
                Text(sub).type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted)
            }
        }
    }

    private func tracksSection(_ tracks: [Store.RunwayItem], since: Double, now: Date) -> some View {
        let stages = store.runwayStages
        let anyMoved = tracks.contains { $0.track.progress(since: since).moved }
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                Text("On the way").type(DS.TypeRole.bodyCopy, 500).foregroundStyle(Color.muted).accessibilityAddTraits(.isHeader)
                if anyMoved, !size.isAccessibilitySize {
                    Spacer(minLength: DS.Space.s8)
                    HStack(spacing: DS.Space.s4) {
                        Capsule().fill(Color.ink).frame(width: 14, height: 4).accessibilityHidden(true)
                        Text("moved since \(ago(Date(timeIntervalSince1970: since), now: now))").type(DS.TypeRole.label).foregroundStyle(Color.muted)
                    }
                    .accessibilityElement(children: .combine)
                }
            }
            if !size.isAccessibilitySize {
                HStack(spacing: DS.Space.s4) {
                    ForEach(stages, id: \.self) { stage in
                        Text(stage).type(DS.TypeRole.label).foregroundStyle(Color.muted)
                            .frame(maxWidth: .infinity, alignment: .center)
                    }
                }
                .accessibilityElement(children: .combine)
                .accessibilityLabel("Stages: \(stages.joined(separator: ", "))")
            }
            VStack(alignment: .leading, spacing: 0) {
                ForEach(tracks) { item in
                    TrackRow(item: item, since: since, now: now, showHost: store.hosts.count > 1, offline: store.offline)
                        .padding(.vertical, DS.Space.s12)
                    if item.id != tracks.last?.id { Rectangle().fill(Color.hairline).frame(height: 1) }
                }
            }
        }
        .padding(.top, DS.Space.s12)
    }

    private func mergedSection(_ merged: [RunwayPage.Merged], now: Date) -> some View {
        let tucked = mergedHidden && !searching
        let limit = searching ? 50 : 10
        let showingAll = searching ? showAllMergedMatches : showAllMerged
        let visible = tucked ? [] : (showingAll ? merged : Array(merged.prefix(limit)))
        let moreTitle = showingAll
            ? (searching ? "Show fewer matches" : "Show fewer")
            : (searching ? "Show all \(merged.count) matches" : "Show \(merged.count - limit) more")

        return VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: DS.Space.s8) {
                Text("Merged").type(DS.TypeRole.bodyCopy, 500).foregroundStyle(Color.muted).accessibilityAddTraits(.isHeader)
                Text("\(merged.count)").type(DS.TypeRole.label).monospacedDigit().foregroundStyle(Color.muted)
                    .accessibilityLabel("\(merged.count) merged")
                Spacer(minLength: DS.Space.s8)
                if !searching {
                    Button(tucked ? "Show" : "Hide") { mergedHidden.toggle() }
                        .buttonStyle(.ds(.quiet))
                        .padding(.trailing, -DS.Space.s12)
                        .accessibilityLabel(tucked ? "Show merged changes" : "Hide merged changes")
                }
            }
            if !tucked {
                ForEach(visible) { row in
                    MergedRow(merged: row, now: now, open: expandedMerged.contains(row.id)) {
                        if expandedMerged.contains(row.id) { expandedMerged.remove(row.id) } else { expandedMerged.insert(row.id) }
                    }
                    .padding(.vertical, DS.Space.s12)
                    if row.id != visible.last?.id { Rectangle().fill(Color.hairline).frame(height: 1) }
                }
                if merged.count > limit {
                    Button(moreTitle) {
                        if searching { showAllMergedMatches.toggle() } else { showAllMerged.toggle() }
                    }
                    .buttonStyle(.ds(.quiet)).padding(.leading, -DS.Space.s12)
                }
            }
        }
        .padding(.top, DS.Space.s12)
    }

    private var empty: some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            Icon("ci", 20).foregroundStyle(Color(DS.Palette.fgFaint))
            Text("Nothing on Runway yet").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text("Changes Chief is driving and what merged show up here.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
        }
        .padding(.top, DS.Space.s12)
        .accessibilityElement(children: .combine)
    }

    private var searchEmpty: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            Icon("search", 20).foregroundStyle(Color(DS.Palette.fgFaint))
            Text("Nothing on Runway matches").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text("Try another word, PR number, stage, or quality.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            Button("Clear search") { query = "" }.buttonStyle(.ds(.secondary)).padding(.top, DS.Space.s4)
                .accessibilityIdentifier("runway-clear-empty")
        }
        .padding(.top, DS.Space.s12)
    }

    private var unpaired: some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            Icon("ci", 20).foregroundStyle(Color(DS.Palette.fgFaint))
            Text("No host paired").type(DS.TypeRole.titleSm).foregroundStyle(Color.ink)
            Text("Pair a host to see what Chief is driving here.").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
            Button("Pair a host…", action: pair).buttonStyle(.ds(.secondary)).padding(.top, DS.Space.s8)
        }
        .padding(.top, DS.Space.s48)
    }

    // ---- pure logic (unit-tested)

    /// When you last looked, and whether to record this visit (rwyLooked in app/dashboard.html).
    /// When `fresh` is false (offline / cached only), returns the comparison window without advancing `seen`.
    nonisolated static func looked(now: Double, seen: Double, since: Double, fresh: Bool = true) -> (since: Double, seen: Double, save: Bool) {
        let gap = 900.0  // 15 minutes away starts a new visit
        guard fresh else {
            let from = since > 0 ? since : (seen > 0 ? seen : now - 86400)
            return (from, seen, false)
        }
        let from = seen <= 0 ? now - 86400 : (now - seen > gap ? seen : (since > 0 ? since : now - 86400))
        let save = now - seen > 60 || since <= 0
        return (from, save ? floor(now) : seen, save)
    }

    /// What Runway comes to (DESIGN.md §10.19a). Never says less than a track, parked change, question, or urgent goal (driven or undriven) under it, and never changes while searching.
    static func title(_ store: Store, asked: [Store.Asked]? = nil, tracks: [Store.RunwayItem]? = nil, goals: [Goal]? = nil) -> String {
        if store.offline { return store.hosts.count == 1 ? "Can't reach your host" : "Can't reach your hosts" }
        let openAsked = asked ?? store.filteredAsked
        if !openAsked.isEmpty { return Question.count(openAsked.count) }
        if store.unheard { return "Checking your hosts" }
        if !store.hosts.isEmpty, store.hosts.allSatisfy({ $0.trouble == .unpaired }) { return store.hosts.count == 1 ? "Pair your host again" : "Pair your hosts again" }
        let items = (tracks ?? store.filteredRunwayTracks).map(\.track)
        let allGoals = goals ?? store.filteredGoals
        let look = allGoals.count { $0.driven == 0 && $0.kind.urgent }
        if !items.isEmpty {
            let driven = allGoals.filter { $0.driven > 0 }
            let tMove = items.count { $0.kind == .move }, gMove = driven.count { $0.kind == .move }
            let tOff = items.count { $0.kind == .off }, gOff = driven.count { $0.kind == .off }
            let tNeeds = items.count { $0.kind == .needs || $0.kind == .parked }, gNeeds = driven.count { $0.kind == .needs }
            if gMove > tMove { return gMove == 1 ? "One goal ready for you" : "\(gMove) goals ready for you" }
            if tMove > 0 { return tMove == 1 ? "One change ready for you" : "\(tMove) changes ready for you" }
            if gOff > tOff { return gOff == 1 ? "One goal off track" : "\(gOff) goals off track" }
            if tOff > 0 { return tOff == 1 ? "One change off track" : "\(tOff) changes off track" }
            if gNeeds > tNeeds { return gNeeds == 1 ? "One goal needs you" : "\(gNeeds) goals need you" }
            if tNeeds > 0 { return tNeeds == 1 ? "One change needs you" : "\(tNeeds) changes need you" }
            if store.awaitingRunway || store.awaitingGoals { return "Checking your hosts" }
            if look > 0 { return "Chief needs nothing from you" }
            return store.knowsRunway && store.knowsGoals ? store.nothingNeedsYou : "No questions that it knows of"
        }
        // Chief isn't driving any track: judge all goals, matching renderRunway in app/dashboard.html.
        let gMove = allGoals.count { $0.kind == .move }, gOff = allGoals.count { $0.kind == .off }, gNeeds = allGoals.count { $0.kind == .needs }
        if gMove > 0 { return gMove == 1 ? "One goal ready for you" : "\(gMove) goals ready for you" }
        if gOff > 0 { return gOff == 1 ? "One goal off track" : "\(gOff) goals off track" }
        if gNeeds > 0 { return gNeeds == 1 ? "One goal needs you" : "\(gNeeds) goals need you" }
        if store.awaitingRunway || store.awaitingGoals { return "Checking your hosts" }
        return store.knowsRunway && store.knowsGoals ? store.nothingNeedsYou : "No questions that it knows of"
    }

    static func subtitle(tracks: [Store.RunwayItem], merged: [RunwayPage.Merged], goals: [Goal] = [], knowsRunway: Bool = true, since: Double) -> String? {
        var bits: [String] = []
        let total = tracks.count
        let free = tracks.count { $0.track.kind == .track }
        if free > 0 {
            let has = free < total
                ? "Chief has the other \(free == 1 ? "change" : "\(free) changes")"
                : "Chief has \(total == 1 ? "the one change" : total == 2 ? "both changes" : "all \(total) changes")"
            bits.append(has + ".")
        } else if total == 0, knowsRunway, !goals.isEmpty, !goals.contains(where: { $0.driven > 0 }) {
            bits.append("Chief isn't driving anything yet.")
        }
        let landed = merged.count { $0.at > since }
        let went = tracks.count { $0.track.progress(since: since).moved }
        if landed > 0 || went > 0 {
            let parts = [landed > 0 ? "\(landed) merged" : nil, went > 0 ? "\(went) moved forward" : nil].compactMap(\.self)
            bits.append(parts.joined(separator: " and ") + " since you last looked.")
        }
        let look = goals.count { $0.driven == 0 && $0.kind.urgent }
        if look > 0, total > 0 {
            bits.append("\(look) \(look == 1 ? "goal" : "goals") without Chief could use a look.")
        }
        return bits.isEmpty ? nil : bits.joined(separator: " ")
    }

    nonisolated static func matches(_ fields: [String], query: String) -> Bool {
        let tokens = query.lowercased().split(whereSeparator: \.isWhitespace)
        guard !tokens.isEmpty else { return true }
        let hay = fields.joined(separator: " ").lowercased()
        return tokens.allSatisfy { hay.contains($0) }
    }

    static func matchesQuestion(_ a: Store.Asked, headline: String, query: String, projects: [String] = []) -> Bool {
        let opts = a.q.options.flatMap { [$0.label, $0.does] }
        return matches([a.q.question, a.q.about ?? "", headline, a.host.name] + a.q.allProjects + projects + opts, query: query)
    }

    static func matchesTrack(_ item: Store.RunwayItem, since: Double, query: String, projects: [String] = []) -> Bool {
        let t = item.track, p = t.progress(since: since)
        let status = p.sentBack ? "Sent back to \(t.stage)" : t.say
        return matches([t.title, t.ref, t.stage, status, t.kind.searchWords, item.host.name, t.project ?? ""] + projects, query: query)
    }

    nonisolated static func matchesMerged(_ m: RunwayPage.Merged, query: String, projects: [String] = []) -> Bool {
        // Match Mac's mergedFinds: unchecked qualities are matched through `summary`, never by matching every "No proof recorded" row.
        let proofWords = (m.proof ?? []).filter { $0.state != .none }.map { "\($0.name) \($0.state.label)" }
        return matches([m.title, m.ref, "merged", m.summary, m.project ?? ""] + projects + proofWords, query: query)
    }

    /// "Today", "Yesterday", weekday within a week, else short month & day (plus year when different).
    nonisolated static func mergedDay(_ at: Double, now: Date = .now, in calendar: Calendar = .current, locale: Locale = .current) -> String {
        guard at.isFinite, at > 0, at < 4_102_444_800 else { return "" }
        let then = Date(timeIntervalSince1970: at)
        let days = calendar.dateComponents([.day], from: calendar.startOfDay(for: then), to: calendar.startOfDay(for: now)).day ?? 0
        if days < 1 { return "Today" }
        if days == 1 { return "Yesterday" }
        if days <= 6 {
            var cal = calendar
            cal.locale = locale
            let idx = cal.component(.weekday, from: then) - 1
            return cal.weekdaySymbols.indices.contains(idx) ? cal.weekdaySymbols[idx] : ""
        }
        let sameYear = calendar.component(.year, from: then) == calendar.component(.year, from: now)
        var style = Date.FormatStyle(calendar: calendar, timeZone: calendar.timeZone).locale(locale).month(.abbreviated).day()
        if !sameYear { style = style.year() }
        return style.format(then)
    }

    /// Compact elapsed duration ("12m", "2h", "3d"), matching app/dashboard.html's `dur`. Safe on extreme/non-finite timestamps.
    nonisolated static func elapsed(_ seconds: Double) -> String {
        guard seconds.isFinite, seconds > 0 else { return "" }
        if seconds < 60 { return "<1m" }
        if seconds < 3600 { return "\(Int(seconds / 60))m" }
        if seconds < 86400 { return "\(Int(seconds / 3600))h" }
        let days = seconds / 86400
        return days < 36500 ? "\(Int(days))d" : ""
    }
}

private struct RunwaySection<Content: View>: View {
    let name: String
    @ViewBuilder let content: Content
    init(_ name: String, @ViewBuilder _ content: () -> Content) { (self.name, self.content) = (name, content()) }
    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            Text(name).type(DS.TypeRole.bodyCopy, 500).foregroundStyle(Color.muted).accessibilityAddTraits(.isHeader)
            content
        }
        .padding(.top, DS.Space.s12)
    }
}

private struct SearchField: View {
    @Binding var query: String
    @FocusState private var typing: Bool

    var body: some View {
        HStack(spacing: DS.Space.s8) {
            Icon("search", 16).foregroundStyle(Color.muted)
            ZStack(alignment: .leading) {
                if query.isEmpty {
                    Text("Search Runway").type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted).accessibilityHidden(true)
                }
                TextField("", text: $query)
                    .type(DS.TypeRole.bodyCopy)
                    .foregroundStyle(Color.ink)
                    .focused($typing)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .submitLabel(.search)
                    .accessibilityLabel("Search Runway")
                    .accessibilityIdentifier("runway-search")
            }
            if !query.isEmpty {
                Button { query = "" } label: {
                    Icon("close", 14).foregroundStyle(Color.muted).frame(width: 44, height: 44).contentShape(.rect)
                }
                .buttonStyle(.plain)
                .padding(.trailing, -DS.Space.s12)
                .accessibilityLabel("Clear search")
            }
        }
        .padding(.horizontal, DS.Space.s12)
        .frame(minHeight: 44)
        .background(Color.surface, in: .rect(cornerRadius: DS.Radius.md))
        .overlay(RoundedRectangle(cornerRadius: DS.Radius.md).strokeBorder(Color.edge))
        .contentShape(.rect)
        .onTapGesture { typing = true }
    }
}

/// One change Chief is driving, over the five stages (rwyTrackEl in app/dashboard.html).
struct TrackRow: View {
    @Environment(\.dynamicTypeSize) private var size
    let item: Store.RunwayItem
    let since: Double
    let now: Date
    let showHost: Bool
    let offline: Bool

    nonisolated static func statusLine(track t: RunwayPage.Track, sentBack: Bool, now: Date) -> (status: String, had: String) {
        let nowSecs = now.timeIntervalSince1970
        let from: Double = t.kind == .track ? t.at : (t.kind == .needs && t.asked_at > 0 ? t.asked_at : 0)
        let held = from > 0 ? Runway.elapsed(nowSecs - from) : ""
        let had = t.since > 0 ? Runway.elapsed(nowSecs - t.since) : ""
        let baseSay = sentBack ? "Sent back to \(t.stage)" : t.say
        return (held.isEmpty ? baseSay : "\(baseSay), \(held)", had)
    }

    var body: some View {
        let t = item.track
        let prog = t.progress(since: since)
        let lines = Self.statusLine(track: t, sentBack: prog.sentBack, now: now)
        let head = size.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: DS.Space.s4))
            : AnyLayout(HStackLayout(alignment: .firstTextBaseline, spacing: DS.Space.s8))

        VStack(alignment: .leading, spacing: DS.Space.s8) {
            head {
                HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                    if !t.ref.isEmpty {
                        Text(t.ref).type(DS.TypeRole.label).monospacedDigit().foregroundStyle(Color.muted).fixedSize()
                    }
                    Text(t.title).type(DS.TypeRole.titleSm, 500).foregroundStyle(Color.ink)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                if !lines.had.isEmpty || showHost {
                    let meta = [showHost ? item.host.name : "", lines.had].filter { !$0.isEmpty }.joined(separator: " · ")
                    Text(meta).type(DS.TypeRole.label).monospacedDigit().foregroundStyle(Color.muted).fixedSize()
                }
            }

            TrackBar(was: prog.was, now: t.clampedPos, moved: prog.moved, kind: t.kind, sentBack: prog.sentBack, offline: offline)

            HStack(alignment: .firstTextBaseline, spacing: DS.Space.s4) {
                if let icon = t.kind.urgentIcon {
                    Icon(icon, 12).foregroundStyle(offline ? Color.muted : t.kind.urgentInk)
                }
                Text(size.isAccessibilitySize ? "\(t.stage) · \(lines.status)" : lines.status)
                    .type(DS.TypeRole.bodyCopy)
                    .foregroundStyle(t.kind.urgent && !offline ? Color.ink : Color.muted)
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(Self.accessibilityLabel(track: t, hostName: item.host.name, showHost: showHost, moved: prog.moved, status: lines.status, had: lines.had, since: since, now: now))
        .accessibilityIdentifier("runway-track")
    }

    nonisolated static func accessibilityLabel(track t: RunwayPage.Track, hostName: String, showHost: Bool, moved: Bool, status: String, had: String, since: Double, now: Date) -> String {
        var parts: [String] = []
        if !t.ref.isEmpty { parts.append(t.ref) }
        parts.append(t.title)
        parts.append("In \(t.stage)")
        if moved { parts.append("moved since \(ago(Date(timeIntervalSince1970: since), now: now))") }
        parts.append(status)
        if !had.isEmpty { parts.append("With Chief \(had)") }
        if showHost { parts.append("on \(hostName)") }
        return parts.joined(separator: ", ")
    }
}

/// The five-part Runway track line with dot (DESIGN.md §10.19a, `.rwyline` in app/dashboard.html).
private struct TrackBar: View {
    let was: Double
    let now: Double
    let moved: Bool
    let kind: RunwayPage.Kind
    let sentBack: Bool
    let offline: Bool

    var body: some View {
        Canvas { ctx, sz in
            let w = sz.width, midY = sz.height / 2
            guard w > 12 else { return }
            let barH: CGFloat = 4, gap: CGFloat = 2
            let dotSize: CGFloat = 12, pad = dotSize / 2
            let trackW = w - dotSize
            let segW = (trackW - gap * 4) / 5
            let xOf: (Double) -> CGFloat = { pad + CGFloat(min(max($0, 0), 1)) * trackW }
            let wasX = xOf(was), nowX = xOf(now)

            // Five segments separated by 2pt gaps so each stage reads as its own part.
            for i in 0..<5 {
                let s0 = pad + CGFloat(i) * (segW + gap), s1 = s0 + segW
                let baseRect = CGRect(x: s0, y: midY - barH / 2, width: segW, height: barH)
                ctx.fill(Path(roundedRect: baseRect, cornerRadius: barH / 2), with: .color(.hairline))

                let bEnd = min(s1, wasX)
                if bEnd > s0 {
                    let r = CGRect(x: s0, y: midY - barH / 2, width: bEnd - s0, height: barH)
                    ctx.fill(Path(roundedRect: r, cornerRadius: barH / 2), with: .color(Color(DS.Palette.fgFaint)))
                }
                if moved {
                    let cStart = max(s0, wasX), cEnd = min(s1, nowX)
                    if cEnd > cStart {
                        let r = CGRect(x: cStart, y: midY - barH / 2, width: cEnd - cStart, height: barH)
                        ctx.fill(Path(roundedRect: r, cornerRadius: barH / 2), with: .color(.ink))
                    }
                }
            }

            // Halo so the dot breaks cleanly over the line.
            let center = CGPoint(x: nowX, y: midY)
            let haloRect = CGRect(x: center.x - 9, y: center.y - 9, width: 18, height: 18)
            ctx.fill(Path(ellipseIn: haloRect), with: .color(.canvas))

            let liveDot: Color = switch kind {
            case .needs: Color(DS.Palette.statusNeedsSolid)
            case .move: Color(DS.Palette.statusYourMoveSolid)
            case .off: Color(DS.Palette.statusCrashedSolid)
            case .parked: Color(DS.Palette.fgFaint)
            case .track: .ink
            }
            let dotColor = offline ? Color.muted : liveDot

            if kind == .needs || kind == .move {
                // Diamond: a square turned 45°, matching `.rwyline .d.k-needs/.k-move`.
                let side: CGFloat = 10, corner = DS.Radius.xs / 2
                var t = CGAffineTransform.identity
                t = t.translatedBy(x: center.x, y: center.y)
                t = t.rotated(by: .pi / 4)
                let rect = CGRect(x: -side / 2, y: -side / 2, width: side, height: side)
                ctx.fill(Path(roundedRect: rect, cornerRadius: corner).applying(t), with: .color(dotColor))
            } else if sentBack {
                // Hollow ring: sent back, Chief has it in hand.
                let ringRect = CGRect(x: center.x - 4.5, y: center.y - 4.5, width: 9, height: 9)
                ctx.fill(Path(ellipseIn: ringRect), with: .color(.canvas))
                ctx.stroke(Path(ellipseIn: ringRect), with: .color(dotColor), lineWidth: 3)
            } else {
                let dotRect = CGRect(x: center.x - 6, y: center.y - 6, width: 12, height: 12)
                ctx.fill(Path(ellipseIn: dotRect), with: .color(dotColor))
            }
        }
        .frame(height: 20)
        .accessibilityHidden(true)
    }
}

/// One merged change with its proof marks, summary, and expandable quality breakdown (rwyMergedEl in app/dashboard.html).
private struct MergedRow: View {
    @Environment(\.dynamicTypeSize) private var size
    let merged: RunwayPage.Merged
    let now: Date
    let open: Bool
    let toggle: () -> Void

    var body: some View {
        let canExpand = !(merged.proof?.isEmpty ?? true)
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            if canExpand {
                Button(action: toggle) { header(chevron: true) }
                    .buttonStyle(.plain)
                    .accessibilityHint(open ? "Hides what was checked" : "Shows what was checked")
                    .accessibilityIdentifier("runway-merged")
            } else {
                header(chevron: false)
                    .accessibilityElement(children: .combine)
                    .accessibilityIdentifier("runway-merged")
            }
            if open, let proof = merged.proof, !proof.isEmpty {
                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    ForEach(proof, id: \.name) { item in
                        HStack(alignment: .center, spacing: DS.Space.s8) {
                            ProofMark(state: item.state)
                            Text(item.state == .full ? item.name : "\(item.name): \(item.state.label)")
                                .type(DS.TypeRole.bodyCopy)
                                .foregroundStyle(item.state == .none ? Color.muted : Color.ink)
                        }
                        .accessibilityElement(children: .combine)
                    }
                }
                .padding(.top, DS.Space.s4)
            }
        }
    }

    private func header(chevron: Bool) -> some View {
        let meta = size.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: DS.Space.s4))
            : AnyLayout(HStackLayout(alignment: .center, spacing: DS.Space.s8))
        let when = Runway.mergedDay(merged.at, now: now)
        return VStack(alignment: .leading, spacing: DS.Space.s4) {
            HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                if !merged.ref.isEmpty {
                    Text(merged.ref).type(DS.TypeRole.label).monospacedDigit().foregroundStyle(Color.muted).fixedSize()
                }
                Text(merged.title).type(DS.TypeRole.titleSm, 500).foregroundStyle(Color.ink)
                    .multilineTextAlignment(.leading)
                    .frame(maxWidth: .infinity, alignment: .leading)
                if chevron {
                    Icon(open ? "chevron-down" : "chevron-right", 12).foregroundStyle(Color.muted)
                }
            }
            meta {
                if !merged.marks.isEmpty {
                    HStack(spacing: 3) {
                        ForEach(Array(merged.marks.enumerated()), id: \.offset) { _, state in
                            ProofMark(state: state)
                        }
                    }
                    .accessibilityHidden(true)
                }
                Text(merged.summary).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted)
                    .frame(maxWidth: .infinity, alignment: .leading)
                if !when.isEmpty {
                    Text(when).type(DS.TypeRole.label).foregroundStyle(Color.muted).fixedSize()
                }
            }
        }
        .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
        .contentShape(.rect)
    }
}

/// One vertical quality mark: filled (checked), half-filled (partly checked), or hollow outline (not checked).
private struct ProofMark: View {
    let state: RunwayPage.Proof.State

    var body: some View {
        Canvas { ctx, sz in
            let rect = CGRect(origin: .zero, size: sz), corner = DS.Radius.xs / 2
            let shape = Path(roundedRect: rect.insetBy(dx: 0.5, dy: 0.5), cornerRadius: corner)
            switch state {
            case .full:
                ctx.fill(Path(roundedRect: rect, cornerRadius: corner), with: .color(.ink))
            case .part:
                let bottom = CGRect(x: 0, y: sz.height / 2, width: sz.width, height: sz.height / 2)
                ctx.fill(Path(roundedRect: bottom, cornerRadius: corner / 2), with: .color(.ink))
                ctx.stroke(shape, with: .color(.muted), lineWidth: 1)
            case .none:
                ctx.stroke(shape, with: .color(.muted), lineWidth: 1)
            }
        }
        .frame(width: 7, height: 13)
        .accessibilityHidden(true)
    }
}

private extension RunwayPage.Kind {
    var searchWords: String {
        switch self {
        case .needs: "needs you"
        case .off: "off track"
        case .move: "your move ready"
        case .track: "on track moving"
        case .parked: "parked needs you"
        }
    }

    var urgentIcon: String? {
        switch self {
        case .needs: "needs-fill"
        case .off: "crashed"
        case .move: "your-move"
        case .track, .parked: nil
        }
    }

    var urgentInk: Color {
        switch self {
        case .needs: .needs
        case .off: .crashed
        case .move: Color(DS.Palette.statusYourMoveFg)
        case .track, .parked: .muted
        }
    }
}

private extension RunwayPage.Proof.State {
    var label: String {
        switch self {
        case .full: "checked"
        case .part: "partly checked"
        case .none: "not checked"
        }
    }
}
