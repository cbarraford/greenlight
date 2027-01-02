import AppKit
import AVFoundation
import Carbon
import Combine
import CoreAudio
import CryptoKit
import Network
import Security
import Speech
import SwiftUI
import UniformTypeIdentifiers
import UserNotifications
import WebKit

/// The Undo toast, over the chat's composer and the voice stage, in the look it sits in.
struct DwimToastBar: View {
    @ObservedObject var dwim: DwimStore
    let l: Look
    var body: some View {
        Group {
            if !dwim.toasts.isEmpty {
                ScrollView(.vertical, showsIndicators: false) {
                    VStack(spacing: DS.Space.s4) { ForEach(dwim.toasts) { t in row(t) } }
                }.frame(maxHeight: 160)
            }
        }.animation(.easeOut(duration: DS.Duration.fast), value: dwim.toast)
    }
    private func row(_ t: DwimToast) -> some View {
        let r = l.id == "phosphor" ? 0 : DS.Radius.md
        return HStack(spacing: DS.Space.s8) {
                if t.pending { ProgressView().controlSize(.mini) }
                else { Image(ds: t.failed ? "needs" : "done", size: iconSize(DS.TypeRole.label.size, scaled: false))
                    .foregroundColor(Color(t.failed ? DS.Palette.statusNeedsFg : DS.Palette.statusDoneFg, dark: l.dark)) }
                Text(t.pending ? "\(t.text) in \(Int(DwimStore.launchGrace)) s" : t.text).font(ds(DS.TypeRole.label)).foregroundColor(hx(l.text))
                    .lineLimit(2).fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 0)
                if t.undoable { action(t) }
            }.padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8).frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: r).fill(hx(l.card))).overlay(RoundedRectangle(cornerRadius: r).stroke(hx(l.line)))
                .accessibilityElement(children: .contain).accessibilityLabel(t.text)
                .transition(.move(edge: .bottom).combined(with: .opacity))
    }
    @ViewBuilder private func action(_ t: DwimToast) -> some View {
        let button = Button(t.undoing ? "Undoing…" : t.pending ? "Cancel" : "Undo") { dwim.undoToast(t.id) }.buttonStyle(.plain)
            .font(ds(DS.TypeRole.label)).foregroundColor(hx(l.link)).disabled(t.undoing)
            .help(t.pending ? "Don't start it" : "Put it back (⇧⌘Z)")
        if dwim.latestUndoableToast?.id == t.id { button.keyboardShortcut("z", modifiers: [.command, .shift]) }
        else { button }
    }
}

// MARK: views

/// Spins a working glyph at the 900ms spinner period while `active` is true; stays still under Reduce Motion.
struct Spin: ViewModifier {
    let active: Bool
    @Environment(\.accessibilityReduceMotion) private var still
    func body(content: Content) -> some View {
        if active && !still {
            TimelineView(.animation) { ctx in
                content.rotationEffect(.degrees(ctx.date.timeIntervalSinceReferenceDate.truncatingRemainder(dividingBy: 0.9) / 0.9 * 360))
            }
        } else {
            content
        }
    }
}

/// One step of a run: its status glyph (§9.4: done, working, crashed), title, the command it ran, and its time.
/// Phosphor prints the state in brackets instead.
struct StepRow: View, Looked {
    let s: Step
    let now: Date
    let current: Bool
    var body: some View {
        let (tag, icon, tint): (String, String, Color) = switch s.state {
        case .done: ("[ok]", "done", dim)
        case .running: ("[..]", "working", working)
        case .failed: ("[!!]", "crashed", crashedInk)
        case .noResult: ("[--]", "ring", dim)
        }
        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
            Group {
                if mono { Text(tag).font(ui(DS.TypeRole.body, s.isRunning ? .bold : .regular)).foregroundColor(s.state == .failed ? crashedInk : s.isNoResult ? dim : fg) }
                else { Image(ds: icon, size: iconSize(DS.TypeRole.body.size)).foregroundColor(tint).modifier(Spin(active: s.isRunning)) }
            }.frame(minWidth: mono ? 32 : DS.Space.s16, alignment: .leading)
                .accessibilityLabel(s.state.label)
            VStack(alignment: .leading, spacing: DS.Space.s2) {
                Text(s.title).font(ui(DS.TypeRole.body, mono && current ? .bold : nil)).foregroundColor(current ? fg : sub)
                if !s.detail.isEmpty {
                    Text(s.detail).font(ds(DS.TypeRole.code, mono: true)).foregroundColor(sub)
                        .lineLimit(2).padding(.horizontal, DS.Space.s4).padding(.vertical, DS.Space.s2)
                        .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(card))
                }
                if !s.out.isEmpty { Text(s.out).font(ui(DS.TypeRole.caption)).foregroundColor(dim).lineLimit(2) }
                if s.isNoResult { Text("no result").font(ui(DS.TypeRole.caption)).foregroundColor(dim).accessibilityHidden(true) }
            }
            Spacer(minLength: DS.Space.s4)
            Text(fmt((s.end ?? now).timeIntervalSince(s.start))).font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(current ? fg : dim)
        }
        .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s4)
        .textSelection(.enabled)
    }
}

let feedClock: DateFormatter = { let f = DateFormatter(); f.dateFormat = "HH:mm:ss"; return f }()

/// A feed line's mark and ink, in the given look colors. Shared by the chat's log and the voice looks' tail.
func feedMark(_ k: FeedLine.Kind, accent: Color, dim: Color, failed: Color, agent: Color, move: Color) -> (String, Color) {
    switch k {
    case .status: return ("·", dim)
    case .call: return ("⏺", accent)
    case .input: return ("↳", dim)
    case .output: return ("⎿", dim)
    case .failed: return ("✕", failed)
    case .think: return ("✻", dim)
    case .said: return ("“", agent)
    case .agent: return ("●", agent)
    case .move: return ("→", move)
    case .action: return ("▸", move)
    }
}

/// Verbose activity's live log, between the conversation and the composer: a header (live dot, filter, follow, Clear, fold)
/// over the newest lines, monospaced. Folded, it's the header and the newest line. Click a long line to read all of it.
struct FeedPanel: View, Looked {
    @ObservedObject var f: Feed
    @ObservedObject var c: Core
    var body: some View {
        let lines = f.shown, live = c.run != nil || c.agents.contains { $0.state == "working" }
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: DS.Space.s8) {
                Button { f.open.toggle() } label: {
                    HStack(spacing: DS.Space.s4) {
                        Image(ds: f.open ? "chevron-down" : "chevron-right", size: iconSize(9), medium: true).frame(width: 10)
                        Image(ds: live ? "working" : "queued", size: iconSize(DS.TypeRole.caption.size)).foregroundColor(live ? working : faint).modifier(Spin(active: live)).accessibilityHidden(true)
                        Text("Live log").font(ui(DS.TypeRole.labelSm))
                    }.contentShape(Rectangle())
                }.buttonStyle(.plain).foregroundColor(sub).accessibilityLabel(f.open ? "Fold the live log" : "Open the live log")
                if f.open {
                    ForEach([nil] + FeedLine.Src.allCases.map { Optional($0) }, id: \.self) { s in
                        Button { f.only = s } label: {
                            Text(s?.rawValue ?? "All").font(ui(DS.TypeRole.caption, f.only == s ? .semibold : .regular))
                                .foregroundColor(f.only == s ? fg : dim).padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s2)
                                .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(f.only == s ? card : .clear))
                        }.buttonStyle(.plain).help(s == nil ? "Everything" : s == .chief ? "\(c.name)'s own turn: calls, their output, thinking" : s == .agents ? "Your workspaces' agents" : "Greenlight's moves and the dashboard's buttons")
                    }
                    Spacer(minLength: 0)
                    Button { f.paused.toggle() } label: { Image(ds: f.paused ? "play" : "pause", size: iconSize(9)) }
                        .buttonStyle(.plain).foregroundColor(dim).help(f.paused ? "Follow the newest line" : "Stop following, to read").accessibilityLabel(f.paused ? "Follow" : "Pause following")
                } else if let l = lines.last {
                    row(l, limit: 1).frame(maxWidth: .infinity, alignment: .leading)
                } else { Spacer(minLength: 0) }
                Button("Clear") { f.clear() }.buttonStyle(.plain).font(ui(DS.TypeRole.caption)).foregroundColor(dim).disabled(f.lines.isEmpty)
            }.padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
            if f.open {
                ScrollViewReader { sv in
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: DS.Space.s4) {
                            if lines.isEmpty {
                                Text(f.only == nil ? "Nothing yet. \(c.name)'s calls, your agents and Greenlight's moves show here as they happen." : "Nothing from \(f.only!.rawValue) yet.")
                                    .font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                            }
                            ForEach(lines) { l in
                                row(l, limit: f.unfolded.contains(l.id) ? nil : l.kind == .think ? 3 : 6)
                                    .onTapGesture { if f.unfolded.contains(l.id) { f.unfolded.remove(l.id) } else { f.unfolded.insert(l.id) } }
                            }
                            Color.clear.frame(height: 1).id("end")
                        }.padding(.horizontal, DS.Space.s12).padding(.bottom, DS.Space.s8)
                    }.frame(height: 190)
                        .onAppear { sv.scrollTo("end", anchor: .bottom) }
                        .onChange(of: lines.last?.id) { if !f.paused { sv.scrollTo("end", anchor: .bottom) } }
                        .onChange(of: lines.last?.text.count) { if !f.paused { sv.scrollTo("end", anchor: .bottom) } }  // thinking grows in place
                }
            }
        }.background(mono ? Color.clear : Color(DS.Palette.bgSunken, dark: lk.dark)).textSelection(.enabled)
    }
    func row(_ l: FeedLine, limit: Int?) -> some View {
        let (m, ink) = feedMark(l.kind, accent: link, dim: dim, failed: crashedInk, agent: working, move: sub)
        let who = l.src == .chief ? fg : l.src == .agents ? working : sub
        return HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
            Text(feedClock.string(from: l.ts)).foregroundColor(faint)
            Text(m).foregroundColor(ink).frame(width: 12, alignment: .center)
            Text("\(Text(l.who).foregroundColor(who).bold()) \(Text(l.text).foregroundColor(l.kind == .think || l.kind == .status ? dim : l.kind == .failed ? crashedInk : fg).italic(l.kind == .think))")
                .lineLimit(limit).truncationMode(.tail).fixedSize(horizontal: false, vertical: true)
        }.font(ds(DS.TypeRole.caption, mono: true).monospacedDigit()).accessibilityElement(children: .combine)
    }
}

/// Verbose activity in a voice look: the log's newest lines under the live line, one line each, in the look's colors.
struct FeedTail: View {
    @ObservedObject var f: Feed
    let n: Int, fg: Color, dim: Color, accent: Color, size: CGFloat
    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) {
            if f.lines.isEmpty { Text("Live log: waiting for activity").foregroundColor(dim) }
            ForEach(f.lines.suffix(n)) { l in
                let (m, ink) = feedMark(l.kind, accent: accent, dim: dim, failed: Color(DS.Palette.statusCrashedFg, dark: isDark), agent: accent, move: accent)
                Text("\(Text(m).foregroundColor(ink)) \(Text(l.who).foregroundColor(fg).bold()) \(Text(l.text.split(separator: "\n").first.map(String.init) ?? "").foregroundColor(l.kind == .think || l.kind == .status ? dim : fg))")
                    .lineLimit(1).truncationMode(.tail)
            }
        }.font(sys(size: size, design: .monospaced)).frame(maxWidth: .infinity, alignment: .leading).accessibilityElement(children: .combine)
    }
}

