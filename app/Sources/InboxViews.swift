import AppKit
import SwiftUI

struct Tip: ViewModifier {
    @ObservedObject var c: Core
    let text: String
    func body(content: Content) -> some View {
        content.accessibilityHint(text).onHover { on in  // writes only what changes: App.hint takes each write as this window speaking
            guard !c.prompting else { return }
            if on { c.hint = text } else if c.hint == text { c.hint = "" }
        }
            .onChange(of: text) { old, new in if c.hint == old { c.hint = new } }
            .onDisappear { if c.hint == text { c.hint = "" } }
    }
}

/// Why an auto-cleared question couldn't be reopened, in plain words with the next step (DESIGN.md §10.21).
struct ReopenFailure: Equatable {
    static let timedOut = "timed out"  // Core.reopenDeadline passed with no answer
    let text: String, detail: String
    /// Trying again could work. False when the host refused: the question was answered or replaced there.
    let canRetry: Bool
    /// why: `decisions.py reopen`'s reason, if it gave one; exit: the command's exit code (255: ssh couldn't connect).
    init(why: String?, exit rc: Int32, host: String) {
        detail = why ?? "exit \(rc)"
        switch why {
        case "not found or already answered":
            text = "This question was already answered or removed, so there’s nothing to reopen."; canRetry = false
        case "a newer question for this key is already open":
            text = "A newer question about this is already open. Answer that one instead."; canRetry = false
        case Self.timedOut:
            text = "\(isLocalHost(host) ? "This Mac" : host) took too long to answer. Try again."; canRetry = true
        case nil where rc == 255 && !isLocalHost(host):
            text = "Couldn’t reach \(host). Check that it’s online, then try again."; canRetry = true
        default:
            text = "Couldn’t reopen this question. Try again."; canRetry = true
        }
    }
}

