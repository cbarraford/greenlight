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
#if canImport(FoundationModels)
import FoundationModels
#endif

// MARK: voice

/// Speech-to-text engines; the right-click menu's Voice submenu picks one.
let appleOnDevice = SFSpeechRecognizer()?.supportsOnDeviceRecognition ?? false  // transcribe() asks for on-device only when this holds
let engines = [("apple", appleOnDevice ? "Apple (on-device)" : "Apple (Apple servers)"), ("whisper", "Whisper (local whisper.cpp)"), ("openai", "OpenAI Whisper API")]
let voiceFile = FileManager.default.temporaryDirectory.appendingPathComponent("greenlight-voice.wav")
var recognizer: SFSpeechRecognizer?  // must outlive its task
func whisperBin() -> String { ud.string(forKey: "whisperBin") ?? "/opt/homebrew/bin/whisper-cli" }
func whisperModel() -> String { ud.string(forKey: "whisperModel") ?? support.deletingLastPathComponent().appendingPathComponent("Greenlight/ggml-large-v3-turbo-q5_0.bin").path }  // one model, copies included


/// The whole of a recording's speech from the Apple recognizer's results (#172). On-device, a pause or 60 s of speech ends an
/// utterance: its last result carries speechRecognitionMetadata, and every result after it, including the final one, holds only
/// the next utterance. Each ended utterance is kept and the next added after it, in order. Apple's servers send one utterance
/// that grows across pauses; its final result ends it, so it is kept once.
struct Transcript {
    private var done: [String] = [], current = ""
    var text: String { (done + [current]).filter { !$0.isEmpty }.joined(separator: " ") }

    mutating func add(_ raw: String, ends: Bool) {
        let t = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if !t.isEmpty { current = t }
        if ends && !current.isEmpty { done.append(current); current = "" }
    }
}

/// Transcribes a recorded file; done(text, error) runs on any thread, exactly once, and removes the recording file afterwards.
/// Both can be set: what was heard before the engine failed, and why it stopped.
func transcribe(_ url: URL, engine: String, done: @escaping (String?, String?) -> Void) {
    let trim = { (s: String) in s.trimmingCharacters(in: .whitespacesAndNewlines) }
    let finish: (String?, String?) -> Void = { text, err in
        try? FileManager.default.removeItem(at: url)
        done(text, err)
    }
    switch engine {
    case "whisper":
        guard FileManager.default.isExecutableFile(atPath: whisperBin()) else {
            return finish(nil, "whisper-cli not found at \(whisperBin()): `brew install whisper-cpp`, or pick another engine")
        }
        DispatchQueue.global().async {
            let p = Process(), out = Pipe()
            p.executableURL = URL(fileURLWithPath: whisperBin())
            p.arguments = ["-m", whisperModel(), "-f", url.path, "-nt", "-np"]
            p.standardOutput = out
            p.standardError = FileHandle.nullDevice
            do { try p.run() } catch { return finish(nil, error.localizedDescription) }
            let text = trim(String(decoding: (try? out.fileHandleForReading.readToEnd()) ?? Data(), as: UTF8.self))
            p.waitUntilExit()
            finish(text, p.terminationStatus == 0 ? nil : "whisper-cli exited \(p.terminationStatus)")
        }
    case "openai":
        DispatchQueue.global(qos: .userInitiated).async {
            guard let key = openAIKey() else { return finish(nil, "no OpenAI key: right-click the star → Voice → Set OpenAI key…, or export OPENAI_API_KEY and relaunch") }
            let b = UUID().uuidString
            var req = URLRequest(url: URL(string: "https://api.openai.com/v1/audio/transcriptions")!)
            req.httpMethod = "POST"
            req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization")
            req.setValue("multipart/form-data; boundary=\(b)", forHTTPHeaderField: "Content-Type")
            let model = ud.string(forKey: "openaiModel") ?? "whisper-1"
            var body = Data("--\(b)\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n\(model)\r\n".utf8)
            body += Data("--\(b)\r\nContent-Disposition: form-data; name=\"file\"; filename=\"voice.wav\"\r\nContent-Type: audio/wav\r\n\r\n".utf8)
            body += (try? Data(contentsOf: url)) ?? Data()
            body += Data("\r\n--\(b)--\r\n".utf8)
            URLSession.shared.uploadTask(with: req, from: body) { data, _, err in
                let j = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
                if let t = j?["text"] as? String { return finish(trim(t), nil) }
                finish(nil, err?.localizedDescription ?? (j?["error"] as? [String: Any])?["message"] as? String ?? "unexpected reply from OpenAI")
            }.resume()
        }
    default:
        SFSpeechRecognizer.requestAuthorization { status in
            DispatchQueue.main.async {
                guard status == .authorized, let r = SFSpeechRecognizer(), r.isAvailable else {
                    return finish(nil, "speech recognition is off: System Settings → Privacy & Security → Speech Recognition")
                }
                recognizer = r
                let req = SFSpeechURLRecognitionRequest(url: url)
                req.requiresOnDeviceRecognition = r.supportsOnDeviceRecognition
                req.addsPunctuation = true
                var fired = false, heard = Transcript()
                r.recognitionTask(with: req) { res, err in
                    DispatchQueue.main.async {
                        guard !fired else { return }
                        if let res { heard.add(res.bestTranscription.formattedString, ends: res.speechRecognitionMetadata != nil || res.isFinal) }
                        if res?.isFinal == true { fired = true; _ = r; finish(heard.text, nil) }
                        else if let err { fired = true; _ = r; finish(heard.text.nilIfEmpty, err.localizedDescription) }  // what was heard, and that it stopped short
                    }
                }
            }
        }
    }
}

