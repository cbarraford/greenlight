import SwiftUI

// MARK: how a run shows its steps (§10.17): a card stack, a line map once steps run at once, the agents'
// screens once it reads them; dots before its first step, and for an answer that is a number

/// The look a run's steps take, each over the ones before it. It's read off the steps alone, and what picks one (two at
/// once, a screen read) stays true for the rest of the run, so a run never goes back. Phosphor lists its steps instead, whatever they are.
enum RunLook: String {
    case stack, line, screens
    static func of(_ steps: [Step], now: Date, mono: Bool = false) -> RunLook {
        if mono { return .stack }
        if steps.contains(where: { $0.screens?.isEmpty == false }) { return .screens }
        return atOnce(steps, now: now) ? .line : .stack
    }
    /// Two steps ran at the same time for over a second (stepBars' allowance: a step's end often lands just after the next one's start).
    static func atOnce(_ steps: [Step], now: Date) -> Bool {
        var until = Date.distantPast  // the latest end so far; steps come in the order they started
        for s in steps {
            let end = s.end ?? now
            if min(until, end).timeIntervalSince(s.start) > 1 { return true }
            until = max(until, end)
        }
        return false
    }
}

/// One step on the line map: its place in the run in seconds, and its lane (steps that run at once sit side by side).
struct StepBar: Equatable { let step: Int, lane: Int, from: TimeInterval, to: TimeInterval }

/// A second of overlap isn't a parallel step: a step's end often lands just after the next one's start.
/// ponytail: 4 lanes at most; a fifth step at the same time shares the last one.
func stepBars(_ steps: [Step], start: Date, now: Date) -> [StepBar] {
    var free: [TimeInterval] = []  // when each lane's last step ended
    return steps.enumerated().map { i, s in
        let from = max(0, s.start.timeIntervalSince(start)), to = max(from, (s.end ?? now).timeIntervalSince(start))
        let lane = free.firstIndex { $0 <= from + 1 } ?? min(free.count, 3)
        let until = s.end == nil ? .infinity : to
        if lane == free.count { free.append(until) } else { free[lane] = max(free[lane], until) }
        return StepBar(step: i, lane: lane, from: from, to: to)
    }
}

private struct ReduceMotionOverrideKey: EnvironmentKey {
    static let defaultValue: Bool? = nil
}

extension EnvironmentValues {
    /// Test-only seam to exercise the Reduce Motion (`accessibilityReduceMotion`) code paths in unit/UI tests.
    var reduceMotionOverride: Bool? {
        get { self[ReduceMotionOverrideKey.self] }
        set { self[ReduceMotionOverrideKey.self] = newValue }
    }
}

/// The front card names the step going now, so over the stack the status line counts the steps, unless it says something else (Reconnecting…).
func countsSteps(_ steps: [Step], status: String, look: RunLook) -> Bool {
    look == .stack && steps.last { $0.isRunning }?.title == status
}

/// The step picked on the line map, under it.
struct PickedStep: View {
    let owner: UUID, s: Step, now: Date, n: Int
    /// Where a transcript finds it: by its run and its number, since Codex uses its step ids again.
    static func place(_ owner: UUID, _ n: Int) -> String { "picked-\(owner)-\(n)" }
    var body: some View {
        StepRow(s: s, now: now, current: false, n: n + 1).padding(.horizontal, -DS.Space.s12)
            .background(UITestTag(id: "runStep"))
            .id(Self.place(owner, n))
    }
}

extension View {
    /// A transcript shows the step just picked on its line map: at the bottom it would open out of sight.
    func showsPickedStep(_ c: Core, _ sv: ScrollViewProxy) -> some View {
        onChange(of: c.stepInView) { if let s = c.stepInView { DispatchQueue.main.async { sv.scrollTo(s) } } }  // after layout; no anchor: only as far as it takes
    }
}

