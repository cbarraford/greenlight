import AppKit
import SwiftUI

// MARK: The menu bar's glance (brand/DESIGN.md §10.13)
// A calm popover under the menu bar icon: the fleet's counts, the question at the top of the inbox, each plan's 5h and weekly
// usage, and one-tap triggers. A glance and a tap, never a second dashboard: anything more opens Greenlight Center.

/// The status strip's counts, from the snapshot's pucks: what needs you (needs or your move, plus any workspace a waiting ping
/// names), what's working, what's ready to merge and what's blocked (crashed). Parked workspaces don't count.
struct GlanceCounts: Equatable { var needs = 0, working = 0, merge = 0, blocked = 0 }

/// A waiting ping's workspace as glanceCounts matches it: the bare name on greenlight's own host (a puck with no _runHost is its,
/// as the dashboard's askedHere reads it), "<host>/<name>" on another, so a same-named twin there isn't lifted.
func askedKey(_ name: String, _ h: String?, defaultHost: String = host) -> String {
    guard let h, !sameHost(h, defaultHost) else { return name }
    return "\(hostNorm(h))/\(name)"
}

func glanceCounts(_ pucks: [[String: Any]], asked: Set<String> = []) -> GlanceCounts {
    var n = GlanceCounts()
    for p in pucks where p["hidden"] as? Bool != true {
        let state = asked.contains(askedKey(p["name"] as? String ?? "", p["_runHost"] as? String)) ? "needs" : p["state"] as? String ?? ""  // as the dashboard lifts them
        switch state {
        case "needs", "raised": n.needs += 1
        case "working": n.working += 1
        case "crashed": n.blocked += 1
        default: break
        }
        if p["step"] as? String == "merge", state != "done", state != "crashed" { n.merge += 1 }
    }
    return n
}

/// One plan window's reading: % used, or nil when it has reset since it was read (shown as "—").
struct GlanceBar: Equatable { let pct: Double? }
/// One agent's plan meter: its 5h and weekly windows, whichever it reports.
struct GlanceMeter: Equatable, Identifiable {
    let id: String, name: String
    var short: GlanceBar?, week: GlanceBar?
    var failed = false
}