/// "#RRGGBB" from the dashboard's theme; gray if it isn't one.
func hexColor(_ s: String) -> Color {
    guard s.hasPrefix("#"), s.count == 7, Int(s.dropFirst(), radix: 16) != nil else { return StatusInk.queued }
    return Color(nsColor: hex(String(s.dropFirst())))
}

/// "⌃⌥V" for the saved voice shortcut.
func shortcutName(_ mods: Int, _ key: String) -> String {
    (mods & controlKey != 0 ? "⌃" : "") + (mods & optionKey != 0 ? "⌥" : "") + (mods & shiftKey != 0 ? "⇧" : "") + (mods & cmdKey != 0 ? "⌘" : "") + key
}


/// The chat's and voice mode's looks (brand/DESIGN.md §10.17): token sets on the same components, switched by the header's
/// style button. Default wears the system tokens in the current appearance; Phosphor is a mono, green-on-near-black homage to
/// the terminal, built from the neutral and Signal scales. `you` inks what you said (the captions' heard line, your turns in the
/// transcript), apart from the look's text, which inks what Chief says. `link` is the accent as text; `accent` is its fill.
struct Look { let id, name, page, stage, card, text, text2, dim, line, accent, link, you, font: String; let dark: Bool }
let sansCSS = "-apple-system,BlinkMacSystemFont,'SF Pro Text',sans-serif", monoCSS = "ui-monospace,'SF Mono',Menlo,monospace"
/// Default: the chat pane is bg.surface on the canvas, bubbles element.rest, hairlines border.subtle (§2, §10.17).
func defaultLook(dark d: Bool) -> Look {
    let p = DS.Palette.self
    return Look(id: "default", name: "Default", page: dsHex(p.bgCanvas, dark: d), stage: dsHex(p.bgSurface, dark: d), card: dsHex(p.elementRest, dark: d),
                text: dsHex(p.fgDefault, dark: d), text2: dsHex(p.fgMuted, dark: d), dim: dsHex(p.fgMuted, dark: d), line: dsHex(p.borderSubtle, dark: d),
                accent: dsHex(accentSet.solid, dark: d), link: dsHex(accentSet.fg, dark: d), you: dsHex(DS.Palette.accentFg, dark: d), font: sansCSS, dark: d)
}
/// Phosphor: always the dark scales. Signal's text step on the darkest neutral, its subtle step for wells, its solid for rules.
let phosphorLook: Look = {
    let p = DS.Palette.self
    return Look(id: "phosphor", name: "Phosphor", page: dsHex(p.bgCanvas, dark: true), stage: dsHex(p.bgCanvas, dark: true), card: dsHex(p.accentSubtle, dark: true),
                text: dsHex(p.accentFg, dark: true), text2: dsHex(p.accentFg, dark: true), dim: dsHex(p.accentHover, dark: true), line: dsHex(p.accentSolid, dark: true),
                accent: dsHex(p.accentFg, dark: true), link: dsHex(p.accentFg, dark: true), you: dsHex(p.fgDefault, dark: true), font: monoCSS, dark: true)
}()
/// The looks the style button cycles through. The six parked looks (Orb, Conversation, On Air, Editorial, HUD, Zen) are gone
/// from the pickers; a stored choice of one opens as Default.
var looks: [Look] { [defaultLook(dark: isDark), phosphorLook] }
/// A look by its stored id, in today's appearance: anything but Phosphor is Default.
func lookNamed(_ id: String?) -> Look { id == "phosphor" ? phosphorLook : defaultLook(dark: isDark) }
extension Look {
    /// What the stage page needs to wear the look: its data-look (stage.html's token overrides). Colours come from the tokens
    /// and the appearance, and a theme of your own from themeVars().
    var vars: String { "document.documentElement.dataset.look = '\(id == "phosphor" ? "phosphor" : "default")';" }
}
func hx(_ h: String, _ o: Double = 1) -> Color { Color(nsColor: hex(h)).opacity(o) }
/// WCAG contrast ratio of two hex colors (1…21): the captions keep your words at 4.5 or more on the look's stage.
func contrast(_ a: String, _ b: String) -> Double {
    func lum(_ h: String) -> Double {
        let c = hex(h), ch = [c.redComponent, c.greenComponent, c.blueComponent].map { v -> Double in let v = Double(v); return v <= 0.04045 ? v / 12.92 : pow((v + 0.055) / 1.055, 2.4) }
        return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]
    }
    let x = lum(a), y = lum(b)
    return (max(x, y) + 0.05) / (min(x, y) + 0.05)
}
/// A hex color's hue in degrees and its saturation (0…1).
func hueSat(_ h: String) -> (hue: Double, sat: Double) { let c = hex(h); return (Double(c.hueComponent) * 360, Double(c.saturationComponent)) }
/// The chat look's id ("default" or "phosphor"); Voice.look sets it.
var chatLookId = ud.string(forKey: "stageStyle") == "phosphor" ? "phosphor" : "default"
/// The chat window (standard and live) wears the same look. Chat views adopt Looked: its members shadow the app-wide color
/// globals (bg, fg, accent, card…, theme) and chatFace, so their bodies read the look's tokens unchanged.
var chatLook: Look { lookNamed(chatLookId) }
protocol Looked {}
extension Looked {
    var lk: Look { chatLook }
    var bg: Color { hx(lk.stage) }
    var page: Color { hx(lk.page) }
    var fg: Color { hx(lk.text) }
    var accent: Color { hx(lk.accent) }
    var link: Color { hx(lk.link) }
    var onAccent: Color { mono ? page : Color(accentSet.onSolid, dark: lk.dark) }
    var card: Color { hx(lk.card) }
    var surface: Color { hx(lk.card) }
    var line: Color { hx(lk.line) }
    var edge: Color { mono ? line : Color(DS.Palette.borderDefault, dark: lk.dark) }
    var dim: Color { hx(lk.dim) }
    var faint: Color { mono ? dim : Color(DS.Palette.fgFaint, dark: lk.dark) }
    var sub: Color { hx(lk.text2) }
    var youInk: Color { hx(lk.you) }  // what you said, apart from Chief's words in fg
    var bubble: Color { hx(lk.card) }
    var mono: Bool { lk.id == "phosphor" }
    /// Status colours (§2.4), one meaning each, in the look's appearance: never the accent.
    func state(_ c: DSColor) -> Color { Color(c, dark: lk.dark) }
    var needs: Color { state(DS.Palette.statusNeedsSolid) }
    var needsInk: Color { state(DS.Palette.statusNeedsFg) }
    var done: Color { state(DS.Palette.statusDoneFg) }
    var crashed: Color { state(DS.Palette.statusCrashedSolid) }
    var crashedInk: Color { state(DS.Palette.statusCrashedFg) }
    var working: Color { state(DS.Palette.statusWorkingFg) }
    /// The conversation's text in the look's face: mono for Phosphor, else the chosen chat font.
    func chatFace(size: CGFloat, weight: Font.Weight = .regular) -> Font {
        mono ? sys(size: size, weight: weight, design: .monospaced) : sys(size: size, weight: weight, face: chatFont)
    }
    /// A type role in the look's face for chrome: mono for Phosphor.
    func ui(_ t: DSType, _ w: Font.Weight? = nil) -> Font { sys(size: t.size, weight: w ?? t.fontWeight, design: mono ? .monospaced : .default) }
}