/// The run's steps as a stack: the step going now in front, the finished ones pushed back behind it.
struct CardStack: View, Looked {
    let steps: [Step], now: Date
    @Environment(\.accessibilityReduceMotion) private var sysStill
    @Environment(\.reduceMotionOverride) private var stillOverride
    private var still: Bool { stillOverride ?? sysStill }
    private static let peek = DS.Space.s8, behind = 3
    private static var face: CGFloat { 108 * fontSize / 13 }
    static var height: CGFloat { face + peek * CGFloat(behind) }  // the dots before the first step are as tall

    /// Steps back to front: finished ones as they ended, then those still going (a parallel step that ends first slides behind the other).
    static func order(_ steps: [Step]) -> [Int] {
        Array((steps.indices.filter { !steps[$0].isRunning }.sorted { (steps[$0].end ?? steps[$0].start, $0) < (steps[$1].end ?? steps[$1].start, $1) } + steps.indices.filter { steps[$0].isRunning }).suffix(behind + 1))
    }
    var body: some View {
        let order = Self.order(steps), e = DS.Easing.drawer
        let cardTransition: AnyTransition = still
            ? .opacity
            : .asymmetric(insertion: .offset(y: 40).combined(with: .opacity), removal: .opacity)
        ZStack(alignment: .top) {
            ForEach(order, id: \.self) { i in
                let d = CGFloat(order.count - 1 - (order.firstIndex(of: i) ?? 0))
                face(steps[i])
                    .scaleEffect(1 - 0.045 * d, anchor: .top).offset(y: -Self.peek * d).zIndex(-Double(d))
                    .accessibilityHidden(d > 0).allowsHitTesting(d == 0)
                    .transition(cardTransition)
            }
        }
        .padding(.top, Self.peek * CGFloat(Self.behind))  // always the full stack's room, so nothing under it moves as it fills
        .animation(still ? .easeInOut(duration: DS.Duration.fast) : .timingCurve(e.0, e.1, e.2, e.3, duration: DS.Duration.drawer), value: order)
    }
    private func face(_ s: Step) -> some View {
        let r = RoundedRectangle(cornerRadius: DS.Radius.lg)
        let (icon, tint): (String, Color) = switch s.state {
        case .done: ("done", dim)
        case .running: ("working", working)
        case .failed: ("crashed", crashedInk)
        case .noResult: ("ring", dim)
        }
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                Image(ds: icon, size: iconSize(DS.TypeRole.body.size)).foregroundColor(tint).modifier(Spin(active: s.isRunning))
                    .accessibilityLabel(s.state.label)
                Text(s.title).font(ui(DS.TypeRole.strong)).foregroundColor(fg).lineLimit(1)
                Spacer(minLength: DS.Space.s4)
                if s.isNoResult { Text("no result").font(ui(DS.TypeRole.caption)).foregroundColor(dim).accessibilityHidden(true) }
                Text(fmt(max(0, (s.end ?? now).timeIntervalSince(s.start)))).font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim)
            }
            if !s.detail.isEmpty || !s.out.isEmpty {
                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    if !s.detail.isEmpty { Text(s.detail).font(ds(DS.TypeRole.code, mono: true)).foregroundColor(fg).lineLimit(s.out.isEmpty ? 2 : 1) }
                    if !s.out.isEmpty { Text(s.out).font(ds(DS.TypeRole.code, mono: true)).foregroundColor(dim).lineLimit(s.detail.isEmpty ? 2 : 1) }
                }
                .padding(DS.Space.s8).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(state(DS.Palette.bgSunken)))
            } else {
                Spacer(minLength: 0)
            }
        }
        .padding(DS.Space.s12).frame(height: Self.face)
        .background(r.fill(state(DS.Palette.bgRaised))).overlay(r.strokeBorder(state(DS.Palette.borderDefault)))
        .textSelection(.enabled)
    }
}

