import AVFoundation
import Foundation

// MARK: Gemini Live: Google's full-duplex voice model, the other voice that can hold voice mode's conversation (#333)
//
// gemini-4-live over the Live API's WebSocket (BidiGenerateContent), on the same socket as GPT-Live. It hears the mic (16 kHz), takes
// the turns and hands each request to Chief through a NON_BLOCKING tool call (ask_chief); Chief's lines go back as that call's
// responses, to be read exactly. Measured 2026-12-02 against gemini-4-live (a raw socket, a `say`-made question):
// - it called ask_chief for the question with the user's words as `request`, and its input transcript came in the same batch;
// - each response's <say> text was read word for word, in order, 3 of 3, when the next waited until it was saying the last
//   (sent sooner, one run read the first twice); text sent outside a call (clientContent, realtimeInput.text) isn't read (it
//   hands it back to ask_chief), and a response to a call already closed was read 2 of 3 times (the third re-read the last
//   answer), so lines with no call open (a typed turn's reply) aren't spoken: unlike GPT-Live, which reads them under the last;
// - talking while a call is pending, or over its reading (`interrupted` within ~0.2 s), cancels nothing: the call stays open;
// - asked the same question again it repeated its last answer without calling, until told never to answer from an earlier result;
// - an empty SILENT final response closes a call with nothing said, even sent as it begins the last batch (read whole, once, 3 of 3);
// - a connection idle 12 minutes got no goAway; resuming by its handle kept the session, and the next question still went to
//   ask_chief. While a call is open no new handle comes, so a resume then goes back to before that call;
// - its audio comes only while it speaks (no silence between
//   turns), 24 kHz, about real time, so a turn's end is `turnComplete`, not a stretch of quiet;
// - the key in an `x-goog-api-key` header works (the docs show only `?key=`, which would put it in the request line).

let geminiRule = "You are the voice of Chief, an assistant whose answers come from a backend that can see the user's work. "
    + "Call ask_chief for every request the user makes, including small talk, goodbyes, and asking you to stop or to reset, "
    + "passing their words as `request`: never answer from your own knowledge, and never from an earlier result, even for a question "
    + "asked before (the work changes by the minute): call ask_chief again. While you wait, at most a few words of acknowledgement. "
    + "When a result gives text in <say> tags, read it aloud exactly, word for word, with nothing added, then stop. Stop speaking when the user interrupts."
let geminiTool = "ask_chief"