/// The run in progress: a status line with the clock and Stop, the steps, and the reply as it streams.
/// Default (§10.17): dots before the first step, then the look the steps call for (RunLooks.swift); Phosphor: a dashed box,
/// brackets, a hash bar and the steps as a list.
struct RunCard: View, Looked {
    @ObservedObject var r: Run
    @ObservedObject var c: Core
    @ObservedObject var clock: Core.RunClock
    init(r: Run, c: Core) { self.r = r; self.c = c; _clock = ObservedObject(wrappedValue: c.runClock) }
    var body: some View {
        let look = RunLook.of(r.steps, now: c.now, mono: mono)
        VStack(alignment: .leading, spacing: mono ? DS.Space.s8 : DS.Space.s12) {
            if mono { label; framed(VStack(alignment: .leading, spacing: DS.Space.s12) { head(look); bar; steps(look) }) }
            else {
                head(look)
                if r.thinks { DotField().id(r.id) } else if r.steps.isEmpty { bar } else { steps(look) }
            }
            if !r.live.isEmpty { liveText }
            if c.liveLine { activity }
        }.onChange(of: r.picked) { c.stepInView = r.picked.map { PickedStep.place(r.id, $0) } }
    }
    /// The steps in the run's look. The step picked on the line map goes with it: no other look has a stop to put it away.
    @ViewBuilder func steps(_ look: RunLook) -> some View {
        if look == .line {
            LineMap(steps: r.steps, start: r.start, now: c.now, picked: $r.picked, onPick: { (NSApp.delegate as? App)?.resignDashboardForPickedStep(in: c) })
            if let i = r.picked, r.steps.indices.contains(i) { PickedStep(owner: r.id, s: r.steps[i], now: c.now, n: i) }
        } else if look == .screens { ScreenWindows(screens: screensSeen(r.steps), c: c) }
        else if mono, !r.steps.isEmpty {
            VStack(spacing: 0) {
                ForEach(Array(r.steps.enumerated()), id: \.element.id) { i, s in
                    StepRow(s: s, now: c.now, current: i == r.steps.count - 1 && s.isRunning)
                }
            }.padding(.horizontal, -DS.Space.s12)  // the rows carry their own inset (for MsgView's list); line them up with the head
                .padding(.top, DS.Space.s8)
                .overlay(alignment: .top) { HLine().stroke(line, style: StrokeStyle(lineWidth: 1, dash: [4, 3])).frame(height: 1) }
                .background(UITestTag(id: "runList"))
        } else if !mono { CardStack(steps: r.steps, now: c.now).background(UITestTag(id: "runStack")) }
    }
    var activity: some View { Activity(c: c, r: r, fg: fg, dim: dim, accent: mono ? fg : working, size: DS.TypeRole.label.size, call: mono) }  // the default look names the step itself
    var state: String { r.stopping ? "stopping" : "working" }
    /// Phosphor's prompt and [working] over its box.
    var label: some View {
        Text("\(Text("\(c.name.lowercased())@greenlight ").foregroundColor(dim))[\(state)]").font(ui(DS.TypeRole.body, .bold)).foregroundColor(fg)
    }
    /// The status line: what's happening, the run's clock, Stop.
    func head(_ look: RunLook) -> some View {
        let counts = !mono && countsSteps(r.steps, status: r.status, look: look)
        let title = counts ? "Step \(r.steps.count)" : r.status, time = fmt(max(0, c.now.timeIntervalSince(r.start)))
        return VStack(alignment: .leading, spacing: DS.Space.s2) {
            HStack(spacing: DS.Space.s8) {
                if !mono { Image(ds: "working", size: iconSize(DS.TypeRole.strong.size)).foregroundColor(working).modifier(Spin(active: true)).accessibilityLabel("\(c.name) is \(state)") }
                Text(mono ? "> \(title.lowercased())" : title).lineLimit(1).foregroundColor(fg).font(ui(DS.TypeRole.strong, mono ? .bold : nil))
                Spacer(minLength: DS.Space.s4)
                Text(time).font(ui(DS.TypeRole.caption).monospacedDigit())
                    .foregroundColor(dim).fixedSize().accessibilityLabel("Time so far: \(time)")
                stop
            }
            let s = stats(counted: counts)
            if !s.isEmpty { Text(s).font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim).lineLimit(2) }
        }
    }
    /// Stop: a secondary button (§10.2), or Phosphor's [ stop ].
    var stop: some View {
        Button(action: c.stop) {
            Text(mono ? "[ stop ]" : "Stop").font(ui(DS.TypeRole.label)).foregroundColor(fg)
                .padding(.horizontal, DS.Space.s8).frame(height: DS.Layout.controlHeightSm)
                .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.sm).fill(mono ? Color.clear : card))
                .overlay(Rectangle().stroke(mono ? fg : .clear))
                .contentShape(Rectangle())
        }.buttonStyle(.plain).disabled(r.stopping).opacity(r.stopping ? 0.5 : 1).accessibilityLabel("Stop").help("Stop this run")
    }
    /// ponytail: no percentage is known, so progress stays indeterminate: the native linear bar in the working colour, or for
    /// Phosphor a 3-cell window stepping along once a second off c.now (no extra timer).
    func lit(_ i: Int) -> Bool { (i - Int(c.now.timeIntervalSince(r.start)) % 10 + 10) % 10 < 3 }
    @ViewBuilder var bar: some View {
        if mono { Text("[" + String((0..<10).map { lit($0) ? "#" : "." }) + "]").font(ui(DS.TypeRole.body)).foregroundColor(fg).accessibilityHidden(true) }
        else { ProgressView().progressViewStyle(.linear).tint(working).frame(height: DS.Space.s4).clipped().accessibilityLabel("Working") }
    }
    /// Phosphor's dashed box around head, bar and steps.
    func framed<V: View>(_ v: V) -> some View {
        v.padding(DS.Space.s12).frame(maxWidth: .infinity, alignment: .leading)
            .overlay(Rectangle().stroke(line, style: StrokeStyle(lineWidth: 1, dash: [4, 3])))
    }
    /// The reply as it streams, with the look's cursor. Renders completed inline tables/charts/code cleanly without raw flicker (#1308).
    @ViewBuilder var liveText: some View {
        let blocks = parseReplyBlocks(r.live, streaming: true, host: nil, observedAt: nil)
        let hasStructured = blocks.contains(where: \.isStructured)
        if hasStructured {
            let view = ReplyBlocksView(blocks: blocks, c: c, host: r.runHost, observedAt: r.start, failed: false, streaming: true, messageId: "live", copiedProseID: c.copiedProseID)
            if mono { HStack(alignment: .firstTextBaseline, spacing: 0) { Text("\(c.name.lowercased())> ").font(chatFace(size: DS.TypeRole.bodyCopy.size)).foregroundColor(dim); view } } else { view }
        } else {
            let cur = Text(mono ? " █" : " ▍").foregroundColor(mono ? fg : link)
            let rest = unmood(staged(r.live).shown)
            // the size and frame MsgView's reply has, so the text doesn't jump when the run lands
            Text("\(mono ? Text("\(c.name.lowercased())> ").foregroundColor(dim) : Text(""))\(Text(mdStreaming(rest)))\(cur)")
                .font(chatFace(size: DS.TypeRole.bodyCopy.size)).lineSpacing(DS.TypeRole.bodyCopy.line - DS.TypeRole.bodyCopy.size - 3).textSelection(.enabled).foregroundColor(fg)
        }
    }
    /// The step count (unless the title has it), the plan, time left and what just finished, and the speed.
    func stats(counted: Bool) -> String {
        let n = r.steps.count
        let s = [counted ? "" : n == 0 ? "No steps yet" : "Step \(n)", byline(r, now: c.now, lead: false), c.tps > 0 ? "\(Int(c.tps)) tok/s" : ""].filter { !$0.isEmpty }.joined(separator: " · ")
        return mono ? s.lowercased() : s
    }
}

/// One message: yours in a bubble at the right; Greenlight's full width with no bubble, then how its run went and any choices
/// it ends on (§10.17). Phosphor prints both as a shell session.
struct MsgView: View, Looked {
    @ObservedObject var m: Msg
    let c: Core
    let name: String  // passed in: MsgView doesn't observe Greenlight, which changes every second while working
    var ask: Question? = nil  // the inbox question this message asked, if any: open, or answered with which choice
    var busy: Bool = false  // passed in so MsgView re-renders when Core.run or Core.clearing changes
    var canApprove: Bool  // updates when switching harnesses
    var copiedProseID: String? = nil  // passed in from ChatView so MsgView never subscribes to Core
    var body: some View {
        switch m.role {
        case .you: you
        case .note:
            Text(m.text).font(ui(DS.TypeRole.caption)).foregroundColor(dim).textSelection(.enabled).frame(maxWidth: .infinity)
        case .greenlight:
            let open = !m.options.isEmpty && ask != nil && ask?.answer == nil
            let (said, q) = open ? asked : (m.text, nil)
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                turn(said, splitQuestion: q)  // the reply, then how the run went: above any choices the reply ends on
                if m.canvas && c.canvas.has {  // it drew the canvas above (#208): not after a relaunch or a new chat, when there's none
                    Label { Text("Updated the canvas") } icon: { Image(ds: "panel", size: iconSize(DS.TypeRole.caption.size)) }
                        .font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                }
                if m.questionExpired {
                    Label { Text(Staged.expiredQuestionNotice) } icon: { Image(ds: "close", size: iconSize(DS.TypeRole.caption.size)) }
                        .font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                }
                if !m.options.isEmpty { choices(open, q) }
                if !m.approvals.isEmpty { approvals }
            }.frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    /// Prose: body-copy (13/19) in the chat font, or Phosphor's mono.
    var prose: Font { chatFace(size: DS.TypeRole.bodyCopy.size) }
    var leading: CGFloat { DS.TypeRole.bodyCopy.line - DS.TypeRole.bodyCopy.size - 3 }  // SF's own line gap is about 3pt at 13

    @ViewBuilder var you: some View {
        if mono {
            Text("\(Text("you> ").foregroundColor(dim))\(Text(m.text).foregroundColor(youInk))").font(prose).lineSpacing(leading).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
        } else {
            HStack {
                Spacer(minLength: DS.Space.s48)
                Text(m.text).font(prose).lineSpacing(leading).foregroundColor(fg).textSelection(.enabled)
                    .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8).background(RoundedRectangle(cornerRadius: DS.Radius.md).fill(bubble))
            }
        }
    }