/// The run as stops on a line, for steps that ran at the same time: the first lane is the trunk, and each step beside it leaves the
/// trunk above its stop and joins it again below. A click on a stop shows its step.
struct LineMap: View, Looked {
    let steps: [Step], start: Date, now: Date
    @Binding var picked: Int?
    var onPick: (() -> Void)? = nil
    @Environment(\.accessibilityReduceMotion) private var sysStill
    @Environment(\.reduceMotionOverride) private var stillOverride
    private var still: Bool { stillOverride ?? sysStill }
    private static let shown = 7, lane: CGFloat = 14, stop: CGFloat = 10
    private var scale: CGFloat { fontSize / 13 }
    private var row: CGFloat { (28 * scale).rounded() }

    var body: some View {
        let bars = stepBars(steps, start: start, now: now), rows = Array(bars.suffix(Self.shown)), e = DS.Easing.drawer
        let track = Self.stop / 2 + 2, inset = track * 2 + CGFloat(rows.map(\.lane).max() ?? 0) * Self.lane + DS.Space.s8
        VStack(alignment: .leading, spacing: 0) {
            if bars.count > rows.count { Text("\(bars.count - rows.count) earlier").font(ui(DS.TypeRole.caption)).foregroundColor(dim).padding(.leading, inset).padding(.bottom, DS.Space.s4) }
            ForEach(rows, id: \.step) { b in
                Button {
                    picked = picked == b.step ? nil : b.step
                    if picked != nil { onPick?() }
                } label: { stopRow(b.step).padding(.leading, inset).frame(height: row).contentShape(Rectangle()) }
                    .buttonStyle(.plain)
                    .transition(still ? .identity : .offset(y: -DS.Space.s8).combined(with: .opacity))
            }
        }
        .background(alignment: .bottomLeading) { rails(rows, track: track).frame(width: inset, height: row * CGFloat(rows.count)) }
        .background(UITestTag(id: "runLine"))
        .onExitCommand { if picked != nil { picked = nil } }
        .animation(still ? nil : .timingCurve(e.0, e.1, e.2, e.3, duration: DS.Duration.drawer), value: steps.count)
    }
    private func stopRow(_ i: Int) -> some View {
        let s = steps[i]
        return HStack(spacing: DS.Space.s8) {
            Text(s.title).font(ui(s.isRunning ? DS.TypeRole.strong : DS.TypeRole.body)).foregroundColor(s.ok == false ? crashedInk : fg).lineLimit(1).layoutPriority(1)
            Text(s.out.isEmpty && s.isNoResult ? "no result" : s.out).font(ds(DS.TypeRole.caption, mono: true)).foregroundColor(dim).lineLimit(1)
            Spacer(minLength: DS.Space.s4)
            Text(fmt(max(0, (s.end ?? now).timeIntervalSince(s.start)))).font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim).fixedSize()
        }
        .padding(.horizontal, DS.Space.s4)
        .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(picked == i ? state(DS.Palette.bgSunken) : .clear).padding(.vertical, 2))
        .accessibilityElement(children: .combine).accessibilityValue(s.state.label)
    }
    private func rails(_ rows: [StepBar], track: CGFloat) -> some View {
        let h = row, steps = steps, rail = state(DS.Palette.borderHover), ground = page
        let ink = rows.map { b in steps[b.step].isRunning ? state(DS.Palette.statusWorkingSolid) : steps[b.step].ok == false ? crashed : dim }
        return SwiftUI.Canvas { g, size in
            let x = { (lane: Int) in track + CGFloat(lane) * Self.lane }, y = { (i: Int) in (CGFloat(i) + 0.5) * h }
            var line = Path()
            line.move(to: CGPoint(x: x(0), y: rows.first?.lane == 0 && rows.first?.step == 0 ? y(0) : 0))
            line.addLine(to: CGPoint(x: x(0), y: rows.last?.lane == 0 ? y(rows.count - 1) : size.height))
            for (i, b) in rows.enumerated() where b.lane > 0 {
                let on = CGPoint(x: x(b.lane), y: y(i)), off = h * 0.8
                line.move(to: CGPoint(x: x(0), y: on.y - off))
                line.addCurve(to: on, control1: CGPoint(x: x(0), y: on.y - off * 0.3), control2: CGPoint(x: on.x, y: on.y - off * 0.7))
                if !steps[b.step].isRunning && i < rows.count - 1 {  // over: back to the trunk; one still going has no way back yet
                    line.addCurve(to: CGPoint(x: x(0), y: on.y + off), control1: CGPoint(x: on.x, y: on.y + off * 0.7), control2: CGPoint(x: x(0), y: on.y + off * 0.3))
                }
            }
            g.stroke(line, with: .color(rail), style: StrokeStyle(lineWidth: 2, lineCap: .round))
            for (i, b) in rows.enumerated() {
                let s = steps[b.step]
                let box = CGRect(x: x(b.lane) - Self.stop / 2, y: y(i) - Self.stop / 2, width: Self.stop, height: Self.stop)
                g.fill(Path(ellipseIn: box), with: .color(s.isRunning ? ink[i] : ground))
                if s.isNoResult {
                    g.stroke(Path(ellipseIn: box.insetBy(dx: 1, dy: 1)), with: .color(ink[i]), style: StrokeStyle(lineWidth: 1.5, dash: [2, 2]))
                } else {
                    g.stroke(Path(ellipseIn: box.insetBy(dx: 1, dy: 1)), with: .color(ink[i]), lineWidth: 2)
                }
            }
        }.accessibilityHidden(true)
    }
}