/// The setup message: the model, the voice, the rule, ask_chief, both transcripts, a sliding context window (an audio session
/// without one ends at 15 minutes) and resumption handles (a connection lasts about 10). `handle` resumes an earlier session.
func geminiSetup(voice: String, instructions: String = geminiRule, tools: Bool = true, handle: String? = nil) -> [String: Any] {
    var s: [String: Any] = ["model": "models/\(LiveAPI.gemini.model)",
                            "generationConfig": ["responseModalities": ["AUDIO"], "speechConfig": ["voiceConfig": ["prebuiltVoiceConfig": ["voiceName": voice]]]],
                            "systemInstruction": ["parts": [["text": instructions]]],
                            "inputAudioTranscription": [String: Any](), "outputAudioTranscription": [String: Any](),
                            "contextWindowCompression": ["slidingWindow": [String: Any]()],
                            "sessionResumption": handle.map { ["handle": $0] } ?? [String: Any]()]
    if tools {
        s["tools"] = [["functionDeclarations": [["name": geminiTool, "description": "Send the user's request to Chief, the backend that answers it.", "behavior": "NON_BLOCKING",
                                                  "parameters": ["type": "OBJECT", "properties": ["request": ["type": "STRING"]], "required": ["request"]]]]]]
    }
    return ["setup": s]
}
/// Chief's lines as a response to the hand-off they answer, read once it's quiet; `last` closes the call.
func geminiRead(_ call: String, _ text: String, last: Bool) -> [String: Any] {
    let t = text.replacingOccurrences(of: "</say>", with: "", options: .caseInsensitive)
    return geminiResponse(call, "Say the following aloud exactly as written, word for word, without an introduction or explanation. "
                            + "Punctuation and symbols are for phrasing; never read them out: <say>\(t)</say>", scheduling: "WHEN_IDLE", more: !last)
}
/// Closes a hand-off nothing will answer (a voice command, a muted turn, a reply already read): nothing is said.
func geminiDone(_ call: String) -> [String: Any] { geminiResponse(call, "", scheduling: "SILENT", more: false) }
private func geminiResponse(_ call: String, _ result: String, scheduling: String, more: Bool) -> [String: Any] {
    ["toolResponse": ["functionResponses": [["id": call, "name": geminiTool, "response": ["result": result], "scheduling": scheduling, "willContinue": more]]]]
}
/// What one Live API server message means to voice mode: one message can carry several (a transcript and audio).
func geminiEvents(_ d: Data) -> [LiveEvent] {
    guard let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return [] }
    var out = [LiveEvent]()
    if j["setupComplete"] != nil { out.append(.started) }
    if let sc = j["serverContent"] as? [String: Any] {
        // each transcript of your turn is whole words with no leading space: one goes after the last with a space
        if let t = (sc["inputTranscription"] as? [String: Any])?["text"] as? String, !t.isEmpty { out.append(.heard(t.first!.isWhitespace ? t : " " + t)) }
        if sc["interrupted"] as? Bool == true { out.append(.interrupted) }
        for p in (sc["modelTurn"] as? [String: Any])?["parts"] as? [[String: Any]] ?? [] {
            if let b = (p["inlineData"] as? [String: Any])?["data"] as? String, let a = Data(base64Encoded: b) { out.append(.audio(a)) }
        }
        if let t = (sc["outputTranscription"] as? [String: Any])?["text"] as? String, !t.isEmpty { out.append(.said(t)) }
        if sc["turnComplete"] as? Bool == true { out.append(.turnDone) }
    }
    for c in (j["toolCall"] as? [String: Any])?["functionCalls"] as? [[String: Any]] ?? [] {
        guard let id = c["id"] as? String else { continue }
        out.append(.asked(id, (c["args"] as? [String: Any])?["request"] as? String ?? ""))
    }
    if let r = j["sessionResumptionUpdate"] as? [String: Any], r["resumable"] as? Bool == true, let h = r["newHandle"] as? String, !h.isEmpty { out.append(.resumable(h)) }
    if j["goAway"] != nil { out.append(.goAway) }
    return out
}
/// A close's reason in words: Google closes the socket (it doesn't refuse the upgrade) when the key is wrong.
func geminiClosed(_ code: Int, _ why: String) -> String? {
    guard code == 1007 || code == 1008, why.range(of: "API key|permission denied", options: [.regularExpression, .caseInsensitive]) != nil else { return nil }
    return "refused the Gemini key (\(code): \(why.hasSuffix(".") ? String(why.dropLast()) : why))"
}

/// The Gemini key: Settings' (Keychain) first, else GEMINI_API_KEY from the app's environment, else the login shell's (read once
/// per launch: an app opened from the Dock has launchd's environment). Blocks on the shell the first time: call it off the main thread.
func geminiKey() -> String? { keychain("gemini")?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty ?? geminiEnvKey }
private let geminiEnvKey: String? = {  // ponytail: read once; an export made since launch needs a relaunch (Settings says so)
    let env = ProcessInfo.processInfo.environment
    var k = env["GEMINI_API_KEY"]?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty
    if k == nil, !unittest {  // never the developer's own key in a test
        k = (shellVariable("GEMINI_API_KEY", shell: env["SHELL"] ?? loginShell()) ?? nil)?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty
    }
    geminiEnvLock.lock(); geminiEnvSeen = .some(k); geminiEnvLock.unlock()
    return k
}()
private let geminiEnvLock = NSLock()
nonisolated(unsafe) private var geminiEnvSeen: String??  // geminiEnvKey once read (Speech.warm reads it as the voice is picked), under the lock
/// Where geminiKey() finds its key, for Settings. Never waits on the shell.
func geminiKeySource() -> String {
    if keychain("gemini")?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty != nil { return "Stored in your Keychain." }
    geminiEnvLock.lock(); let seen = geminiEnvSeen; geminiEnvLock.unlock()
    guard let env = seen else { return "Looking for GEMINI_API_KEY in your shell…" }
    return env == nil ? "No key: set one here, or export GEMINI_API_KEY in your shell and relaunch Greenlight." : "Using GEMINI_API_KEY; a key set here comes first."
}

