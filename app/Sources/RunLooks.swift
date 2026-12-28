import SwiftUI

// MARK: how a run shows its steps (§10.17): a card stack, or a time strip once a step runs long

/// The look a run's steps take. It's read off the steps alone, and a step only ever gets longer, so a run never goes back to the stack.
enum RunLook: String {
    case stack, strip
    static let long: TimeInterval = 20  // a step past this: how long it's taking says more than a card would
    static let record: TimeInterval = 30  // a run past this keeps a slim strip, under the stack and then under its reply
    static func of(_ steps: [Step], now: Date) -> RunLook {
        steps.contains { ($0.end ?? now).timeIntervalSince($0.start) > long } ? .strip : .stack
    }
}

/// One step on the strip: its place in the run in seconds, and its lane (steps that run at once sit under each other).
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

/// The seconds the strip's width stands for: some room ahead of the playhead while the run goes, all of it once it's over.
func stripSpan(_ elapsed: TimeInterval, running: Bool) -> TimeInterval { running ? max(20, elapsed * 1.12) : max(1, elapsed) }

/// The step under a click: the nearest bar within `slop` seconds (a quick step's bar is a few points wide), in that lane first
/// and then in the closest one (a slim strip's lanes are too thin to aim at).
func barHit(_ bars: [StepBar], at t: TimeInterval, lane: Int, slop: TimeInterval) -> Int? {
    bars.map { (step: $0.step, off: abs($0.lane - lane), d: max($0.from - t, t - $0.to, 0)) }
        .filter { $0.d <= slop }.min { ($0.off, $0.d) < ($1.off, $1.d) }?.step
}

/// The step picked on a time strip, under it. The chat scrolls just enough to show it: at the bottom it would open out of sight.
struct PickedStep: View {
    let c: Core, s: Step, now: Date, n: Int
    private var place: String { "picked-\(s.id)" }
    var body: some View {
        StepRow(s: s, now: now, current: false, n: n).padding(.horizontal, -DS.Space.s12)
            .background(UITestTag(id: "runStep"))
            .id(place)
            .onAppear { c.stepInView = place }
            .onDisappear { if c.stepInView == place { c.stepInView = nil } }
    }
}

/// A run's steps as bars as long as they took. A click, or ← → with the keys on it, picks one; its owner shows that step.
/// Full while a step runs long: titles in the bars and a time scale. Slim: the record under the stack and a reply.
struct TimeStrip: View, Looked {
    let steps: [Step], start: Date
    var end: Date? = nil  // nil: still running
    var now = Date()  // the run's once-a-second clock: all that moves the strip under Reduce Motion
    var slim = false
    @Binding var picked: Int?
    @Environment(\.accessibilityReduceMotion) private var still

    private var scale: CGFloat { fontSize / 13 }
    private var barH: CGFloat { slim ? 10 : DS.Layout.controlHeightMd * scale }
    private var height: CGFloat { slim ? DS.Layout.hitTargetMin : barH + DS.Space.s4 + DS.TypeRole.caption.line * scale }
    private var top: CGFloat { slim ? (height - barH) / 2 : 0 }

    var body: some View {
        GeometryReader { g in
            Group {
                // ponytail: 20 redraws a second of one canvas, only while the run goes; raise it if the playhead looks stepped
                if end == nil && !still { TimelineView(.animation(minimumInterval: 1 / 20)) { ctx in canvas(ctx.date) } }
                else { canvas(end ?? now) }
            }
            .contentShape(Rectangle())
            .onTapGesture { p in
                let at = end ?? Date(), bars = stepBars(steps, start: start, now: at), lanes = CGFloat((bars.map(\.lane).max() ?? 0) + 1)
                let perPoint = stripSpan(at.timeIntervalSince(start), running: end == nil) / max(1, g.size.width)
                let lane = min(lanes - 1, max(0, ((p.y - top) / (barH / lanes)).rounded(.down)))
                let hit = barHit(bars, at: p.x * perPoint, lane: Int(lane), slop: 12 * perPoint)
                picked = hit == picked ? nil : hit
            }
        }
        .frame(height: height)
        .focusable(interactions: .activate)
        .allowsWindowActivationEvents(true)  // as a button does: the click that brings the window forward also picks
        .background(UITestTag(id: "runStrip"))
        .onMoveCommand { d in if d == .left { move(-1) } else if d == .right { move(1) } }
        .accessibilityElement().accessibilityLabel("Steps over time")
        .accessibilityValue(picked.flatMap { steps.indices.contains($0) ? "Step \($0 + 1) of \(steps.count): \(steps[$0].title)" : nil } ?? "\(steps.count) step\(steps.count == 1 ? "" : "s")")
        .accessibilityAdjustableAction { move($0 == .increment ? 1 : -1) }
    }

    private func move(_ by: Int) {
        guard !steps.isEmpty else { return }
        picked = min(steps.count - 1, max(0, picked.map { $0 + by } ?? (by > 0 ? 0 : steps.count - 1)))
    }

