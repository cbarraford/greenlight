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
func glanceMark(_ id: String) -> String { ["claude": "claude", "codex": "openai", "agy": "agy", "gemini": "agy"][id] ?? "terminal" }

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

/// Label and target for the waiting question's trailing button: when options overflow (>3) or there are none, open the inbox
/// where every choice and the Reply box live; otherwise Open goes straight to the workspace page (or the inbox if none).
func glanceQuestionOpen(_ q: Question) -> (title: String, action: GlanceAction) {
    let needRoom = q.options.count > 3 || q.options.isEmpty
    return (needRoom ? "Answer…" : "Open", needRoom ? .inbox : (q.about.map { .open($0) } ?? .inbox))
}

/// The next due task in Chief's ledger, for the Glance's open-tasks summary.
struct GlanceTaskDue: Equatable {
    let title: String
    let dueTs: TimeInterval
}

/// Chief's open tasks summary for the Glance: open count, stalled count, and the earliest due task (if any).
struct GlanceTasks: Equatable {
    var open = 0
    var stalled = 0
    var nextDue: GlanceTaskDue?
}

func glanceTasks(_ tasks: [[String: Any]]?) -> GlanceTasks {
    var out = GlanceTasks()
    let activeStatuses: Set<String> = ["open", "waiting", "blocked"]
    for t in tasks ?? [] {
        guard let status = t["status"] as? String, activeStatuses.contains(status) else { continue }
        out.open += 1
        if t["stalled"] as? Bool == true || status == "blocked" { out.stalled += 1 }
        if let num = t["due_ts"] as? NSNumber, CFGetTypeID(num) != CFBooleanGetTypeID() {
            let due = num.doubleValue
            let title = (t["text"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if due.isFinite, due > 0, !title.isEmpty, out.nextDue == nil || due < out.nextDue!.dueTs {
                out.nextDue = GlanceTaskDue(title: title, dueTs: due)
            }
        }
    }
    return out
}

func glanceDueText(_ due: GlanceTaskDue, now: TimeInterval = Date().timeIntervalSince1970) -> String {
    let diff = due.dueTs - now
    guard diff.isFinite else { return "due now" }
    let span: (Double) -> String = { s in
        let clamped = min(s, 365.0 * 100.0 * 86400.0)
        let m = max(1, Int((clamped / 60).rounded()))
        if m < 60 { return "\(m)m" }
        let h = m / 60
        if h < 48 { return "\(h)h" }
        return "\(h / 24)d"
    }
    if abs(diff) < 60 { return "due now" }
    return diff < 0 ? "overdue \(span(-diff))" : "in \(span(diff))"
}

/// The glance's live data, refreshed from each snapshot (App.publishDashSnap) and whenever a question changes (App.tick).
final class Glance: ObservableObject {
    @Published var counts = GlanceCounts()
    @Published var meters: [GlanceMeter] = []
    @Published var prompt: GlancePrompt?
    @Published var promptMore = 0
    @Published var tasks = GlanceTasks()
    @Published var desk = DeskStatus.empty
    private var pucks: [[String: Any]] = []
    private var lastAsked = Set<String>()
    func update(pucks p: [[String: Any]]? = nil, usage: [[String: Any]]?? = nil, tasks t: [[String: Any]]? = nil, asked: Set<String>, desk d: DeskStatus? = nil) {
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
        if let t { let gt = glanceTasks(t); if gt != tasks { tasks = gt } }
        if let d, d != desk { desk = d }
    }
}

/// A tap in the glance. The App closes the popover first, then acts (except toggles and inline answers).
enum GlanceAction: Equatable { case filter(String), tasks, round, center, basement, voice, quiet, inbox, open(String), answer(UUID, String), quit }

struct GlanceView: View {
    @ObservedObject var c: Core
    @ObservedObject var v: Voice
    @ObservedObject var g: Glance
    let act: (GlanceAction) -> Void

    var body: some View {
        let _ = c.look  // re-render when appearance, accent or text size flips while open
        let visibleWaiting = c.appScopedWaiting
        let topQuestion = visibleWaiting.first(where: \.isBannerWaiting) ?? visibleWaiting.first
        VStack(alignment: .leading, spacing: DS.Space.s16) {  // sections parted by space, not lines (§4)
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                deskLine
                strip
            }
            if g.tasks.open > 0 { tasksRow.id(c.look) }
            if let q = topQuestion { question(q, more: visibleWaiting.count - 1) }
            else if let p = g.prompt { agentPrompt(p, more: g.promptMore) }
            else if g.desk.state == .roundPending { roundAction }
            if !g.meters.isEmpty { meters.id(c.look) }  // rows and bars keep their ink across a light/dark flip unless rebuilt (their data didn't change)
            triggers
        }
        .padding(DS.Space.s12).frame(width: 352, alignment: .leading)
        .background(Color(DS.Palette.bgRaised, dark: isDark))
        .preferredColorScheme(isDark ? .dark : .light)
        .accessibilityElement(children: .contain).accessibilityLabel("Greenlight glance")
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
        return HStack(spacing: DS.Space.s8) {
            Image(ds: glyph, size: 12).foregroundColor(glyphInk).accessibilityHidden(true)
            Text(d.line)
                .font(ds(DS.TypeRole.label).monospacedDigit())
                .fontWeight(d.state == .bannerWaiting ? .semibold : .medium)
                .foregroundColor(textInk)
                .lineLimit(1).truncationMode(.tail)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, fill != nil ? DS.Space.s8 : 0)
        .padding(.vertical, fill != nil ? DS.Space.s4 : 0)
        .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(fill ?? .clear))
        .help(d.detail)
        .accessibilityElement(children: .combine)
        .accessibilityLabel(d.detail.isEmpty ? d.line : "\(d.line). \(d.detail)")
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
        return HStack(spacing: DS.Space.s4) {
            GlanceChip(count: needsCount, label: "Needs you", glyph: urgentNeeds ? "needs-fill" : "needs", ink: urgentNeeds ? StatusInk.needs : nil) {
                act(n.needs == 0 && globalBanners > 0 ? .inbox : .filter("you"))
            }
            GlanceChip(count: n.working, label: "Working", glyph: "working", ink: nil, spin: n.working > 0) { act(.filter("working")) }
            GlanceChip(count: n.merge, label: "To merge", glyph: "merge", ink: nil) { act(.filter("merge")) }
            GlanceChip(count: n.blocked, label: "Blocked", glyph: n.blocked > 0 ? "crashed-fill" : "crashed", ink: n.blocked > 0 ? StatusInk.crashed : nil) { act(.filter("crashed")) }
        }
    }

    // MARK: Chief's open tasks

    var tasksRow: some View {
        GlanceTasksRow(tasks: g.tasks) { act(.tasks) }
    }

    // MARK: the top waiting question

    func question(_ q: Question, more: Int) -> some View {
        let (mr, said) = q.label, opts = Array(q.options.prefix(3))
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
                if let mr { Text(mr).font(ds(DS.TypeRole.label)).foregroundColor(sub).lineLimit(1) }
                Spacer(minLength: 0)
                Text(ago(q.ts)).font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim)
            }
            if let whyLine {
                Text(whyLine).font(ds(DS.TypeRole.caption)).foregroundColor(isBanner ? StatusInk.needsInk : sub).lineLimit(1).truncationMode(.tail)
            }
            Text(said).font(chatFace(size: DS.TypeRole.body.size)).foregroundColor(fg).lineLimit(3).fixedSize(horizontal: false, vertical: true)
            ViewThatFits(in: .horizontal) {
                HStack(spacing: DS.Space.s8) { answers(q, opts) }
                VStack(alignment: .leading, spacing: DS.Space.s8) { answers(q, opts) }
            }
            if more > 0 {
                Button { act(.inbox) } label: { Text("+\(more) more waiting").font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(sub) }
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

    @ViewBuilder func answers(_ q: Question, _ opts: [String]) -> some View {
        ForEach(Array(opts.enumerated()), id: \.offset) { _, o in
            AnswerChip(title: o, key: nil, likely: q.suggest?.choice == o) { act(.answer(q.id, o)) }
        }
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
    let action: () -> Void
    @StateObject private var hover = Flag()
    var body: some View {
        Button(action: action) {
            VStack(alignment: .leading, spacing: DS.Space.s2) {
                HStack(spacing: DS.Space.s4) {
                    Image(ds: glyph, size: 12).foregroundColor(ink ?? dim).modifier(Spin(active: spin))
                    Text("\(count)").font(ds(DS.TypeRole.titleSm).monospacedDigit()).foregroundColor(count > 0 ? fg : dim)
                }
                Text(label).font(ds(DS.TypeRole.caption)).foregroundColor(sub).lineLimit(1).minimumScaleFactor(0.85)
            }.frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s4)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(hover.on ? DS.Palette.elementHover : DS.Palette.bgRaised, dark: isDark)))
                .contentShape(Rectangle())
        }.buttonStyle(.plain).onHover { hover.on = $0 }
            .help("Open Greenlight Center filtered to \(label.lowercased())")
            .accessibilityLabel("\(count) \(label.lowercased()). Open in Greenlight Center")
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