/// What differs between the two voices that can hold voice mode's conversation: where the socket goes, what it says, how its
/// events read. Chosen as voice mode starts (Speech kind "live" or "gemini").
struct LiveAPI {
    let kind: String, name: String, company: String, model: String, host: String, path: String
    let keyHeader: String  // the upgrade's auth header, up to the key
    let micRate: Double
    let voices: [String], voiceKey: String, defaultVoice: String
    let hello: (_ voice: String, _ instructions: String, _ handle: String?) -> [String: Any]
    let audio: (_ base64: String) -> [String: Any]
    let read: (_ call: String, _ text: String, _ last: Bool) -> [String: Any]
    let done: ((String) -> [String: Any])?  // closes a hand-off with nothing said; nil: they need no closing
    let events: (Data) -> [LiveEvent]
    let closed: (Int, String) -> String?  // a close's reason in its own words, else nil
    let bye: String?  // sent before the close frame
    let waitsForStart: Bool  // nothing but the hello goes before .started
    let previewRule: String, previewKick: [String: Any]?  // Settings' preview: its rule, and what makes it speak
    let key: () -> String?, keyNote: String  // the key, and where to set it
    var voice: String { ud.string(forKey: voiceKey).flatMap { voices.contains($0) ? $0 : nil } ?? defaultVoice }
    static func of(_ kind: String) -> LiveAPI? { [openAI, gemini].first { $0.kind == kind } }

    static let openAI = LiveAPI(
        kind: "live", name: "GPT-Live", company: "OpenAI", model: "gpt-live-1.1", host: "api.openai.com", path: "/v1/live/sessions",
        keyHeader: "Authorization: Bearer ", micRate: 24000,
        voices: ["marin", "cedar", "quartz", "ripple", "vesper", "willow", "stone", "gleam", "meridian", "bossa", "tempo", "beacon", "delta", "cinder",
                 "nuri", "juni", "flitz", "brise", "sillage", "nira", "harema", "shida", "noeul"], voiceKey: "liveVoice", defaultVoice: "marin",
        hello: { v, i, _ in liveStart(voice: v, instructions: i) }, audio: { ["type": "session.input_audio.append", "audio": $0] },
        read: { d, t, _ in liveRead(d, t) }, done: nil, events: { [liveEvent($0)].filter { $0 != .other } }, closed: { _, _ in nil },
        bye: #"{"type":"session.close"}"#, waitsForStart: false, previewRule: livePreviewRule, previewKick: nil,
        key: { openAIKey() }, keyNote: "Set key… above, or export OPENAI_API_KEY and relaunch")
    /// Voices: Google's 30 named presets, every one in the Live API's voice list (GET /v1beta/voices, 2,150 in all) on 2026-12-02.
    static let gemini = LiveAPI(
        kind: "gemini", name: "Gemini Live", company: "Gemini", model: "gemini-4-live", host: "generativelanguage.googleapis.com",
        path: "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent", keyHeader: "x-goog-api-key: ", micRate: 16000,
        voices: ["Puck", "Zephyr", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede", "Callirrhoe", "Autonoe", "Enceladus", "Iapetus", "Umbriel", "Algieba", "Despina",
                 "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar", "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi",
                 "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat"],
        voiceKey: "geminiVoice", defaultVoice: "Puck",
        hello: { v, i, h in geminiSetup(voice: v, instructions: i, tools: i != geminiPreviewRule, handle: h) },
        audio: { ["realtimeInput": ["audio": ["data": $0, "mimeType": "audio/pcm;rate=16000"]]] },
        read: { geminiRead($0, $1, last: $2) }, done: geminiDone, events: geminiEvents, closed: geminiClosed,
        bye: nil, waitsForStart: true, previewRule: geminiPreviewRule,
        previewKick: ["clientContent": ["turns": [["role": "user", "parts": [["text": "Say exactly: \(livePreviewLine)"]]]], "turnComplete": true]],
        key: { geminiKey() }, keyNote: "Set key… above, or export GEMINI_API_KEY and relaunch")
}
let geminiPreviewRule = "You are a voice preview. When asked to say a line, say exactly that line, nothing else, then stay silent."