    private func canvas(_ at: Date) -> some View {
        let bars = stepBars(steps, start: start, now: at), lanes = CGFloat((bars.map(\.lane).max() ?? 0) + 1)
        let elapsed = max(0, at.timeIntervalSince(start)), span = stripSpan(elapsed, running: end == nil)
        let track = mono ? card : state(DS.Palette.bgSunken), rest = mono ? dim : state(DS.Palette.fgFaint), live = mono ? fg : state(DS.Palette.statusWorkingSolid)
        let bad = crashed, ink = fg, note = dim, onLive = mono ? page : state(DS.Palette.statusWorkingOnSolid), onBad = mono ? page : state(DS.Palette.statusCrashedOnSolid)
        let onRest = mono ? page : lk.dark ? Color.black : fg  // on fgFaint, white falls short of 4.5:1 in both appearances
        let label = ui(DS.TypeRole.labelSm), tick = ui(DS.TypeRole.caption).monospacedDigit()
        let round: CGFloat = mono ? 0 : slim ? 3 : DS.Radius.xs, barH = barH, top = top, slim = slim, picked = picked, steps = steps, running = end == nil
        return SwiftUI.Canvas { g, size in  // the app has a Canvas of its own
            let k = size.width / span, gap: CGFloat = lanes > 1 ? 1 : 0, h = (barH - gap * (lanes - 1)) / lanes
            g.fill(Path(roundedRect: CGRect(x: 0, y: top, width: size.width, height: barH), cornerRadius: round), with: .color(track))
            for b in bars {
                let s = steps[b.step], w = max(4, (b.to - b.from) * k - 2)
                let box = CGRect(x: min(b.from * k, size.width - w), y: top + CGFloat(b.lane) * (h + gap), width: w, height: h)
                let shape = Path(roundedRect: box, cornerRadius: min(round, h / 3, w / 3))
                g.fill(shape, with: .color(s.ok == false ? bad : s.ok == nil && running ? live : rest))
                if b.step == picked { g.stroke(Path(roundedRect: box.insetBy(dx: -1, dy: -1), cornerRadius: min(round, h / 3, w / 3) + 1), with: .color(ink), lineWidth: 1.5) }
                if !slim && lanes == 1 && w > 64 {
                    var c = g
                    c.clip(to: Path(box.insetBy(dx: 6, dy: 0)))
                    c.draw(Text(s.title).font(label).foregroundColor(s.ok == false ? onBad : s.ok == nil && running ? onLive : onRest), at: CGPoint(x: box.minX + 8, y: box.midY), anchor: .leading)
                }
            }
            if running { g.fill(Path(CGRect(x: min(size.width - 2, elapsed * k), y: top - (slim ? 2 : 0), width: 2, height: barH + (slim ? 4 : 0))), with: .color(ink)) }
            guard !slim else { return }
            let every = [5.0, 15, 30, 60, 120, 300, 600, 1800, 3600].first { $0 * k >= 56 } ?? 7200
            for t in stride(from: 0, to: span, by: every) {
                let text = g.resolve(Text(fmt(t)).font(tick).foregroundColor(note)), w = text.measure(in: size).width
                if t * k + w <= size.width { g.draw(text, at: CGPoint(x: t * k, y: size.height), anchor: .bottomLeading) }
            }
        }
    }
}

/// The run's steps as a stack: the step going now in front, the finished ones pushed back behind it.
struct CardStack: View, Looked {
    let steps: [Step], now: Date
    @Environment(\.accessibilityReduceMotion) private var still
    private static let peek: CGFloat = 8, behind = 3
    private var scale: CGFloat { fontSize / 13 }

    /// Steps back to front: finished ones, then those still going (a parallel step that ends first slides behind the other).
    static func order(_ steps: [Step]) -> [Int] {
        Array((steps.indices.filter { steps[$0].ok != nil } + steps.indices.filter { steps[$0].ok == nil }).suffix(behind + 1))
    }
    var body: some View {
        let order = Self.order(steps), e = DS.Easing.drawer
        ZStack(alignment: .top) {
            ForEach(order, id: \.self) { i in
                let d = CGFloat(order.count - 1 - (order.firstIndex(of: i) ?? 0))
                face(steps[i])
                    .scaleEffect(1 - 0.045 * d, anchor: .top).offset(y: -Self.peek * d).zIndex(-Double(d))
                    .accessibilityHidden(d > 0).allowsHitTesting(d == 0)
                    .transition(.asymmetric(insertion: .offset(y: 40).combined(with: .opacity), removal: .opacity))
            }
        }
        .padding(.top, Self.peek * CGFloat(Self.behind))  // always the full stack's room, so nothing under it moves as it fills
        .animation(still ? nil : .timingCurve(e.0, e.1, e.2, e.3, duration: DS.Duration.drawer), value: order)
    }
    private func face(_ s: Step) -> some View {
        let st = s.ok == true ? 0 : s.ok == nil ? 1 : 2, r = RoundedRectangle(cornerRadius: DS.Radius.lg)
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                Image(ds: ["done", "working", "crashed"][st], size: iconSize(DS.TypeRole.body.size)).foregroundColor([dim, working, crashedInk][st]).modifier(Spin(active: st == 1))
                    .accessibilityLabel(["Done", "Running", "Failed"][st])
                Text(s.title).font(ui(DS.TypeRole.strong)).foregroundColor(fg).lineLimit(1)
                Spacer(minLength: DS.Space.s4)
                Text(fmt(max(0, (s.end ?? now).timeIntervalSince(s.start)))).font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim)
            }
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                if !s.detail.isEmpty { Text(s.detail).font(ds(DS.TypeRole.code, mono: true)).foregroundColor(fg).lineLimit(s.out.isEmpty ? 2 : 1) }
                if !s.out.isEmpty { Text(s.out).font(ds(DS.TypeRole.code, mono: true)).foregroundColor(dim).lineLimit(s.detail.isEmpty ? 2 : 1) }
            }
            .padding(DS.Space.s8).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(state(DS.Palette.bgSunken)))
        }
        .padding(DS.Space.s12).frame(height: 108 * scale)
        .background(r.fill(state(DS.Palette.bgRaised))).overlay(r.strokeBorder(state(DS.Palette.borderDefault)))
        .textSelection(.enabled)
    }
}