/// Chief's open tasks count plus the next due task, opening Chief's list in Center on tap.
struct GlanceTasksRow: View {
    let tasks: GlanceTasks
    let action: () -> Void
    @StateObject private var hover = Flag()
    var body: some View {
        let now = Date().timeIntervalSince1970
        let countText = "\(tasks.open) open \(tasks.open == 1 ? "task" : "tasks")"
        let stalledText = tasks.stalled > 0 ? " · \(tasks.stalled) stalled" : ""
        let dueText = tasks.nextDue.map { glanceDueText($0, now: now) } ?? ""
        let dueLine = tasks.nextDue.map { "\($0.title) (\(dueText))" } ?? ""
        Button(action: action) {
            VStack(alignment: .leading, spacing: DS.Space.s2) {
                HStack(spacing: DS.Space.s8) {
                    Image(ds: tasks.stalled > 0 ? "needs-fill" : "bookmark", size: 12)
                        .foregroundColor(tasks.stalled > 0 ? StatusInk.needs : sub)
                        .accessibilityHidden(true)
                    Text(countText).font(ds(DS.TypeRole.label).monospacedDigit()).fontWeight(.semibold).foregroundColor(fg)
                    if tasks.stalled > 0 {
                        Text("\(tasks.stalled) stalled").font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(StatusInk.needsInk)
                    }
                    Spacer(minLength: 0)
                    Image(ds: "chevron-right", size: 12).foregroundColor(dim).accessibilityHidden(true)
                }
                if let due = tasks.nextDue {
                    let overdue = due.dueTs < now
                    HStack(spacing: DS.Space.s8) {
                        Text(due.title).font(ds(DS.TypeRole.caption)).foregroundColor(sub).lineLimit(1)
                        Spacer(minLength: 0)
                        Text(dueText).font(ds(DS.TypeRole.caption).monospacedDigit())
                            .foregroundColor(overdue ? StatusInk.needsInk : dim)
                    }
                }
            }
            .padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s4)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(hover.on ? DS.Palette.elementActive : DS.Palette.elementHover, dark: isDark)))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain).onHover { hover.on = $0 }
        .help("Open Chief's list in Greenlight Center")
        .accessibilityLabel("Chief's list: \(countText)\(stalledText)\(dueLine.isEmpty ? "" : ". Next due: \(dueLine)"). Open in Greenlight Center")
    }
}