/// The bell's panel, a triage list: one line per waiting question, the open one (Core.inboxFocus) expanded with its choices,
/// then the last few answered, and a footer of keys and Clear all.
struct Inbox: View {
    @ObservedObject var c: Core
    /// Splits closed questions into the Answered and Auto-cleared (ping-only, reopenable) sections.
    static func sections(from questions: [Question], now: Date = Date()) -> (answered: [Question], autoCleared: [Question]) {
        let isResolved: (Question) -> Bool = { $0.answer?.hasPrefix("(resolved:") == true }
        let cutoff = now.addingTimeInterval(-86400)
        let answeredAll = questions.filter { $0.answer != nil && !isResolved($0) && $0.answer != "(superseded)" }
        let last = Set(answeredAll.suffix(3).map(\.id))
        let done = Array(answeredAll.filter { last.contains($0.id) || ($0.auto != nil && $0.ts > cutoff) }.reversed())
        // Only pings support decisions.py reopen: never show cleared/stale chat questions with a Reopen button.
        let autoCleared = Array(questions.filter { $0.ping && isResolved($0) && $0.ts > cutoff }.suffix(5).reversed())
        return (done, autoCleared)
    }
    var body: some View {
        let w = c.inboxWaiting, otherN = c.otherProjectWaitingCount, open = c.inboxFocus?.id
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: DS.Space.s8) {
                Text("Inbox").font(sys(size: DS.TypeRole.label.size, weight: .medium)).foregroundColor(dim)
                if !w.isEmpty {
                    Text("\(w.count)").font(sys(size: DS.TypeRole.caption.size, weight: .bold)).foregroundColor(.black.opacity(0.8))
                        .padding(.horizontal, 6).frame(minWidth: 18, minHeight: 16).background(Capsule().fill(StatusInk.needs))
                        .accessibilityLabel("\(w.count) waiting")
                }
                Spacer()  // no close button: Esc, the bell or a click outside closes it, as a popover
                if c.inboxShowAll && otherN > 0 {
                    Button("This project") { c.inboxShowAll = false }
                        .buttonStyle(.plain).font(sys(size: DS.TypeRole.caption.size)).foregroundColor(sub)
                        .help("Show only questions in this window's selected projects")
                }
            }.padding(.horizontal, DS.Space.s16).padding(.top, DS.Space.s12).padding(.bottom, DS.Space.s4)
            if w.isEmpty {
                HStack(alignment: .top, spacing: DS.Space.s12) {
                    Image(ds: "done", size: iconSize(DS.TypeRole.title.size)).foregroundColor(dim)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("No questions waiting").fontWeight(.semibold)
                        Text(otherN > 0 ? "\(otherN) waiting in other projects." : "The bell lights up when \(c.name) needs a decision.")
                            .font(sys(size: DS.TypeRole.label.size)).foregroundColor(dim)
                        if otherN > 0 {
                            Button("Show all projects (\(otherN))") { c.inboxShowAll = true }
                                .buttonStyle(.plain).font(sys(size: DS.TypeRole.label.size)).foregroundColor(accent)
                                .padding(.top, DS.Space.s4)
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, DS.Space.s16).padding(.top, DS.Space.s8).padding(.bottom, DS.Space.s16)
            } else {
                let rows = VStack(spacing: 0) {
                    ForEach(w) { q in if q.id == open { QuestionRow(c: c, q: q) } else { InboxLine(c: c, q: q) } }
                }.padding(.vertical, DS.Space.s4)
                ViewThatFits(in: .vertical) { rows; ScrollView { rows } }
                if !c.inboxShowAll && otherN > 0 {
                    HStack {
                        Button("Show \(otherN) from other projects") { c.inboxShowAll = true }
                            .buttonStyle(.plain).font(sys(size: DS.TypeRole.caption.size)).foregroundColor(sub)
                        Spacer()
                    }.padding(.horizontal, DS.Space.s16).padding(.bottom, DS.Space.s8)
                }
            }
            // the last few answered, and every answer greenlight gave for you in the last day (each with its Undo)
            let (done, autoCleared) = Self.sections(from: c.questions)
            if !autoCleared.isEmpty {
                Divider().overlay(line)
                VStack(alignment: .leading, spacing: DS.Space.s8) {
                    Button { c.inboxShowAutoCleared.toggle() } label: {
                        HStack(spacing: DS.Space.s8) {
                            Text("AUTO-CLEARED (\(autoCleared.count))").font(sys(size: DS.TypeRole.caption.size, weight: .semibold)).foregroundColor(dim)
                            Spacer()
                            Text(c.inboxShowAutoCleared ? "Hide" : "Show").font(sys(size: DS.TypeRole.caption.size)).foregroundColor(sub)
                        }
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    if c.inboxShowAutoCleared {
                        ForEach(Array(autoCleared)) { q in
                            let raw = q.answer ?? ""
                            let why = raw.hasPrefix("(resolved: ") && raw.hasSuffix(")")
                                ? String(raw.dropFirst(11).dropLast())
                                : raw
                            let failure = c.reopenFailures[q.id], busy = c.reopeningIDs.contains(q.id)
                            VStack(alignment: .leading, spacing: DS.Space.s4) {
                                HStack(spacing: DS.Space.s8) {
                                    Image(ds: "done", size: iconSize(DS.TypeRole.caption.size), medium: true)
                                        .foregroundColor(dim).frame(width: 12)
                                    Text(q.title(c.name)).foregroundColor(sub).lineLimit(1).frame(width: 92, alignment: .leading)
                                    Text(why).foregroundColor(dim).lineLimit(1).help(q.text)
                                    Spacer(minLength: DS.Space.s8)
                                    if failure?.canRetry != false {  // the host refused: asking again would only be refused again
                                        Button(busy ? "Reopening…" : failure != nil ? "Try again" : "Reopen") { c.reopenResolved(q) }
                                            .buttonStyle(.plain).foregroundColor(busy ? dim : accent)
                                            .help("Put this question back in your inbox if it still needs you.")
                                    }
                                }.font(sys(size: DS.TypeRole.label.size))
                                if let failure {
                                    HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                                        Image(ds: "crashed", size: 12).foregroundColor(StatusInk.crashedInk).frame(width: 12)
                                            .accessibilityLabel("Failed")
                                        Text(failure.text).font(ds(DS.TypeRole.caption)).foregroundColor(StatusInk.crashedInk)
                                            .fixedSize(horizontal: false, vertical: true).help(failure.detail)
                                    }
                                }
                            }
                        }
                    }
                }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12)
            }
            if !done.isEmpty {
                Divider().overlay(line)
                VStack(alignment: .leading, spacing: DS.Space.s8) {
                    Text("ANSWERED").font(sys(size: DS.TypeRole.caption.size, weight: .semibold)).foregroundColor(dim)
                    ForEach(Array(done)) { q in
                        HStack(spacing: DS.Space.s8) {
                            let dismissed = q.answer == "(dismissed)"
                            let isDeadline = q.answer?.hasPrefix("Deadline: ") == true
                            let canUndo = q.auto != nil && (!isDeadline || canUndoDeadline(ts: q.ts.timeIntervalSince1970))
                            Image(ds: isDeadline ? "waiting" : q.auto != nil ? "sparkles" : dismissed ? "close" : "check", size: iconSize(DS.TypeRole.caption.size), medium: true)
                                .foregroundColor(q.auto != nil ? accent : dismissed ? dim : StatusInk.done).frame(width: 12)
                            Text(q.title(c.name)).foregroundColor(sub).lineLimit(1).frame(width: 92, alignment: .leading)
                            Text(dismissed ? "Dismissed" : q.answer ?? "").foregroundColor(dim).lineLimit(1).help(q.text)
                            Spacer(minLength: DS.Space.s8)
                            if canUndo {
                                Button("Ask again") { c.undoAuto(q) }.buttonStyle(.plain).foregroundColor(accent)
                                    .help(isDeadline ? "Re-opens the question (available within 24 h)." : "Greenlight will ask again. This does not reverse an action already taken.")
                            }
                        }.font(sys(size: DS.TypeRole.label.size))
                    }
                }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12)
            }
            if !w.isEmpty {
                Divider().overlay(line)
                HStack(spacing: DS.Space.s8) {
                    if c.inboxConfirm {
                        Text("Dismiss all \(w.count) without answering?").foregroundColor(sub)
                        Spacer(minLength: DS.Space.s8)
                        Button("Cancel") { c.inboxConfirm = false }.buttonStyle(.plain).foregroundColor(dim).help("Esc")
                        Button("Clear all", action: c.clearInbox).buttonStyle(.plain).fontWeight(.semibold).foregroundColor(fg)
                            .padding(.horizontal, DS.Space.s12).frame(minHeight: 26).background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(surface))
                            .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).stroke(edge)).help("Return")
                    } else {
                        Group { kbd("↑↓"); Text("move"); kbd("⌫"); Text("dismiss"); kbd("esc"); Text("close") }.foregroundColor(dim)
                        Spacer(minLength: DS.Space.s8)
                        Button { c.inboxConfirm = true } label: { HStack(spacing: 6) { Text("Clear all"); kbd("⇧⌫") } }.buttonStyle(.plain).foregroundColor(sub)
                            .help("Dismiss every waiting question without answering. Nothing is sent.")
                    }
                }.font(sys(size: DS.TypeRole.caption.size)).padding(.horizontal, DS.Space.s16).frame(minHeight: 38)
            }
        }
        .background(RoundedRectangle(cornerRadius: DS.Radius.lg).fill(Color(DS.Palette.bgRaised, dark: isDark)))  // bg.raised: the lightest surface in dark (§10.13)
        .overlay(RoundedRectangle(cornerRadius: DS.Radius.lg).stroke(edge))
        .clipShape(RoundedRectangle(cornerRadius: DS.Radius.lg))
        .shadow(color: .black.opacity(isDark ? 0.45 : 0.10), radius: 12, y: 6)  // elevation 2: an overlay, no scrim (§10.13)
        .accessibilityElement(children: .contain).accessibilityLabel("Questions waiting for you")
    }
}