    /// What was said and how the run went. Phosphor leads with the name's prompt.
    @ViewBuilder func turn(_ said: String, splitQuestion: String? = nil) -> some View {
        let col = VStack(alignment: .leading, spacing: DS.Space.s8) {
            let answer = dotAnswer(said, count: mono ? nil : m.count)
            if let n = answer.dots { DotCount(n: n.n, words: n.words, fresh: m.start.map { Date().timeIntervalSince($0 + m.duration) < 2 } ?? false) }
            let blocks = Self.resolvedTurnBlocks(m.resolvedBlocks, splitQuestion: splitQuestion)
            let replyHost = m.host ?? m.originHost
            let replyObservedAt = m.start.map { $0.addingTimeInterval(m.duration) }
            if shouldRenderReplyBlocksInline(blocks, prose: answer.prose) {
                ReplyBlocksView(blocks: blocks, c: c, host: replyHost, observedAt: replyObservedAt, failed: m.failed, messageId: m.id.uuidString, copiedProseID: copiedProseID)
            } else if !answer.prose.isEmpty {
                InlineProseBlockView(text: unmood(answer.prose), c: c, host: replyHost, observedAt: replyObservedAt, failed: m.failed, sourceId: m.id.uuidString, copiedProseID: copiedProseID)
            }
            work
        }
        if mono { HStack(alignment: .firstTextBaseline, spacing: 0) { Text("\(name.lowercased())> ").font(prose).foregroundColor(dim); col } } else { col }
    }

    static func resolvedTurnBlocks(_ initialBlocks: [ReplyBlock], splitQuestion: String?) -> [ReplyBlock] {
        var blocks = initialBlocks
        guard let q = splitQuestion, !q.isEmpty else { return blocks }
        let qTrim = q.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !qTrim.isEmpty else { return blocks }
        for idx in blocks.indices.reversed() {
            guard case .prose(let id, let text) = blocks[idx] else { continue }
            let tTrim = text.trimmingCharacters(in: .whitespacesAndNewlines)
            if tTrim == qTrim {
                blocks.remove(at: idx)
                break
            } else if tTrim.hasSuffix(qTrim) {
                let trimmed = String(tTrim.dropLast(qTrim.count)).trimmingCharacters(in: .whitespacesAndNewlines)
                if trimmed.isEmpty { blocks.remove(at: idx) } else { blocks[idx] = .prose(id: id, text: trimmed) }
                break
            }
        }
        return blocks
    }

    static func closedAnswerPresentation(_ answer: String) -> (icon: String, label: String, value: String?) {
        if answer == "(dismissed)" { return ("close", "Dismissed without an answer", nil) }
        if answer == "(superseded)" { return ("close", "Asked again", nil) }
        if answer.hasPrefix("(resolved:") { return ("close", "No longer open", nil) }
        return ("done", "You answered", answer)
    }

    /// The choices a reply ends on. Open: a needs banner (§10.21: tint, glyph, the question) with the choices as buttons, the
    /// first primary. Answered: a hairline box with the choice made.
    func choices(_ open: Bool, _ q: String?) -> some View {
        let chips = ForEach(m.options, id: \.self) { o in
            Button { c.choose(m, o) } label: { chip(o, open) }.buttonStyle(.plain).disabled(busy).accessibilityLabel(o)
        }
        return VStack(alignment: .leading, spacing: DS.Space.s12) {
            if open {
                if !mono, let s = screenAsked(m.steps, about: ask?.rows ?? [], c.pucks) { ScreenWindows(screens: [s], c: c, nested: true) }
                needsTag
                if let q { question(q) }  // the question sits with its answers
            }
            if !open, let a = ask?.answer {  // answered, dismissed, superseded, or resolved: the choices fold away
                let view = Self.closedAnswerPresentation(a)
                HStack(spacing: DS.Space.s8) {
                    Image(ds: view.icon, size: iconSize(DS.TypeRole.label.size)).foregroundColor(dim)
                    Text(view.label)
                    if let val = view.value { Text(val).fontWeight(.semibold).foregroundColor(fg).lineLimit(2) }
                }.font(ui(DS.TypeRole.label)).foregroundColor(dim)
            } else {
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: DS.Space.s8) { chips }
                    VStack(alignment: .leading, spacing: DS.Space.s8) { chips }
                }
            }
        }.padding(open ? DS.Space.s12 : DS.Space.s8).frame(maxWidth: .infinity, alignment: .leading).background(box(open))
    }
    /// The calls the run was denied (chat.py's approval event, #292). Open: a needs banner with each exact call, then
    /// Approve & run (primary: Greenlight runs a command exactly as shown), Always allow (when chat.py offered prefix rules,
    /// listed) and Deny. A blocked call shows why, with no button. Answered: a hairline box saying which.
    var approvals: some View {
        let open = m.decided == nil, d = m.decided ?? "", mark = d == "approved" || d == "always" ? "done" : "close"
        let live = m.approvals.filter(\.runnable), keep = live.flatMap { $0.always ?? [] }
        let off = busy || !canApprove
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            if open {
                if mono { Text("-- needs your approval --").font(chatFace(size: DS.TypeRole.body.size, weight: .bold)).foregroundColor(fg) }
                else { Label { Text("Needs your approval") } icon: { Image(ds: "needs", size: iconSize(DS.TypeRole.label.size)) }.font(ds(DS.TypeRole.label)).foregroundColor(needsInk) }
            } else {
                let status = approvalStatus(d)
                HStack(spacing: DS.Space.s8) {
                    Image(ds: mark, size: iconSize(DS.TypeRole.label.size)).foregroundColor(dim)
                    Text(status)
                }.font(ui(DS.TypeRole.label)).foregroundColor(dim)
            }
            ForEach(m.approvals) { a in
                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    Text(approvalCaption(a)).font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                    Text(a.what).font(ds(DS.TypeRole.code, mono: true)).foregroundColor(open && a.runnable ? fg : dim).textSelection(.enabled)
                        .lineLimit(open ? nil : 2).fixedSize(horizontal: false, vertical: true)
                }
            }
            if open && !canApprove, let call = live.first {
                Text("Switch Chief to \(harnessDisplayName(call.engine ?? "claude")) to approve.").font(ui(DS.TypeRole.caption)).foregroundColor(dim)
            }
            if open && !keep.isEmpty {
                Text("Always allow keeps: " + keep.map(ruleLabel).joined(separator: ", ")).font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                    .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
            }
            if open {
                HStack(spacing: DS.Space.s8) {
                    if !live.isEmpty {
                        Button { c.approve(m) } label: { chip("Approve & run", true, primary: true, disabled: off) }.buttonStyle(.plain).disabled(off).accessibilityLabel("Approve and run")
                    }
                    if !keep.isEmpty {
                        Button { c.approve(m, always: true) } label: { chip("Always allow", true, primary: false, disabled: off) }.buttonStyle(.plain).disabled(off).accessibilityLabel("Always allow")
                    }
                    Button { c.deny(m) } label: { chip(live.isEmpty ? "Dismiss" : "Deny", true, primary: false, disabled: busy) }.buttonStyle(.plain).disabled(busy).accessibilityLabel(live.isEmpty ? "Dismiss" : "Deny")
                }
            }
        }.padding(open ? DS.Space.s12 : DS.Space.s8).frame(maxWidth: .infinity, alignment: .leading).background(box(open))
    }
    private func approvalCaption(_ a: Approval) -> String {
        if !a.runnable { return "Blocked, Greenlight can't allow it: " + (a.tool == "Bash" ? "this command" : a.tool) }
        return a.tool == "Bash" ? "Run this command" : "Use \(a.tool)"
    }
    /// `Bash(gh pr view:*)` → `gh pr view …`: the prefix the user is allowing.
    private func ruleLabel(_ r: String) -> String {
        guard r.hasPrefix("Bash("), r.hasSuffix(")") else { return r }
        let body = String(r.dropFirst(5).dropLast())
        return body.hasSuffix(":*") ? String(body.dropLast(2)) + " …" : body
    }
    private func approvalStatus(_ d: String) -> String {
        switch d {
        case "approved": return "You approved"
        case "always": return "You approved and always allow it"
        case "denied": return "You denied"
        case "blocked": return "Chief can't do this here"
        case "expired_replaced": return "No longer pending (a newer reply replaced it)"
        case "expired_harness": return "No longer pending (switched away from Claude)"
        case "expired_ttl": return "No longer pending (expired after an hour)"
        default: return "No longer pending"
        }
    }
    @ViewBuilder func box(_ open: Bool) -> some View {
        let r = RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.md)
        if mono { r.fill(open ? card : .clear).overlay(r.strokeBorder(open ? fg : line, style: StrokeStyle(lineWidth: 1, dash: [4, 3]))) }
        else if open { r.fill(state(DS.Palette.statusNeedsBg)).overlay(r.strokeBorder(state(DS.Palette.statusNeedsBorder))) }
        else { r.strokeBorder(line) }
    }
    @ViewBuilder var needsTag: some View {
        if mono { Text("-- needs your answer --").font(chatFace(size: DS.TypeRole.body.size, weight: .bold)).foregroundColor(fg) }
        else {
            Label { Text("Needs your answer") } icon: { Image(ds: "needs", size: iconSize(DS.TypeRole.label.size)) }.font(ds(DS.TypeRole.label)).foregroundColor(needsInk)
        }
    }
    @ViewBuilder func question(_ q: String) -> some View {
        let t = MDText(text: q).font(chatFace(size: DS.TypeRole.bodyCopy.size, weight: mono ? .regular : .semibold)).lineSpacing(leading).textSelection(.enabled).foregroundColor(fg)
        if mono { HStack(alignment: .firstTextBaseline, spacing: 0) { Text("? ").font(prose).foregroundColor(dim); t } } else { t }
    }
    /// One choice; the first is the primary while the question's open (§10.2: one primary per view), the rest secondary.
    func chip(_ o: String, _ open: Bool, primary: Bool? = nil, disabled: Bool? = nil) -> some View {
        // while a run is going or approvals can't fire the choices wait (disabled, §10.2): element.rest and fg.faint, no accent
        let off = disabled ?? busy, p = (primary ?? (open && o == m.options.first)) && !off, n = (m.options.firstIndex(of: o) ?? (primary == false ? 1 : 0)) + 1
        let ink = off ? faint : mono ? (p ? page : fg) : p ? onAccent : fg, fill = mono ? (p ? fg : Color.clear) : p ? accent : off ? card : open ? bg : card
        let r = RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.sm)
        return Text(mono ? "[\(n)] \(o)" : o).font(ui(DS.TypeRole.label)).foregroundColor(ink)
            .padding(.horizontal, DS.Space.s12).frame(minHeight: DS.Layout.controlHeightMd)
            .background(r.fill(fill)).overlay(r.strokeBorder(mono && !p ? (off ? faint : dim) : .clear))
            .contentShape(r)
    }
    /// An open question's text split in two: what was said before it, and its last paragraph when that asks something.
    var asked: (String, String?) {
        let t = m.text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let r = t.range(of: "\n\n", options: .backwards) else { return t.contains("?") ? ("", t) : (t, nil) }
        let last = String(t[r.upperBound...])
        return last.contains("?") ? (String(t[..<r.lowerBound]), last) : (t, nil)
    }
    @ViewBuilder var work: some View {
        if !m.steps.isEmpty || m.duration > 0 {
            Button { m.expanded.toggle() } label: { worked.contentShape(Rectangle()) }.buttonStyle(.plain).background(UITestTag(id: "replyWorked"))
            if m.expanded && !m.steps.isEmpty {
                VStack(spacing: 0) { ForEach(m.steps) { s in StepRow(s: s, now: Date(), current: false) } }
                    .padding(.vertical, DS.Space.s8).background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.md).fill(card)).background(UITestTag(id: "replySteps"))
            }
        }
    }
    /// "Worked 1m 2s · 6 steps": a quiet line with the done or crashed glyph and a chevron; Phosphor's [ok] … [+].
    @ViewBuilder var worked: some View {
        if mono {
            Text("[\(m.failed ? "err" : "ok")] \(summary.lowercased()) [\(m.expanded ? "-" : "+")]").font(ui(DS.TypeRole.body)).foregroundColor(m.failed ? crashedInk : dim)
        } else {
            HStack(spacing: DS.Space.s4) {
                Image(ds: m.failed ? "crashed" : "done", size: iconSize(DS.TypeRole.caption.size)).foregroundColor(m.failed ? crashedInk : dim)
                Text(summary).monospacedDigit()
                Image(ds: m.expanded ? "chevron-down" : "chevron-right", size: iconSize(9), medium: true)
            }.font(ds(DS.TypeRole.caption)).foregroundColor(dim).frame(minHeight: DS.Layout.hitTargetMin)
        }
    }
    var summary: String {
        let cmds = m.steps.filter { !$0.detail.isEmpty && $0.title != "Loaded skill" }.count
        var s = "Worked \(fmt(m.duration)) · \(m.steps.count) step\(m.steps.count == 1 ? "" : "s")"
        if cmds > 0 { s += " · \(cmds) command\(cmds == 1 ? "" : "s")" }
        return s
    }
}