/// Claude Code's live line, under the reply in the chat and in every voice look: the running call, then the spinner with time, tokens and speed.
/// ponytail: no live shell output; claude's stream only sends a tool's elapsed seconds while it runs.
struct Activity: View {
    @ObservedObject var c: Core
    @ObservedObject var r: Run
    let fg: Color, dim: Color, accent: Color, size: CGFloat
    var body: some View {
        let t = max(0, c.now.timeIntervalSince(r.start)), cur = r.steps.last.flatMap { $0.ok == nil ? $0 : nil }
        let w = r.stopping ? "Stopping…" : c.voice.waitWord.hasSuffix("…") ? c.voice.waitWord : c.voice.waitWord + "…"
        let bits = [fmt(t), c.outTok > 0 ? "↓ \(kfmt(c.outTok)) tokens" : nil, c.tps > 0 ? "\(Int(c.tps)) tok/s" : nil,
                    r.thinking ? "thinking" : nil].compactMap { $0 }.joined(separator: " · ")
        VStack(alignment: .leading, spacing: 2) {
            if let s = cur {
                Text("\(Text("⏺ ").foregroundColor(accent))\(r.call.isEmpty ? s.title : r.call)").foregroundColor(fg).lineLimit(1).truncationMode(.middle)
                Text("  ⎿  Running… \(fmt(c.now.timeIntervalSince(s.start)))").foregroundColor(dim)
            }
            Text("\(Text(["·", "✢", "✳", "✶", "✻", "✽"][Int(t) % 6] + " ").foregroundColor(accent))\(Text(w).foregroundColor(fg)) \(Text("(\(bits))").foregroundColor(dim))").lineLimit(1)
        }.font(sys(size: size, design: .monospaced)).textSelection(.enabled).accessibilityElement(children: .combine)
    }
}

/// A workspace's agent (Claude Code, Codex…) that's working or asking you, from dash.py's snapshot (finished ones aren't counted); id is the worktree's path.
struct Agent: Equatable, Identifiable { let id: String, name: String, state: String, type: String }
func agentsOf(_ pucks: [[String: Any]]) -> [Agent] {
    pucks.compactMap { p in
        guard let a = p["agent"] as? [String: Any], let st = a["state"] as? String, ["working", "waiting"].contains(st), let path = p["path"] as? String else { return nil }
        return Agent(id: path, name: p["name"] as? String ?? path, state: st, type: a["type"] as? String ?? "")
    }.sorted { ($0.state == "waiting" ? 0 : 1, $0.name) < ($1.state == "waiting" ? 0 : 1, $1.name) }
}