/// The screens a run has read, each session's newest reading, in the order it first read them.
func screensSeen(_ steps: [Step]) -> [AgentScreen] {
    var seen: [AgentScreen] = []
    for s in steps.flatMap({ $0.screens ?? [] }) {
        if let i = seen.firstIndex(where: { $0.id == s.id }) { seen[i] = s } else { seen.append(s) }
    }
    return seen
}

/// The agent's screen a reply's own question is about: the one that asks, in a workspace the question names (`about`, its hexes). Two
/// that fit show neither: another agent's question right over the reply's buttons would read as what they answer.
func screenAsked(_ steps: [Step], about rows: [String], _ pucks: [[String: Any]]) -> AgentScreen? {
    let hits = screensSeen(steps).filter { s in !s.ask.isEmpty && (consolePuck(s.id, pucks)?["name"] as? String).map(rows.contains) == true }
    return hits.count == 1 ? hits[0] : nil
}

/// How far a look has come in: the windows that are up, or how settled the dots are. (@State would break the CLT build.)
final class CameIn: ObservableObject {
    @Published var at: CGFloat
    init(_ at: CGFloat) { self.at = at }
}

/// The agents' screens Chief read, as small windows that come up one by one; one that asks the user something opens large, under the
/// others. A click opens that terminal. Still captures: the rows the step printed, never a live terminal.
struct ScreenWindows: View, Looked {
    let screens: [AgentScreen], c: Core
    @StateObject private var up: CameIn  // how many have come up
    @Environment(\.accessibilityReduceMotion) private var sysStill
    @Environment(\.reduceMotionOverride) private var stillOverride
    private var still: Bool { stillOverride ?? sysStill }
    private static let most = 6
    private var scale: CGFloat { fontSize / 13 }
    private let nested: Bool
    /// `nested`: in the card of the reply's own question, which has the edge: all there from the start, with no card of their own.
    init(screens: [AgentScreen], c: Core, nested: Bool = false) { self.screens = screens; self.c = c; self.nested = nested; _up = StateObject(wrappedValue: CameIn(nested ? CGFloat(screens.count) : 0)) }