/// Greenlight's markdown as blocks: headings, paragraphs, and list items with a hanging indent (md() alone leaves "- " and "### " literal).
struct MDText: View, Looked {
    struct Block: Equatable, Sendable {
        var mark: String? = nil
        var indent: Int = 0
        var heading: Int = 0  // ATX heading level 1...6, or 0 for paragraphs and list items
        var text: String
        var gap: Bool = true
    }

    let text: String
    var body: some View {
        let bs = blocks
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            ForEach(Array(bs.enumerated()), id: \.offset) { i, b in
                if let mark = b.mark {
                    HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                        bullet(mark, nth(bs, i)).monospacedDigit().frame(minWidth: 12, alignment: .trailing)
                        Text(md(b.text)).fixedSize(horizontal: false, vertical: true)
                    }
                    .padding(.leading, CGFloat(b.indent) * DS.Space.s16).padding(.top, b.gap ? 0 : -DS.Space.s4)  // items 4pt apart, paragraphs 8
                } else if b.heading > 0 {
                    Text(md(b.text))
                        .font(headingFont(b.heading))
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.top, i > 0 ? DS.Space.s4 : 0)
                        .accessibilityAddTraits(.isHeader)
                } else {
                    Text(md(b.text)).fixedSize(horizontal: false, vertical: true)
                }
            }
        }
    }
    /// Heading typography (§3, §10.18): `#` uses title-sm, `##`–`######` use strong, scaled with Settings › Text size.
    func headingFont(_ level: Int) -> Font {
        let role = level == 1 ? DS.TypeRole.titleSm : DS.TypeRole.strong
        return chatFace(size: role.size, weight: mono ? .bold : role.fontWeight)
    }
    /// The list mark: the item's own (a number, or a muted dot), Phosphor's `*`.
    func bullet(_ mark: String, _ n: Int) -> Text {
        Text(mono && mark == "•" ? "*" : mark).foregroundColor(dim)
    }
    /// Item i's place (from 1) in its list, counting back to the item that opened it.
    func nth(_ bs: [Block], _ i: Int) -> Int {
        var n = 0, j = i
        while j >= 0, bs[j].mark != nil, bs[j].indent >= bs[i].indent {
            if bs[j].indent == bs[i].indent { n += 1; if bs[j].gap { break } }
            j -= 1
        }
        return max(n, 1)
    }
    private static let listMarkRegex = try! NSRegularExpression(pattern: #"^ *([-*+•]|\d+[.)]) +"#)
    private static let headingRegex = try! NSRegularExpression(pattern: #"^ {0,3}(#{1,6})[ \t]+"#)
    private final class BlocksBox {
        let blocks: [Block]
        init(_ b: [Block]) { blocks = b }
    }
    nonisolated(unsafe) private static let blocksCache: NSCache<NSString, BlocksBox> = {
        let c = NSCache<NSString, BlocksBox>()
        c.countLimit = 512
        return c
    }()
    /// Strips CommonMark's optional closing `#` run when preceded by whitespace (or covering the whole string).
    private static func headingBody(_ raw: Substring) -> String {
        let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard s.hasSuffix("#") else { return s }
        var end = s.endIndex
        while end > s.startIndex, s[s.index(before: end)] == "#" { end = s.index(before: end) }
        if end == s.startIndex { return "" }
        let before = s[s.index(before: end)]
        if before == " " || before == "\t" {
            return String(s[..<end]).trimmingCharacters(in: .whitespaces)
        }
        return s
    }
    /// gap: a list item that starts a list (paragraph spacing above) rather than continuing one.
    var blocks: [Block] { Self.parseBlocks(text) }

    static func parseBlocks(_ text: String) -> [Block] {
        let key = text as NSString
        if let hit = Self.blocksCache.object(forKey: key) { return hit.blocks }
        var out: [Block] = [], para: [String] = [], fence = false
        func flush() { if !para.isEmpty { out.append(Block(text: para.joined(separator: "\n"))); para = [] } }
        for line in text.components(separatedBy: "\n") {
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.hasPrefix("```") { fence.toggle(); para.append(line); continue }
            if fence { para.append(line); continue }
            let ns = line as NSString
            let fullRange = NSRange(location: 0, length: ns.length)
            if let hm = Self.headingRegex.firstMatch(in: line, range: fullRange),
               let fullR = Range(hm.range, in: line),
               let hashesR = Range(hm.range(at: 1), in: line) {
                let body = headingBody(line[fullR.upperBound...])
                if !body.isEmpty {
                    flush()
                    out.append(Block(heading: line[hashesR].count, text: body))
                    continue
                }
            }
            if let m = Self.listMarkRegex.firstMatch(in: line, range: fullRange),
               let r = Range(m.range, in: line) {
                let gap = !para.isEmpty || out.last?.mark == nil
                flush()
                let mark = line[r].trimmingCharacters(in: .whitespaces)
                out.append(Block(mark: mark.first?.isNumber == true ? mark : "•", indent: line.prefix { $0 == " " }.count / 2, text: String(line[r.upperBound...]), gap: gap))
            } else if trimmed.isEmpty {
                flush()
            } else if para.isEmpty, line.hasPrefix("  "), let last = out.last, last.mark != nil {
                out[out.count - 1].text += " " + trimmed  // a wrapped item's continuation
            } else { para.append(line) }
        }
        flush()
        if text.utf8.count <= 16_384 { Self.blocksCache.setObject(BlocksBox(out), forKey: key) }
        return out
    }
}

/// Instant hover hint by the cursor (App.showTab), in place of the native tooltip: that one waits ~1 s, shows only while
/// Greenlight is the front app, and would double this one. VoiceOver reads the text as the control's hint.
/// A click that changes what the control does (captions on, the next style) updates the hint in place; one that removes the
/// control (voice mode off) drops it, as its hover-exit never comes.

/// The stage while voice mode is on (its transcript too: Live.stage swaps the card in place), else the chat.
struct StageOr<A: View, B: View>: View {
    @ObservedObject var v: Voice
    @ViewBuilder var stage: () -> A
    @ViewBuilder var chat: () -> B
    var body: some View { if v.on { stage() } else { chat() } }
}

/// The chat pane (§10.17): a header (name, state, voice knobs), the conversation, the live log, and the composer.
/// Default wears the system tokens; Phosphor the terminal's mono hand.
struct ChatView: View, Looked {
    @ObservedObject var c: Core
    @FocusState private var typing: Bool
    @FocusState private var searching: Bool
    var body: some View {
        VStack(spacing: 0) {
            header
            rule
            ZStack(alignment: .top) {
            Group {  // settings cover the dashboard pane: App.settingsHost
            StageOr(v: c.voice) { StageView(v: c.voice, c: c) } chat: {
            VStack(spacing: 0) {
            CanvasPanel(cv: c.canvas)  // a typed reply's table or ```stage block, over the transcript (#208)
            ScrollViewReader { sv in
                ScrollView {
                    VStack(alignment: .leading, spacing: DS.Space.s12) {  // 12 inside a turn, 24 between turns; eager VStack avoids SwiftUI macOS LazyVStack stale row-height estimates (#722) and nested-LazyVStack blank rendering
                        ForEach(shown) { m in
                            MsgView(m: m, c: c, name: c.name, ask: c.question(for: m), busy: c.run != nil || c.clearingCount(on: m.host ?? c.chatHost) > 0, canApprove: c.canApprove(m), copiedProseID: c.copiedProseID).padding(.top, m.role == .you && m.id != shown.first?.id ? DS.Space.s12 : 0)
                        }
                        if let r = c.run { RunCard(r: r, c: c) }
                        ForEach(Array(c.queue.enumerated()), id: \.offset) { i, q in
                            HStack { Spacer(minLength: DS.Space.s48); queued([q.display, q.files.map { "📎 \($0.name)" }.joined(separator: "  ")].filter { !$0.isEmpty }.joined(separator: "\n"), i) }
                        }
                        if c.offerShows { OfferCard(c: c).transition(.opacity) }
                        Color.clear.frame(height: 1).id("bottom")
                    }.padding(DS.Space.s16)
                    .background(ChatScrollObserver(c: c))
                }
                .onAppear {
                    if c.savedScroll == nil {
                        DispatchQueue.main.async { sv.scrollTo("bottom", anchor: .bottom) }  // after layout, or it lands short
                    }
                }
                .onChange(of: c.msgs.count) { sv.scrollTo("bottom", anchor: .bottom) }
                .onChange(of: c.canvasTick) { DispatchQueue.main.async { sv.scrollTo("bottom", anchor: .bottom) } }  // after the panel's layout (#208)
                .showsPickedStep(c, sv)
                .onChange(of: c.run?.steps.count ?? -1) { if c.savedScroll == nil { sv.scrollTo("bottom", anchor: .bottom) } }
                .onChange(of: c.run?.live.count ?? -1) { if c.savedScroll == nil { sv.scrollTo("bottom", anchor: .bottom) } }
                .onChange(of: c.offerShows) { if c.offerShows && c.savedScroll == nil { DispatchQueue.main.async { if c.savedScroll == nil { sv.scrollTo("bottom", anchor: .bottom) } } } }
                .onChange(of: c.queue.count) { sv.scrollTo("bottom", anchor: .bottom) }
            }.overlay { if !shown.contains(where: { $0.role != .note }) && c.run == nil && c.queue.isEmpty && c.offer.isEmpty { emptyState } }  // a note alone (New chat's) is still empty
            if c.verbose { rule; FeedPanel(f: c.feed, c: c) }
            footer  // the composer's own border is its edge: no rule over it
            }.id(c.look)
            .overlay { DropArea(c: c) }  // files dragged anywhere on the chat, the field too
            .overlay { if c.dropping { dropHint } }
            }
            }
            }
            rule
            ChatFooterBar(c: c, telemetry: c.telemetry)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(lk.dark ? chrome : bg)  // dark: the reading surface is the window's darkest plane, so bubbles and the composer sit on it
        .foregroundColor(fg)
        .environment(\.colorScheme, lk.dark ? .dark : .light)  // the look's: Default follows the app, Phosphor is always dark
        .font(ui(DS.TypeRole.body))
        .tint(accent)
    }

    // MARK: the look's chrome (header, rules, queued messages, composer)

    var busy: Bool { c.run != nil }
    var shown: [Msg] { c.shown }
    /// §10.21: centred, a 20 icon, a title-sm line and a body line that names the first action; ⌃R once there's history.
    var emptyState: some View {
        VStack(spacing: DS.Space.s8) {
            Image(ds: "chat-text", size: 20).foregroundColor(faint).accessibilityHidden(true)
            Text("Ask about your workspaces").font(ui(DS.TypeRole.titleSm))
            Text("Ask a question, or drag a workspace to Context.").foregroundColor(dim).multilineTextAlignment(.center)
            if !c.sent.isEmpty {
                HStack(spacing: DS.Space.s4) { kbd("⌃R"); Text("searches the prompts you've sent") }.font(ui(DS.TypeRole.caption)).foregroundColor(faint)
            }
        }.padding(DS.Space.s24)
    }
    var stateWord: String { c.connected ? (busy ? "working" : "idle") : "offline" }
    var inset: CGFloat { DS.Space.s16 }
    /// A chrome label in the look's face: mono for Phosphor, tabular figures, sentence case (§3).
    func tag(_ s: String, _ t: DSType = DS.TypeRole.caption, _ w: Font.Weight? = nil) -> Text {
        Text(s).font(ui(t, w).monospacedDigit())
    }

    var header: some View {
        Group {
            if c.editingName {
                headerRow(showMeta: false, showState: false, fixedTitle: false)
            } else {
                ViewThatFits(in: .horizontal) {  // narrow pane drops host, then state tag, before truncating the assistant name
                    headerRow(showMeta: true, showState: true, fixedTitle: true)
                    headerRow(showMeta: false, showState: true, fixedTitle: true)
                    headerRow(showMeta: false, showState: false, fixedTitle: true)
                    headerRow(showMeta: false, showState: false, fixedTitle: false)
                }
            }
        }.padding(.leading, inset).padding(.trailing, DS.Space.s12).frame(height: DS.Layout.barHeight - 1)  // with its rule, the bar's 44: one hairline across the window
            .background(chrome)
    }

    @ViewBuilder func headerRow(showMeta: Bool, showState: Bool, fixedTitle: Bool) -> some View {
        HStack(spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) { title(showState: showState) }.fixedSize(horizontal: fixedTitle, vertical: false)
            if showMeta { HStack(spacing: DS.Space.s8) { meta }.fixedSize() }  // beside the name: where it runs
            Spacer(minLength: DS.Space.s8)
            HStack(spacing: DS.Space.s4) {
                VoiceButtons(v: c.voice, c: c)  // style, voice and its own window: every Center window's chat
            }
        }
    }

    /// The name as the look prints it; double-click to rename (Return or click away saves). Only the display changes, never c.name.
    @ViewBuilder func nameView(_ shown: String, _ f: Font) -> some View {
        if c.editingName {
            ChatNameField(name: $c.name, font: f, onDone: c.doneNaming)
        } else {
            Text(shown).font(f).lineLimit(1).truncationMode(.tail).layoutPriority(1).onTapGesture(count: 2) { c.editingName = true }.help("Double-click to rename")
        }
    }

    /// Who and how it is: the name (strong) and its state as glyph and word (working, offline; idle says nothing in colour).
    /// Phosphor: a prompt, name@greenlight ~/chat.
    @ViewBuilder func title(showState: Bool = true) -> some View {
        let n = c.name
        if mono {
            nameView("\(n.lowercased())@greenlight", ds(DS.TypeRole.body, mono: true))
            Text("~/chat").foregroundColor(dim)
        } else {
            nameView(n, ds(DS.TypeRole.titleSm))
            if showState && (busy || !c.connected) {  // idle says nothing
                Label { Text(stateWord.capitalized) } icon: { Image(ds: c.connected ? "working" : "crashed", size: iconSize(DS.TypeRole.label.size)).modifier(Spin(active: c.connected)) }
                    .font(ds(DS.TypeRole.label)).foregroundColor(c.connected ? working : crashedInk).lineLimit(1).fixedSize()
                    .accessibilityLabel(stateWord)
            }
        }
    }

    /// Host and tok/s at the right; Phosphor adds its [state].
    @ViewBuilder var meta: some View {
        HostPill(c: c, tps: tps)
        if mono {
            Text("[\(stateWord)]").fontWeight(busy ? .bold : .regular).foregroundColor(c.connected ? (busy ? fg : dim) : crashedInk)
        }
    }

    /// The hairline between header, list and footer (§10.1: one side draws it); Phosphor dashes it.
    @ViewBuilder var rule: some View {
        if mono { HLine().stroke(line, style: StrokeStyle(lineWidth: 1, dash: [4, 3])).frame(height: 1) }
        else { Rectangle().fill(line).frame(height: 1) }
    }

    /// A message waiting for the run to finish: your bubble, dashed, and labelled Queued.
    @ViewBuilder func queued(_ q: String, _ i: Int) -> some View {
        let dash = StrokeStyle(lineWidth: 1, dash: [4, 3])
        let text = mono ? Text("\(Text("you> ").foregroundColor(dim))\(Text(q))") : Text(q)
        VStack(alignment: .trailing, spacing: DS.Space.s4) {
            text.font(chatFace(size: DS.TypeRole.bodyCopy.size)).foregroundColor(mono ? youInk : fg)  // full strength; the dashes and the label say queued
                .multilineTextAlignment(.trailing).padding(.horizontal, mono ? 0 : DS.Space.s12).padding(.vertical, mono ? 0 : DS.Space.s8)
                .background { if !mono { RoundedRectangle(cornerRadius: DS.Radius.md).stroke(edge, style: dash) } }
            tag(mono ? "(queued)" : "Queued · sends after this run").foregroundColor(dim)
        }
    }

    /// ⌃R: fuzzy search over the prompts you sent; with no query, the recent ones.
    var histPanel: some View {
        let ms = c.hmatches, q = (c.hq ?? "").trimmingCharacters(in: .whitespaces)
        return VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: DS.Space.s8) {
                Image(ds: "search").foregroundColor(dim).accessibilityHidden(true)
                TextField("Search prompt history", text: Binding(get: { c.hq ?? "" }, set: { c.hq = $0; c.hsel = 0 }))
                    .textFieldStyle(.plain)
                    .accessibilityIdentifier("prompt-history-search")
                    .focused($searching)
                    .onAppear {
                        typing = false
                        DispatchQueue.main.async {
                            if c.hq != nil { searching = true }
                        }
                    }
                    .onDisappear { searching = false }
                if !q.isEmpty { Text("\(ms.count) match\(ms.count == 1 ? "" : "es")").font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim) }
            }.padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
            rule
            ScrollViewReader { sv in
                ScrollView {
                    VStack(alignment: .leading, spacing: DS.Space.s2) {
                        if q.isEmpty && !ms.isEmpty { Text("Recent").font(ui(DS.TypeRole.label)).foregroundColor(dim).padding(.horizontal, DS.Space.s8).padding(.top, DS.Space.s4) }
                        ForEach(Array(ms.enumerated()), id: \.offset) { i, m in
                            Button { c.useHist(m.s.t) } label: {
                                HStack(spacing: DS.Space.s12) {
                                    Text(marked(m.s.t, m.pos)).lineLimit(1).truncationMode(.tail).foregroundColor(sub)
                                    Spacer(minLength: DS.Space.s4)
                                    Text(ago(m.s.at)).font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim)
                                }.padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s8).contentShape(Rectangle())
                                    .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.sm).fill(i == c.hsel ? (mono ? card : Color(DS.Palette.accentSubtle, dark: lk.dark)) : .clear))
                            }.buttonStyle(.plain).id(i)
                        }
                        if ms.isEmpty { Text(c.sent.isEmpty ? "Nothing sent yet" : "No prompts match").foregroundColor(dim).padding(DS.Space.s12) }
                    }.padding(DS.Space.s4)
                }.frame(maxHeight: 220)
                    .onChange(of: c.hsel) { sv.scrollTo(c.hsel) }
            }
            rule
            Text("↑↓ move · ↵ put in prompt · ⌃R ⌃S older · newer · esc back to your draft").font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
        }.background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.md).fill(mono ? page : Color(DS.Palette.bgRaised, dark: lk.dark)))
            .overlay(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.md).stroke(line))
    }

    func marked(_ t: String, _ pos: [Int]) -> AttributedString {
        let at = Set(pos)
        var a = AttributedString()
        for (i, ch) in t.prefix(300).enumerated() {
            var s = AttributedString(ch.isNewline ? " " : String(ch))
            if at.contains(i) { s.foregroundColor = fg; s.font = ui(DS.TypeRole.strong) }
            a += s
        }
        return a
    }

    var tps: String { c.run != nil && c.tps > 0 ? " · \(Int(c.tps)) tok/s" : c.lastTps > 0 ? " · last \(Int(c.lastTps)) tok/s" : "" }

    /// A file or MR waiting to go with your next message: a secondary chip (§10.5), radius sm.
    func chipBox<V: View>(_ v: V) -> some View {
        v.foregroundColor(mono ? fg : sub).padding(.leading, DS.Space.s8).padding(.trailing, DS.Space.s4).frame(height: DS.Layout.controlHeightSm)
            .background(RoundedRectangle(cornerRadius: corner).fill(card))
    }

    var footer: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            if !c.attached.isEmpty || !c.visualContexts.isEmpty {
                ScrollViewReader { chipSV in
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: DS.Space.s8) {
                            ForEach(c.attached) { a in
                                chipBox(HStack(spacing: DS.Space.s4) {
                                    Image(ds: "hex-fill", size: iconSize(9)).foregroundColor(a.color)  // the MR's state colour, as on the board
                                    tag(a.label, DS.TypeRole.labelSm).lineLimit(1)
                                    Button { c.attached.removeAll { $0.id == a.id }; c.unattach?(a.id) } label: {
                                        Image(ds: "close", size: iconSize(9), medium: true).foregroundColor(dim).frame(width: 16, height: 16)
                                    }.buttonStyle(.plain).accessibilityLabel("Remove \(a.label) from the chat")
                                }).help(a.sent ? "Already sent to \(c.name)" : "Goes to \(c.name) with your next message")
                                .id("att:\(a.id)")
                            }
                            ForEach(c.visualContexts) { vc in
                                chipBox(HStack(spacing: DS.Space.s4) {
                                    Image(ds: "chat-text", size: iconSize(DS.TypeRole.caption.size)).foregroundColor(accent)
                                    tag(vc.label, DS.TypeRole.labelSm).lineLimit(1).truncationMode(.tail).frame(maxWidth: 180, alignment: .leading)
                                    Button { c.removeVisualContext(vc.id) } label: {
                                        Image(ds: "close", size: iconSize(9), medium: true).foregroundColor(dim).frame(width: 16, height: 16)
                                    }.buttonStyle(.plain).accessibilityLabel("Remove \(vc.label) from follow-up")
                                }).help("Selected \(vc.kind) — attached to your next message without sending automatically")
                                .id("vc:\(vc.id)")
                            }
                        }
                    }
                    .onAppear {
                        if let id = c.visualContextRevealID {
                            DispatchQueue.main.async { chipSV.scrollTo("vc:\(id)", anchor: .trailing) }
                        }
                    }
                    .onChange(of: c.visualContextRevealTick) {
                        guard let id = c.visualContextRevealID else { return }
                        DispatchQueue.main.async { chipSV.scrollTo("vc:\(id)", anchor: .trailing) }
                    }
                }
            }
            if !c.files.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: DS.Space.s8) { ForEach(c.files) { fileChip($0) } }
                }
            }
            DwimToastBar(dwim: c.dwimStore, l: lk)
            if !c.fileNote.isEmpty {
                Label { Text(c.fileNote) } icon: { Image(ds: "needs", size: iconSize(DS.TypeRole.caption.size)) }.font(ui(DS.TypeRole.caption)).foregroundColor(needsInk)
                    .fixedSize(horizontal: false, vertical: true).accessibilityLabel("Not attached: \(c.fileNote)")
            }
            if c.hq != nil { histPanel }
            VStack(spacing: 0) {  // §10.17: the text full width, its controls in a row under it
            HStack(alignment: .bottom, spacing: DS.Space.s4) {
                if let since = c.recording {
                    HStack(spacing: DS.Space.s2) {
                        ForEach(c.levels.indices, id: \.self) { i in
                            Capsule().fill(crashed).frame(width: 2, height: 3 + CGFloat(c.levels[i]) * 19)
                        }
                    }.frame(height: 38).accessibilityHidden(true)  // two lines of text: the box keeps its height
                    Text("Listening… " + fmt(Date().timeIntervalSince(since))).font(ui(DS.TypeRole.label).monospacedDigit()).foregroundColor(dim)
                    Spacer(minLength: 0)
                } else {
                    let ph = c.transcribing ? "Transcribing…" : c.run != nil ? "Queue a follow-up…" : c.attached.isEmpty ? greeting
                        : "Ask about \(c.attached.count == 1 && c.attached[0].mrs == 1 ? c.attached[0].label : "these \(c.attached.reduce(0) { $0 + $1.mrs }) MRs")…"
                    TextField("Message", text: $c.input, prompt: Text(ph).foregroundColor(mono ? dim : faint), axis: .vertical)
                        .textFieldStyle(.plain).font(chatFace(size: DS.TypeRole.bodyCopy.size))
                        .lineLimit(2...10).padding(.vertical, DS.Space.s8).focused($typing)  // two lines to write in over the controls' row, growing to ten
                        .accessibilityIdentifier("chat-composer")
                        .padding(.leading, mono ? 18 : DS.Space.s4).overlay(alignment: .topLeading) { promptGlyph }
                        .onKeyPress(.return, phases: .down) { k in
                            if k.modifiers.contains(.shift) {  // newline at the cursor
                                NSApp.sendAction(#selector(NSResponder.insertNewlineIgnoringFieldEditor(_:)), to: nil, from: nil)
                            } else { c.submit() }
                            return .handled
                        }
                    if c.vim && c.vimMode != "normal" {  // normal mode shows nothing
                        Text(c.vimMode).font(ui(DS.TypeRole.caption).italic()).foregroundColor(dim).padding(.bottom, DS.Space.s8)
                    }
                }
            }.padding(.horizontal, DS.Space.s4)
            HStack(spacing: DS.Space.s4) {
                if c.recording == nil { attachButton }
                Spacer(minLength: 0)
                let rec = c.recording != nil, pad = padSize
                Button(action: c.toggleVoice) {
                    Group {
                        if c.transcribing { ProgressView().controlSize(.small).scaleEffect(0.7) }
                        else if mono { Text(rec ? "[stop]" : "[mic]").padding(.horizontal, DS.Space.s4) }
                        else { Image(ds: rec ? "stop" : "mic", size: iconSize(DS.TypeRole.body.size)) }
                    }.frame(minWidth: pad).frame(height: pad)
                        .background(RoundedRectangle(cornerRadius: corner).fill(rec ? crashed : .clear))  // quiet until it records
                        .foregroundColor(rec ? Color(DS.Palette.statusCrashedOnSolid, dark: lk.dark) : mono ? fg : dim)
                }.buttonStyle(.plain).disabled(c.transcribing)
                    .modifier(Tip(c: c, text: c.recording != nil ? "Stop and transcribe (\(c.shortcut))" : "Speak to \(c.name) (\(c.shortcut))"))
                    .accessibilityLabel(c.recording != nil ? "Stop recording" : "Speak")
                let empty = (c.input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && c.files.isEmpty) || c.reading > 0  // submit() ignores it anyway
                Button(action: c.submit) {
                    sendLabel.frame(minWidth: pad).frame(height: pad)
                        .background(RoundedRectangle(cornerRadius: corner).fill(empty ? .clear : mono ? fg : accent))
                        .overlay(RoundedRectangle(cornerRadius: corner).stroke(mono && empty ? line : .clear))
                        .foregroundColor(empty ? faint : mono ? page : onAccent)
                }.buttonStyle(.plain).disabled(empty).accessibilityLabel("Send")
            }
            }
            .padding(DS.Space.s4)
            .background { composerBox }
            .onChange(of: c.hq == nil) {
                if c.hq == nil {
                    searching = false
                    DispatchQueue.main.async {
                        if c.hq == nil { typing = true }
                    }
                }
            }  // ⌃R closed: back to the field
            if c.hp >= 0 {
                Text("History \(c.hp + 1) of \(c.walk.count)\(c.hsaved.isEmpty ? "" : " starting “\(c.hsaved.prefix(32))”") · ↑ older · ↓ newer\(c.vim ? "" : " · esc back to your draft")").font(ui(DS.TypeRole.caption)).foregroundColor(dim)
            }
        }.padding(.horizontal, inset).padding(.top, DS.Space.s12).padding(.bottom, inset)  // the box sits as far from the footer as from the sides
    }

    /// The composer's +: attach files (the open panel). Drops and ⌘V attach too.
    var attachButton: some View {
        let pad = padSize
        return Button { c.pickFiles(NSApp.keyWindow) } label: {
            Group {
                if mono { Text("[+]").padding(.horizontal, DS.Space.s4) }
                else { Image(ds: "attach", size: iconSize(DS.TypeRole.body.size)) }
            }.frame(minWidth: pad).frame(height: pad).foregroundColor(mono ? fg : dim).contentShape(Rectangle())
        }.buttonStyle(.plain)
            .modifier(Tip(c: c, text: "Attach files: \(ChatFile.supported). Or drop them here, or paste."))
            .accessibilityLabel("Attach files")
    }
    /// A file waiting to go with the next message: its thumbnail or icon, name and size, and × to take it off.
    func fileChip(_ f: ChatFile) -> some View {
        chipBox(HStack(spacing: DS.Space.s4) {
            if let t = f.thumb { Image(nsImage: t).resizable().aspectRatio(contentMode: .fill).frame(width: 18, height: 18).clipShape(RoundedRectangle(cornerRadius: DS.Radius.xs)) }
            else { Image(ds: "file-text", size: iconSize(DS.TypeRole.label.size)).foregroundColor(dim) }
            tag(f.name, DS.TypeRole.labelSm).lineLimit(1).truncationMode(.middle).frame(maxWidth: 150, alignment: .leading)
            tag(byteSize(f.data.count)).foregroundColor(dim).lineLimit(1).fixedSize()
            Button { c.files.removeAll { $0.id == f.id } } label: {
                Image(ds: "close", size: iconSize(9), medium: true).foregroundColor(dim).frame(width: 16, height: 16)
            }.buttonStyle(.plain).accessibilityLabel("Remove \(f.name)")
        })
            .help("\(f.kindName), goes to \(c.name) with your next message")
            .accessibilityElement(children: .contain).accessibilityLabel("Attached \(f.name), \(byteSize(f.data.count))")
    }
    /// Files dragged over the chat: where they'll go.
    var dropHint: some View {
        RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.lg).fill(bg.opacity(0.9))
            .overlay(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.lg).stroke(accent, style: StrokeStyle(lineWidth: 2, dash: [6, 4])))
            .overlay(VStack(spacing: DS.Space.s8) {
                Image(ds: "attach", size: iconSize(DS.TypeRole.title.size)).foregroundColor(link)
                Text("Drop to attach").font(ui(DS.TypeRole.titleSm))
                Text(ChatFile.supported.prefix(1).uppercased() + ChatFile.supported.dropFirst()).font(ui(DS.TypeRole.caption)).foregroundColor(dim)
            })
            .padding(DS.Space.s12).allowsHitTesting(false).accessibilityHidden(true)
    }

    var padSize: CGFloat { DS.Layout.controlHeightMd }
    var greeting: String { mono ? "talk to \(c.name.lowercased())_" : "Talk to \(c.name)…" }

    /// Phosphor leads the line you type with a shell prompt.
    @ViewBuilder var promptGlyph: some View {
        if mono { Text("$").foregroundColor(typing ? fg : dim).padding(.top, DS.Space.s8).accessibilityHidden(true) }
    }
    /// The composer's frame (§10.4): the input well with a 1px border, the accent ring on focus; walking the history (↑↓)
    /// thickens it. Phosphor: a dashed box.
    @ViewBuilder var composerBox: some View {
        let hot = typing || c.hp >= 0, walk: CGFloat = c.hp >= 0 ? 1 : 0
        if mono {
            Rectangle().fill(hot ? card : .clear).overlay(Rectangle().stroke(hot ? fg : line, style: StrokeStyle(lineWidth: 1 + walk, dash: [4, 3])))
        } else {
            let r = RoundedRectangle(cornerRadius: DS.Radius.md)
            r.fill(Color(lk.dark ? DS.Palette.elementRest : DS.Palette.bgSurface, dark: lk.dark))  // light: the text background, grey reads as disabled
                .overlay(r.stroke(hot ? Color(DS.Palette.accentRing, dark: lk.dark) : edge, lineWidth: 1 + walk))
        }
    }
    @ViewBuilder var sendLabel: some View {
        if mono { Text("[ send ]").padding(.horizontal, DS.Space.s4) }
        else { Image(ds: "arrow-up", size: iconSize(DS.TypeRole.body.size), medium: true) }
    }
}