enum Talk { case speaking, listening, thinking, muted }
/// Who has the floor: Chief speaking or thinking comes first; with neither, you're heard unless you muted the mic.
func voiceTalk(speaking: Bool, thinking: Bool, micMuted: Bool) -> Talk { speaking ? .speaking : thinking ? .thinking : micMuted ? .muted : .listening }
/// The status every look shows: muted is said even while Chief speaks or thinks, since some looks show only this.
func voiceTalkLabel(_ t: Talk, micMuted: Bool = false) -> String {
    switch t {
    case .speaking: return micMuted ? "Speaking · muted" : "Speaking"
    case .thinking: return micMuted ? "Thinking · muted" : "Thinking"
    case .muted: return "Muted"
    case .listening: return "Listening"
    }
}
/// Window ▸ the mic's item, by what choosing it does now.
func micMenuTitle(muted: Bool) -> String { muted ? "Unmute Microphone" : "Mute Microphone" }
/// Every look's hint line while the mic is muted, whoever has the floor.
let mutedHint = "mic muted · ⇧⌘M unmutes"
/// Push to talk's hint while the mic waits for you (#14).
func pttHint(_ key: Int = Voice.pttKey) -> String { "hold \(key == kVK_Space ? "Space" : "the talk key") or the talk button to talk" }
/// Whether talking over the voice cuts it off: only with echo cancellation (else the mic hears the voice itself), and GPT-Live
/// takes turns on its own whatever "Interrupt by talking" says.
func voiceInterruptible(live: Bool, vp: Bool, bargeIn: Bool) -> Bool { vp && (live || bargeIn) }
/// What every look shows, from Voice and Core.
struct Live {
    let v: Voice, c: Core
    var talk: Talk { voiceTalk(speaking: v.speaking > 0, thinking: c.run != nil, micMuted: v.micMuted) }
    var label: String { voiceTalkLabel(talk, micMuted: v.micMuted) }
    var hint: String { v.micMuted ? (v.pttOn ? pttHint() : mutedHint) : talk == .speaking ? (!v.fallback.isEmpty && !v.isLive ? "Apple's voice: \(v.fallback)" : voiceInterruptible(live: v.isLive, vp: v.vp, bargeIn: v.bargeIn) ? "talk to interrupt" : "speaking") : talk == .thinking ? "say “stop” to cancel" : "say “goodbye” to end voice mode" }
    var heard: String { v.captions ? v.heard : "" }
    var said: String { v.captions ? v.caption : "" }  // the sentence being spoken: the stage shows the [screen] text, which can differ
    var frac: Double { c.ctxFull }
    var pct: Int { Int((frac * 100).rounded()) }
    var known: Bool { c.window > 0 }  // else tokens only: an unknown window is no "0%"
    var high: Bool { frac > 0.75 }
    var tokens: String { c.window > 0 ? "\(kfmt(c.context)) of \(kfmt(c.window))" : kfmt(c.context) }
    var name: String { c.name }
    /// The live line, in the look's colors, while Chief works (off in Settings → Chat & voice).
    /// With verbose activity on, the live log's newest lines follow it.
    @ViewBuilder func activity(_ l: Look, ink: Color? = nil, accent: Color? = nil, size: CGFloat = DS.TypeRole.label.size) -> some View {
        if c.verbose {
            VStack(alignment: .leading, spacing: 6) {
                if c.liveLine, let r = c.run { Activity(c: c, r: r, fg: ink ?? hx(l.text), dim: hx(l.dim), accent: accent ?? hx(l.accent), size: size) }
                FeedTail(f: c.feed, n: 3, fg: ink ?? hx(l.text), dim: hx(l.dim), accent: accent ?? hx(l.accent), size: size - 1)
            }.frame(maxWidth: .infinity, alignment: .leading)
        } else if c.liveLine, let r = c.run { Activity(c: c, r: r, fg: ink ?? hx(l.text), dim: hx(l.dim), accent: accent ?? hx(l.accent), size: size).frame(maxWidth: .infinity, alignment: .leading) }
    }
    func clear() { v.run(.reset) }
    /// The stage, inset in its card so the card's rounded corners show (the web view itself is square); the header's
    /// transcript knob swaps in the conversation as text, without leaving voice mode.
    func stage(_ l: Look, r: CGFloat = DS.Radius.md, pad: CGFloat = DS.Space.s8, border: Color? = nil) -> some View {
        Group { if v.transcript { StageTranscript(c: c) } else { StageWeb(web: v.stageWeb).padding(pad) } }.frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(RoundedRectangle(cornerRadius: r).fill(hx(l.stage)))
            .overlay(RoundedRectangle(cornerRadius: r).stroke(border ?? .clear))
    }
    /// The context readout as a button: its popover has the totals and Compact.
    func ctx<L: View>(@ViewBuilder _ label: () -> L) -> some View {
        Button { c.ctxOpen.toggle() } label: { label() }.buttonStyle(.plain).accessibilityLabel("Context, \(c.ctxSpoken)").modifier(CtxPop(c: c))
    }
    func clearButton<L: View>(@ViewBuilder _ label: () -> L) -> some View {
        Button(action: clear) { label() }.buttonStyle(.plain).help("Clear the context and start a new conversation (or say “reset”)").accessibilityLabel("Clear the context")
    }
}

/// Voice mode's transcript, in the stage's card: the chat's messages, without its composer (you talk), newest in view.
struct StageTranscript: View {
    @ObservedObject var c: Core
    var body: some View {
        ScrollViewReader { sv in
            ScrollView {
                VStack(alignment: .leading, spacing: DS.Space.s12) {
                    ForEach(c.shown) { m in
                        MsgView(m: m, c: c, name: c.name, ask: c.question(for: m), busy: c.run != nil || c.clearing > 0, canApprove: c.canApprove(m))
                    }
                    if let r = c.run { RunCard(r: r, c: c) }
                    Color.clear.frame(height: 1).id("bottom")
                }.padding(DS.Space.s12)
            }.lineLimit(nil)  // Phosphor caps its stage column at 4 lines: not the messages
            .onAppear { DispatchQueue.main.async { sv.scrollTo("bottom", anchor: .bottom) } }  // after layout, or it lands short
            .onChange(of: c.msgs.count) { sv.scrollTo("bottom") }
            .onChange(of: c.run?.live.count ?? -1) { sv.scrollTo("bottom") }
        }.id(c.look)
    }
}

/// Voice mode's screen, in place of the chat, in the look the header's style button last picked (§10.18).
struct StageView: View {
    @ObservedObject var v: Voice
    @ObservedObject var c: Core
    var body: some View {
        let s = Live(v: v, c: c), l = lookNamed(v.look.id)  // Default follows today's appearance
        Group {
            if l.id == "phosphor" { PhosphorLook(s: s, l: l) } else { DefaultLook(s: s, l: l) }
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            VStack(spacing: 0) { DwimToastBar(c: c, l: l).padding(.horizontal, DS.Space.s12).padding(.bottom, DS.Space.s8); StageFiles(c: c, l: l); StageQuickBar(v: v, c: c, l: l) }
                .animation(.easeOut(duration: DS.Duration.fast), value: c.toast)
        }
        .background(hx(l.page))
        .overlay { DropArea(c: c) }  // files dragged anywhere on the stage go with what you say next, as on the chat
        .overlay { if c.dropping { StageDropHint(l: l) } }
        .environment(\.colorScheme, l.dark ? .dark : .light)
    }
}