/// A key, as the inbox shows it: "1", "R", "⇧⌫".
/// §10.4: an input's fill. Dark fields sit above their card, never below the window.
var fieldFill: Color { Color(isDark ? DS.Palette.elementRest : DS.Palette.bgSurface, dark: isDark) }

/// §10.4 for a one-line field: its own surface and edge, and the accent ring while it has the keyboard.
struct DSField: TextFieldStyle {
    // Capture the current palette in the style. SwiftUI may keep a field alive when the
    // window changes appearance, even though its text and focus have not changed.
    private let fill = fieldFill, border: Color, ring: Color
    /// invalid: DESIGN.md §10.4's Invalid state, the `status.crashed.border` border (focused too); the caller puts its caption below (Settings › Round times).
    init(invalid: Bool = false) {
        let bad = Color(DS.Palette.statusCrashedBorder, dark: isDark)
        border = invalid ? bad : edge
        ring = invalid ? bad : Color(accentSet.ring, dark: isDark)
    }
    func _body(configuration: TextField<Self._Label>) -> some View {
        Box(fill: fill, border: border, ring: ring) { configuration }
    }
    private struct Box<V: View>: View {
        let fill, border, ring: Color
        @ViewBuilder let field: () -> V
        @FocusState private var on: Bool
        var body: some View {
            field().textFieldStyle(.plain).focused($on).padding(.horizontal, DS.Space.s8).frame(height: DS.Layout.controlHeightSm)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(fill))
                .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(on ? ring : border, lineWidth: on ? 2 : 1))
        }
    }
}

