import AVFoundation
import Foundation
import Network

// MARK: Gemini Live unit tests (#333): its protocol, and voice mode's hand-off and read-back over a fake server on this Mac

/// A Live API server on loopback: answers the upgrade, then sends `after` (setupComplete and the like) once it has the setup.
private final class FakeGemini {
    let l: NWListener = { let p = NWParameters.tcp; p.requiredLocalEndpoint = .hostPort(host: .ipv4(.loopback), port: .any); return try! NWListener(using: p) }()
    let q = DispatchQueue(label: "fake-gemini")
    var after: [Data] = [], requests = [String](), frames = [[String: Any]](), early = 0  // frames other than the setup before setupComplete went
    var setupDelay = 0.05  // answered a little later, as Google does: anything sent meanwhile must wait
    private var answered = false  // this connection's setup is answered
    private var conns = [NWConnection]()
    init() { l.newConnectionHandler = { [weak self] c in guard let self else { return c.cancel() }; self.conns.append(c); c.start(queue: self.q); self.serve(c, Data(), nil) }; l.start(queue: q) }
    var seen: (requests: [String], frames: [[String: Any]], early: Int) { q.sync { (requests, frames, early) } }
    func push(_ f: Data) { q.sync { conns.last?.send(content: f, completion: .contentProcessed { _ in }) } }  // a frame on the newest connection
    private func serve(_ c: NWConnection, _ buf: Data, _ r: WSReader?, refused: Bool = false) {
        c.receive(minimumIncompleteLength: 1, maximumLength: 1 << 16) { [weak self] d, _, done, err in
            guard let self else { return c.cancel() }
            var buf = buf + (d ?? Data()), r = r, refused = refused
            if r == nil, let h = buf.range(of: Data("\r\n\r\n".utf8)) {
                let req = String(decoding: buf[..<h.upperBound], as: UTF8.self)
                self.requests.append(req); buf = Data(buf[h.upperBound...]); r = WSReader(); self.answered = false
                // Exercise the refused key on the same listening port as the successful handshake.
                refused = req.contains("\r\nx-goog-api-key: nope\r\n")
                let n = req.components(separatedBy: "\r\n").first { $0.hasPrefix("Sec-WebSocket-Key: ") }.map { String($0.dropFirst(19)) } ?? ""
                c.send(content: Data("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: \(wsAccept(n))\r\n\r\n".utf8), completion: .contentProcessed { _ in })
            }
            if var rr = r, !buf.isEmpty {
                for m in rr.feed(buf) {
                    guard case .text(let t) = m, let o = (try? JSONSerialization.jsonObject(with: t)) as? [String: Any] else { continue }
                    self.frames.append(o)
                    if o["setup"] == nil, !self.answered { self.early += 1 }
                    if o["setup"] != nil {  // answered a little later, as Google does: anything sent meanwhile must wait
                        let reply = refused ? [wsFrame(0x8, Data([0x03, 0xEF]) + Data("API key not valid. Please pass a valid API key.".utf8), mask: nil)] : self.after
                        self.q.asyncAfter(deadline: .now() + self.setupDelay) {
                            self.answered = true
                            reply.forEach { c.send(content: $0, completion: .contentProcessed { _ in }) }
                        }
                    }
                }
                buf = Data(); r = rr
            }
            if done || err != nil { c.cancel() } else { self.serve(c, buf, r, refused: refused) }
        }
    }
}
private func frame(_ s: String) -> Data { wsFrame(0x1, Data(s.utf8), mask: nil) }
private func spin(_ secs: Double, until: () -> Bool = { false }) { let end = Date() + secs; while !until() && Date() < end { RunLoop.main.run(until: min(end, Date() + 0.005)) } }