    var body: some View {
        let asks = screens.filter { !$0.ask.isEmpty }, rest = Array(screens.filter { $0.ask.isEmpty }.suffix(max(0, Self.most - asks.count)))
        let order = rest + asks, e = DS.Easing.out
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            if !rest.isEmpty {
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 150 * scale), spacing: DS.Space.s8)], spacing: DS.Space.s8) {
                    ForEach(rest) { window($0, at: order.firstIndex(of: $0) ?? 0, of: order.count) }
                }
            }
            ForEach(asks) { window($0, at: order.firstIndex(of: $0) ?? 0, of: order.count) }
        }
        .animation(still ? nil : .timingCurve(e.0, e.1, e.2, e.3, duration: DS.Duration.slow), value: up.at)
        .task(id: order.count) {
            if still { up.at = CGFloat(order.count) }
            while up.at < CGFloat(order.count) {
                up.at += 1
                do { try await Task.sleep(for: .milliseconds(240)) } catch { return }
            }
        }
    }
    private func window(_ s: AgentScreen, at i: Int, of all: Int) -> some View {
        let asks = !s.ask.isEmpty, shown = i < Int(up.at) || still, r = RoundedRectangle(cornerRadius: DS.Radius.md)
        let puck = consolePuck(s.id, c.pucks), name = puck?["name"] as? String ?? (s.opens ? s.id : "Terminal \(s.id)")
        let rows = s.text.components(separatedBy: "\n").suffix(asks ? 8 : 4).joined(separator: "\n")
        let card = VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s4) {
                Image(ds: asks ? "needs" : "terminal", size: iconSize(DS.TypeRole.label.size)).foregroundColor(asks ? needsInk : dim)
                Text(name).font(ui(DS.TypeRole.label)).foregroundColor(fg).lineLimit(1).truncationMode(.middle)
            }
            if asks { Text(s.ask).font(ui(DS.TypeRole.strong)).foregroundColor(needsInk).lineLimit(3).multilineTextAlignment(.leading) }
            Text(rows).font(ds(DS.TypeRole.caption, mono: true)).foregroundColor(sub).lineLimit(asks ? 8 : 4).multilineTextAlignment(.leading)
                .padding(DS.Space.s8).frame(maxWidth: .infinity, minHeight: (asks ? 0 : 72) * scale, alignment: .topLeading)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(state(DS.Palette.bgSunken)))
        }
        .padding(nested ? 0 : DS.Space.s8).frame(maxWidth: .infinity, alignment: .leading)
        .background(r.fill(nested ? .clear : state(asks ? DS.Palette.statusNeedsBg : DS.Palette.bgRaised)))
        .overlay(r.strokeBorder(nested ? .clear : state(asks ? DS.Palette.statusNeedsBorder : i == Int(up.at) - 1 && Int(up.at) < all ? DS.Palette.statusWorkingSolid : DS.Palette.borderDefault)))
        .contentShape(r)
        return Group {
            if s.opens {
                Button { c.openConsole(s.id) } label: { card }.buttonStyle(.plain).help("Open \(name)'s terminal").accessibilityHint("Opens its terminal")
            } else { card.accessibilityElement() }  // only a picture: no button for the keys or VoiceOver either
        }
        .background(UITestTag(id: !s.opens ? "runPane" : asks ? "runAsk" : "runWindow"))
        .opacity(shown ? 1 : 0).scaleEffect(shown ? 1 : 0.96)
        .accessibilityLabel(asks ? "\(name) asks: \(s.ask)" : "\(name)'s screen")
    }
}

/// One grid dot coordinate (`0..<cols`, `0..<rows`) in `DotField`.
struct DotCell: Equatable { let col: Int, row: Int }