/// The 5h and weekly windows of each agent in dash.py's `usage` (the footer meters' data). Agents with neither are left out.
func glanceMeters(_ usage: [[String: Any]]?, now: TimeInterval = Date().timeIntervalSince1970) -> [GlanceMeter] {
    (usage ?? []).compactMap { u in
        let state = u["state"] as? String ?? "ok"
        guard let id = u["id"] as? String, state == "ok" || state == "failed" else { return nil }
        let subs = u["subscriptions"] as? [[String: Any]] ?? [u]
        let wins = subs.map { $0["windows"] as? [[String: Any]] ?? [] }
        guard wins.contains(where: { !$0.isEmpty }) else { return nil }
        let tightest: (String) -> GlanceBar? = { span in
            wins.compactMap { glanceBar($0, span, now) }.max { ($0.pct ?? -1) < ($1.pct ?? -1) }
        }
        let short = tightest("5h"), week = tightest("week")
        guard short != nil || week != nil else { return nil }
        return GlanceMeter(id: id, name: (u["name"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? id, short: short, week: week, failed: state == "failed")
    }
}

/// The window labelled `span` ("5h", "week"): an exact label first ("5h", "Week"), else one that has it as a word ("Gemini 5h").
func glanceBar(_ wins: [[String: Any]], _ span: String, _ now: TimeInterval) -> GlanceBar? {
    let words: ([String: Any]) -> [String] = { ($0["label"] as? String ?? "").lowercased().split { !$0.isLetter && !$0.isNumber }.map(String.init) }
    guard let w = wins.first(where: { words($0) == [span] }) ?? wins.first(where: { words($0).contains { $0.hasPrefix(span) } }),
          let pct = (w["pct"] as? NSNumber)?.doubleValue else { return nil }
    if let r = (w["resets"] as? NSNumber)?.doubleValue, r > 0, r <= now { return GlanceBar(pct: nil) }
    return GlanceBar(pct: max(0, min(100, pct)))
}

/// What a click on the menu bar icon does. Settings › General › Menu bar click: "glance" (the default) opens the glance on a
/// left click and the compact menu on a right click; "window" shows or hides the window on a left click and opens the glance on
/// a right click. ⌃-click is a right click.
enum MenuClickTarget: Equatable { case glance, window, menu }
func menuClickTarget(right: Bool, pref: String) -> MenuClickTarget {
    pref == "window" ? (right ? .glance : .window) : (right ? .menu : .glance)
}

/// True when the transient popover just closed because of a mouse-down on the status item itself, so the matching mouse-up
/// shouldn't immediately reopen it.
func shouldSuppressGlanceReopen(closedOnIconAt: Date, now: Date = Date()) -> Bool {
    let dt = now.timeIntervalSince(closedOnIconAt)
    return dt >= 0 && dt < 0.5
}

/// The agent's mark for a plan meter.
func glanceMark(_ id: String) -> String { HarnessesGen.mark(id) }

/// A waiting agent prompt from the snapshot, shown when the inbox has no ping waiting.
struct GlancePrompt: Equatable {
    let name: String
    let mr: String?
    let text: String
    let idleHours: Double?
}

/// Picks the highest-priority waiting agent prompt (non-hidden, state == "needs", agent.state == "waiting", longest idle first)
/// and returns how many other waiting agent prompts sit behind it.
func glancePrompt(_ pucks: [[String: Any]]) -> (top: GlancePrompt?, more: Int) {
    var items: [(GlancePrompt, Double)] = []
    for p in pucks where p["hidden"] as? Bool != true {
        guard p["state"] as? String == "needs",
              let name = p["name"] as? String, !name.isEmpty,
              let ag = p["agent"] as? [String: Any], ag["state"] as? String == "waiting" else { continue }
        let last = (ag["last"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let why = (p["why"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let text = last.isEmpty ? why : last
        guard !text.isEmpty else { continue }
        let mrObj = p["mr"] as? [String: Any]
        let ref = (mrObj?["ref"] as? String).flatMap { $0.isEmpty ? nil : $0 }
            ?? (mrObj?["iid"] as? NSNumber).map { "!\($0.intValue)" }
        let idle = (ag["idle_h"] as? NSNumber)?.doubleValue
        items.append((GlancePrompt(name: name, mr: ref, text: text, idleHours: idle), idle ?? -1))
    }
    guard !items.isEmpty else { return (nil, 0) }
    items.sort { $0.1 > $1.1 }
    return (items[0].0, items.count - 1)
}

/// Label and target for the waiting question's trailing button: with no answers to pick, the inbox focused on this question,
/// where its Reply box lives; otherwise Open goes straight to the workspace page (or the inbox focused on it if none).
func glanceQuestionOpen(_ q: Question) -> (title: String, action: GlanceAction) {
    let type = q.options.isEmpty
    return (type ? "Answer…" : "Open", type ? .inbox(q.id) : (q.about.map { .open($0) } ?? .inbox(q.id)))
}

/// Status line shown instead of "All clear" when the Desk is `.clear` yet Needs, Blocked, or a waiting prompt exists.
struct GlanceAttentionLine: Equatable { let glyph: String; let line: String; let detail: String; let crashed: Bool }
func glanceAttentionLine(counts: GlanceCounts) -> GlanceAttentionLine? {
    if counts.blocked > 0 && counts.needs > 0 {
        let verb = counts.needs == 1 ? "needs" : "need"
        return GlanceAttentionLine(glyph: "crashed-fill", line: "\(counts.needs) \(verb) you · \(counts.blocked) blocked",
                                   detail: "Some workspaces need your attention or stopped with an error.", crashed: true)
    }
    if counts.blocked > 0 {
        let noun = counts.blocked == 1 ? "workspace is" : "workspaces are"
        return GlanceAttentionLine(glyph: "crashed-fill", line: "\(counts.blocked) \(noun) blocked",
                                   detail: "A workspace stopped with an error.", crashed: true)
    }
    if counts.needs > 0 {
        let noun = counts.needs == 1 ? "workspace needs" : "workspaces need"
        return GlanceAttentionLine(glyph: "needs-fill", line: "\(counts.needs) \(noun) you",
                                   detail: "A workspace needs your attention.", crashed: false)
    }
    return nil
}

/// Single source of truth for the Glance header when no question is pinned and no machine is lost.
enum GlanceHeaderState: Equatable { case desk, attention(GlanceAttentionLine), quiet }
func glanceHeaderState(desk: DeskStatus, prompt: GlancePrompt?, counts: GlanceCounts) -> GlanceHeaderState {
    if desk.state != .clear { return .desk }
    if let note = glanceAttentionLine(counts: counts) { return .attention(note) }
    if prompt != nil {
        return .attention(GlanceAttentionLine(glyph: "needs-fill", line: "1 workspace needs you",
                                              detail: "An agent is waiting on your answer.", crashed: false))
    }
    return .quiet
}

/// Headline and subtitle for the quiet/connecting view: never says "Nothing needs you" while a machine hasn't answered,
/// and never promises an alert under Quiet or away hours.
func glanceQuietCopy(quiet: Bool, awayUntil: String?, connecting: [String]) -> (title: String, subtitle: String) {
    if !connecting.isEmpty {
        let names = glanceNames(connecting)
        let tail = quiet
            ? "Waiting for \(names) to answer. Quiet is on, so notifications stay in the inbox."
            : "Waiting for \(names) to answer before I can promise quiet."
        return ("Still connecting", tail)
    }
    if quiet { return ("Nothing needs you", "Quiet is on, so I’ll hold notifications in the inbox.") }
    if let away = awayUntil { return ("Nothing needs you", "Away hours until \(away). Only always-interrupt alerts can break in.") }
    return ("Nothing needs you", "You’ll hear from me if that changes.")
}

/// Large option lists or long/wrapped multi-line questions scroll inside a bounded container so answers and controls never clip offscreen.
func glanceQuestionScrolls(_ q: Question) -> Bool {
    if q.options.count > 4 || q.label.1.count > 400 { return true }
    let visualLines = q.label.1.split(omittingEmptySubsequences: false, whereSeparator: \.isNewline)
        .reduce(0) { $0 + max(1, ($1.count + 41) / 42) }
    return visualLines > 12
}

/// Machines in a sentence: "one", "one and two", "one, two and three".
func glanceNames(_ names: [String]) -> String {
    names.count < 2 ? names.first ?? "" : names.dropLast().joined(separator: ", ") + " and " + names.last!
}

/// What losing these machines means for you.
func glanceLostSays(_ lost: [LostHost]) -> String {
    let n = lost.reduce(0) { $0 + $1.working }, it = lost.count == 1 ? "it" : "them"
    let tail = switch n {
    case 0: "I can’t tell whether anything there needs you."
    case 1: "An agent was working there, and it may need you."
    default: "\(n) agents were working there, and one of them may need you."
    }
    return "\(glanceNames(lost.map(\.name))) stopped answering, so I won’t hear from \(it). \(tail)"
}

/// How long a machine has been gone: "under a minute", "6m", "2h".
func glanceGone(_ since: Date, now: Date = Date()) -> String {
    let s = Int(now.timeIntervalSince(since))
    return s < 60 ? "under a minute" : s < 3600 ? "\(s / 60)m" : s < 86400 ? "\(s / 3600)h" : "\(s / 86400)d"
}

/// The quietest machine's last frame timestamp across `hosts`, or nil when any machine has never reported a frame.
func glanceHeard(hosts: [String], primaryHost: String = host, serverFrameAt: Date, localFrameAt: Date) -> Date? {
    let frames = hosts.map { sameHost($0, primaryHost) ? serverFrameAt : localFrameAt }
    return frames.min().flatMap { $0 == .distantPast ? nil : $0 }
}

/// The glance's live data, refreshed from each snapshot (App.publishDashSnap) and whenever a question changes (App.tick).
final class Glance: ObservableObject {
    @Published var counts = GlanceCounts()
    @Published var meters: [GlanceMeter] = []
    @Published var prompt: GlancePrompt?
    @Published var promptMore = 0
    @Published var desk = DeskStatus.empty
    @Published var lost: [LostHost] = []
    @Published var connecting: [HostRef] = []
    @Published var heard: Date?  // when the quietest machine last sent anything
    @Published var asked: [AskedTell] = []  // what you asked to be told about
    @Published var showAllAsked = false  // expanded past the default 4-row cap in Glance
    @Published var uncancelled = [String: String]()  // a Cancel that failed: its ask, and why
    @Published var picked: UUID?  // the question whose notification opened the glance: it comes first
    private var pucks: [[String: Any]] = []
    private var lastAsked = Set<String>()
    func update(pucks p: [[String: Any]]? = nil, usage: [[String: Any]]?? = nil, asked: Set<String>, desk d: DeskStatus? = nil) {
        if let p {
            pucks = p
            let found = glancePrompt(p)
            if found.top != prompt { prompt = found.top }
            if found.more != promptMore { promptMore = found.more }
        }
        if p != nil || lastAsked != asked {
            lastAsked = asked
            let n = glanceCounts(pucks, asked: asked)
            if n != counts { counts = n }
        }
        if let usage { let m = glanceMeters(usage); if m != meters { meters = m } }
        if let d, d != desk { desk = d }
    }
}

/// A tap in the glance. The App closes the popover first, then acts (except toggles, inline answers and Try again).
enum GlanceAction: Equatable {
    case filter(String), round, center, basement, voice, quiet, inbox(UUID?), open(String), answer(UUID, String), retry, untell(AskedTell), quit
    /// Actions that leave the Glance popover open instead of dismissing it.
    var keepsGlanceOpen: Bool {
        switch self { case .quiet, .answer, .retry, .untell: return true; default: return false }
    }
}

struct GlanceView: View {
    @ObservedObject var c: Core
    @ObservedObject var v: Voice
    @ObservedObject var g: Glance
    let act: (GlanceAction) -> Void

    var body: some View {
        let _ = c.look  // re-render when appearance, accent or text size flips while open
        let visibleWaiting = c.appScopedWaiting
        let topQuestion = g.picked.flatMap { id in c.waiting.first { $0.id == id } } ?? visibleWaiting.first(where: \.isBannerWaiting) ?? visibleWaiting.first
        VStack(alignment: .leading, spacing: DS.Space.s16) {  // sections parted by space, not lines (§4)
            if let q = topQuestion { question(q, more: visibleWaiting.filter { $0.id != q.id }.count) }
            if !g.lost.isEmpty { cantSee }
            else if topQuestion == nil {
                switch glanceHeaderState(desk: g.desk, prompt: g.prompt, counts: g.counts) {
                case .desk: deskLine
                case .attention(let note): attentionLine(note)
                case .quiet: allQuiet
                }
            }
            strip
            if topQuestion == nil {
                if let p = g.prompt { agentPrompt(p, more: g.promptMore) }
                else if g.desk.state == .roundPending { roundAction }
            }
            if !g.asked.isEmpty { askedAbout }
            if !g.meters.isEmpty { meters.id(c.look) }  // rows and bars keep their ink across a light/dark flip unless rebuilt (their data didn't change)
            triggers
        }
        .padding(DS.Space.s12).frame(width: 352, alignment: .leading)
        .background(Color(DS.Palette.bgRaised, dark: isDark))
        .preferredColorScheme(isDark ? .dark : .light)
        .accessibilityElement(children: .contain).accessibilityLabel("Greenlight glance")
    }

    // MARK: the promise: nothing needs you, or why greenlight can't say so

    var allQuiet: some View {
        let copy = glanceQuietCopy(quiet: c.quiet, awayUntil: g.desk.awayUntil, connecting: g.connecting.map(\.name))
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            headline(copy.title, copy.subtitle)
            VStack(alignment: .leading, spacing: 0) {
                let n = Core.outboxHosts.count
                if g.connecting.isEmpty {
                    proof("host", n == 1 ? "\(shown(Core.outboxHosts[0])) is answering" : "All \(n) machines are answering", g.heard.map(ago) ?? "")
                } else {
                    let names = glanceNames(g.connecting.map(\.name))
                    proof("waiting", g.connecting.count == n ? "Connecting to \(names)" : "Waiting for \(names)", "Connecting…")
                }
                proof("done-fill", "Handled without you today", "\(c.handledToday)")
            }
        }
        .background(UITestTag(id: g.connecting.isEmpty ? "glance:quiet" : "glance:connecting"))
        .accessibilityElement(children: .contain).accessibilityLabel(copy.title)
    }

    private func attentionLine(_ note: GlanceAttentionLine) -> some View {
        statusLine(glyph: note.glyph, glyphInk: note.crashed ? StatusInk.crashed : StatusInk.needs,
                   text: note.line, bold: true, textInk: fg,
                   fill: Color(note.crashed ? DS.Palette.statusCrashedBg : DS.Palette.statusNeedsBg, dark: isDark),
                   detail: note.detail)
            .background(UITestTag(id: "glance:attention"))
    }

    private func statusLine(glyph: String, glyphInk: Color, text: String, bold: Bool, textInk: Color, fill: Color?, detail: String) -> some View {
        HStack(spacing: DS.Space.s8) {
            Image(ds: glyph, size: 12).foregroundColor(glyphInk).accessibilityHidden(true)
            Text(text)
                .font(ds(DS.TypeRole.label).monospacedDigit())
                .fontWeight(bold ? .semibold : .medium)
                .foregroundColor(textInk)
                .lineLimit(1).truncationMode(.tail)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, fill != nil ? DS.Space.s8 : 0)
        .padding(.vertical, fill != nil ? DS.Space.s4 : 0)
        .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(fill ?? .clear))
        .help(detail)
        .accessibilityElement(children: .combine)
        .accessibilityLabel(detail.isEmpty ? text : "\(text). \(detail)")
    }

    var cantSee: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            headline("I can’t promise quiet", glanceLostSays(g.lost))
            TimelineView(.periodic(from: .now, by: 30)) { t in
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(Core.outboxHosts, id: \.self) { h in
                        let k = hostNorm(h)
                        if let l = g.lost.first(where: { $0.key == k }) {
                            proof("crashed-fill", l.name, "No answer for \(glanceGone(l.since, now: t.date))", crashed: true)
                                .help("Since \(l.since.formatted(date: .omitted, time: .shortened))")
                        } else if g.connecting.contains(where: { $0.key == k }) {
                            proof("waiting", shown(h), "Connecting…")
                        } else { proof("host", shown(h), "Answering") }
                    }
                }
            }
            GlanceButton(title: "Try again", glyph: "refresh") { act(.retry) }
                .background(UITestTag(id: "text:Try again"))
        }.accessibilityElement(children: .contain).accessibilityLabel("I can’t promise quiet")
    }

    /// What you asked to be told about: the note under it, and a way out.
    var askedAbout: some View {
        let expanded = g.showAllAsked && g.asked.count > 4
        let rows = expanded ? g.asked : Array(g.asked.prefix(4))
        return VStack(alignment: .leading, spacing: DS.Space.s4) {
            Text("You asked about").font(ds(DS.TypeRole.label)).foregroundColor(sub).accessibilityAddTraits(.isHeader)
            if expanded && rows.count > 6 {
                ScrollView(.vertical) { askedRows(rows) }.frame(height: 220)
            } else {
                askedRows(rows)
            }
            if g.asked.count > 4 {
                Button(action: { g.showAllAsked.toggle() }) {
                    Text(expanded ? "Show fewer" : "+\(g.asked.count - 4) more")
                        .font(ds(DS.TypeRole.caption)).foregroundColor(sub)
                        .frame(minHeight: DS.Layout.controlHeightSm, alignment: .leading)
                        .contentShape(Rectangle())
                }.buttonStyle(.plain).accessibilityLabel(expanded ? "Show fewer asks" : "Show \(g.asked.count - 4) more asks")
            }
        }.accessibilityElement(children: .contain).accessibilityLabel("You asked about")
    }

    private func askedRows(_ rows: [AskedTell]) -> some View {
        let labels = AskedTell.displayLabels(for: g.asked)
        return VStack(alignment: .leading, spacing: DS.Space.s4) {
            ForEach(rows, id: \.key) { a in
                let label = labels[a.key] ?? a.text
                HStack(spacing: DS.Space.s8) {
                    Image(ds: "bell", size: 12).foregroundColor(dim).accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 0) {
                        Text(label).font(ds(DS.TypeRole.label)).foregroundColor(fg).lineLimit(1).truncationMode(.middle)
                        if let why = g.uncancelled[a.key] { Text(verbatim: "Couldn’t cancel: \(why)").font(ds(DS.TypeRole.caption)).foregroundColor(StatusInk.crashed).lineLimit(1) }
                        else if !a.note.isEmpty { Text(a.note).font(ds(DS.TypeRole.caption)).foregroundColor(sub).lineLimit(1).help(a.note) }
                    }
                    Spacer(minLength: DS.Space.s8)
                    GlanceButton(title: "Cancel", glyph: "close") { act(.untell(a)) }.accessibilityLabel("Cancel: \(label)")
                }.frame(minHeight: DS.Layout.controlHeightMd)
            }
        }
    }

    private func shown(_ h: String) -> String { isLocalHost(h) ? c.localShown : h }

    private func headline(_ title: String, _ text: String) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            Text(title).font(ds(DS.TypeRole.title)).foregroundColor(fg).accessibilityAddTraits(.isHeader)
            Text(text).font(ds(DS.TypeRole.bodyCopy)).foregroundColor(sub).fixedSize(horizontal: false, vertical: true)
        }.background(UITestTag(id: "text:\(title)\n\(text)"))
    }

    private func proof(_ glyph: String, _ label: String, _ value: String, crashed: Bool = false) -> some View {
        HStack(spacing: DS.Space.s8) {
            Image(ds: glyph, size: 12).foregroundColor(crashed ? StatusInk.crashed : dim).accessibilityHidden(true)
            Text(label).font(ds(DS.TypeRole.label)).foregroundColor(fg).lineLimit(1)
            Spacer(minLength: DS.Space.s8)
            Text(value).font(ds(DS.TypeRole.label).monospacedDigit()).foregroundColor(crashed ? StatusInk.crashedInk : sub).lineLimit(1).layoutPriority(1)
        }.frame(minHeight: DS.Layout.controlHeightMd).accessibilityElement(children: .combine)
            .background(UITestTag(id: "text:\(label): \(value)"))
    }

    // MARK: "All clear until …" Desk status line (#650)

    var deskLine: some View {
        let d = g.desk
        let glyph: String = {
            switch d.state {
            case .clear: return "done"
            case .roundPending: return "waiting"
            case .bannerWaiting: return "needs-fill"
            }
        }()
        let glyphInk: Color = {
            switch d.state {
            case .clear: return dim
            case .roundPending: return sub
            case .bannerWaiting: return StatusInk.needs
            }
        }()
        let textInk: Color = d.state == .clear ? sub : fg
        let fill: Color? = {
            switch d.state {
            case .clear: return nil
            case .roundPending: return Color(DS.Palette.elementHover, dark: isDark)
            case .bannerWaiting: return Color(DS.Palette.statusNeedsBg, dark: isDark)
            }
        }()
        return statusLine(glyph: glyph, glyphInk: glyphInk, text: d.line, bold: d.state == .bannerWaiting,
                          textInk: textInk, fill: fill, detail: d.detail)
    }

    var roundAction: some View {
        HStack(spacing: DS.Space.s8) {
            GlanceButton(title: "Open round", glyph: "waiting") { act(.round) }
            Spacer(minLength: 0)
        }
    }

    // MARK: status strip

    var strip: some View {
        let n = g.counts
        let globalBanners = c.appScopedBannerWaiting.filter { $0.targetWorkspaces.isEmpty }.count
        let needsCount = n.needs + globalBanners
        let urgentNeeds = needsCount > 0 && g.desk.state != .roundPending
        let unsure = !g.lost.isEmpty
        return HStack(spacing: DS.Space.s4) {
            GlanceChip(count: needsCount, label: "Needs you", glyph: urgentNeeds ? "needs-fill" : "needs", ink: urgentNeeds ? StatusInk.needs : nil, unsure: unsure) {
                act(n.needs == 0 && globalBanners > 0 ? .inbox(nil) : .filter("you"))
            }
            GlanceChip(count: n.working, label: "Working", glyph: "working", ink: nil, spin: n.working > 0, unsure: unsure) { act(.filter("working")) }
            GlanceChip(count: n.merge, label: "To merge", glyph: "merge", ink: nil, unsure: unsure) { act(.filter("merge")) }
            GlanceChip(count: n.blocked, label: "Blocked", glyph: n.blocked > 0 ? "crashed-fill" : "crashed", ink: n.blocked > 0 ? StatusInk.crashed : nil, unsure: unsure) { act(.filter("crashed")) }
        }
    }

    // MARK: the top waiting question

    func question(_ q: Question, more: Int) -> some View {
        let (mr, said) = q.label, opts = q.options
        let isBanner = q.isBannerWaiting
        let whyLine: String? = {
            if isBanner, let r = q.bannerReason, !r.isEmpty { return r }
            if !isBanner && q.awayHeldAt != nil { return "Held during away hours" }
            return nil
        }()
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                Image(ds: isBanner ? "needs-fill" : "waiting", size: 12)
                    .foregroundColor(isBanner ? StatusInk.needs : sub).accessibilityHidden(true)
                Text(q.title(c.name)).font(ds(DS.TypeRole.label)).fontWeight(.semibold).foregroundColor(fg).lineLimit(1)
                    .background(UITestTag(id: "text:\(q.title(c.name))"))
                if let mr { Text(mr).font(ds(DS.TypeRole.label)).foregroundColor(sub).lineLimit(1) }
                Spacer(minLength: 0)
                Text(ago(q.ts)).font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim)
            }
            if let whyLine {
                Text(whyLine).font(ds(DS.TypeRole.caption)).foregroundColor(isBanner ? StatusInk.needsInk : sub).lineLimit(1).truncationMode(.tail)
            }
            if glanceQuestionScrolls(q) {
                ScrollView(.vertical) {
                    VStack(alignment: .leading, spacing: DS.Space.s8) {
                        questionBody(q, said, lineLimit: nil)
                        answerChips(q, opts)
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }.frame(height: 240)
                HStack(spacing: DS.Space.s8) { questionTrailing(q) }
            } else {
                questionBody(q, said, lineLimit: 14)
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: DS.Space.s8) { answers(q, opts) }
                    VStack(alignment: .leading, spacing: DS.Space.s8) { answers(q, opts) }
                }
            }
            if more > 0 {
                Button { act(.inbox(nil)) } label: { Text("+\(more) more waiting").font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(sub) }
                    .buttonStyle(.plain).accessibilityLabel("\(more) more questions waiting: open the inbox")
            }
        }.accessibilityElement(children: .contain).accessibilityLabel("Waiting question")
    }

    func agentPrompt(_ p: GlancePrompt, more: Int) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                Image(ds: "needs-fill", size: 12).foregroundColor(StatusInk.needs).accessibilityHidden(true)
                Text(p.name).font(ds(DS.TypeRole.label)).fontWeight(.semibold).foregroundColor(fg).lineLimit(1)
                if let mr = p.mr { Text(mr).font(ds(DS.TypeRole.label)).foregroundColor(sub).lineLimit(1) }
                Spacer(minLength: 0)
                if let h = p.idleHours, h >= 0 {
                    Text(ago(Date().addingTimeInterval(-h * 3600))).font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim)
                }
            }
            Text(p.text).font(chatFace(size: DS.TypeRole.body.size)).foregroundColor(fg).lineLimit(3).fixedSize(horizontal: false, vertical: true)
            HStack(spacing: DS.Space.s8) {
                GlanceButton(title: "Answer…", glyph: "external") { c.recordAgentPromptOpen(key: "\(p.name)|\(p.text)", idleHours: p.idleHours, via: "glance"); act(.open(p.name)) }
                if more > 0 {
                    Button { act(.filter("you")) } label: { Text("+\(more) more waiting").font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(sub) }
                        .buttonStyle(.plain).accessibilityLabel("\(more) more waiting agents: open in Greenlight Center")
                }
            }
        }.accessibilityElement(children: .contain).accessibilityLabel("Waiting agent prompt")
    }

    @ViewBuilder private func questionBody(_ q: Question, _ said: String, lineLimit: Int?) -> some View {
        Text(said).font(chatFace(size: DS.TypeRole.body.size)).foregroundColor(fg).lineLimit(lineLimit).fixedSize(horizontal: false, vertical: true)
        if let s = q.suggest {
            let line = "I’d say “\(s.choice)”: you picked it \(s.agree) of \(s.count) time\(s.count == 1 ? "" : "s")."
            Text(line)
                .font(ds(DS.TypeRole.label).monospacedDigit()).foregroundColor(sub).fixedSize(horizontal: false, vertical: true)
                .background(UITestTag(id: "text:\(line)"))
        }
    }

    @ViewBuilder private func answerChips(_ q: Question, _ opts: [String]) -> some View {
        ForEach(Array(opts.enumerated()), id: \.offset) { idx, o in
            AnswerChip(title: o, key: nil, likely: q.suggest?.choice == o) { act(.answer(q.id, o)) }
                .background(UITestTag(id: "glance:ans:\(idx)"))
                .background(UITestTag(id: "text:\(o)"))
        }
    }

    @ViewBuilder func answers(_ q: Question, _ opts: [String]) -> some View {
        answerChips(q, opts)
        questionTrailing(q)
    }

    @ViewBuilder private func questionTrailing(_ q: Question) -> some View {
        let open = glanceQuestionOpen(q)
        GlanceButton(title: open.title, glyph: "external") { c.recordPingOpen(q, via: "glance"); act(open.action) }
    }

    // MARK: plan meters

    var meters: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                Text("Plan usage").font(ds(DS.TypeRole.label)).foregroundColor(sub)
                Spacer(minLength: 0)
                Text("5h").font(ds(DS.TypeRole.caption)).foregroundColor(dim).frame(width: 84, alignment: .leading)
                Text("Week").font(ds(DS.TypeRole.caption)).foregroundColor(dim).frame(width: 84, alignment: .leading)
            }.accessibilityHidden(true)
            ForEach(g.meters) { m in
                HStack(spacing: DS.Space.s8) {
                    Image(ds: glanceMark(m.id), size: 12).foregroundColor(sub).accessibilityHidden(true)
                    Text(m.name).font(ds(DS.TypeRole.label)).foregroundColor(fg).lineLimit(1)
                    if m.failed { Text("Stale").font(ds(DS.TypeRole.caption)).foregroundColor(faint).help("Refresh failed: these are the last readings") }
                    Spacer(minLength: 0)
                    GlanceMeterBar(bar: m.short).frame(width: 84)
                    GlanceMeterBar(bar: m.week).frame(width: 84)
                }
                .accessibilityElement(children: .ignore)
                .accessibilityLabel("\(m.name): 5 hours \(glanceSays(m.short)), week \(glanceSays(m.week))\(m.failed ? ", refresh failed" : "")")
            }
        }
    }

    // MARK: quick triggers

    var triggers: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s4) {
                GlanceButton(title: "Center", glyph: "hex", wide: true) { act(.center) }
                GlanceButton(title: "Basement", glyph: "terminal", wide: true) { act(.basement) }
            }
            HStack(spacing: DS.Space.s16) {
                GlanceSwitch(title: "Voice", on: v.on || v.starting) { act(.voice) }
                    .help("Live voice chat with Chief (⇧⌘L)")
                GlanceSwitch(title: "Quiet", on: c.quiet) { act(.quiet) }
                    .help(c.quiet ? "Notifications are off. Questions still wait in the inbox." : "Turn notifications off; questions still wait in the inbox")
                Spacer(minLength: 0)
                Button { act(.quit) } label: { HStack(spacing: DS.Space.s4) { Text("Quit"); kbd("⌘Q") } }
                    .buttonStyle(.plain).font(ds(DS.TypeRole.label)).foregroundColor(sub)
                    .padding(.horizontal, DS.Space.s8).frame(minHeight: DS.Layout.controlHeightSm).contentShape(Rectangle())
                    .keyboardShortcut("q").accessibilityLabel("Quit Greenlight")
            }
        }
    }
}

