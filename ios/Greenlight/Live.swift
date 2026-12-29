import Live
import SwiftUI

/// Live Chat: what you said, Chief's answer in large type, its choices as buttons, and what the call is doing.
struct LiveChat<Tabs: View, Choices: View>: View {
    let call: Call
    let line: ChatLine?
    let next: String?  // said while Chief was on something else: it goes once that's done
    @Binding var words: String
    let note: String?, going: Bool
    let send: () -> Void
    @ViewBuilder let tabs: () -> Tabs
    @ViewBuilder let choices: (Turn, ChatLine) -> Choices
    @Environment(\.dynamicTypeSize) private var size  // at the largest sizes the words and buttons get the needles' room
    @State private var typing = false
    @FocusState private var field: Bool

    var body: some View {
        VStack(spacing: 0) {
            ZStack {
                Text("Live Chat").type(DS.TypeRole.title).foregroundStyle(Color.ink).accessibilityAddTraits(.isHeader).accessibilityIdentifier("title")
                Button { call.end() } label: { Image(ds: "chevron-down", size: 20).foregroundStyle(Color.ink).frame(width: 44, height: 44).contentShape(.rect) }
                    .buttonStyle(.plain).accessibilityLabel("End and go back to typed chat")
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .padding(.horizontal, DS.Space.s4)
            tabs()
                .padding(.horizontal, DS.Space.s16)
            ScrollView {
                VStack(alignment: .leading, spacing: DS.Space.s16) { said }
                    .frame(maxWidth: .infinity, alignment: .leading).padding(DS.Space.s16)
            }
            .scrollBounceBehavior(.basedOnSize)
            // not in the place of the last answer: these words can be anyone's nearby, and that answer may be waiting for your OK
            if !call.heard.isEmpty {
                you(call.heard).lineLimit(3).truncationMode(.head)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s8).accessibilityIdentifier("heard")
            }
            if !typing && !size.isAccessibilitySize { Needles(phase: call.muted ? .connecting : call.phase).frame(minHeight: 60, maxHeight: 220).padding(.horizontal, DS.Space.s16) }
            Text(state).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted).multilineTextAlignment(.center)
                .padding(DS.Space.s12).accessibilityIdentifier("call-state")
            if typing {
                Composer(prompt: "Ask Chief", words: $words, note: note, going: going, send: send).focused($field)
                    .onAppear { field = true }  // asked for before the field is there, the keyboard may stay away
            } else if let note { Note(words: note).padding(.horizontal, DS.Space.s16) }
            HStack(alignment: .top, spacing: DS.Space.s32) {
                round(call.muted ? "mic-off" : "mic", call.muted ? "Unmute" : "Mute") { call.mute(!call.muted) }
                round("keyboard", typing ? "Hide keyboard" : "Type") { typing.toggle(); if !typing { field = false } }
                round("stop", "End") { call.end() }
            }
            .padding(.bottom, DS.Space.s12)
        }
        .background(Color.canvas)
    }

    @ViewBuilder private var said: some View {
        if let line, line.kind != "allowed" { you(line.text) }
        if let line, let r = line.reply {
            if !r.text.isEmpty { answer(r.text) }
            choices(r, line)
        }
        if let next { Text("Next: “\(next)”").type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted).accessibilityIdentifier("next") }
    }

    private func you(_ words: String) -> some View { Text("You: “\(words)”").type(DS.TypeRole.titleSm, 400).foregroundStyle(Color.muted) }

    /// A short first paragraph is the answer; the rest explains it.
    @ViewBuilder private func answer(_ text: String) -> some View {
        let parts = text.split(separator: "\n\n", maxSplits: 1).map(String.init)
        if let first = parts.first, first.count <= 140, case let blocks = Prose.blocks(first), blocks.count == 1, case .words = blocks[0] {
            Text(Prose.inline(first)).type(DS.TypeRole.titleLg).foregroundStyle(Color.ink).accessibilityIdentifier("reply")
            if parts.count > 1 { Prose(text: parts[1]) }
        } else {
            Prose(text: text).accessibilityIdentifier("reply")
        }
    }

    private var state: String {
        if call.muted { return "Muted. \(call.provider) can't hear you." }
        return switch call.phase {
        case .connecting: "Connecting to \(call.provider)…"
        case .listening: line?.reply?.options.isEmpty == false ? "Listening. Say an option, or anything else." : "Listening"
        case .thinking: "Chief is working on it"
        case .speaking: "Speaking. Talk to cut in."
        case .ended: "The call has ended."
        }
    }

    private func round(_ icon: String, _ name: String, _ act: @escaping () -> Void) -> some View {
        Button(action: act) {
            VStack(spacing: DS.Space.s8) {
                Image(ds: icon, size: 20).foregroundStyle(Color.ink).frame(width: 60, height: 60)
                    .background(Color(DS.Palette.elementRest), in: .circle).overlay(Circle().strokeBorder(Color.edge))
                Text(name).type(DS.TypeRole.bodyCopy).foregroundStyle(Color.muted).multilineTextAlignment(.center)
            }
            .frame(maxWidth: .infinity).contentShape(.rect)
        }
        .buttonStyle(.plain).accessibilityLabel(name)
    }
}

/// Chief's needles (DESIGN.md §10.17), swaying while it listens and turning faster while it thinks. Still under Reduce Motion.
/// ponytail: a sum of sines, not the Mac stage's coupled oscillators: at this size they look alike
private struct Needles: View {
    @Environment(\.accessibilityReduceMotion) private var still
    let phase: Call.Phase

    var body: some View {
        let quiet = phase == .connecting, speed = phase == .thinking ? 1.6 : phase == .speaking ? 1.0 : 0.4
        TimelineView(.animation(minimumInterval: 1 / 30, paused: still || quiet)) { t in
            Canvas { g, size in
                let now = still || quiet ? 0 : t.date.timeIntervalSinceReferenceDate.truncatingRemainder(dividingBy: 6283) * speed
                let step = 24.0, half = 6.0
                for y in stride(from: step / 2, to: size.height, by: step) {
                    for x in stride(from: step / 2, to: size.width, by: step) {
                        let a = sin(x / 90 + now) + cos(y / 70 - now * 0.7) + sin((x + y) / 120 + now * 0.4)
                        let (dx, dy) = (cos(a) * half, sin(a) * half)
                        let off = hypot((x - size.width / 2) / (size.width / 2), (y - size.height / 2) / (size.height / 2))
                        var p = Path()
                        p.move(to: CGPoint(x: x - dx, y: y - dy)); p.addLine(to: CGPoint(x: x + dx, y: y + dy))
                        g.stroke(p, with: .color(.ink.opacity(max(0.06, 0.5 - off * 0.4) * (quiet ? 0.4 : 1))), style: .init(lineWidth: 1.5, lineCap: .round))
                    }
                }
            }
        }
        .accessibilityHidden(true)
    }
}