func kbd(_ k: String) -> some View {
    Text(k).font(sys(size: 10, weight: .medium)).foregroundColor(dim).padding(.horizontal, 4).frame(minWidth: 16, minHeight: 16)
        .overlay(RoundedRectangle(cornerRadius: DS.Radius.xs).stroke(edge)).accessibilityHidden(true)
}

/// A waiting question, folded to a line: which workspace, what it asks, how long ago. Click opens it.
struct InboxLine: View {
    @ObservedObject var c: Core
    let q: Question
    @StateObject private var hover = Flag()  // not @State: see Config.swift
    var body: some View {
        Button { c.inboxPick = q.id } label: {
            HStack(spacing: DS.Space.s8) {
                Image(ds: "needs-fill", size: 12).foregroundColor(StatusInk.needs)
                Text(q.title(c.name)).font(sys(size: DS.TypeRole.label.size, weight: .semibold)).lineLimit(1).frame(width: 92, alignment: .leading)
                Text(q.label.1).font(sys(size: DS.TypeRole.label.size)).foregroundColor(sub).lineLimit(1)
                Spacer(minLength: DS.Space.s4)
                Text(q.deadline.map { "\($0.label) · \(deadlineCountdown($0.at))" } ?? ago(q.ts))
                    .font(sys(size: DS.TypeRole.caption.size)).monospacedDigit().foregroundColor(dim)
            }.padding(.horizontal, DS.Space.s16).frame(height: 32).background(hover.on ? surface : .clear).contentShape(Rectangle())
        }.buttonStyle(.plain).onHover { hover.on = $0 }.accessibilityLabel("\(q.title(c.name)): \(q.label.1)").accessibilityHint("Opens the question")
    }
}