func glanceSays(_ b: GlanceBar?) -> String { b.map { $0.pct.map { "\(Int($0.rounded()))% used" } ?? "reset since" } ?? "not reported" }

/// A count in the status strip: the count over its label, neutral until it needs you (§10.5, §12: colour only there).
struct GlanceChip: View {
    let count: Int, label: String, glyph: String, ink: Color?
    var spin = false
    var unsure = false  // a machine isn't answering: none that I know of isn't none
    let action: () -> Void
    @StateObject private var hover = Flag()
    private var none: Bool { unsure && count == 0 }
    var body: some View {
        Button(action: action) {
            VStack(alignment: .leading, spacing: DS.Space.s2) {
                HStack(spacing: DS.Space.s4) {
                    Image(ds: glyph, size: 12).foregroundColor(ink ?? dim).modifier(Spin(active: spin))
                    Text(none ? "—" : "\(count)").font(ds(DS.TypeRole.titleSm).monospacedDigit()).foregroundColor(count > 0 ? fg : dim)
                }
                Text(label).font(ds(DS.TypeRole.caption)).foregroundColor(sub).lineLimit(1).minimumScaleFactor(0.85)
            }.frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s4)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(hover.on ? DS.Palette.elementHover : DS.Palette.bgRaised, dark: isDark)))
                .contentShape(Rectangle())
        }.buttonStyle(.plain).onHover { hover.on = $0 }
            .help("Open Greenlight Center filtered to \(label.lowercased())")
            .accessibilityLabel("\(none ? "Unknown" : "\(count)") \(label.lowercased()). Open in Greenlight Center")
    }
}