/// StageQuickBar's text (an object, not @State: see Config.swift).
final class Draft: ObservableObject { @Published var text = "" }

/// The stage's foot (#14): type or paste a branch name, an MR number or a stack trace into the voice session without leaving it
/// (Return sends, ⌥Return a new line), the mic's mode (open mic or push to talk) and, in push to talk, the button you hold to talk.
struct StageQuickBar: View {
    @ObservedObject var v: Voice
    @ObservedObject var c: Core
    let l: Look
    @StateObject private var draft = Draft()  // not @State: see Config.swift
    @FocusState private var focused: Bool
    var mono: Bool { l.id == "phosphor" }
    var r: CGFloat { mono ? 0 : DS.Radius.sm }
    var body: some View {
        HStack(spacing: DS.Space.s8) {
            modeButton
            TextField("Type or paste for \(c.name)", text: $draft.text, axis: .vertical)
                .textFieldStyle(.plain).font(ds(DS.TypeRole.body, mono: mono)).foregroundColor(hx(l.text)).lineLimit(1...5)
                .focused($focused).onSubmit(send)
                .padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s4).frame(minHeight: DS.Layout.controlHeightMd)
                .background(RoundedRectangle(cornerRadius: r).fill(hx(l.page)))
                .overlay(RoundedRectangle(cornerRadius: r).stroke(focused ? hx(l.accent) : hx(l.line), style: StrokeStyle(lineWidth: 1, dash: mono ? [4, 3] : [])))
                .accessibilityLabel("Type or paste for \(c.name)").accessibilityHint("Return sends it as your next turn")
            if v.pttOn { holdButton }
            Button(action: send) {
                Image(ds: "arrow-up", size: iconSize(DS.TypeRole.body.size)).frame(width: DS.Layout.controlHeightMd, height: DS.Layout.controlHeightMd).contentShape(Rectangle())
            }.buttonStyle(.plain).foregroundColor(blank ? hx(l.dim).opacity(0.5) : hx(l.text)).disabled(blank)
                .help("Send to \(c.name) (Return)").accessibilityLabel("Send")
        }.padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
            .background(hx(l.stage)).overlay(alignment: .top) { Rectangle().fill(hx(l.line)).frame(height: 1) }
    }
    var blank: Bool { draft.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
    func send() {
        guard !blank else { return }
        v.typed(draft.text); draft.text = ""
        if v.pttOn { focused = false }  // hand the keys back so Space works as push to talk right away
    }
    /// Open mic or push to talk, as a quiet button that switches between them (GPT-Live: open mic only).
    var modeButton: some View {
        Button { v.ptt.toggle() } label: {
            HStack(spacing: DS.Space.s4) {
                Text(v.pttOn ? "Push to talk" : "Open mic").font(ds(DS.TypeRole.label, mono: mono)).lineLimit(1).fixedSize()
                Image(ds: "chevron-up-down", size: iconSize(DS.TypeRole.label.size))
            }.padding(.horizontal, DS.Space.s8).frame(height: DS.Layout.controlHeightMd).contentShape(Rectangle())
        }.buttonStyle(.plain).foregroundColor(hx(l.dim)).disabled(v.isLive && v.on)
            .help(v.isLive && v.on ? "\(v.live.api.name) takes turns on its own: open mic only" : v.pttOn ? "Switch to open mic: it hears you whenever you talk" : "Switch to push to talk: it hears you only while you hold to talk")
            .accessibilityLabel("Mic mode: \(v.pttOn ? "push to talk" : "open mic")").accessibilityHint("Switches the mic mode")
    }
    /// Held: the mic listens; let go: what it heard goes. Space (with no text field focused) does the same.
    var holdButton: some View {
        HStack(spacing: DS.Space.s4) {
            Image(ds: v.holding ? "waveform" : "mic", size: iconSize(DS.TypeRole.label.size))
            Text(v.holding ? "Listening" : "Hold to talk").font(ds(DS.TypeRole.label, mono: mono)).lineLimit(1).fixedSize()
        }.padding(.horizontal, DS.Space.s12).frame(height: DS.Layout.controlHeightMd)
            .foregroundColor(v.holding ? hx(l.text) : hx(l.dim))
            .background(RoundedRectangle(cornerRadius: r).fill(v.holding ? hx(l.accent).opacity(mono ? 0.25 : 0.18) : hx(l.card)))
            .overlay(RoundedRectangle(cornerRadius: r).stroke(v.holding ? hx(l.accent) : .clear))
            .scaleEffect(v.holding ? 0.97 : 1)
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 0).onChanged { _ in v.pttDown() }.onEnded { _ in v.pttUp() })
            .help("Hold to talk; let go to send. Or hold \(Voice.pttKey == kVK_Space ? "Space" : "the talk key").")
            .accessibilityElement(children: .ignore).accessibilityLabel(v.holding ? "Listening, release to send" : "Hold to talk")
            .accessibilityAddTraits(.isButton).accessibilityAction { v.holding ? v.pttUp() : v.pttDown() }
    }
}