/// The open question: all of it, its answers (1–9), Other… (R), and where it came from, Open and Dismiss (⌫).
struct QuestionRow: View {
    @ObservedObject var c: Core
    let q: Question
    @FocusState private var typing: Bool
    var body: some View {
        let (mr, said) = q.label
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                Image(ds: "needs-fill", size: 12).foregroundColor(StatusInk.needs)  // ping or chat, it waits on you
                Text(q.title(c.name)).font(sys(size: DS.TypeRole.label.size, weight: .semibold)).lineLimit(1)
                if let mr { Text(mr).font(sys(size: DS.TypeRole.label.size)).foregroundColor(sub) }
                Spacer(minLength: 0)
                Text(q.deadline.map { "\($0.label) · \(deadlineCountdown($0.at))" } ?? ago(q.ts))
                    .font(sys(size: DS.TypeRole.caption.size)).monospacedDigit().foregroundColor(dim)
            }
            Text(md(said)).font(chatFace(size: DS.TypeRole.body.size)).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
            let chips = Group {  // equal weight, unless autonomy.py's past answers make one likely (tier 2): that one is preselected
                ForEach(Array(q.options.enumerated()), id: \.element) { i, o in
                    AnswerChip(title: o, key: i < 9 ? "\(i + 1)" : nil, likely: q.suggest?.choice == o) { c.answer(q, o) }
                }
                if c.replyingTo != q.id {
                    Button { c.replyText = ""; c.replyingTo = q.id } label: { HStack(spacing: 6) { kbd("R"); Text(q.options.isEmpty ? "Reply" : "Other…") } }
                        .buttonStyle(.plain).font(sys(size: DS.TypeRole.label.size))
                        .padding(.horizontal, DS.Space.s8).frame(minHeight: DS.Layout.controlHeightMd)
                        .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(DS.Palette.elementHover, dark: isDark))).contentShape(Rectangle())
                }
            }
            ViewThatFits(in: .horizontal) {
                HStack(spacing: DS.Space.s8) { chips }
                VStack(alignment: .leading, spacing: DS.Space.s8) { chips }
            }
            if c.replyingTo == q.id {
                HStack(spacing: DS.Space.s8) {
                    TextField("Reply to \(c.name)…", text: $c.replyText).textFieldStyle(.plain).onSubmit(send).focused($typing)
                        .onAppear { DispatchQueue.main.async { typing = true } }
                    Button(action: send) {
                        Image(ds: "arrow-up", size: iconSize(DS.TypeRole.caption.size), medium: true).frame(width: 24, height: 24)
                            .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(accent)).foregroundColor(bg)
                    }.buttonStyle(.plain).accessibilityLabel("Send reply")
                }.padding(.leading, DS.Space.s12).padding(.trailing, 2).padding(.vertical, 2)
                    .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(bg)).overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).stroke(accent))
            }
            if let dl = q.deadline {
                HStack(spacing: DS.Space.s4) {
                    Image(ds: "waiting", size: 12)
                    Text("I’ll do “\(dl.choice)” at \(dl.label) (\(deadlineCountdown(dl.at))) unless you say otherwise.")
                        .monospacedDigit().lineLimit(2)
                }.font(sys(size: DS.TypeRole.caption.size)).foregroundColor(sub)
            }
            HStack(spacing: DS.Space.s4) {
                if let s = q.suggest {
                    Label { Text(likelyNote(s)) } icon: { Image(ds: "sparkles") }.lineLimit(1)
                        .help("Greenlight's guess from your past answers to this sort of question. Nothing is sent until you choose.")
                    Text("·")
                }
                Text(q.ping ? "Ping" : "Asked in the chat")
                Spacer(minLength: DS.Space.s8)
                if let ws = q.about {
                    Button("Open") { c.openPage(ws) }.buttonStyle(.plain).foregroundColor(sub).help("Show \(ws) in the dashboard")
                }
                Button("Dismiss") { c.dismiss(q) }.buttonStyle(.plain).foregroundColor(sub).padding(.leading, DS.Space.s8)
                    .help("Dismiss without answering (⌫)")
            }.font(sys(size: DS.TypeRole.caption.size)).foregroundColor(dim)
        }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s8)  // a row in the popover, not a card inside it (§10.13)
    }
    func send() {
        let t = c.replyText.trimmingCharacters(in: .whitespacesAndNewlines)
        if !t.isEmpty { c.answer(q, t) }
    }
}

extension Question {
    /// The workspace a ping is about (its key; "@…" keys are groups, so their one named workspace if any).
    var about: String? { key.flatMap { $0.hasPrefix("@") ? nil : $0 } ?? (ws?.count == 1 ? ws?.first : nil) }
    /// What the inbox calls it: its workspace(s), else where it came from.
    func title(_ name: String) -> String { about ?? ws.map { $0.joined(separator: ", ") } ?? (ping ? "\(name) ping" : "Your chat with \(name)") }
    /// The MR a ping names as "<workspace> (!N)", and its text without that when it's only a label ("<workspace> (!N): …").
    var label: (String?, String) {
        guard let ws = about, text.hasPrefix(ws + " (!") else { return (nil, text) }
        let from = text.index(text.startIndex, offsetBy: ws.count + 2)
        guard let close = text[from...].firstIndex(of: ")") else { return (nil, text) }
        let rest = text[text.index(after: close)...]
        return (String(text[from..<close]), rest.hasPrefix(": ") ? String(rest.dropFirst(2)) : text)
    }
}