/// Grid geometry for `DotField`: dots `step` apart, centred inside `size`.
struct DotGrid: Equatable {
    static let step: CGFloat = 14
    let cols: Int, rows: Int, left: CGFloat, top: CGFloat
    init(size: CGSize) {
        cols = max(0, Int(size.width / Self.step))
        rows = max(0, Int(size.height / Self.step))
        left = (size.width - CGFloat(cols - 1) * Self.step) / 2
        top = (size.height - CGFloat(rows - 1) * Self.step) / 2
    }
    var count: Int { cols * rows }
    func point(col: Int, row: Int) -> CGPoint {
        CGPoint(x: left + CGFloat(col) * Self.step, y: top + CGFloat(row) * Self.step)
    }
    func point(_ cell: DotCell) -> CGPoint {
        guard cols > 0, rows > 0 else { return .zero }
        return point(col: min(max(0, cell.col), cols - 1), row: min(max(0, cell.row), rows - 1))
    }
    func cell(index: Int) -> DotCell {
        guard cols > 0 else { return DotCell(col: 0, row: 0) }
        return DotCell(col: index % cols, row: index / cols)
    }
}

/// One expanding blue wave emitted from a picked dot at `startTime`.
struct DotRing: Equatable {
    let cycle: Int, cell: DotCell, origin: CGPoint, startTime: TimeInterval
}

/// Picks a random starting dot when `DotField` starts and a fresh dot on each new wave cycle.
/// Injectable `pick` (`(Int) -> Int`, returning `0..<count`) makes the origin sequence deterministic in tests.
final class DotFieldWave: ObservableObject {
    static let speed: Double = 2.4
    static let period: TimeInterval = 2 * .pi / speed
    static let wavelengthScale: CGFloat = 22
    static let yStretch: CGFloat = 1.6

    private let pick: (Int) -> Int
    private var startedAt: Date?
    private var origins: [Int: DotCell] = [:]
    private var lastPicked: DotCell?

    init(pick: @escaping (Int) -> Int = { Int.random(in: 0..<$0) }) {
        self.pick = pick
    }

    /// Seconds elapsed since this animation started, anchored on the first frame's clock.
    func elapsed(at now: Date) -> TimeInterval {
        if startedAt == nil { startedAt = now }
        return max(0, now.timeIntervalSince(startedAt ?? now))
    }

    /// Selects a dot index in `0..<count`, avoiding `excluding` when there is more than one dot.
    static func pickIndex(count: Int, excluding prev: Int?, using pick: (Int) -> Int) -> Int {
        guard count > 0 else { return 0 }
        if let prev, (0..<count).contains(prev), count > 1 {
            let span = count - 1
            let raw = ((pick(span) % span) + span) % span
            return raw >= prev ? raw + 1 : raw
        }
        return ((pick(count) % count) + count) % count
    }

    /// Returns (and caches) the origin dot for `cycle` within `grid`.
    func origin(forCycle cycle: Int, in grid: DotGrid) -> DotCell {
        if let existing = origins[cycle] { return existing }
        guard grid.count > 0 else { return DotCell(col: 0, row: 0) }
        let prevCell = origins[cycle - 1] ?? lastPicked
        let prevIndex: Int? = prevCell.map { c in
            min(c.row, grid.rows - 1) * grid.cols + min(c.col, grid.cols - 1)  // where it's drawn now, after a resize too
        }
        let idx = Self.pickIndex(count: grid.count, excluding: prevIndex, using: pick)
        let cell = grid.cell(index: idx)
        origins[cycle] = cell
        lastPicked = cell
        return cell
    }

    /// Active cycle indices whose expanding waves can reach `size` at `elapsed`.
    static func activeCycleRange(at elapsed: TimeInterval, size: CGSize) -> ClosedRange<Int> {
        let t = max(0, elapsed)
        let maxFar = hypot(size.width, size.height * yStretch)
        let maxCycle = max(0, Int(floor((t + period / 4) / period)))
        let minRaw = Int(floor((t - (Double(maxFar / wavelengthScale) + .pi / 2) / speed) / period))
        let minCycle = max(0, min(maxCycle, minRaw))
        return minCycle...maxCycle
    }

