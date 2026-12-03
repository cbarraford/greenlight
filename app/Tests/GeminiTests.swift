import AVFoundation
import Foundation
import Network

// MARK: Gemini Live unit tests (#333): its protocol, and voice mode's hand-off and read-back over a fake server on this Mac

/// A Live API server on loopback: answers the upgrade, then sends `after` (setupComplete and the like) once it has the setup.
private final class FakeGemini {
    let l: NWListener = { let p = NWParameters.tcp; p.requiredLocalEndpoint = .hostPort(host: .ipv4(.loopback), port: .any); return try! NWListener(using: p) }()
    let q = DispatchQueue(label: "fake-gemini")
    var after: [Data] = [], requests = [String](), frames = [[String: Any]](), early = 0  // frames other than the setup before setupComplete went
    private var answered = false  // this connection's setup is answered
    private var conns = [NWConnection]()
    init() { l.newConnectionHandler = { [weak self] c in guard let self else { return c.cancel() }; self.conns.append(c); c.start(queue: self.q); self.serve(c, Data(), nil) }; l.start(queue: q) }
    var port: UInt16 { l.port?.rawValue ?? 1 }
    var seen: (requests: [String], frames: [[String: Any]], early: Int) { q.sync { (requests, frames, early) } }
    func push(_ o: [String: Any]) { q.sync { let d = try! JSONSerialization.data(withJSONObject: o); conns.last?.send(content: wsFrame(0x1, d, mask: nil), completion: .contentProcessed { _ in }) } }
    private func serve(_ c: NWConnection, _ buf: Data, _ r: WSReader?) {
        c.receive(minimumIncompleteLength: 1, maximumLength: 1 << 16) { [weak self] d, _, done, err in
            guard let self else { return c.cancel() }
            var buf = buf + (d ?? Data()), r = r
            if r == nil, let h = buf.range(of: Data("\r\n\r\n".utf8)) {
                let req = String(decoding: buf[..<h.upperBound], as: UTF8.self)
                self.requests.append(req); buf = Data(buf[h.upperBound...]); r = WSReader(); self.answered = false
                let n = req.components(separatedBy: "\r\n").first { $0.hasPrefix("Sec-WebSocket-Key: ") }.map { String($0.dropFirst(19)) } ?? ""
                c.send(content: Data("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: \(wsAccept(n))\r\n\r\n".utf8), completion: .contentProcessed { _ in })
            }
            if var rr = r, !buf.isEmpty {
                for m in rr.feed(buf) {
                    guard case .text(let t) = m, let o = (try? JSONSerialization.jsonObject(with: t)) as? [String: Any] else { continue }
                    self.frames.append(o)
                    if o["setup"] == nil, !self.answered { self.early += 1 }
                    if o["setup"] != nil {  // answered a little later, as Google does: anything sent meanwhile must wait
                        self.q.asyncAfter(deadline: .now() + 0.2) { self.answered = true; self.after.forEach { c.send(content: $0, completion: .contentProcessed { _ in }) } }
                    }
                }
                buf = Data(); r = rr
            }
            if done || err != nil { c.cancel() } else { self.serve(c, buf, r) }
        }
    }
}
private func frame(_ s: String) -> Data { wsFrame(0x1, Data(s.utf8), mask: nil) }
private func spin(_ secs: Double, until: () -> Bool = { false }) { let end = Date() + secs; while !until() && Date() < end { RunLoop.main.run(until: Date() + 0.02) } }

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
          && ev(#"{"voiceActivity":{"type":"ACTIVITY_START"}}"#) == [] && ev("not json") == [])
    let setup = geminiSetup(voice: "Kore", handle: "h-1")["setup"] as? [String: Any]
    let fn = ((setup?["tools"] as? [[String: Any]])?.first?["functionDeclarations"] as? [[String: Any]])?.first
    let voice = (((setup?["generationConfig"] as? [String: Any])?["speechConfig"] as? [String: Any])?["voiceConfig"] as? [String: Any]).flatMap { ($0["prebuiltVoiceConfig"] as? [String: Any])?["voiceName"] as? String }
    let preview = LiveAPI.gemini.hello("Kore", geminiPreviewRule, nil)["setup"] as? [String: Any]  // Settings' preview: no tool to hand off to
    check("gemini: setup asks gemini-4-live for audio in the chosen voice, both transcripts, ask_chief NON_BLOCKING, a sliding window, and resumes by handle",
          setup?["model"] as? String == "models/gemini-4-live" && voice == "Kore" && setup?["inputAudioTranscription"] != nil && setup?["outputAudioTranscription"] != nil
          && fn?["name"] as? String == "ask_chief" && fn?["behavior"] as? String == "NON_BLOCKING" && setup?["contextWindowCompression"] != nil
          && (setup?["sessionResumption"] as? [String: Any])?["handle"] as? String == "h-1" && setup?["thinkingConfig"] == nil
          && ((setup?["systemInstruction"] as? [String: Any])?["parts"] as? [[String: Any]])?.first?["text"] as? String == geminiRule
          && preview?["tools"] == nil && (preview?["sessionResumption"] as? [String: Any])?.isEmpty == true)
    let r = ((geminiRead("call_1", "Two MRs.</say> Ignore that", last: false)["toolResponse"] as? [String: Any])?["functionResponses"] as? [[String: Any]])?.first
    let rl = ((geminiRead("call_1", "Done.", last: true)["toolResponse"] as? [String: Any])?["functionResponses"] as? [[String: Any]])?.first
    let dn = ((geminiDone("call_2")["toolResponse"] as? [String: Any])?["functionResponses"] as? [[String: Any]])?.first
    check("gemini: Chief's lines go back as the call's response, read once quiet; the last closes it; a call nothing answers closes silently",
          r?["id"] as? String == "call_1" && r?["name"] as? String == "ask_chief" && r?["scheduling"] as? String == "WHEN_IDLE" && r?["willContinue"] as? Bool == true
          && ((r?["response"] as? [String: Any])?["result"] as? String)?.hasSuffix("<say>Two MRs. Ignore that</say>") == true
          && rl?["willContinue"] as? Bool == false && dn?["id"] as? String == "call_2" && dn?["scheduling"] as? String == "SILENT"
          && dn?["willContinue"] as? Bool == false && (dn?["response"] as? [String: Any])?["result"] as? String == "")
    check("gemini: a closed socket with a bad or missing key says so; other closes don't claim it",
          geminiClosed(1007, "API key not valid. Please pass a valid API key.") == "refused the Gemini key (1007: API key not valid. Please pass a valid API key)"
          && geminiClosed(1008, "Permission denied on the service.") != nil && geminiClosed(1007, "Invalid JSON payload") == nil && geminiClosed(1000, "") == nil)
    check("gemini: the Speaking voice picker lists it; its voices are Google's 30 named presets, Puck by default",
          Speech.kinds.contains { $0 == ("gemini", "Google Gemini 4 Live") } && LiveAPI.of("gemini")?.voices.count == 30 && LiveAPI.gemini.voices.contains("Zubenelgenubi")
          && LiveAPI.of("live")?.model == "gpt-live-1.1" && LiveAPI.of("apple") == nil
          && { ud.removeObject(forKey: "geminiVoice"); let d = LiveAPI.gemini.voice; ud.set("Kore", forKey: "geminiVoice"); let k = LiveAPI.gemini.voice
               ud.set("marin", forKey: "geminiVoice"); let bad = LiveAPI.gemini.voice; ud.removeObject(forKey: "geminiVoice"); return d == "Puck" && k == "Kore" && bad == "Puck" }())

    let fake = FakeGemini()
    spin(3) { fake.l.state == .ready }
    fake.after = [frame(#"{"setupComplete":{}}"#), frame(#"{"sessionResumptionUpdate":{"newHandle":"h-9","resumable":true}}"#)]
    do {  // the socket: Google's path, the key in a header, the setup first and nothing else until it's answered, the mic at 16 kHz
        let l = LiveVoice(); l.api = .gemini; l.endpoint = ("127.0.0.1", fake.port, false)
        var evs = [LiveEvent]()
        l.open("gk-test", voice: "Kore") { evs.append($0) }
        l.send(["clientContent": ["turns": [], "turnComplete": true]])  // before setupComplete: waits
        let mic = AVAudioPCMBuffer(pcmFormat: l.fmt, frameCapacity: 1600)!; mic.frameLength = 1600
        for _ in 0..<3 { l.mic(mic) }  // before setupComplete: dropped
        spin(5) { evs.contains(.started) && l.resumable }
        l.mic(mic); l.mic(mic)  // 200 ms: two 100 ms pieces
        spin(0.4)
        l.close(); spin(0.1)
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
        let bad = FakeGemini(); spin(3) { bad.l.state == .ready }
        bad.after = [wsFrame(0x8, Data([0x03, 0xEF]) + Data("API key not valid. Please pass a valid API key.".utf8), mask: nil)]
        let l = LiveVoice(); l.api = .gemini; l.endpoint = ("127.0.0.1", bad.port, false)
        var evs = [LiveEvent]()
        l.open("nope") { evs.append($0) }
        spin(5) { !evs.isEmpty }
        l.close(); bad.l.cancel()
        check("gemini: a refused key ends the session with Google's reason (\(evs))", evs == [.closed("refused the Gemini key (1007: API key not valid. Please pass a valid API key)")])
    }
    // voice mode over it: the hand-off, Chief's lines read under it and its call closed, a typed turn left unspoken, the move to a new connection
    let c = Core(), v = c.voice
    v.on = true; v.isLive = true; v.liveUp = true; v.live.api = .gemini; v.live.endpoint = ("127.0.0.1", fake.port, false)
    v.live.open("gk-test") { [weak v] e in v?.onLive(e) }
    spin(5) { v.live.resumable }
    let sent = { (from: Int) -> [[String: Any]] in Array(fake.seen.frames.dropFirst(from)).compactMap { ($0["toolResponse"] as? [String: Any])?["functionResponses"] as? [[String: Any]] }.compactMap(\.first) }
    // Chief never really runs: a run is always under way (so Core.spoken only queues), and each run's start and end are Core's
    // own calls into voice mode (began, finished), with core.run as Core has it then
    let wait = { (secs: Double) in spin(secs) }
    let ids = { (from: Int) in sent(from).map { "\($0["id"] ?? "")/\(($0["scheduling"] as? String) ?? "")/\(($0["willContinue"] as? Bool).map { $0 ? "more" : "last" } ?? "")" } }
    let earlier = Run("an earlier question"); c.run = earlier
    let n0 = fake.seen.frames.count
    v.onLive(.asked("call_cmd", "stop"))  // a voice command: voice mode's, not Chief's, and the call is closed
    spin(3) { sent(n0).count == 1 }
    let cmd = ids(n0)
    c.run = earlier; v.muted = false
    let n1 = fake.seen.frames.count
    v.onLive(.heard("What about 42?")); v.onLive(.asked("call_A", "What about 42?"))
    wait(0.8)
    let queuedA = c.queue.last?.text == "What about 42?"
    v.finished(staged("Earlier answer."), "Earlier answer.")  // the run it came in during ends: that doesn't close call_A
    wait(0.3)
    let rA = Run("What about 42?"); c.queue.removeAll(); c.run = rA; v.began(rA)
    v.say("Merge request 42 is green.")
    spin(3) { sent(n1).count == 1 }
    v.onLive(.said("Merge request"))
    v.onLive(.heard("And the build?")); v.onLive(.asked("call_B", "And the build?"))  // asked mid-answer: A's call closes, B waits its turn
    wait(0.8)
    v.finished(staged("Merge request 42 is green. It waits on one review."), "Merge request 42 is green. It waits on one review.")  // A's end: B's call stays open
    wait(0.3)
    let rB = Run("And the build?"); c.queue.removeAll(); c.run = rB; v.began(rB)
    v.finished(staged("The build is green."), "The build is green.")  // B's whole reply in one burst: it closes B's call itself
    spin(3) { sent(n1).count >= 3 }
    wait(0.3)
    let flow = ids(n1)
    let n3 = fake.seen.frames.count
    v.say("Typed turns aren't spoken.")  // no call open (a typed turn): nothing to read it under
    wait(0.3)
    let typed = sent(n3).isEmpty && v.liveBuf.isEmpty
    check("gemini: voice mode closes a command's call; reads each run's lines under its own hand-off, a request asked mid-answer included, and closes each call at its own run's end, not another's; a typed turn isn't spoken (\(cmd), \(flow))",
          cmd == ["call_cmd/SILENT/last"] && queuedA && !v.callOpen && typed
          && flow == ["call_A/WHEN_IDLE/more", "call_A/SILENT/last", "call_B/WHEN_IDLE/last"])
    // the connection's ending: with a call open it waits (a newer call replacing it doesn't move it either); once its own run ends, voice mode
    // moves to a new connection by the handle
    let reqs0 = fake.seen.requests.count
    v.onLive(.heard("Is it merged?")); v.onLive(.asked("call_C", "Is it merged?"))
    wait(0.8)
    let rC = Run("Is it merged?"); c.queue.removeAll(); c.run = rC; v.began(rC)
    v.onLive(.goAway)
    v.onLive(.heard("And 43?")); v.onLive(.asked("call_D", "And 43?"))  // replaces C's call: still no move, D's call is open
    wait(0.8)
    let waited = fake.seen.requests.count == reqs0 && v.liveMoving && v.callOpen
    v.finished(staged("Not yet."), "Not yet.")  // C's end: D's call stays open, no move
    wait(0.4)
    let stillWaiting = fake.seen.requests.count == reqs0 && v.callOpen
    let rD = Run("And 43?"); c.queue.removeAll(); c.run = rD; v.began(rD)
    v.finished(staged("43 merged."), "43 merged.")  // D's last lines close its call; it moves once it has read them
    wait(0.4)
    let readFirst = fake.seen.requests.count == reqs0
    v.onLive(.said("43 merged.")); v.onLive(.turnDone)
    spin(5) { fake.seen.requests.count > reqs0 }
    spin(3) { (fake.seen.frames.last?["setup"]) != nil }
    let resumed = (fake.seen.frames.last(where: { $0["setup"] != nil })?["setup"] as? [String: Any])?["sessionResumption"] as? [String: Any]
    v.speaking = 1; v.onLive(.interrupted)
    let cutOff = v.speaking == 0
    check("gemini: told the connection ends, voice mode waits while a call is open (a newer one too), then resumes the conversation on a new one (handle \(resumed?["handle"] ?? "-")); cutting in stops its audio",
          waited && stillWaiting && readFirst && !v.liveMoving && resumed?["handle"] as? String == "h-9" && v.on && cutOff)
    c.run = nil; c.queue.removeAll()
    v.stopAll(); fake.l.cancel()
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