/// A secondary button (§10.2) one step up from bg.raised.
struct GlanceButton: View {
    let title: String, glyph: String
    var wide = false
    let action: () -> Void
    @StateObject private var hover = Flag()
    var body: some View {
        Button(action: action) {
            HStack(spacing: DS.Space.s4) {
                Image(ds: glyph, size: iconSize(DS.TypeRole.label.size, scaled: false))
                Text(title).lineLimit(1)
            }.font(ds(DS.TypeRole.label)).foregroundColor(fg)
                .padding(.horizontal, DS.Space.s8).frame(maxWidth: wide ? .infinity : nil, minHeight: DS.Layout.controlHeightMd)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(hover.on ? DS.Palette.elementActive : DS.Palette.elementHover, dark: isDark)))
                .contentShape(Rectangle())
        }.buttonStyle(.plain).onHover { hover.on = $0 }.accessibilityLabel(title)
    }
}

/// An on/off setting: a native switch beside its label, so it never reads as an action.
struct GlanceSwitch: View {
    let title: String, on: Bool
    let flip: () -> Void
    var body: some View {
        Toggle(isOn: Binding(get: { on }, set: { if $0 != on { flip() } })) {
            Text(title).font(ds(DS.TypeRole.label)).foregroundColor(fg)
        }.toggleStyle(.switch).controlSize(.mini).tint(accent).fixedSize()
    }
}