/// Voice mode's files: the ones waiting to go with what you say next (dropped on the stage, pasted, or picked with the header's
/// paperclip), each with × to take it off; why the last one couldn't attach; and that some are still being read. Nothing when there are none.
struct StageFiles: View {
    @ObservedObject var c: Core
    let l: Look
    var body: some View {
        if !c.files.isEmpty || !c.fileNote.isEmpty || c.reading > 0 {
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                if !c.files.isEmpty || c.reading > 0 {
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: DS.Space.s8) {
                            ForEach(c.files) { chip($0) }
                            if c.reading > 0 { HStack(spacing: DS.Space.s4) { ProgressView().controlSize(.mini); Text("Reading…") }.font(ds(DS.TypeRole.caption)).foregroundColor(hx(l.dim)) }
                        }
                    }
                    Text(c.reading > 0 && c.files.isEmpty ? "Checking the file…" : "\(c.files.count == 1 ? "Goes" : "These go") to \(c.name) with what you say next")
                        .font(ds(DS.TypeRole.caption)).foregroundColor(hx(l.dim)).lineLimit(1)
                }
                if !c.fileNote.isEmpty {
                    Label { Text(c.fileNote) } icon: { Image(ds: "needs", size: iconSize(DS.TypeRole.caption.size)) }.font(ds(DS.TypeRole.labelSm))
                        .foregroundColor(Color(DS.Palette.statusNeedsFg, dark: l.dark))
                        .fixedSize(horizontal: false, vertical: true).accessibilityLabel("Not attached: \(c.fileNote)")
                }
            }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s8).frame(maxWidth: .infinity, alignment: .leading)
                .background(hx(l.stage)).overlay(alignment: .top) { Rectangle().fill(hx(l.line)).frame(height: 1) }
        }
    }
    func chip(_ f: ChatFile) -> some View {
        HStack(spacing: DS.Space.s4) {
            if let t = f.thumb { Image(nsImage: t).resizable().aspectRatio(contentMode: .fill).frame(width: 18, height: 18).clipShape(RoundedRectangle(cornerRadius: DS.Radius.xs)) }
            else { Image(ds: "file-text", size: iconSize(DS.TypeRole.caption.size, scaled: false)).foregroundColor(hx(l.dim)) }
            Text(f.name).font(ds(DS.TypeRole.labelSm)).foregroundColor(hx(l.text)).lineLimit(1).truncationMode(.middle).frame(maxWidth: 150, alignment: .leading)
            Text(byteSize(f.data.count)).font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(hx(l.dim)).lineLimit(1).fixedSize()
            Button { c.files.removeAll { $0.id == f.id } } label: {
                Image(ds: "close", size: iconSize(9, scaled: false), medium: true).foregroundColor(hx(l.dim)).frame(width: 16, height: 16)
            }.buttonStyle(.plain).accessibilityLabel("Remove \(f.name)")
        }.padding(.leading, DS.Space.s4).padding(.trailing, DS.Space.s4).frame(height: DS.Layout.controlHeightSm)
            .background(RoundedRectangle(cornerRadius: l.id == "phosphor" ? 0 : DS.Radius.sm).fill(hx(l.card)))
            .help("\(f.kindName), goes to \(c.name) with what you say next")
            .accessibilityElement(children: .contain).accessibilityLabel("Attached \(f.name), \(byteSize(f.data.count))")
    }
}
/// Files dragged over the stage: where they'll go, in the stage's look.
struct StageDropHint: View {
    let l: Look
    var body: some View {
        let r = l.id == "phosphor" ? 0 : DS.Radius.lg
        RoundedRectangle(cornerRadius: r).fill(hx(l.page).opacity(0.9))
            .overlay(RoundedRectangle(cornerRadius: r).stroke(hx(l.accent), style: StrokeStyle(lineWidth: 2, dash: [6, 4])))
            .overlay(VStack(spacing: DS.Space.s8) {
                Image(ds: "attach", size: iconSize(DS.TypeRole.title.size, scaled: false)).foregroundColor(hx(l.link))
                Text("Drop to attach").font(ds(DS.TypeRole.titleSm)).foregroundColor(hx(l.text))
                Text("Goes with what you say next: \(ChatFile.supported)").font(ds(DS.TypeRole.caption)).foregroundColor(hx(l.dim)).multilineTextAlignment(.center)
            }.padding(.horizontal, DS.Space.s24))
            .padding(DS.Space.s12).allowsHitTesting(false).accessibilityHidden(true)
    }
}

/// The last n levels, Chief's where it's louder (it's speaking), yours otherwise.
func levels(_ m: Meter, _ n: Int) -> [(Float, Bool)] { zip(m.chief, m.you).suffix(n).map { a, b in (max(a, b), a >= b && a > 0) } }

/// Waveform bars: Chief's in `on`, yours in `off`.
struct Bars: View {
    @ObservedObject var m: Meter
    var n = 44, w: CGFloat = 2, gap: CGFloat = 2, h: CGFloat = 24, on: Color, off: Color
    @Environment(\.accessibilityReduceMotion) private var still
    var body: some View {
        HStack(alignment: .center, spacing: gap) {
            ForEach(Array(levels(m, n).enumerated()), id: \.offset) { _, x in
                Capsule().fill(x.1 ? on : off).frame(width: w, height: 2 + CGFloat(x.0) * (h - 2))
            }
        }.frame(height: h).animation(still ? nil : .linear(duration: 0.06), value: m.you).accessibilityHidden(true)
    }
}

struct HLine: Shape { func path(in r: CGRect) -> Path { Path { $0.move(to: CGPoint(x: 0, y: r.midY)); $0.addLine(to: CGPoint(x: r.maxX, y: r.midY)) } } }

/// Who has the floor, as a glyph: the meter's wave while either of you speaks, the working ring while Chief thinks.
func talkGlyph(_ t: Talk) -> String { t == .thinking ? "working" : t == .muted ? "mic-off" : t == .listening ? "mic" : "waveform" }

// MARK: Default: the system tokens. A header (name, who has the floor), the stage card, the captions, and a bar with the wave,
// the context used and Start over.