/// One answer greenlight gave for you, in Settings › Autonomy: what, when, how sure, and reconsideration.
struct AutonomyActRow: View {
    let a: AutonomyReport.Act, title: String, fg: Color, dim: Color, undo: () -> Void
    var body: some View {
        let said = a.text.map { String(splitOptions($0).0.prefix(120)) } ?? ""
        let isDeadline = a.act == "deadline"
        let expired = isDeadline && !canUndoDeadline(ts: a.ts)
        let detail = isDeadline
            ? "\(ago(Date(timeIntervalSince1970: a.ts))) · Deadline default · \(said)"
            : "\(ago(Date(timeIntervalSince1970: a.ts))) · \(Int(((a.prob ?? 0) * 100).rounded()))% sure · \(said)"
        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s12) {
            VStack(alignment: .leading, spacing: 2) {
                Text("\(a.choice) · \(title)").font(sys(size: DS.TypeRole.body.size, weight: .medium)).foregroundColor(fg)
                Text(detail)
                    .font(sys(size: DS.TypeRole.label.size)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true)
            }.frame(minWidth: 0, maxWidth: .infinity, alignment: .leading).padding(.trailing, DS.Space.s12)
            if a.undone != nil { Text("Asked again").font(sys(size: DS.TypeRole.caption.size)).foregroundColor(dim) }
            else if expired { Text("Undo expired").font(sys(size: DS.TypeRole.caption.size)).foregroundColor(dim) }
            else { Button("Ask me again", action: undo).help(isDeadline ? "Re-opens the question (available within 24 h)" : "Asks you again; it does not reverse an action already taken") }
        }.padding(.horizontal, DS.Space.s16).padding(.vertical, 10)
    }
}

/// Whether a deadline default settled at `ts` is still within its 24-hour undo window.
func canUndoDeadline(ts: Double, now: Date = Date()) -> Bool {
    now.timeIntervalSince1970 - ts <= 24 * 3600
}

/// Relative countdown string for a deadline epoch timestamp (e.g. "in 2h 15m", "in 4m", "due now").
func deadlineCountdown(_ at: Double, now: Date = Date()) -> String {
    let diff = max(0, Int((at - now.timeIntervalSince1970).rounded()))
    if diff == 0 { return "due now" }
    if diff < 60 { return "in <1m" }
    let mins = (diff + 59) / 60
    if mins < 60 { return "in \(mins)m" }
    let hrs = mins / 60, rem = mins % 60
    return rem == 0 ? "in \(hrs)h" : "in \(hrs)h \(rem)m"
}

/// The badge under a preselected chip: "Likely: keep · you picked it 6 of 7 times (86%)".
func likelyNote(_ s: Suggest) -> String {
    "Likely: \(s.choice) · you picked it \(s.agree) of \(s.count) time\(s.count == 1 ? "" : "s") (\(Int((s.prob * 100).rounded()))%)"
}

/// An inbox answer: a restrained amber outline, filled on hover; choosing sends it. likely: preselected (filled, a check).
struct AnswerChip: View {
    let title: String
    var key: String?  // its number key, shown as a badge
    var likely = false
    let action: () -> Void
    @StateObject private var hover = Flag()  // not @State: see Config.swift
    var body: some View {
        Button(action: action) {
            HStack(spacing: 6) {
                if let key { kbd(key) }
                if likely { Image(ds: "check", size: iconSize(DS.TypeRole.caption.size), medium: true) }
                Text(title)
            }
            .padding(.horizontal, DS.Space.s8).frame(minHeight: DS.Layout.controlHeightMd)  // a secondary button (§10.2): the suggested one says so with a check and weight
            .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(hover.on ? DS.Palette.elementActive : DS.Palette.elementHover, dark: isDark)))  // one step up: the popover is bg.raised, which is element.rest in dark
            .contentShape(Rectangle())
        }.buttonStyle(.plain).font(sys(size: DS.TypeRole.label.size, weight: likely ? .semibold : .regular)).onHover { hover.on = $0 }
            .accessibilityLabel(likely ? "\(title), suggested" : title)
    }
}
final class Flag: ObservableObject { @Published var on = false }