/// The chat pane's shared footer (§10.11, §10.17): model picker on the left, Context and Clear on the right.
/// Used by both typed chat and the live voice view so the two can't drift.
struct ChatFooterBar: View, Looked {
    @ObservedObject var c: Core
    @ObservedObject var telemetry: TelemetryStore
    @Environment(\.colorSchemeContrast) private var contrast
    static let clearTip = "Clear the context and start a new conversation"
    static func performClear(_ c: Core) {
        if c.voice.on { c.voice.run(.reset) } else { c.clear() }
    }

    var body: some View {
        HStack(spacing: DS.Space.s4) {
            modelButton
            Spacer(minLength: DS.Space.s4)
            ContextButton(c: c).fixedSize()
            clearButton.fixedSize()
        }.font(ui(DS.TypeRole.caption).monospacedDigit()).controlSize(.small)
            .padding(.leading, DS.Space.s16 - DS.Space.s8)  // modelButton's own 8: its text sits on the pane's left margin
            .padding(.trailing, DS.Space.s16)  // Clear's right edge aligns with the composer's right edge
            .frame(height: DS.Layout.footerHeight - 1).background(chrome)
    }

    /// Model and effort, as a quiet button; opens Settings.
    var modelButton: some View {
        let m = c.modelName, e = c.supportsEffort ? effortName(c.effort) : nil
        let label = mono ? "--model \(m.lowercased().replacingOccurrences(of: " ", with: "-"))" + (e.map { " --effort \($0.lowercased())" } ?? "") : m + (e.map { " · \($0)" } ?? "")
        return Button { c.settingsOpen = true } label: {
            HStack(spacing: DS.Space.s4) {
                Text(label).lineLimit(1).truncationMode(.middle)  // after the hint, the model gives way
                if !mono { Image(ds: "chevron-up-down", size: iconSize(9), medium: true) }
            }.foregroundColor(mono ? fg : dim)
                .padding(.horizontal, DS.Space.s8).frame(height: DS.Layout.controlHeightSm).contentShape(Rectangle())
        }.buttonStyle(.plain).fixedSize(horizontal: false, vertical: true).modifier(Tip(c: c, text: "Change model and effort in Settings"))
    }

