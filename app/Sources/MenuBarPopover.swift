import AppKit
import SwiftUI

// MARK: The menu bar's glance (brand/DESIGN.md §10.13)
// A calm popover under the menu bar icon: the fleet's counts, the question at the top of the inbox, each plan's 5h and weekly
// usage, and one-tap triggers. A glance and a tap, never a second dashboard: anything more opens Greenlight Center.

/// The status strip's counts, from the snapshot's pucks: what needs you (needs or your move, plus any workspace a waiting ping
/// names), what's working, what's ready to merge and what's blocked (crashed). Parked workspaces don't count.
struct GlanceCounts: Equatable { var needs = 0, working = 0, merge = 0, blocked = 0 }

func glanceCounts(_ pucks: [[String: Any]], asked: Set<String> = []) -> GlanceCounts {
    var n = GlanceCounts()
    for p in pucks where p["hidden"] as? Bool != true {
        let state = asked.contains(p["name"] as? String ?? "") ? "needs" : p["state"] as? String ?? ""  // as the dashboard lifts them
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
        guard let id = u["id"] as? String, state == "ok" || state == "failed",
              let wins = u["windows"] as? [[String: Any]], !wins.isEmpty else { return nil }
        let short = glanceBar(wins, "5h", now), week = glanceBar(wins, "week", now)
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

/// The agent's mark for a plan meter.
func glanceMark(_ id: String) -> String { ["claude": "claude", "codex": "openai", "agy": "agy", "gemini": "agy"][id] ?? "terminal" }

/// The glance's live data, refreshed from each snapshot (App.publishDashSnap) and whenever a question changes (App.tick).
final class Glance: ObservableObject {
    @Published var counts = GlanceCounts()
    @Published var meters: [GlanceMeter] = []
    private var pucks: [[String: Any]] = []
    func update(pucks p: [[String: Any]]? = nil, usage: [[String: Any]]?? = nil, asked: Set<String>) {
        if let p { pucks = p }
        let n = glanceCounts(pucks, asked: asked)
        if n != counts { counts = n }
        if let usage { let m = glanceMeters(usage); if m != meters { meters = m } }
    }
}

/// A tap in the glance. The App closes the popover first, then acts.
enum GlanceAction { case filter(String), center, basement, voice, quiet, task, inbox, open(String), quit }

struct GlanceView: View {
    @ObservedObject var c: Core
    @ObservedObject var g: Glance
    let act: (GlanceAction) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s16) {  // sections parted by space, not lines (§4)
            strip
            if let q = c.waiting.first { question(q, more: c.waiting.count - 1) }
            if !g.meters.isEmpty { meters }
            triggers
        }
        .padding(DS.Space.s12).frame(width: 340, alignment: .leading)
        .background(Color(DS.Palette.bgRaised, dark: isDark))
        .preferredColorScheme(isDark ? .dark : .light)
        .accessibilityElement(children: .contain).accessibilityLabel("Greenlight glance")
    }

    // MARK: status strip

    var strip: some View {
        let n = g.counts
        return HStack(spacing: DS.Space.s4) {
            GlanceChip(count: n.needs, label: "Needs you", glyph: n.needs > 0 ? "needs-fill" : "needs", ink: n.needs > 0 ? StatusInk.needs : nil) { act(.filter("you")) }
            GlanceChip(count: n.working, label: "Working", glyph: "working", ink: nil) { act(.filter("working")) }
            GlanceChip(count: n.merge, label: "To merge", glyph: "merge", ink: nil) { act(.filter("merge")) }
            GlanceChip(count: n.blocked, label: "Blocked", glyph: n.blocked > 0 ? "crashed-fill" : "crashed", ink: n.blocked > 0 ? StatusInk.crashed : nil) { act(.filter("crashed")) }
        }
    }

    // MARK: the top waiting question

    func question(_ q: Question, more: Int) -> some View {
        let (mr, said) = q.label, opts = Array(q.options.prefix(3))
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                Image(ds: "needs-fill", size: 12).foregroundColor(StatusInk.needs).accessibilityHidden(true)  // the one coloured item: it waits on you
                Text(q.title(c.name)).font(ds(DS.TypeRole.label)).fontWeight(.semibold).foregroundColor(fg).lineLimit(1)
                if let mr { Text(mr).font(ds(DS.TypeRole.label)).foregroundColor(sub).lineLimit(1) }
                Spacer(minLength: 0)
                Text(ago(q.ts)).font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim)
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

    @ViewBuilder func answers(_ q: Question, _ opts: [String]) -> some View {
        ForEach(opts, id: \.self) { o in
            AnswerChip(title: o, key: nil, likely: q.suggest?.choice == o) { c.answer(q, o) }
        }
        // More than three choices, or none: open it where there's room to answer
        GlanceButton(title: opts.count < q.options.count || q.options.isEmpty ? "Answer…" : "Open", glyph: "external") { act(q.about.map { .open($0) } ?? .inbox) }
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
                GlanceButton(title: "New task", glyph: "plus", wide: true) { act(.task) }
            }
            HStack(spacing: DS.Space.s16) {
                GlanceSwitch(title: "Voice", on: c.voice.on || c.voice.starting) { act(.voice) }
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
    let action: () -> Void
    @StateObject private var hover = Flag()
    var body: some View {
        Button(action: action) {
            VStack(alignment: .leading, spacing: DS.Space.s2) {
                HStack(spacing: DS.Space.s4) {
                    Image(ds: glyph, size: 12).foregroundColor(ink ?? dim)
                    Text("\(count)").font(ds(DS.TypeRole.titleSm).monospacedDigit()).foregroundColor(count > 0 ? fg : dim)
                }
                Text(label).font(ds(DS.TypeRole.caption)).foregroundColor(sub).lineLimit(1)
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