/// A slim plan bar: neutral (fg.muted on element.active), so usage never outshouts what needs you; only a full window (the
/// agent is capped) turns crashed, with its glyph. No reading (not reported, or reset since) is a faint "—", never an empty bar.
struct GlanceMeterBar: View {
    let bar: GlanceBar?
    var body: some View {
        if let pct = bar?.pct {
            let full = pct.rounded() >= 100
            HStack(spacing: DS.Space.s4) {
                GeometryReader { geo in
                    ZStack(alignment: .leading) {
                        Capsule().fill(Color(DS.Palette.elementActive, dark: isDark))
                        Capsule().fill(Color(full ? DS.Palette.statusCrashedSolid : DS.Palette.fgMuted, dark: isDark)).frame(width: geo.size.width * CGFloat(pct) / 100)
                    }
                }.frame(height: DS.Space.s4)
                if full { Image(ds: "crashed-fill", size: 12).foregroundColor(StatusInk.crashed) }
                Text("\(Int(pct.rounded()))%").font(ds(DS.TypeRole.caption).monospacedDigit())
                    .foregroundColor(full ? StatusInk.crashedInk : sub).frame(width: 32, alignment: .trailing)
            }
        } else {
            Text("—").font(ds(DS.TypeRole.caption)).foregroundColor(faint).frame(maxWidth: .infinity, alignment: .trailing)
        }
    }
}