    /// Expanding rings currently crossing `grid` at `elapsed`, pruning finished cycles (keeping cycle 0 for Reduce Motion).
    func activeRings(at elapsed: TimeInterval, in grid: DotGrid, size: CGSize) -> [DotRing] {
        guard grid.count > 0 else { return [] }
        let range = Self.activeCycleRange(at: elapsed, size: size)
        let rings = range.map { k -> DotRing in
            let cell = origin(forCycle: k, in: grid)
            return DotRing(cycle: k, cell: cell, origin: grid.point(cell), startTime: Double(k) * Self.period)
        }
        if origins.count > rings.count + 1 {
            origins = origins.filter { $0.key == 0 || $0.key >= range.lowerBound }
        }
        return rings
    }

    /// Wave intensity (`0...1`) at `point` from active expanding `rings` at `elapsed`.
    static func intensity(at point: CGPoint, elapsed: TimeInterval, rings: [DotRing]) -> Double {
        let t = max(0, elapsed)
        var restFactor = 1.0
        for ring in rings {
            let far = hypot(point.x - ring.origin.x, (point.y - ring.origin.y) * yStretch)  // taller than round: the field is low and wide, and only the curve makes it a ring
            let theta = Double(far / wavelengthScale) - (t - ring.startTime) * speed
            if abs(theta) < .pi / 2 {
                let wk = pow(cos(theta), 3)
                restFactor *= (1 - wk)
            }
        }
        return 1 - restFactor
    }

    /// Static wave intensity (`0...1`) under Reduce Motion: concentric rings around the starting dot.
    static func staticIntensity(at point: CGPoint, origin: CGPoint) -> Double {
        let far = hypot(point.x - origin.x, (point.y - origin.y) * yStretch)
        return pow(max(0, cos(Double(far / wavelengthScale))), 3)
    }
}

/// Dots a slow wave goes through while Chief thinks, before its first step: as tall as the card stack that takes its place.
struct DotField: View, Looked {
    let dark: Bool
    @StateObject private var wave: DotFieldWave  // not @State: see Config.swift
    @Environment(\.accessibilityReduceMotion) private var sysStill
    @Environment(\.reduceMotionOverride) private var stillOverride
    private var still: Bool { stillOverride ?? sysStill }
    init(dark: Bool, pick: @escaping (Int) -> Int = { Int.random(in: 0..<$0) }) {
        self.dark = dark
        _wave = StateObject(wrappedValue: DotFieldWave(pick: pick))
    }
    var body: some View {
        let rest = Color(DS.Palette.borderHover, dark: dark), lit = Color(DS.Palette.statusWorkingSolid, dark: dark)
        Group {
            // ponytail: 20 redraws a second of one canvas, only before the first step
            if still { field(0, rest, lit, still: true) }
            else { TimelineView(.animation(minimumInterval: 1 / 20)) { ctx in field(wave.elapsed(at: ctx.date), rest, lit, still: false) } }
        }
        .frame(height: CardStack.height).accessibilityElement().accessibilityLabel("Thinking")
    }
    private func field(_ t: TimeInterval, _ rest: Color, _ lit: Color, still: Bool) -> some View {
        SwiftUI.Canvas { g, size in
            let grid = DotGrid(size: size)
            guard grid.count > 0 else { return }
            let startOrigin = still ? grid.point(wave.origin(forCycle: 0, in: grid)) : .zero
            let rings = still ? [] : wave.activeRings(at: t, in: grid, size: size)
            for i in 0..<grid.cols {
                for j in 0..<grid.rows {
                    let p = grid.point(col: i, row: j)
                    let w = still ? DotFieldWave.staticIntensity(at: p, origin: startOrigin) : DotFieldWave.intensity(at: p, elapsed: t, rings: rings)
                    let r = 1.25 + 1.5 * w, dot = Path(ellipseIn: CGRect(x: p.x - r, y: p.y - r, width: r * 2, height: r * 2))
                    g.fill(dot, with: .color(rest))
                    if w > 0.05 { g.fill(dot, with: .color(lit.opacity(w))) }
                }
            }
        }
    }
}