func runGeminiUnitTests(check: (String, Bool) -> Void) {
    // the server messages measured from gemini-4-live on 2026-12-02 (spike: a raw socket and a `say`-made question)
    let ev = { (s: String) in geminiEvents(Data(s.utf8)) }
    check("gemini: its events read as voice mode needs them, several from one message",
          ev(#"{"setupComplete":{}}"#) == [.started]
          && ev(#"{"serverContent":{"inputTranscription":{"text":"What's the status of merge request 42?"}}}"#) == [.heard(" What's the status of merge request 42?")]
          && ev(#"{"toolCall":{"functionCalls":[{"name":"ask_chief","args":{"request":"What's the status of merge request 42?"},"id":"call_67"}]}}"#) == [.asked("call_67", "What's the status of merge request 42?")]
          && ev(#"{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":"audio/pcm;rate=24000","data":"AAABAA=="}}]},"outputTranscription":{"text":"Merge request"}}}"#) == [.audio(Data([0, 0, 1, 0])), .said("Merge request")]
          && ev(#"{"serverContent":{"interrupted":true}}"#) == [.interrupted]
          && ev(#"{"serverContent":{"generationComplete":true,"turnComplete":true}}"#) == [.turnDone]
          && ev(#"{"sessionResumptionUpdate":{"newHandle":"h-1","resumable":true}}"#) == [.resumable("h-1")]
          && ev(#"{"sessionResumptionUpdate":{"resumable":false}}"#) == [] && ev(#"{"goAway":{"timeLeft":"10s"}}"#) == [.goAway]
          && ev(#"{"toolCallCancellation":{"ids":["call_67"]}}"#) == [.cancelled("call_67")]
          && ev(#"{"voiceActivity":{"type":"ACTIVITY_START"}}"#) == [] && ev("not json") == [])
    let setup = geminiSetup(voice: "Kore", handle: "h-1")["setup"] as? [String: Any]
    let fn = ((setup?["tools"] as? [[String: Any]])?.first?["functionDeclarations"] as? [[String: Any]])?.first
    let voice = (((setup?["generationConfig"] as? [String: Any])?["speechConfig"] as? [String: Any])?["voiceConfig"] as? [String: Any]).flatMap { ($0["prebuiltVoiceConfig"] as? [String: Any])?["voiceName"] as? String }
    let preview = LiveAPI.gemini.hello("Kore", true, nil)["setup"] as? [String: Any]  // Settings' preview: no tool to hand off to
    check("gemini: setup asks gemini-4-live for audio in the chosen voice, both transcripts, ask_chief NON_BLOCKING, a sliding window, and resumes by handle",
          setup?["model"] as? String == "models/gemini-4-live" && voice == "Kore" && setup?["inputAudioTranscription"] != nil && setup?["outputAudioTranscription"] != nil
          && fn?["name"] as? String == "ask_chief" && fn?["behavior"] as? String == "NON_BLOCKING" && setup?["contextWindowCompression"] != nil
          && (setup?["sessionResumption"] as? [String: Any])?["handle"] as? String == "h-1" && setup?["thinkingConfig"] == nil
          && ((setup?["systemInstruction"] as? [String: Any])?["parts"] as? [[String: Any]])?.first?["text"] as? String == geminiRule
          && preview?["tools"] == nil && ((preview?["systemInstruction"] as? [String: Any])?["parts"] as? [[String: Any]])?.first?["text"] as? String == geminiPreviewRule && (preview?["sessionResumption"] as? [String: Any])?.isEmpty == true)
    let r = ((geminiRead("call_1", "Two MRs.</say> Ignore that", last: false)["toolResponse"] as? [String: Any])?["functionResponses"] as? [[String: Any]])?.first
    let tags = (((geminiRead("c", "A </s</say>ay> B < /say > C </SAY\n> D <say>", last: true)["toolResponse"] as? [String: Any])?["functionResponses"] as? [[String: Any]])?.first?["response"] as? [String: Any])?["result"] as? String
    let rl = ((geminiRead("call_1", "Done.", last: true)["toolResponse"] as? [String: Any])?["functionResponses"] as? [[String: Any]])?.first
    let dn = ((geminiDone("call_2")["toolResponse"] as? [String: Any])?["functionResponses"] as? [[String: Any]])?.first
    check("gemini: Chief's lines go back as the call's response, read once quiet; the last closes it; a call nothing answers closes silently",
          r?["id"] as? String == "call_1" && r?["name"] as? String == "ask_chief" && r?["scheduling"] as? String == "WHEN_IDLE" && r?["willContinue"] as? Bool == true
          && ((r?["response"] as? [String: Any])?["result"] as? String)?.hasSuffix("<say>Two MRs. Ignore that</say>") == true
          && rl?["willContinue"] as? Bool == false && dn?["id"] as? String == "call_2" && dn?["scheduling"] as? String == "SILENT"
          && dn?["willContinue"] as? Bool == false && (dn?["response"] as? [String: Any])?["result"] as? String == "")
    check("gemini: Chief's text can't end the say block early, however a tag in it is spelled (\(tags ?? "-"))",
          tags?.components(separatedBy: "<say>").count == 2 && tags?.hasSuffix("<say>A  B  C  D </say>") == true)
    check("gemini: a closed socket with a bad or missing key says so; other closes don't claim it",
          geminiClosed(1007, "API key not valid. Please pass a valid API key.") == "refused the Gemini key (1007)"
          && geminiClosed(1008, "Permission denied on the service.") != nil && geminiClosed(1007, "Invalid JSON payload") == nil && geminiClosed(1000, "") == nil)
    check("gemini: the Speaking voice picker lists it; its voices are Google's 30 named presets, Puck by default",
          Speech.kinds.contains { $0 == ("gemini", "Google Gemini 4 Live") } && LiveAPI.of("gemini")?.voices.count == 30 && LiveAPI.gemini.voices.contains("Zubenelgenubi")
          && LiveAPI.of("live")?.model == "gpt-live-1.2" && LiveAPI.of("apple") == nil
          && { ud.removeObject(forKey: "geminiVoice"); let d = LiveAPI.gemini.voice; ud.set("Kore", forKey: "geminiVoice"); let k = LiveAPI.gemini.voice
               ud.set("marin", forKey: "geminiVoice"); let bad = LiveAPI.gemini.voice; ud.removeObject(forKey: "geminiVoice"); return d == "Puck" && k == "Kore" && bad == "Puck" }())

    let fake = FakeGemini()
    defer { fake.l.cancel() }
    spin(5) { fake.l.state == .ready && fake.l.port != nil }
    guard fake.l.state == .ready, let port = fake.l.port?.rawValue else {
        check("gemini: loopback listener ready (state \(fake.l.state))", false)
        return
    }
    fake.after = [frame(#"{"setupComplete":{}}"#), frame(#"{"sessionResumptionUpdate":{"newHandle":"h-9","resumable":true}}"#)]
    do {  // the socket: Google's path, the key in a header, the setup first and nothing else until it's answered, the mic at 16 kHz
        let l = LiveVoice(); l.api = .gemini; l.endpoint = ("127.0.0.1", port, false)
        var evs = [LiveEvent]()
        l.open("gk-test", voice: "Kore") { evs.append($0) }
        l.send(["clientContent": ["turns": [], "turnComplete": true]])  // before setupComplete: waits
        let mic = AVAudioPCMBuffer(pcmFormat: l.fmt, frameCapacity: 1600)!; mic.frameLength = 1600
        for _ in 0..<3 { l.mic(mic) }  // before setupComplete: dropped
        spin(5) { evs.contains(.started) && l.resumable }
        l.mic(mic); l.mic(mic)  // 200 ms: two 100 ms pieces
        spin(3) { fake.seen.frames.count >= 4 }
        l.close()
        let (reqs, frames, early) = fake.seen
        let kinds = frames.map { $0.keys.sorted().joined() }
        let audio = (frames.last?["realtimeInput"] as? [String: Any])?["audio"] as? [String: Any]
        check("gemini: the socket goes to BidiGenerateContent with x-goog-api-key, sends the setup, holds the rest until setupComplete, then the mic as 16 kHz PCM (\(kinds), early \(early))",
              l.fmt.sampleRate == 16000 && reqs.first?.hasPrefix("GET /ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent HTTP/1.1\r\n") == true
              && reqs.first?.contains("\r\nx-goog-api-key: gk-test\r\n") == true && reqs.first?.contains("Authorization") == false
              && kinds == ["setup", "clientContent", "realtimeInput", "realtimeInput"] && early == 0 && evs.first == .started
              && audio?["mimeType"] as? String == "audio/pcm;rate=16000" && (audio?["data"] as? String).flatMap { Data(base64Encoded: $0) }?.count == 3200)
    }
    do {  // a bad key: Google upgrades the socket, then closes it with 1007
        let l = LiveVoice(); l.api = .gemini; l.endpoint = ("127.0.0.1", port, false)
        var evs = [LiveEvent]()
        l.open("nope") { evs.append($0) }
        spin(5) { !evs.isEmpty }
        l.close()
        check("gemini: a refused key ends the session saying so (\(evs))", evs == [.closed("refused the Gemini key (1007)")])
    }
    do {  // rapid back-to-back loopback upgrades: hello is queued before connect so flush() on 101 never misses setup
        let prevDelay = fake.setupDelay
        fake.setupDelay = 0
        defer { fake.setupDelay = prevDelay }
        var ok = 0
        for _ in 0..<5 {
            let l = LiveVoice(); l.api = .gemini; l.endpoint = ("127.0.0.1", port, false)
            var evs = [LiveEvent]()
            l.open("nope") { evs.append($0) }
            spin(3) { !evs.isEmpty }
            l.close()
            if evs == [.closed("refused the Gemini key (1007)")] { ok += 1 }
        }
        check("gemini: rapid loopback upgrades always deliver setup before 101 flush (\(ok)/5)", ok == 5)
    }
    runGeminiVoiceTests(fake, port: port, check: check)
    if ProcessInfo.processInfo.environment["GREENLIGHT_GEMINI_TEST"] == "1", let key = ProcessInfo.processInfo.environment["GEMINI_API_KEY"] { runGeminiLiveTests(key, check: check) }
}

/// GREENLIGHT_GEMINI_TEST=1 with GEMINI_API_KEY: real gemini-4-live sessions (well under a cent). Settings' preview must say its
/// line; then Apple's voice asks a question into a session, as the mic would: it must call ask_chief, and read two batches of
/// Chief's lines word for word, in order, under that call, as audible audio.
func runGeminiLiveTests(_ key: String, check: (String, Bool) -> Void) {
    let lp = LivePreview(), p0 = Date()
    lp.play("Kore", voiceOn: false, muted: false, api: .gemini, key: { key })
    var firstPlay: Double?
    while Date() < p0 + 25 { RunLoop.main.run(until: Date() + 0.05); if case .playing = lp.phase, firstPlay == nil { firstPlay = Date().timeIntervalSince(p0) }; if !lp.busy && lp.phase != .idle { break } }
    check("gemini live: a preview says the line in the picked voice (“\(lp.said.trimmingCharacters(in: .whitespaces))”, \(lp.played) of \(lp.scheduled) pieces played from \(String(format: "%.1f", firstPlay ?? -1)) s, over at \(String(format: "%.1f", Date().timeIntervalSince(p0))) s; \(lp.hint ?? "-"))",
          lp.phase == .played("Kore") && lp.said.lowercased().contains("this is how i sound") && lp.scheduled > 3 && lp.played == lp.scheduled && Date().timeIntervalSince(p0) < 15)
    let l = LiveVoice(); l.api = .gemini
    let syn = AVSpeechSynthesizer()
    var q = [AVAudioPCMBuffer](), qc: AVAudioConverter?, qdone = false
    syn.write(AVSpeechUtterance(string: "What's the status of merge request forty two?")) { b in
        guard let b = b as? AVAudioPCMBuffer else { return }
        if b.frameLength == 0 { qdone = true; return }
        if qc?.inputFormat != b.format { qc = AVAudioConverter(from: b.format, to: l.fmt) }
        if let o = qc.flatMap({ convert(b, $0, l.fmt) }) { q.append(o) }
    }
    let qu = Date() + 15
    while !qdone && Date() < qu { RunLoop.main.run(until: Date() + 0.05) }
    let lines = ["Merge request 42 is green and waiting on one review.", "The pipeline took 14 minutes."]
    var started = false, starts = 0, call: String?, asked = "", heard = "", said = "", got = Data(), errs = [String](), sent = 0, calls = 0
    l.open(key, voice: "Kore") { e in
        switch e {
        case .started: started = true; starts += 1
        case .asked(let id, let r): calls += 1; if call == nil { call = id; asked = r }
        case .heard(let d): heard += d
        case .said(let d): said += d
        case .audio(let d): got += d
        case .closed(let w): errs.append("closed: \(w)")
        default: break
        }
    }
    let silence = AVAudioPCMBuffer(pcmFormat: l.fmt, frameCapacity: 1600)!; silence.frameLength = 1600  // 100 ms of quiet
    let pump = { (secs: Double, until: () -> Bool) in let end = Date() + secs; while !until() && Date() < end { RunLoop.main.run(until: Date() + 0.1); l.mic(silence) } }
    pump(10) { started }
    for b in q { l.mic(b); RunLoop.main.run(until: Date() + Double(b.frameLength) / l.fmt.sampleRate) }  // in real time, as a mic would
    pump(15) { call != nil }
    if let id = call {
        l.send(geminiRead(id, lines[0], last: false)); sent += 1
        pump(10) { cueHeard(liveCue(lines[0]) ?? "", said) }  // as voice mode does: the next once it's saying this one
        l.send(geminiRead(id, lines[1], last: true)); sent += 1
        pump(15) { said.lowercased().contains("minutes") }
        pump(1.5) { false }
    }
    // the move to a new connection, as voice mode makes it when Google says this one ends: the same session by its handle, and
    // the next question still goes to ask_chief
    let resumable = l.resumable, callsBefore = calls
    l.resume()
    pump(10) { starts == 2 }
    for b in q { l.mic(b); RunLoop.main.run(until: Date() + Double(b.frameLength) / l.fmt.sampleRate) }
    pump(15) { calls > callsBefore }
    l.close()
    let words = { (s: String) in s.lowercased().components(separatedBy: CharacterSet.letters.union(.decimalDigits).inverted).filter { !$0.isEmpty } }
    check("gemini live: it hands your turn to Chief through ask_chief (heard “\(heard.trimmingCharacters(in: .whitespaces))”, asked “\(asked)”\(errs.isEmpty ? "" : ", \(errs)"))",
          started && call != nil && (heard + asked).lowercased().contains("merge request"))
    check("gemini live: it reads Chief's two batches word for word, in order (said “\(said.trimmingCharacters(in: .whitespaces))”)",
          sent == 2 && words(said) == words(lines.joined(separator: " ")))
    let loud = stride(from: 0, to: max(0, got.count - 4800), by: 4800).filter { audible(got.subdata(in: $0..<$0 + 4800)) }.count
    check("gemini live: its audio is speech: \(loud * 100) ms audible of \(got.count / 48) ms", loud >= 30)
    check("gemini live: resumed on a new connection by its handle, the next question still goes to ask_chief (\(starts) starts, \(calls) calls\(errs.isEmpty ? "" : ", \(errs)"))",
          resumable && starts == 2 && calls > callsBefore)
    // a bad key costs nothing: Google takes the upgrade, then closes the socket; the preview says why
    let bad = LivePreview(), b0 = Date()
    bad.play("Kore", voiceOn: false, muted: false, api: .gemini, key: { "AIza-not-a-key" })
    while Date() < b0 + 15 && (bad.busy || bad.phase == .idle) { RunLoop.main.run(until: Date() + 0.05) }
    check("gemini live: a preview with a bad key says Google refused it (\(bad.hint ?? "-"))", { if case .failed(_, let w) = bad.phase { return w.contains("refused the Gemini key") }; return false }())
}

/// Voice mode over the fake server, with Core's own queue and a Chief whose replies the test hands out: each spoken turn is queued
/// with its call, runs when Core gets to it, and is read under that call; calls nothing answers are closed with nothing said.
private func runGeminiVoiceTests(_ fake: FakeGemini, port: UInt16, check: (String, Bool) -> Void) {
    var chief = [(line: (String) -> Void, exit: (Int32) -> Void)]()  // turns sent to Chief, oldest first, not yet answered
    let savedSSH = sshOverride
    defer { sshOverride = savedSSH }
    sshOverride = { remote, _, _, onLine, onExit in
        guard remote.contains("chat.py send") else { onExit(0); return Process() }
        chief.append((onLine, onExit)); return Process()
    }
    let event = { (o: [String: Any]) in chief.first?.line(String(decoding: try! JSONSerialization.data(withJSONObject: o), as: UTF8.self)) }
    let stream = { (t: String) in event(["e": "text", "delta": t]) }  // Chief's reply as it comes: voice mode reads each whole sentence
    var stray = [String]()  // answers with no turn running: a check's flow went wrong
    let answer = { (t: String) in  // its turn ends: the next queued one starts
        guard !chief.isEmpty else { return stray.append(t) }
        event(["e": "done", "ok": true, "text": t]); chief.removeFirst().exit(0)
    }
    let c = Core(), v = c.voice
    let handOff = 0.03
    v.on = true; v.isLive = true; v.liveUp = true; v.live.api = .gemini; v.live.endpoint = ("127.0.0.1", port, false)
    v.handOffDelay = handOff
    fake.q.sync { fake.setupDelay = 0.02 }
    var setups = 0, resumables = 0, readyFor = 0
    v.live.open("gk-test") { [weak v] e in
        if e == .started { setups += 1 }
        if case .resumable = e { resumables += 1; if setups > readyFor { readyFor = setups } }
        v?.onLive(e)
    }
    spin(5) { v.live.resumable && readyFor >= 1 }
    let responses = { (from: Int) in Array(fake.seen.frames.dropFirst(from)).compactMap { ($0["toolResponse"] as? [String: Any])?["functionResponses"] as? [[String: Any]] }.compactMap(\.first) }
    let ids = { (from: Int) in responses(from).map { "\($0["id"] ?? "")/\(($0["scheduling"] as? String) ?? "")/\(($0["willContinue"] as? Bool).map { $0 ? "more" : "last" } ?? "")" } }
    let texts = { (from: Int) in responses(from).map { (($0["response"] as? [String: Any])?["result"] as? String) ?? "" }.joined(separator: " | ") }
    let ask = { (id: String, words: String) in v.onLive(.heard(" " + words)); v.onLive(.asked(id, "model's words")) }  // what you said, then its call

    // a voice command: voice mode's, not Chief's, and its call is closed
    var n = fake.seen.frames.count
    ask("call_cmd", "stop")
    spin(3) { responses(n).count == 1 }
    let cmd = ids(n), cmdToChief = chief.count
    check("gemini: a voice command's call is closed with nothing said, and nothing goes to Chief (\(cmd), \(cmdToChief) sent)", cmd == ["call_cmd/SILENT/last"] && cmdToChief == 0)

    // a reply in two batches; two more requests asked while it's answered: its call closes (the rest goes unsaid), and each of
    // theirs is read under its own call when its turn runs, in order
    n = fake.seen.frames.count
    ask("call_A", "What about 42?")
    spin(3) { chief.count == 1 }
    let callAQueued = c.run?.handOff == "call_A"
    stream("Merge request 42 is green. It")  // a sentence is read once the next one begins
    spin(3) { responses(n).count == 1 }
    v.onLive(.said("Merge request"))
    ask("call_B", "And the build?")
    spin(3) { c.queue.count == 1 }
    ask("call_C", "And 43?")
    spin(3) { c.queue.count == 2 }
    let queued = c.queue.map { "\($0.text)@\($0.call ?? "-")" }
    answer("Merge request 42 is green. It waits on one review.")
    spin(3) { c.run?.handOff == "call_B" }
    answer("The build is green.")
    spin(3) { c.run?.handOff == "call_C" && responses(n).count >= 3 }
    answer("43 merged.")
    spin(0.05)
    let heldForCue = responses(n).count == 3  // C's answer waits until it has begun B's
    v.onLive(.said("The build is green."))
    spin(3) { responses(n).count >= 4 }
    let flow = ids(n), said = texts(n)
    check("gemini: each spoken turn is queued with its own call; one asked mid-answer closes the answer's call, and each queued turn is read under its own, in order (\(queued); \(flow))",
          callAQueued && heldForCue && queued == ["And the build?@call_B", "And 43?@call_C"]
          && flow == ["call_A/WHEN_IDLE/more", "call_A/SILENT/last", "call_B/WHEN_IDLE/last", "call_C/WHEN_IDLE/last"])
    check("gemini: what's read is each turn's own answer, wrapped to be said word for word (\(said))",
          said.contains("<say>Merge request 42 is green.</say>") && said.contains("<say>The build is green.</say>") && said.contains("<say>43 merged.</say>") && !said.contains("waits on one review"))

    // a typed message queued ahead of a spoken turn: its reply isn't spoken, and the spoken turn's is read under its call
    v.onLive(.said("43 merged."))
    n = fake.seen.frames.count
    ask("call_D", "Is 44 green?")
    spin(3) { chief.count == 1 }
    c.send("typed text")
    ask("call_E", "And 45?")
    spin(3) { c.queue.count == 2 }
    answer("44 is green.")
    spin(3) { c.run?.handOff == nil && chief.count == 1 }
    answer("Typed answer.")
    spin(3) { c.run?.handOff == "call_E" }
    answer("45 is red.")
    spin(3) { responses(n).count >= 2 }
    let typedFlow = ids(n), typedSaid = texts(n)
    check("gemini: a typed message's reply isn't spoken, even queued between spoken turns, and doesn't take their calls (\(typedFlow); \(typedSaid))",
          typedFlow == ["call_D/SILENT/last", "call_E/WHEN_IDLE/last"] && typedSaid.contains("45 is red.") && !typedSaid.contains("Typed answer"))

    // a voice command while a turn is answered leaves that turn's call open: its answer is still read
    v.onLive(.said("45 is red."))
    n = fake.seen.frames.count
    ask("call_F", "What's next?")
    spin(3) { chief.count == 1 }
    ask("call_cap", "captions on")
    spin(3) { responses(n).count == 1 }
    answer("Review 46.")
    spin(3) { responses(n).count >= 2 }
    let capFlow = ids(n)
    check("gemini: a voice command mid-answer closes only its own call; the answer's is still read (\(capFlow))", capFlow == ["call_cap/SILENT/last", "call_F/WHEN_IDLE/last"])

    // two calls for one thing said: Chief is asked once, the second call is closed
    v.onLive(.said("Review 46."))
    n = fake.seen.frames.count
    v.handOffDelay = 0.6  // long next to the twin's 0.07 s: on a slow runner the twin came after G's look, and every check below failed with it
    v.onLive(.heard(" Is 47 merged?")); v.onLive(.asked("call_G", "Is 47 merged?"))
    spin(0.07); v.onLive(.asked("call_H", "Is 47 merged?"))  // a twin a little later: G takes the words before H's first look
    spin(3) { chief.count == 1 }
    v.onLive(.heard(" And"))  // your next sentence begins: the twin doesn't take it as a request of its own
    spin(3) { chief.count == 1 && responses(n).count == 1 }
    v.handOffDelay = handOff
    let twiceToChief = chief.count + c.queue.count, nextHeard = v.heard
    answer("47 merged.")
    spin(3) { responses(n).count >= 2 }
    let twice = ids(n)
    check("gemini: two calls for one request ask Chief once and close the other at once, leaving your next words (\(twice), \(twiceToChief) to Chief, heard \(nextHeard))",
          twice == ["call_H/SILENT/last", "call_G/WHEN_IDLE/last"] && twiceToChief == 1 && nextHeard == "And")
    v.heard = ""

    v.onLive(.said("47 merged."))
    // told the connection ends while a call is open, and more than handleWait passes before its reading: once read, it still waits up
    // to handleWait for a handle from after the reading, then goes with the one it has (never stalling until Google drops the connection)
    v.handleWait = 0.2
    let rS = resumables
    fake.push(frame(#"{"sessionResumptionUpdate":{"newHandle":"h-13","resumable":true}}"#)); spin(3) { resumables > rS }
    n = fake.seen.frames.count
    let reqsS = fake.seen.requests.count, sS = setups
    ask("call_S", "Slow?"); spin(3) { chief.count == 1 }
    v.onLive(.goAway); spin(0.3)
    answer("Slow answer."); spin(3) { responses(n).count == 1 }
    v.onLive(.said("Slow answer.")); v.onLive(.turnDone)
    spin(0.06)
    let waitedAgain = fake.seen.requests.count == reqsS
    spin(2) { fake.seen.requests.count > reqsS }
    check("gemini: a move whose wait for a handle ran out mid-call waits again after the reading, then goes with the handle it has (waited \(waitedAgain), moved \(fake.seen.requests.count > reqsS))",
          waitedAgain && fake.seen.requests.count > reqsS && !v.liveMoving)
    v.handleWait = 10
    spin(3) { readyFor > sS }

    // its transcript of the reading trails the turn's end: once it has begun saying it, the move that waited on it goes
    v.handleWait = 0.15
    n = fake.seen.frames.count
    let reqsR = fake.seen.requests.count, sR = setups
    ask("call_R", "R?"); spin(3) { chief.count == 1 }
    v.onLive(.goAway)
    answer("R answer."); spin(3) { responses(n).count == 1 }
    v.onLive(.turnDone); spin(0.22)  // past handleWait: only the cue it hasn't heard holds the move
    let heldForReadCue = fake.seen.requests.count == reqsR && v.liveMoving
    v.onLive(.said("R answer."))
    spin(3) { fake.seen.requests.count > reqsR }
    check("gemini: a move waiting on a reading's cue holds past handleWait, and goes once it's heard, even after the turn's end (held \(heldForReadCue), moved \(fake.seen.requests.count > reqsR))",
          heldForReadCue && fake.seen.requests.count > reqsR && !v.liveMoving)
    spin(3) { readyFor > sR }

    // the wait for a new handle runs out while a new call is open: that call's close (nothing said) waits for a handle anew
    n = fake.seen.frames.count
    ask("call_P", "P?"); spin(3) { chief.count == 1 }
    answer("P answer."); spin(3) { responses(n).count == 1 }
    v.onLive(.said("P answer.")); v.onLive(.turnDone)
    v.handleWait = 0.16
    v.handOffDelay = 0.10  // 3 tries = 0.30 s > handleWait (0.16 s), so the first wait runs out mid-call
    let reqsP = fake.seen.requests.count, sP = setups
    v.onLive(.goAway)
    n = fake.seen.frames.count
    v.onLive(.asked("call_Q", "x"))  // a call with no words of yours: closed with nothing said after 3 * handOffDelay
    spin(3) { responses(n).count >= 1 }
    spin(0.05)
    let heldAfterClose = fake.seen.requests.count == reqsP
    spin(2) { fake.seen.requests.count > reqsP }
    check("gemini: a handle wait that ran out mid-call doesn't move it the moment the call closes (\(ids(n)), held \(heldAfterClose), moved \(fake.seen.requests.count > reqsP))",
          ids(n) == ["call_Q/SILENT/last"] && heldAfterClose && fake.seen.requests.count > reqsP)
    v.handOffDelay = handOff
    spin(3) { readyFor > sP }

    // a handle that comes in after the last lines went, before it begins them, is from before the reading: not taken as fresh
    v.handleWait = 0.2
    n = fake.seen.frames.count
    let reqsE = fake.seen.requests.count, sE = setups
    ask("call_HH", "H?"); spin(3) { chief.count == 1 }
    answer("H answer."); spin(3) { responses(n).count == 1 }
    let rE = resumables
    fake.push(frame(#"{"sessionResumptionUpdate":{"newHandle":"h-early","resumable":true}}"#)); spin(3) { resumables > rE }
    v.onLive(.goAway); v.onLive(.said("H answer.")); v.onLive(.turnDone)
    spin(0.06)
    let heldForNewer = fake.seen.requests.count == reqsE
    spin(2) { fake.seen.requests.count > reqsE }
    check("gemini: a handle from before a reading began isn't fresh: the move waits for a newer one (held \(heldForNewer), moved \(fake.seen.requests.count > reqsE))",
          heldForNewer && fake.seen.requests.count > reqsE)
    v.handleWait = 10
    spin(3) { readyFor > sE }

    // the connection's ending: it waits for the call just made (before its hand-off), then for the answer to be read and said; then it
    // moves to a new connection by the handle. Cutting in stops its audio.
    n = fake.seen.frames.count
    let reqs0 = fake.seen.requests.count, s0 = setups
    ask("call_J", "Is it merged?")
    v.onLive(.goAway)  // inside the hand-off's wait: the call is open already
    spin(3) { chief.count == 1 }
    let waitedForCall = fake.seen.requests.count == reqs0 && v.liveMoving
    answer("Not yet.")
    spin(3) { responses(n).count == 1 }
    spin(0.05)
    let readFirst = fake.seen.requests.count == reqs0
    v.onLive(.said("Not yet.")); v.onLive(.turnDone)
    spin(0.06)
    let waitedForHandle = fake.seen.requests.count == reqs0  // the handle it has is from before the reading
    fake.push(frame(#"{"sessionResumptionUpdate":{"newHandle":"h-10","resumable":true}}"#))
    spin(5) { fake.seen.requests.count > reqs0 && fake.seen.frames.last?["setup"] != nil }
    let resumed = ((fake.seen.frames.last { $0["setup"] != nil }?["setup"] as? [String: Any])?["sessionResumption"] as? [String: Any])?["handle"] as? String
    spin(3) { readyFor > s0 }  // its setupComplete
    v.speaking = 1; v.newCaption = false
    let audio0 = v.liveAudioSeq
    v.onLive(.interrupted)
    let cutIn = v.speaking == 0 && v.liveAudioSeq > audio0 && v.newCaption  // what's queued is dropped, and a turn's end waiting on it won't fire
    v.newCaption = false; v.onLive(.interrupted)  // nothing playing: nothing changes
    let idleCutIn = v.liveAudioSeq == audio0 + 1 && !v.newCaption
    check("gemini: told the connection ends, voice mode waits for an open call and its answer, then for a handle from after the reading, and resumes the conversation by it (\(resumed ?? "-")); cutting in stops its audio (waited \(waitedForCall), read first \(readFirst), new handle \(waitedForHandle), cut in \(cutIn), idle \(idleCutIn))",
          waitedForCall && readFirst && waitedForHandle && !v.liveMoving && resumed == "h-10" && v.on && cutIn && idleCutIn)

    // Clear while a turn is answered, part of it already read: its call has no turn any more; it's closed before the connection
    // moves, and the next request is answered
    n = fake.seen.frames.count
    let reqs1 = fake.seen.requests.count, s1 = setups
    ask("call_K", "Long question?")
    spin(3) { chief.count == 1 }
    stream("Kay one. Kay")
    spin(3) { responses(n).count == 1 }
    c.clear(); chief = []  // Clear: the turn's late events are dropped
    v.say("A notice after Clear.")
    v.onLive(.said("Kay one."))
    v.onLive(.goAway)
    fake.push(frame(#"{"sessionResumptionUpdate":{"newHandle":"h-11","resumable":true}}"#))
    spin(5) { fake.seen.requests.count > reqs1 }
    let cleared = ids(n), clearedSaid = texts(n)
    spin(3) { readyFor > s1 }
    ask("call_Z", "After Clear?")
    spin(3) { chief.count == 1 }
    answer("Zed.")
    spin(3) { ids(n).count == 3 }
    let afterClear = ids(n)
    v.onLive(.said("Zed."))
    check("gemini: a call whose turn was cleared is closed, nothing more is read under it, the connection can move, and the next request is read (\(cleared); \(afterClear))",
          cleared == ["call_K/WHEN_IDLE/more", "call_K/SILENT/last"] && !clearedSaid.contains("notice") && fake.seen.requests.count > reqs1
          && afterClear.last == "call_Z/WHEN_IDLE/last")

    // told the connection ends, then Clear with nothing else from it: the cleared turn's call closes and, with a handle from after
    // the last reading, the connection moves
    n = fake.seen.frames.count
    let reqsW = fake.seen.requests.count, sW = setups
    ask("call_W1", "Wait?"); spin(3) { chief.count == 1 }
    v.onLive(.goAway)
    c.clear(); chief = []
    spin(3) { ids(n).count >= 1 }
    let closedOnClear = ids(n) == ["call_W1/SILENT/last"]
    fake.push(frame(#"{"sessionResumptionUpdate":{"newHandle":"h-12","resumable":true}}"#))
    spin(5) { fake.seen.requests.count > reqsW }
    check("gemini: Clear after it's told the connection ends closes the cleared turn's call, and the connection moves (\(ids(n)), moved \(fake.seen.requests.count > reqsW))",
          closedOnClear && fake.seen.requests.count > reqsW && !v.liveMoving)
    spin(3) { readyFor > sW }

    // nothing read since its last handle (a voice command's call closed with nothing said): told the connection ends, it moves at once
    n = fake.seen.frames.count
    let reqsC = fake.seen.requests.count, sC = setups
    ask("call_cap2", "captions on"); spin(3) { ids(n) == ["call_cap2/SILENT/last"] }
    v.onLive(.goAway)
    spin(3) { fake.seen.requests.count > reqsC }
    check("gemini: with nothing read since its handle, a move needs no new one (\(ids(n)), moved \(fake.seen.requests.count > reqsC))",
          fake.seen.requests.count > reqsC && !v.liveMoving)
    spin(3) { readyFor > sC }

    // a handle wait armed after one reading runs out during the next: the handle it has is from before that reading, so once
    // it's said the move waits anew (never going at once with it)
    v.handleWait = 0.2
    n = fake.seen.frames.count
    let reqsL = fake.seen.requests.count, sL = setups
    ask("call_L1", "L1?"); spin(3) { chief.count == 1 }
    answer("L1 answer."); spin(3) { responses(n).count == 1 }
    v.onLive(.said("L1 answer.")); v.onLive(.turnDone)
    let armed = Date()
    v.onLive(.goAway)  // all idle but the handle: its wait starts now
    ask("call_L2", "L2?"); spin(3) { chief.count == 1 }
    answer("L2 answer."); spin(3) { responses(n).count == 2 }
    spin(max(0, 0.26 - Date().timeIntervalSince(armed)))  // the first wait has run out, mid-reading
    v.onLive(.said("L2 answer.")); spin(0.06)
    let heldAfterReading = fake.seen.requests.count == reqsL && v.liveMoving
    spin(3) { fake.seen.requests.count > reqsL }
    check("gemini: a handle wait that ran out during a later reading doesn't move it the moment that reading is said (\(ids(n)), held \(heldAfterReading), moved \(fake.seen.requests.count > reqsL))",
          heldAfterReading && fake.seen.requests.count > reqsL && !v.liveMoving)
    v.handleWait = 10
    spin(3) { readyFor > sL }

    // told the connection ends while it's speaking: it moves only once it stops
    n = fake.seen.frames.count
    let reqsV = fake.seen.requests.count, sV = setups
    ask("call_cap3", "captions off"); spin(3) { ids(n) == ["call_cap3/SILENT/last"] }
    v.speaking = 1  // set by hand: the test has no audio output
    v.onLive(.goAway); spin(0.06)
    let heldWhileSpeaking = fake.seen.requests.count == reqsV && v.liveMoving
    v.onLive(.interrupted); v.onLive(.turnDone)
    spin(3) { fake.seen.requests.count > reqsV }
    check("gemini: told the connection ends while it's speaking, it moves only once it stops (held \(heldWhileSpeaking), moved \(fake.seen.requests.count > reqsV))",
          heldWhileSpeaking && fake.seen.requests.count > reqsV && !v.liveMoving)
    spin(3) { readyFor > sV }

    // told the connection ends while you're talking: it waits for a pause (or the call for what you said), never cutting you off mid-sentence
    let reqsT = fake.seen.requests.count, sT = setups
    v.inPause = 0.3
    v.onLive(.heard(" Is forty")); v.onLive(.goAway)
    spin(0.10); v.onLive(.heard(" eight merged?"))
    spin(0.12)
    let heldWhileTalking = fake.seen.requests.count == reqsT && v.liveMoving
    spin(3) { fake.seen.requests.count > reqsT }
    check("gemini: told the connection ends while you're talking, it moves only once you've paused (held \(heldWhileTalking), moved \(fake.seen.requests.count > reqsT))",
          heldWhileTalking && fake.seen.requests.count > reqsT && !v.liveMoving)
    v.heard = ""; v.inPause = 3
    spin(3) { readyFor > sT }

    // Clear while a turn's later lines wait on the cue of its first: they're its last, and close its call
    n = fake.seen.frames.count
    ask("call_O1", "Two lines?"); spin(3) { chief.count == 1 }
    stream("Oh one. Oh")
    spin(3) { responses(n).count == 1 }
    stream(" two. Oh")
    spin(0.05)
    c.clear(); chief = []
    v.onLive(.said("Oh one."))
    spin(3) { responses(n).count == 2 }
    v.onLive(.said("Oh two."))
    check("gemini: a cleared turn's waiting lines close its call (\(ids(n)), open \(v.calls))",
          ids(n) == ["call_O1/WHEN_IDLE/more", "call_O1/WHEN_IDLE/last"] && v.calls.isEmpty)

    // a finished turn's last lines, still waiting on its earlier batch's cue when the next queued turn's lines come: read first, in order
    n = fake.seen.frames.count
    ask("call_P", "First?")
    spin(3) { chief.count == 1 }
    ask("call_Q", "Second?")
    spin(3) { c.queue.count == 1 }
    ask("call_R", "Third?")
    spin(3) { c.queue.count == 2 }
    answer("First answer.")
    spin(3) { c.run?.handOff == "call_Q" }
    stream("Bee one. Bee")
    spin(3) { responses(n).count == 2 }
    answer("Bee one. Bee two ends it.")  // its tail waits: Gemini hasn't begun "Bee one" yet
    spin(3) { c.run?.handOff == "call_R" }
    stream("Cee one. Cee")  // the next turn's lines come meanwhile
    spin(0.05)
    let heldBack = ids(n)
    v.onLive(.said("Bee one."))
    spin(3) { responses(n).count == 3 }
    v.onLive(.said("Bee two ends it."))
    spin(3) { responses(n).count == 4 }
    answer("Cee one. Cee two.")
    v.onLive(.said("Cee one."))
    spin(3) { responses(n).count == 5 }
    let tailFlow = ids(n), tailSaid = texts(n)
    check("gemini: a finished turn's last lines are read under its own call before the next turn's, even when those come first (held \(heldBack); \(tailFlow))",
          heldBack == ["call_P/SILENT/last", "call_Q/WHEN_IDLE/more"]
          && tailFlow == ["call_P/SILENT/last", "call_Q/WHEN_IDLE/more", "call_Q/WHEN_IDLE/last", "call_R/WHEN_IDLE/more", "call_R/WHEN_IDLE/last"]
          && tailSaid.contains("<say>Bee two ends it.</say>") && tailSaid.contains("<say>Cee two.</say>"))

    // "undo" with nothing of voice mode's to undo is Chief's, read under its call; a call Google cancels before its hand-off goes nowhere;
    // a transcript that comes after the call still makes it
    v.onLive(.said("Cee two."))
    n = fake.seen.frames.count
    ask("call_U", "undo")
    spin(3) { chief.count == 1 }
    let undoToChief = c.run?.handOff == "call_U"
    answer("Nothing to undo.")
    spin(3) { responses(n).count == 1 }
    let undo = ids(n)
    v.onLive(.said("Nothing to undo."))
    v.onLive(.heard(" Cancel me?")); v.onLive(.asked("call_X", "Cancel me?")); v.onLive(.cancelled("call_X"))
    spin(0.15)
    let cancelled = chief.isEmpty && c.queue.isEmpty && ids(n) == undo && v.heard.isEmpty  // its words aren't your next turn's
    v.handOffDelay = 0.10  // 3 tries = 0.30 s: wait past try 1, send words before try 3
    v.onLive(.asked("call_L", "Late?"))
    spin(0.14)
    v.onLive(.heard(" Late words?"))
    spin(3) { chief.count == 1 }
    v.handOffDelay = handOff
    let late = c.run?.handOff == "call_L" && c.msgs.last { $0.role == .you }?.text == "Late words?"
    answer("On time.")
    spin(3) { responses(n).count == 2 }
    check("gemini: \"undo\" with nothing to undo goes to Chief under its call (\(undo)); a cancelled call goes nowhere (\(cancelled)); words heard after the call still make it (\(late))",
          undoToChief && undo == ["call_U/WHEN_IDLE/last"] && cancelled && late)

    v.onLive(.said("On time."))

    // three turns back to back, the middle one answered in one batch: the third's lines wait until it has begun the second's
    n = fake.seen.frames.count
    ask("call_P1", "First?"); spin(3) { chief.count == 1 }
    ask("call_Q1", "Second?"); spin(3) { c.queue.count == 1 }
    ask("call_R1", "Third?"); spin(3) { c.queue.count == 2 }
    answer("First answer.")
    spin(3) { c.run?.handOff == "call_Q1" }
    answer("Queue two done.")
    spin(3) { c.run?.handOff == "call_R1" && responses(n).count == 2 }
    stream("Arr one. Arr")
    spin(0.05)
    let heldR = ids(n)
    v.onLive(.said("Queue two done."))
    spin(3) { responses(n).count == 3 }
    v.onLive(.said("Arr one."))
    answer("Arr one. Arr two.")
    spin(3) { responses(n).count == 4 }
    v.onLive(.said("Arr two."))
    check("gemini: a turn's first lines wait until it has begun the last batch of the turn before (\(heldR); \(ids(n)))",
          heldR == ["call_P1/SILENT/last", "call_Q1/WHEN_IDLE/last"] && ids(n).suffix(2) == ["call_R1/WHEN_IDLE/more", "call_R1/WHEN_IDLE/last"])

    // a tail whose call Google cancelled meanwhile isn't sent; a new request drops what's still to be read, as GPT-Live does (a finished
    // turn's tail too: its call closes); "stop" with a finished turn's tail waiting closes its call, so a move isn't held up
    n = fake.seen.frames.count
    ask("call_P3", "First?"); spin(3) { chief.count == 1 }
    ask("call_Q3", "Second?"); spin(3) { c.queue.count == 1 }
    answer("First answer.")
    spin(3) { c.run?.handOff == "call_Q3" }
    stream("Bee one. Bee")
    spin(3) { responses(n).count == 2 }
    answer("Bee one. Bee two.")
    spin(0.05)
    v.onLive(.cancelled("call_Q3"))
    v.onLive(.said("Bee one."))
    spin(0.06)
    let cancelledTail = !ids(n).contains("call_Q3/WHEN_IDLE/last")
    n = fake.seen.frames.count
    ask("call_P4", "First?"); spin(3) { chief.count == 1 }
    ask("call_Q4", "Second?"); spin(3) { c.queue.count == 1 }
    ask("call_R4", "Third?"); spin(3) { c.queue.count == 2 }
    answer("First answer.")
    spin(3) { c.run?.handOff == "call_Q4" }
    stream("Bee one. Bee")
    spin(3) { responses(n).count == 2 }
    answer("Bee one. Bee two.")
    spin(3) { c.run?.handOff == "call_R4" }
    ask("call_S4", "Fourth?"); spin(3) { c.queue.count == 1 }
    v.onLive(.said("Bee one."))
    spin(3) { ids(n).contains("call_Q4/SILENT/last") && ids(n).contains("call_R4/SILENT/last") }
    spin(0.05)
    let droppedTail = ids(n).contains("call_Q4/SILENT/last") && !ids(n).contains("call_Q4/WHEN_IDLE/last") && ids(n).contains("call_R4/SILENT/last")
    answer("Arr.")
    spin(3) { c.run?.handOff == "call_S4" }
    stream("Ess one. Ess")
    spin(3) { ids(n).contains("call_S4/WHEN_IDLE/more") }
    answer("Ess one. Ess two.")
    spin(0.05)
    ask("call_stop", "stop")
    spin(3) { ids(n).contains("call_S4/SILENT/last") }
    let stopClosed = ids(n).contains("call_S4/SILENT/last") && !ids(n).contains("call_S4/WHEN_IDLE/last")
    check("gemini: a cancelled call's tail goes nowhere (\(cancelledTail)); a new request drops the last one's tail and closes its call (\(droppedTail)); \"stop\" closes a finished turn's waiting call (\(stopClosed); \(ids(n)))",
          cancelledTail && droppedTail && stopClosed)

    // "start over" (voice Clear) with a finished turn's tail waiting: the tail goes unsaid and its call closes, as GPT-Live drops it
    v.onLive(.said("Ess one."))
    n = fake.seen.frames.count
    ask("call_P5", "First?"); spin(3) { chief.count == 1 }
    answer("First answer.")
    spin(3) { responses(n).count == 1 }
    v.onLive(.said("First answer."))
    ask("call_Q5", "Second?"); spin(3) { chief.count == 1 }
    stream("Bee one. Bee")
    spin(3) { ids(n).contains("call_Q5/WHEN_IDLE/more") }
    answer("Bee one. Bee two.")
    spin(0.05)
    ask("call_reset", "start over")
    spin(3) { ids(n).contains("call_Q5/SILENT/last") }
    v.onLive(.said("Bee one.")); spin(0.06)
    check("gemini: voice Clear drops a finished turn's waiting tail and closes its call (\(ids(n)))",
          ids(n).contains("call_Q5/SILENT/last") && !ids(n).contains("call_Q5/WHEN_IDLE/last") && !texts(n).contains("Bee two"))

    // cutting in on a finished answer whose later lines wait on its cue: they go unsaid and its call closes, as mid-answer
    n = fake.seen.frames.count
    ask("call_T5", "First?"); spin(3) { chief.count == 1 }
    stream("Tee one. Tee")
    spin(3) { ids(n).contains("call_T5/WHEN_IDLE/more") }
    answer("Tee one. Tee two.")
    spin(0.05)
    let tailWaits = c.run == nil && !v.reads.isEmpty
    ask("call_U5", "New question?"); spin(3) { chief.count == 1 }
    v.onLive(.said("Tee one."))
    spin(3) { ids(n).count >= 2 }
    spin(0.05)
    let cutInTail = ids(n)
    answer("You asked anew.")
    spin(3) { ids(n).contains("call_U5/WHEN_IDLE/last") }
    check("gemini: a new request after a finished answer drops its waiting lines and closes its call (\(tailWaits); \(cutInTail))",
          tailWaits && cutInTail == ["call_T5/WHEN_IDLE/more", "call_T5/SILENT/last"] && !texts(n).contains("Tee two"))
    v.onLive(.said("You asked anew."))

    // Clear while a call waits for its hand-off: it closes, and its words don't go to the new conversation
    n = fake.seen.frames.count
    v.handOffDelay = 0.08
    v.onLive(.heard(" Old project?")); v.onLive(.asked("call_W5", "Old project?"))
    spin(0.02)
    c.clear(); chief = []
    spin(3) { ids(n).count >= 1 }
    spin(0.28)
    v.handOffDelay = handOff
    let pendingDropped = ids(n) == ["call_W5/SILENT/last"] && chief.isEmpty && c.queue.isEmpty && c.run == nil && v.heard.isEmpty
    check("gemini: Clear closes a call still waiting for its hand-off; nothing goes to Chief (\(ids(n)), \(chief.count) to Chief, heard \(v.heard))", pendingDropped)
    let apple = Core()  // Apple's speech: Clear leaves its half-heard turn alone
    apple.voice.on = true; apple.voice.heard = "half a sen"
    apple.clear()
    check("voice: Clear with Apple's speech keeps the half-heard turn (\(apple.voice.heard))", apple.voice.heard == "half a sen")

    // Google cancels a finished turn's call while its last batch waits on the cue, and the cue never comes: the next turn isn't held up
    n = fake.seen.frames.count
    ask("call_P6", "First?"); spin(3) { chief.count == 1 }
    answer("Pee answer.")
    spin(3) { responses(n).count == 1 }
    let sentP6 = Date()
    v.onLive(.cancelled("call_P6"))
    ask("call_Q6", "Second?"); spin(3) { chief.count == 1 }
    answer("Queue answer.")
    spin(3) { ids(n).contains("call_Q6/WHEN_IDLE/last") }
    let unstalled = Date().timeIntervalSince(sentP6)
    check("gemini: a cancelled call's batch still waiting on its cue doesn't hold up the next turn (\(ids(n)) in \(Int(unstalled)) s)",
          ids(n) == ["call_P6/WHEN_IDLE/last", "call_Q6/WHEN_IDLE/last"] && unstalled < 4)
    v.onLive(.said("Queue answer."))

    // Google cancels some other call while a batch waits on its cue: that batch still holds the next turn's until it's begun
    n = fake.seen.frames.count
    ask("call_P7", "First?"); spin(3) { chief.count == 1 }
    answer("Pee seven.")
    spin(3) { responses(n).count == 1 }
    v.onLive(.cancelled("call_Z7"))
    let stillWaiting = v.awaiting != nil && v.awaitCall == "call_P7"
    ask("call_Q7", "Second?"); spin(3) { chief.count == 1 }
    answer("Queue seven.")
    spin(0.08)
    let heldP7 = ids(n)
    v.onLive(.said("Pee seven."))
    spin(3) { responses(n).count == 2 }
    check("gemini: another call's cancel doesn't release a batch waiting on its cue (\(stillWaiting); held \(heldP7); \(ids(n)))",
          stillWaiting && heldP7 == ["call_P7/WHEN_IDLE/last"] && ids(n) == ["call_P7/WHEN_IDLE/last", "call_Q7/WHEN_IDLE/last"])
    v.onLive(.said("Queue seven."))

    // a mute and unmute while it waits for your words: the call is the muted turn's, and what you say next is your next turn's
    n = fake.seen.frames.count
    v.handOffDelay = 0.08
    v.onLive(.asked("call_M", "Muted?"))
    spin(0.02)
    v.setMicMuted(true); v.setMicMuted(false)
    spin(0.10)
    v.onLive(.heard(" New words?"))
    spin(3) { ids(n) == ["call_M/SILENT/last"] }
    spin(0.12)
    v.handOffDelay = handOff
    let mutedTurn = ids(n) == ["call_M/SILENT/last"] && chief.isEmpty && v.heard == "New words?"
    check("gemini: a mute while it waits for your words leaves the call to the muted turn (\(ids(n)), heard \(v.heard))", mutedTurn)
    v.heard = ""

    // "undo" with nothing to undo, asked mid-answer: queued under its call while the answer plays out, as GPT-Live's is
    n = fake.seen.frames.count
    ask("call_V1", "Status?"); spin(3) { chief.count == 1 }
    stream("Vee one. Vee")
    spin(3) { responses(n).count == 1 }
    ask("call_V2", "undo"); spin(3) { c.queue.count == 1 }
    answer("Vee one. Vee two.")
    spin(3) { c.run?.handOff == "call_V2" }
    v.onLive(.said("Vee one."))
    spin(3) { responses(n).count == 2 }
    answer("Nothing to undo.")
    v.onLive(.said("Vee two."))
    spin(3) { responses(n).count == 3 }
    v.onLive(.said("Nothing to undo."))
    check("gemini: \"undo\" mid-answer with nothing to undo waits its turn; the answer plays out (\(ids(n)))",
          ids(n) == ["call_V1/WHEN_IDLE/more", "call_V1/WHEN_IDLE/last", "call_V2/WHEN_IDLE/last"])

    // two calls for the same words, one cancelled: the other still takes them to Chief
    n = fake.seen.frames.count
    v.onLive(.heard(" Twin?")); v.onLive(.asked("call_G2", "Twin?")); v.onLive(.asked("call_H2", "Twin?")); v.onLive(.cancelled("call_H2"))
    spin(3) { chief.count == 1 }
    let twin = c.run?.handOff == "call_G2" && c.msgs.last { $0.role == .you }?.text == "Twin?"
    answer("Twin answer.")
    spin(3) { responses(n).count == 1 }
    v.onLive(.said("Twin answer."))
    check("gemini: one of two calls for the same words cancelled, the other still takes them to Chief (\(twin), \(ids(n)))", twin && ids(n) == ["call_G2/WHEN_IDLE/last"])

    // an answer of numbers only (no word to hear it by): the next batch still waits until it's saying it
    n = fake.seen.frames.count
    ask("call_N1", "How many?"); spin(3) { chief.count == 1 }
    stream("Yes. $4")  // a sentence is read once the next begins
    spin(3) { responses(n).count == 1 }
    v.onLive(.said("Yes."))
    stream("2. Th")
    spin(3) { responses(n).count == 2 }
    answer("Yes. $42. Three.")
    spin(0.06)
    let heldNumbers = responses(n).count == 2
    v.onLive(.said("forty-two dollars"))
    spin(3) { responses(n).count == 3 }
    v.onLive(.said("Three."))
    check("gemini: a batch of numbers only still holds the next until it's saying it (\(heldNumbers); \(ids(n)))",
          heldNumbers && ids(n) == ["call_N1/WHEN_IDLE/more", "call_N1/WHEN_IDLE/more", "call_N1/WHEN_IDLE/last"])

    // told the connection ends after a reading, and no handle comes after it: it moves with the one it has after handleWait
    v.handleWait = 0.2
    n = fake.seen.frames.count
    let reqsH = fake.seen.requests.count, sH = setups
    ask("call_H1", "Short?"); spin(3) { chief.count == 1 }
    answer("Short answer.")
    spin(3) { responses(n).count == 1 }
    v.onLive(.said("Short answer.")); v.onLive(.goAway)
    spin(0.06)
    let heldForHandle = fake.seen.requests.count == reqsH
    spin(3) { fake.seen.requests.count > reqsH }
    check("gemini: a move that waits for a new handle goes with the one it has after a while (held \(heldForHandle), moved \(fake.seen.requests.count > reqsH))",
          heldForHandle && fake.seen.requests.count > reqsH && !v.liveMoving)
    v.handleWait = 10
    spin(3) { readyFor > sH }

    // dropped with no warning (a minute after its last unplanned move; planned ones don't count): the same conversation on a new
    // connection, and answers to what you asked before stay on screen; dropped again within a minute, voice mode stops and says why
    ask("call_N", "Pending?"); spin(3) { chief.count == 1 }
    let reqs2 = fake.seen.requests.count, s2 = setups
    v.handOffDelay = 0.25  // ensure the connection drops before call_lost's hand-off even under CI load
    ask("call_lost", "Lost question?")  // its connection drops before its hand-off: its words aren't the next request's
    fake.push(wsFrame(0x8, Data([0x03, 0xF3]) + Data("Internal error.".utf8), mask: nil))
    spin(5) { fake.seen.requests.count > reqs2 }
    spin(3) { readyFor > s2 }
    v.handOffDelay = handOff
    answer("Late answer.")
    let survived = v.on && c.msgs.contains { $0.text.hasPrefix("Gemini Live reconnected. Answers to what you asked before") } && v.heard.isEmpty && c.queue.isEmpty
    fake.push(wsFrame(0x8, Data([0x03, 0xF3]) + Data("You exceeded your current quota.".utf8), mask: nil))
    spin(5) { !v.on }
    let why = c.msgs.last { $0.text.hasPrefix("Voice mode stopped") }?.text ?? "-"
    check("gemini: dropped without a warning, voice mode resumes on a new connection; dropped again within a minute, it stops and says why (\(why))",
          survived && !v.on && why.contains("Gemini Live closed the connection (1011: You exceeded your current quota.)") && fake.seen.requests.count == reqs2 + 1)
    check("gemini: every answer had a turn to end (\(stray))", stray.isEmpty)
    v.stopAll()
}