    /// Secondary Clear button (§10.2): deliberate fill and border at rest, clear hover shift, both Default and Phosphor.
    var clearButton: some View {
        let hot = c.hint == Self.clearTip
        let highContrast = contrast == .increased || NSWorkspace.shared.accessibilityDisplayShouldIncreaseContrast
        let fill: Color = mono ? (hot ? line.opacity(0.35) : card)
            : Color(hot ? DS.Palette.elementHover : DS.Palette.elementRest, dark: lk.dark)
        let border: Color = mono ? (hot ? fg : line)
            : hot ? (highContrast ? fg : Color(DS.Palette.borderHover, dark: lk.dark))
            : Color(highContrast ? DS.IncreasedContrast.borderDefault : DS.Palette.borderDefault, dark: lk.dark)
        let shape = RoundedRectangle(cornerRadius: corner)
        return Button(action: { Self.performClear(c) }) {
            Group {
                if mono {
                    Text("[ clear ]")
                } else {
                    HStack(spacing: DS.Space.s4) {
                        Image(ds: "clear", size: iconSize(DS.TypeRole.caption.size))
                        Text("Clear")
                    }
                }
            }
            .font(ui(DS.TypeRole.labelSm))
            .padding(.horizontal, DS.Space.s8)
            .frame(minHeight: DS.Layout.controlHeightSm - DS.Space.s4)  // 20pt visible pill inside 24pt hit target (§4)
            .foregroundColor(fg)
            .background(shape.fill(fill))
            .overlay(shape.strokeBorder(border, lineWidth: 1))
            .frame(height: DS.Layout.hitTargetMin)
            .contentShape(Rectangle())
        }.buttonStyle(.plain).modifier(Tip(c: c, text: Self.clearTip)).accessibilityLabel("Clear")
    }
}