struct DefaultLook: View {
    let s: Live, l: Look
    var body: some View {
        let muted = hx(l.dim)
        VStack(spacing: DS.Space.s12) {
            HStack(spacing: DS.Space.s8) {
                Text(s.name).font(ds(DS.TypeRole.strong)).foregroundColor(hx(l.text))
                Label { Text(voiceTalkLabel(s.talk, micMuted: s.v.micMuted)) } icon: { Image(ds: talkGlyph(s.talk), size: iconSize(DS.TypeRole.label.size)).modifier(Spin(active: s.talk == .thinking)) }
                    .font(ds(DS.TypeRole.label)).foregroundColor(s.talk == .thinking ? Color(DS.Palette.statusWorkingFg, dark: l.dark) : muted)
                Spacer(minLength: DS.Space.s8)
                Text(s.hint).font(ds(DS.TypeRole.caption)).foregroundColor(muted).lineLimit(1)
            }
            s.stage(l, r: DS.Radius.md, pad: DS.Space.s8, border: hx(l.line))
            if !s.heard.isEmpty {  // captions: your words, in a bubble
                HStack { Spacer(minLength: DS.Space.s48)
                    Text(s.heard).font(ds(DS.TypeRole.bodyCopy, face: chatFont)).foregroundColor(hx(l.text)).lineLimit(4)
                        .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8).background(RoundedRectangle(cornerRadius: DS.Radius.md).fill(hx(l.card))) }
            }
            if !s.said.isEmpty { Text(s.said).font(ds(DS.TypeRole.bodyCopy, face: chatFont)).foregroundColor(hx(l.text)).lineLimit(4).frame(maxWidth: .infinity, alignment: .leading) }  // and what's being said
            s.activity(l)
            HStack(spacing: DS.Space.s12) {
                Bars(m: s.v.meter, n: 40, on: hx(l.accent), off: Color(DS.Palette.borderDefault, dark: l.dark))
                Spacer(minLength: DS.Space.s4)
                if s.c.context > 0 { s.ctx {
                    Label { Text(s.known ? "\(s.pct)% context" : "\(s.tokens) tokens") } icon: { if s.high { Image(ds: "needs", size: iconSize(DS.TypeRole.label.size)) } }
                        .font(ds(DS.TypeRole.label).monospacedDigit()).foregroundColor(s.high ? Color(DS.Palette.statusNeedsFg, dark: l.dark) : muted)
                } }  // nothing to say until the conversation has used some
                s.clearButton {
                    Label { Text("Start over") } icon: { Image(ds: "compose", size: iconSize(DS.TypeRole.label.size)) }.font(ds(DS.TypeRole.label)).foregroundColor(hx(l.text))
                        .padding(.horizontal, DS.Space.s8).frame(height: DS.Layout.controlHeightMd).background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(hx(l.card)))
                }
            }
        }.padding(DS.Space.s16)
    }
}

// MARK: Phosphor: the terminal's spirit, mono and green on near-black. Shell prompts and brackets, dashed rules, no glow.

struct PhosphorLook: View {
    let s: Live, l: Look
    var body: some View {
        let ink = hx(l.text), faint = hx(l.dim), f = Int((s.frac * 10).rounded())
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: DS.Space.s8) {
                Text("\(s.name.lowercased())@greenlight"); Text("~/voice").foregroundColor(faint)
                Spacer(); Text("[\((s.v.micMuted ? "Muted" : s.label).lowercased())]").foregroundColor(faint)  // short: the line is full; "wait" below says thinking
            }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12)
            HLine().stroke(faint, style: StrokeStyle(lineWidth: 1, dash: [4, 3])).frame(height: 1)
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                Text("$ stage --live").foregroundColor(faint)
                s.stage(l, r: 0, pad: 0)
                if !s.heard.isEmpty { Text("\(Text("you> ").foregroundColor(faint))\(Text(s.heard).foregroundColor(hx(l.you)))") }
                if !s.said.isEmpty { Text("\(Text("\(s.name.lowercased())> ").foregroundColor(faint))\(s.said)\(s.talk == .speaking ? " █" : "")") }
                s.activity(l, accent: ink, size: DS.TypeRole.code.size)
            }.lineLimit(4).padding(DS.Space.s16)
            HStack(spacing: DS.Space.s12) { Text(s.talk == .speaking ? s.name.lowercased() : s.talk == .listening ? "you" : s.talk == .muted ? "muted" : "wait").foregroundColor(faint); Glyphs(m: s.v.meter, talk: s.talk) }
                .padding(.horizontal, DS.Space.s16).padding(.bottom, DS.Space.s12)
            HLine().stroke(faint, style: StrokeStyle(lineWidth: 1, dash: [4, 3])).frame(height: 1)
            HStack(spacing: DS.Space.s12) {
                s.ctx { Text("ctx [\(String(repeating: "#", count: f) + String(repeating: ".", count: 10 - f))] \(s.c.ctxShort)\(s.high ? " !" : "")")
                    .foregroundColor(s.high ? Color(DS.Palette.statusNeedsFg, dark: true) : ink) }
                Text(s.tokens).foregroundColor(faint).lineLimit(1)
                Spacer()
                s.clearButton { Text("[ clear ]").fontWeight(.semibold).foregroundColor(hx(l.page)).padding(.horizontal, DS.Space.s8).frame(height: DS.Layout.controlHeightMd).background(ink) }
            }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12)
        }.font(ds(DS.TypeRole.code, mono: true)).foregroundColor(ink)
    }
}
struct Glyphs: View {
    @ObservedObject var m: Meter
    let talk: Talk
    var body: some View {
        let g = Array("▁▂▃▄▅▆▇█")
        Text(talk == .thinking ? "·   ·   ·   ·   ·   ·" : String(levels(m, 36).map { g[min(7, Int($0.0 * 7 + 0.5))] })).lineLimit(1).accessibilityHidden(true)
    }
}