/// `[count: 12 open PRs]` as its number and its words; nil unless it starts with one of up to four digits.
func dotCount(_ s: String) -> (n: String, words: String)? {
    let n = String(s.prefix { "0123456789".contains($0) }), words = s.dropFirst(n.count)
    guard (1...4).contains(n.count), words.first == " " || words.isEmpty else { return nil }
    return (n, words.trimmingCharacters(in: .whitespaces))
}

/// A reply's count for its dots, and the prose under them: none when the count is all it said, as the dots have its words beside them.
func dotAnswer(_ said: String, count: String?) -> (dots: (n: String, words: String)?, prose: String) {
    guard let count, let n = dotCount(count) else { return (nil, said) }
    return (n, said == count ? "" : said)
}

/// A number in dots, 5 by 7 to a digit; `settled` 0…1 brings them in from around it.
struct DotDigits: Shape {
    let n: String
    var settled: CGFloat
    static let step: CGFloat = 7
    var animatableData: CGFloat { get { settled } set { settled = newValue } }
    /// Each digit's rows, a bit to a dot, the leftmost the highest.
    static let rows: [[Int]] = [[14, 17, 19, 21, 25, 17, 14], [4, 12, 4, 4, 4, 4, 14], [14, 17, 1, 2, 4, 8, 31], [31, 2, 4, 2, 1, 17, 14], [2, 6, 10, 18, 31, 2, 2],
                                [31, 16, 30, 1, 1, 17, 14], [6, 8, 16, 30, 17, 17, 14], [31, 1, 2, 4, 8, 8, 8], [14, 17, 17, 14, 17, 17, 14], [14, 17, 17, 15, 1, 2, 12]]
    static func width(_ n: String) -> CGFloat { (CGFloat(n.count) * 6 - 1) * step }
    func path(in box: CGRect) -> Path {
        var p = Path()
        for (d, ch) in n.enumerated() {
            for (j, bits) in Self.rows[ch.wholeNumberValue ?? 0].enumerated() {
                for i in 0..<5 where bits >> (4 - i) & 1 == 1 {
                    let to = CGPoint(x: (CGFloat(d * 6 + i) + 0.5) * Self.step, y: (CGFloat(j) + 0.5) * Self.step)
                    let a = CGFloat((d * 35 + j * 5 + i) * 137) * .pi / 180, away = 26 * (1 - settled), r = Self.step * (0.2 + 0.2 * settled)
                    p.addEllipse(in: CGRect(x: box.minX + to.x + cos(a) * away - r, y: box.minY + to.y + sin(a) * away - r, width: r * 2, height: r * 2))
                }
            }
        }
        return p
    }
}

/// A reply that is one count: its number in dots, its words beside it. The dots come together once, when the reply lands.
struct DotCount: View, Looked {
    let n: String, words: String
    @StateObject private var settled: CameIn
    @Environment(\.accessibilityReduceMotion) private var sysStill
    @Environment(\.reduceMotionOverride) private var stillOverride
    private var still: Bool { stillOverride ?? sysStill }
    init(n: String, words: String, fresh: Bool) { self.n = n; self.words = words; _settled = StateObject(wrappedValue: CameIn(fresh ? 0 : 1)) }
    var body: some View {
        let e = DS.Easing.out
        HStack(spacing: DS.Space.s16) {
            DotDigits(n: n, settled: still ? 1 : settled.at).fill(fg).frame(width: DotDigits.width(n), height: 7 * DotDigits.step)
            Text(words).font(ui(DS.TypeRole.title)).foregroundColor(fg).lineLimit(2)
        }
        .padding(.vertical, DS.Space.s4)
        .accessibilityElement().accessibilityLabel("\(n) \(words)")
        .onAppear { withAnimation(.timingCurve(e.0, e.1, e.2, e.3, duration: 0.4)) { settled.at = 1 } }
    }
}