/// One "Context N%" control; its popover has the token totals and Compact. Neutral until the window is nearly full, then
/// status.needs with its glyph.
struct ContextButton: View, Looked {
    @ObservedObject var c: Core
    var body: some View {
        let full = c.ctxFull, high = full > 0.75
        return Button { c.ctxOpen.toggle() } label: {
            HStack(spacing: DS.Space.s4) {
                if high { Image(ds: "needs", size: iconSize(DS.TypeRole.caption.size)) }
                else {
                    ZStack {
                        Circle().stroke(line, lineWidth: 2)
                        Circle().trim(from: 0, to: max(full, 0.02)).stroke(dim, style: StrokeStyle(lineWidth: 2, lineCap: .round)).rotationEffect(.degrees(-90))
                    }.frame(width: 12, height: 12)
                }
                Text(mono ? "ctx \(c.ctxShort)" : "Context \(c.ctxShort)").lineLimit(1).fixedSize().font(ui(DS.TypeRole.caption).monospacedDigit())
            }.foregroundColor(high ? needsInk : mono ? fg : dim).padding(.horizontal, DS.Space.s8).frame(height: DS.Layout.controlHeightSm)
                .background(RoundedRectangle(cornerRadius: corner).fill(c.ctxOpen ? card : .clear)).contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityLabel("Context, \(c.ctxSpoken)").modifier(CtxPop(c: c))
    }
}

/// The context popover: token totals and Compact. On the shared chat footer's Context button.
struct CtxPop: ViewModifier, Looked {
    @ObservedObject var c: Core
    func body(content: Content) -> some View {
        let can = c.canCompact, full = c.ctxFull, high = full > 0.75
        return content.popover(isPresented: $c.ctxOpen, arrowEdge: .top) {
                VStack(alignment: .leading, spacing: DS.Space.s8) {
                    Text("Context").font(ui(DS.TypeRole.titleSm))
                    Text(c.window > 0 ? "\(kfmt(c.context)) of \(kfmt(c.window)) tokens used" : "\(kfmt(c.context)) tokens used")
                        .font(ui(DS.TypeRole.label).monospacedDigit()).foregroundColor(high ? needsInk : sub)
                    if c.window > 0 { ProgressView(value: full).tint(high ? needs : dim) }
                    Button { c.compact(); c.ctxOpen = false } label: { Label { Text("Compact") } icon: { Image(ds: "collapse") } }.disabled(!can)
                    Text(c.run != nil ? "Wait for the reply to finish." : c.isClaude ? "Summarizes the chat to free context."
                         : "Starts a fresh session with recent exchanges from this chat.")
                        .font(ui(DS.TypeRole.caption)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true)
                }.padding(DS.Space.s12).frame(width: 240)
                    // in the look, not the window's appearance: the look's ink on the look's stage (it opens from the live looks too)
                    .font(ui(DS.TypeRole.body)).foregroundColor(fg)
                    .environment(\.colorScheme, lk.dark ? .dark : .light).presentationBackground(mono ? page : Color(DS.Palette.bgRaised, dark: lk.dark))
            }
    }

}
extension Core {
    var ctxFull: Double { window > 0 ? min(Double(context) / Double(window), 1) : 0 }
    /// The readout: "27%", or the tokens ("35k") while the window is unknown (a harness that doesn't say, or not yet).
    var ctxShort: String { window > 0 ? "\(Int((ctxFull * 100).rounded()))%" : kfmt(context) }
    var ctxSpoken: String { window > 0 ? "\(Int((ctxFull * 100).rounded())) percent used" : "\(kfmt(context)) tokens used" }
}

/// The chat header's host pill: quiet/neutral when healthy, colorized with status glyph when warn or critical,
/// opening a resource metrics popover on hover or click.
struct HostPill: View, Looked {
    @ObservedObject var c: Core
    @ObservedObject var telemetry: TelemetryStore
    let tps: String
    init(c: Core, tps: String) {
        self._c = ObservedObject(wrappedValue: c)
        self._telemetry = ObservedObject(wrappedValue: c.telemetry)
        self.tps = tps
    }
    var body: some View {
        let h = hostBadgeName(c.chatHost)
        let metrics = hostMetricsEntry(in: telemetry.hostMetrics, for: c.chatHost)
        let lvl = metrics?.level ?? .ok
        let fgColor: Color = lvl == .critical ? crashedInk : (lvl == .warn ? needsInk : dim)
        let bgColor: Color = lvl == .critical ? state(DS.Palette.statusCrashedBg) : (lvl == .warn ? state(DS.Palette.statusNeedsBg) : .clear)
        let borderColor: Color = lvl == .critical ? state(DS.Palette.statusCrashedBorder) : (lvl == .warn ? state(DS.Palette.statusNeedsBorder) : .clear)
        let iconName: String? = lvl == .critical ? "crashed" : (lvl == .warn ? "needs" : nil)
        let spoken = lvl == .ok ? h : "\(h), \(lvl == .critical ? "critical" : "warning")"
        Button { c.hostMetricsOpen.toggle() } label: {
            HStack(spacing: DS.Space.s4) {
                if let iconName { Image(ds: iconName, size: iconSize(DS.TypeRole.caption.size)) }
                Text("\(h)\(tps)").font(ui(DS.TypeRole.caption, lvl == .ok ? nil : .medium).monospacedDigit()).lineLimit(1)
            }
            .foregroundColor(fgColor)
            .padding(.horizontal, lvl == .ok ? DS.Space.s2 : DS.Space.s8)
            .padding(.vertical, lvl == .ok ? 0 : DS.Space.s2)
            .background { if lvl != .ok { Capsule().fill(bgColor) } }
            .overlay { if lvl != .ok { Capsule().stroke(borderColor, lineWidth: 1) } }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { inside in if inside && metrics != nil { c.hostMetricsOpen = true } }
        .accessibilityLabel(spoken)
        .modifier(HostMetricsPop(c: c, hostName: h, metrics: metrics))
    }
}

/// Popover showing live CPU, RAM, Disk, and Swap resource metrics for the active Chief host.
struct HostMetricsPop: ViewModifier, Looked {
    @ObservedObject var c: Core
    let hostName: String
    let metrics: HostMetricsSnapshot?
    private func barTint(_ lvl: HostMetricsLevel) -> Color {
        lvl == .critical ? crashed : (lvl == .warn ? needs : dim)
    }
    private func valueColor(_ lvl: HostMetricsLevel) -> Color {
        lvl == .critical ? crashedInk : (lvl == .warn ? needsInk : sub)
    }
    @ViewBuilder private func metricRow(_ label: String, value: String, fraction: Double, level: HostMetricsLevel) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) {
            HStack(spacing: DS.Space.s8) {
                Text(label).font(ui(DS.TypeRole.label)).foregroundColor(fg)
                Spacer(minLength: DS.Space.s4)
                Text(value).font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(valueColor(level))
            }
            ProgressView(value: min(max(fraction, 0), 1)).tint(barTint(level))
        }
    }
    func body(content: Content) -> some View {
        content.popover(isPresented: $c.hostMetricsOpen, arrowEdge: .bottom) {
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                HStack(spacing: DS.Space.s8) {
                    Text(hostName).font(ui(DS.TypeRole.titleSm))
                    Spacer(minLength: DS.Space.s4)
                    if let m = metrics, m.level != .ok {
                        HStack(spacing: DS.Space.s4) {
                            Image(ds: m.level == .critical ? "crashed" : "needs", size: iconSize(DS.TypeRole.caption.size))
                            Text(m.level == .critical ? "Critical" : "Warning").font(ui(DS.TypeRole.labelSm))
                        }
                        .foregroundColor(m.level == .critical ? crashedInk : needsInk)
                        .padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s2)
                        .background(Capsule().fill(state(m.level == .critical ? DS.Palette.statusCrashedBg : DS.Palette.statusNeedsBg)))
                    }
                }
                if let m = metrics {
                    if let cpu = m.cpu, let text = m.cpuSummary {
                        metricRow("CPU", value: text, fraction: m.cpuBarFraction, level: cpu.level)
                    }
                    if let mem = m.mem, let text = m.memSummary {
                        metricRow("RAM", value: text, fraction: mem.pct / 100.0, level: mem.level)
                    }
                    if let disk = m.disk, let text = m.diskSummary {
                        metricRow("Disk", value: text, fraction: disk.pct / 100.0, level: disk.level)
                    }
                    if let swap = m.swap, let text = m.swapSummary {
                        metricRow("Swap", value: text, fraction: swap.pct / 100.0, level: swap.level)
                    }
                    if let why = m.reasonSummary {
                        Text(why).font(ui(DS.TypeRole.caption)).foregroundColor(valueColor(m.level))
                            .fixedSize(horizontal: false, vertical: true)
                    }
                } else {
                    Text("No host metrics reported yet.").font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                }
            }
            .padding(DS.Space.s12).frame(width: 260)
            .font(ui(DS.TypeRole.body)).foregroundColor(fg)
            .environment(\.colorScheme, lk.dark ? .dark : .light)
            .presentationBackground(mono ? page : Color(DS.Palette.bgRaised, dark: lk.dark))
        }
    }
}