struct StageWeb: NSViewRepresentable {
    let web: WKWebView
    func makeNSView(context: Context) -> WKWebView { web }
    func updateNSView(_ v: WKWebView, context: Context) {}
}

/// The muted mic knob's fill: status.needs (you have to unmute to be heard), never the accent the voice button lights in.
func mutedFill(_ l: Look) -> String { dsHex(DS.Palette.statusNeedsSolid, dark: l.dark) }

/// The voice button's help and accessibility label. While a start is under way (its retries take up to ~3 s) a press cancels it, so it says so.
func voiceButtonText(on: Bool, starting: Bool) -> (help: String, label: String) {
    on ? ("End voice mode (or say “goodbye”)", "End voice mode")
        : starting ? ("Starting voice mode… click to cancel", "Cancel starting voice mode")
        : ("Start voice mode: talk with it hands-free", "Start voice mode")
}

/// The chat header's knobs, top right, in the state they're in: what a click does now, for the hover hint (`help`) and VoiceOver (`label`).
struct HeaderTips {
    var on = false, starting = false, transcript = false, captions = false, out = false, micMuted = false
    var name = "Chief", look = "Default", next = "Phosphor"
    var attach: (help: String, label: String) { ("Attach \(ChatFile.supported) to what you say next", "Attach files") }
    var view: (help: String, label: String) {
        transcript ? ("Show the stage: what \(name) draws as it talks", "Show the stage") : ("Show the transcript: the conversation as text", "Show the transcript")
    }
    var caption: (help: String, label: String) {
        captions ? ("Hide captions: the words said and heard", "Turn captions off") : ("Show captions: the words said and heard, as text", "Turn captions on")
    }
    var mic: (help: String, label: String) {
        micMuted ? ("Unmute the mic: \(name) hears you again (⇧⌘M)", "Unmute the microphone")
            : ("Mute the mic: nothing you say is heard or sent until you unmute (⇧⌘M)", "Mute the microphone")
    }
    var style: (help: String, label: String) { ("Style: \(look). Click for \(next)", "Chat style: \(look). Switch to \(next)") }
    var voice: (help: String, label: String) { voiceButtonText(on: on, starting: starting) }
    var pop: (help: String, label: String) {
        out ? ("Put the chat back in its window's right pane", "Put back in its window")
            : ("Pop the chat out into its own window (close it to bring it back)", "Move to its own window")
    }
}

/// The chat header's voice controls: voice mode on/off, and while on, the transcript and captions. Each hints on hover (Tip):
/// at once, under the pane, even while Greenlight isn't the front app (the native tooltip waits for that).
struct VoiceButtons: View, Looked {
    @ObservedObject var v: Voice
    @ObservedObject var c: Core
    var out: Bool { c.chatOut }  // the chat is in its own window
    var nextLook: Look { looks[((looks.firstIndex { $0.id == v.look.id } ?? 0) + 1) % looks.count] }
    var tips: HeaderTips {
        HeaderTips(on: v.on, starting: v.starting, transcript: v.transcript, captions: v.captions, out: out, micMuted: v.micMuted, name: c.name, look: v.look.name, next: nextLook.name)
    }
    var body: some View {
        let t = tips
        HStack(spacing: DS.Space.s4) {
            if v.on {
                knob("attach", t.attach) { c.pickFiles(NSApp.keyWindow) }  // voice mode has no composer (its transcript neither): its +. Drops and ⌘V attach too
                knob(v.transcript ? "waveform" : "chat-text", t.view) { v.transcript.toggle() }
                knob(v.captions ? "captions-fill" : "captions", t.caption) { v.captions.toggle() }
                Button(action: v.toggleMic) {  // muted: filled in a warning color the look's accent (the voice button's) isn't
                    shell(Image(ds: v.micMuted ? "mic-off" : "mic"), on: v.micMuted, fill: v.micMuted ? hx(mutedFill(lk)) : nil)
                }.buttonStyle(.plain).modifier(Tip(c: c, text: t.mic.help)).accessibilityLabel(t.mic.label)
            }
            // one style for live and standard chat
            knob("palette", t.style) { v.look = nextLook }
            Button(action: v.toggle) { shell(Image(ds: "waveform", size: iconSize(DS.TypeRole.body.size), medium: true), on: v.on || v.starting).opacity(v.starting ? 0.6 : 1) }
                .buttonStyle(.plain).modifier(Tip(c: c, text: t.voice.help)).accessibilityLabel(t.voice.label)
            knob(out ? "panel" : "external", t.pop) { c.popChat(!out) }  // its own window, or back
        }
    }
    func knob(_ icon: String, _ t: (help: String, label: String), _ act: @escaping () -> Void) -> some View {
        Button(action: act) { shell(Image(ds: icon)) }.buttonStyle(.plain).modifier(Tip(c: c, text: t.help)).accessibilityLabel(t.label)
    }
    /// The knob: a quiet icon button (§10.2), 28 square; lit, the accent's solid (or status.needs for the muted mic). Phosphor: square.
    func shell<V: View>(_ icon: V, on: Bool = false, fill: Color? = nil) -> some View {
        let s = DS.Layout.controlHeightMd, r: CGFloat = mono ? 0 : DS.Radius.sm
        let lit = fill == nil ? onAccent : Color(DS.Palette.statusNeedsOnSolid, dark: lk.dark)
        return icon.font(ds(DS.TypeRole.body)).frame(width: s, height: s).foregroundColor(on ? lit : mono ? fg : dim)
            .background(RoundedRectangle(cornerRadius: r).fill(on ? fill ?? accent : .clear))
            .overlay(RoundedRectangle(cornerRadius: r).stroke(mono && !on ? line : .clear)).contentShape(Rectangle())
    }
}