/// Reusable hover-tooltip state so `App.showTab` updates one panel in place without allocating an NSHostingView per hover.
final class HintState: ObservableObject {
    @Published var text = ""
}
struct HintTabView: View {
    @ObservedObject var state: HintState
    var body: some View { HintTab(text: state.text) }
}

/// The hover hint, by the cursor (App.showTab).
struct HintTab: View {
    let text: String
    var body: some View {
        let shape = RoundedRectangle(cornerRadius: DS.Radius.sm)
        HStack(spacing: DS.Space.s8) {
            Circle().fill(accent).frame(width: 6, height: 6)
            Text(text).font(sys(size: DS.TypeRole.caption.size)).foregroundColor(fg).lineLimit(3).fixedSize(horizontal: false, vertical: true)
        }.padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s4 + 2)
            .background(shape.fill(bg)).overlay(shape.stroke(edge))
            .preferredColorScheme(isDark ? .dark : .light)
    }
}
/// The hint's size: its one line, or wrapped at 480 pt (a long name), so it never runs off screen.
/// Measured directly with NSFont/CoreText instead of allocating a throwaway NSHostingController on every hover.
func hintSize(_ text: String) -> NSSize {
    let pt = DS.TypeRole.caption.size * fontSize / 13
    let font = NSFont.systemFont(ofSize: pt, weight: .regular)
    let maxTextW: CGFloat = 480 - (DS.Space.s12 * 2 + 6 + DS.Space.s8)
    let maxH = ceil(font.ascender - font.descender + font.leading) * 3 + 2
    let rect = (text as NSString).boundingRect(
        with: NSSize(width: maxTextW, height: maxH),
        options: [.usesLineFragmentOrigin, .usesFontLeading],
        attributes: [.font: font]
    )
    let w = ceil(rect.width) + DS.Space.s12 * 2 + 6 + DS.Space.s8 + 2
    let h = ceil(min(rect.height, maxH)) + (DS.Space.s4 + 2) * 2 + 2
    return NSSize(width: min(480, max(44, w)), height: max(22, h))
}
/// Where the hint goes: just below and right of the cursor (clear of the arrow), as a tooltip does; above it near the
/// screen's bottom (high enough to clear most of a control the cursor is in), and shifted left near its right edge, so it's never off screen.
func hintFrame(_ size: NSSize, mouse m: NSPoint, screen v: NSRect) -> NSRect {
    var r = NSRect(x: m.x + 10, y: m.y - 22 - size.height, width: size.width, height: size.height)
    if r.minY < v.minY + 4 { r.origin.y = m.y + 24 }
    r.origin.x = max(v.minX + 4, min(r.origin.x, v.maxX - size.width - 4))
    return r
}

/// Settings over the whole window (dashboard and chat), not just the chat pane.
/// The bell's inbox, over the dashboard under the top bar's bell: App.inboxHost.
struct InboxOverlay: View {
    @ObservedObject var c: Core
    var body: some View {
        if c.inboxOpen {
            ZStack(alignment: .topTrailing) {
                Color.clear.contentShape(Rectangle()).onTapGesture { c.inboxOpen = false }  // no scrim: the dashboard stays readable
                VStack(spacing: 0) { Inbox(c: c); Spacer(minLength: 0) }.frame(width: 400).padding(.top, DS.Layout.barHeight + DS.Space.s8).padding(.trailing, DS.Space.s16).padding(.bottom, DS.Space.s16)
                Button("") { c.inboxOpen = false }.keyboardShortcut(.cancelAction).opacity(0).frame(width: 0, height: 0)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .foregroundColor(fg)
            .preferredColorScheme(isDark ? .dark : .light)
            .font(sys(size: DS.TypeRole.body.size))
        }
    }
}

/// One accent swatch (§10.20): the accent's solid fill, a ring and a check when it's the one you're on.