/// The canvas over the transcript (#208): the stage's own page, drawn when a typed reply has a ```stage block or a table. Its
/// quiet header collapses it, and collapsing is remembered (Settings-free: the last choice stands).
struct CanvasPanel: View, Looked {
    @ObservedObject var cv: Canvas
    @StateObject private var ui = CanvasUI()  // not @State: see Config.swift
    var body: some View {
        if cv.has {
            VStack(spacing: 0) {
                HStack(spacing: DS.Space.s4) {
                    Button { cv.collapsed.toggle() } label: {
                        HStack(spacing: DS.Space.s8) {
                            Image(ds: "panel", size: iconSize(DS.TypeRole.label.size))
                            Text("Canvas").font(ui(DS.TypeRole.label))
                            if cv.collapsed && cv.fresh { Text("Updated").font(ui(DS.TypeRole.caption)).foregroundColor(dim) }  // folded away, but a reply drew on it
                            Spacer(minLength: DS.Space.s8)
                        }.frame(maxHeight: .infinity).contentShape(Rectangle())
                    }
                    .buttonStyle(.plain).accessibilityLabel(cv.collapsed ? "Show the canvas" : "Hide the canvas")
                    if !cv.collapsed {
                        tool(ui.copied ? "check" : "copy", ui.copied ? "Copied" : "Copy the latest card as Markdown", label: ui.copied ? "Copied" : "Copy Markdown") {
                            if cv.copyMarkdown() { ui.copied = true; DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { ui.copied = false } }
                        }.disabled(cv.markdown.isEmpty)
                        tool("window", "Open the latest card in its own window", label: "Pop out") { cv.popOut() }
                    }
                    tool(cv.collapsed ? "chevron-down" : "chevron-up", cv.collapsed ? "Show the canvas" : "Hide the canvas", label: nil) { cv.collapsed.toggle() }
                        .accessibilityHidden(true)  // the row's own button says it
                }
                .foregroundColor(dim).padding(.leading, DS.Space.s16).padding(.trailing, DS.Space.s8).frame(height: DS.Layout.controlHeightLg)
                if !cv.collapsed { StageWeb(web: cv.web).frame(height: cv.height); grip }
                if mono { HLine().stroke(line, style: StrokeStyle(lineWidth: 1, dash: [4, 3])).frame(height: 1) } else { Rectangle().fill(line).frame(height: 1) }
            }
        }
    }
    /// A quiet icon button in the header (§10.2): 24 square, the 16 glyph in fg.muted.
    func tool(_ icon: String, _ help: String, label: String?, _ act: @escaping () -> Void) -> some View {
        Button(action: act) {
            Image(ds: icon, size: iconSize(DS.TypeRole.label.size)).frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm).contentShape(Rectangle())
        }.buttonStyle(.plain).help(help).accessibilityLabel(label ?? help)
    }
    /// The resize grip under the canvas (#14): drag it to the height you want, kept for next time; double-click fits the content again.
    var grip: some View {
        ZStack {
            Color.clear
            Capsule().fill(ui.dragFrom == nil ? line : dim).frame(width: DS.Space.s32, height: DS.Space.s4)
        }.frame(height: DS.Space.s12).contentShape(Rectangle())
            .onHover { inside in guard inside != ui.hoveringGrip else { return }; ui.hoveringGrip = inside; inside ? NSCursor.resizeUpDown.push() : NSCursor.pop() }
            .onDisappear { if ui.hoveringGrip { ui.hoveringGrip = false; NSCursor.pop() } }
            .gesture(DragGesture(minimumDistance: 1, coordinateSpace: .global)
                .onChanged { g in let from = ui.dragFrom ?? cv.height; ui.dragFrom = from; cv.prefer(from + g.translation.height) }
                .onEnded { _ in ui.dragFrom = nil })
            .onTapGesture(count: 2) { cv.prefer(nil) }
            .help("Drag to resize the canvas; double-click to fit it to its card")
            .accessibilityElement().accessibilityLabel("Canvas height").accessibilityValue("\(Int(cv.height)) points")
            .accessibilityAdjustableAction { d in cv.prefer(cv.height + (d == .increment ? DS.Space.s24 : -DS.Space.s24)) }
    }
}

/// CanvasPanel's own view state (an object, not @State: see Config.swift).
final class CanvasUI: ObservableObject {
    @Published var copied = false
    @Published var dragFrom: CGFloat?
    @Published var hoveringGrip = false
}

/// Bridges SwiftUI's chat `ScrollView` to its underlying `NSScrollView` so chat scroll position
/// persists continuously as the user scrolls and restores cleanly on relaunch.
struct ChatScrollObserver: NSViewRepresentable {
    let c: Core
    func makeCoordinator() -> Coord { Coord(c: c) }
    func makeNSView(context: Context) -> ProbeView {
        let v = ProbeView()
        v.onAttach = { [weak coord = context.coordinator] sv in coord?.attach(sv) }
        return v
    }
    func updateNSView(_ v: ProbeView, context: Context) {
        context.coordinator.c = c
        context.coordinator.syncSaved()
        if let sv = v.enclosingScrollView { context.coordinator.attach(sv) }
    }

    final class ProbeView: NSView {
        var onAttach: ((NSScrollView) -> Void)?
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            if let sv = enclosingScrollView { onAttach?(sv) }
        }
    }

    final class Coord {
        var c: Core
        weak var scrollView: NSScrollView?
        private var obs: NSObjectProtocol?
        private var restoring = false
        private var restoredOnce = false
        private var pendingRestore: Core.ChatScrollSnap?

        init(c: Core) { self.c = c }
        deinit { if let obs { NotificationCenter.default.removeObserver(obs) } }

        func attach(_ sv: NSScrollView) {
            guard scrollView !== sv else { return }
            if let obs { NotificationCenter.default.removeObserver(obs); self.obs = nil }
            scrollView = sv
            sv.contentView.postsBoundsChangedNotifications = true
            obs = NotificationCenter.default.addObserver(forName: NSView.boundsDidChangeNotification, object: sv.contentView, queue: .main) { [weak self] _ in
                self?.recordScroll()
            }
            if !restoredOnce {
                restoredOnce = true
                pendingRestore = c.savedScroll
                restoreIfNeeded(sv)
            }
        }

        func syncSaved() {
            if c.savedScroll == nil {
                pendingRestore = nil
                restoring = false
            }
        }

        @discardableResult
        private func applyPending(_ sv: NSScrollView) -> Bool {
            syncSaved()
            guard let saved = pendingRestore, let doc = sv.documentView else { return false }
            let maxY = max(0.0, Double(doc.bounds.height - sv.contentView.bounds.height))
            guard maxY > 2 else { return false }
            restoring = true
            let top = min(max(0.0, saved.top), maxY)
            let y = doc.isFlipped ? top : max(0.0, maxY - top)
            sv.contentView.scroll(to: NSPoint(x: 0, y: y))
            sv.reflectScrolledClipView(sv.contentView)
            pendingRestore = nil
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { [weak self] in self?.restoring = false }
            return true
        }

        private func restoreIfNeeded(_ sv: NSScrollView) {
            guard pendingRestore != nil else { return }
            restoring = true
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.08) { [weak self, weak sv] in
                guard let self, let sv, self.pendingRestore != nil else { return }
                if !self.applyPending(sv) {
                    guard self.pendingRestore != nil else { return }
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { [weak self, weak sv] in
                        guard let self, let sv, self.pendingRestore != nil else { return }
                        if !self.applyPending(sv) { self.restoring = false }
                    }
                }
            }
        }

        private func recordScroll() {
            guard !restoring, let sv = scrollView, let doc = sv.documentView else { return }
            if pendingRestore != nil {
                _ = applyPending(sv)
                return
            }
            let docH = Double(doc.bounds.height)
            let visH = Double(sv.contentView.bounds.height)
            let maxY = max(0.0, docH - visH)
            guard maxY > 2 else { return }
            let rawY = Double(sv.contentView.bounds.origin.y)
            let top = doc.isFlipped ? rawY : max(0.0, maxY - rawY)
            let atBottom = (maxY - top) <= 24
            c.setChatScroll(top: top, maxY: maxY, atBottom: atBottom)
        }
    }
}

/// Inline chat header rename field: allows clearing or typing multi-word names in a local draft
/// while `Core.name` and persisted `ud` always hold a normalized non-empty assistant name.
struct ChatNameField: View {
    @Binding var name: String
    let font: Font
    let onDone: () -> Void
    @StateObject private var draft: AssistantNameDraft  // not @State: see Config.swift

    init(name: Binding<String>, font: Font, onDone: @escaping () -> Void) {
        self._name = name
        self.font = font
        self.onDone = onDone
        self._draft = StateObject(wrappedValue: AssistantNameDraft(name.wrappedValue))
    }

    private func commit() {
        draft.commit(currentName: name) { if name != $0 { name = $0 } }
        onDone()
    }

    var body: some View {
        TextField("Name", text: $draft.text, onEditingChanged: { if !$0 { commit() } })
            .textFieldStyle(.plain).font(font).frame(width: 160)
            .onAppear { draft.handleExternalNameChange(name) }
            .onSubmit(commit)
            .onChange(of: draft.text) { _, val in
                draft.handleTextChange(val) { if name != $0 { name = $0 } }
            }
            .onChange(of: name) { _, newName in
                draft.handleExternalNameChange(newName)
            }
    }
}
