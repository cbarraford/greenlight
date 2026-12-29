import Foundation
import Speech

/// Speech recognition, turn buffering, utterance/command state machine, Chief turn lifecycle, and Live backend call routing.
extension Voice {
    /// A fresh recognition request: after each of your turns, after Chief speaks (its echo is in the old one), after an error.
    func listen() {
        guard !isLive, !micMuted else { return }  // muted: unmuting listens again
        task?.cancel()
        let r = SFSpeechAudioBufferRecognitionRequest()
        r.shouldReportPartialResults = true
        if rec?.supportsOnDeviceRecognition == true { r.requiresOnDeviceRecognition = true }
        request = r
        heard = ""; words = Transcript()
        guard let rec else { return deaf("macOS has no English speech recognizer") }
        let asked = Date()
        task = rec.recognitionTask(with: r) { [weak self] res, err in
            DispatchQueue.main.async {
                guard let self, self.on, self.request === r else { return }
                if let res { self.recognized(res.bestTranscription.formattedString, ends: res.speechRecognitionMetadata != nil || res.isFinal) }
                guard err != nil || res?.isFinal == true else { return }
                if let err, self.keepsFailing(after: Date().timeIntervalSince(asked)) { return self.deaf(err.localizedDescription) }
                if !self.heard.isEmpty { self.turn() }
                else {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) { [weak self] in
                        guard let self, self.on, self.request === r else { return }
                        self.listen()
                    }  // e.g. no speech yet
                }
            }
        }
    }

    /// A result from Apple's recognizer: a pause ends an utterance, and the results after it hold only the next one, so they're added
    /// up. Not while Chief talks: those are its echo, and cutting in is judged on the utterance you cut in with.
    func recognized(_ t: String, ends: Bool) {
        if speaking > 0 { words = Transcript() }
        words.add(t, ends: ends)
        partial(words.text)
    }

    /// Whether recognition has failed within a second of starting ten times in a row: it isn't "no speech yet", it can't work.
    func keepsFailing(after secs: Double) -> Bool {
        quickFails = secs < 1 ? quickFails + 1 : 0
        return quickFails >= 10
    }

    /// Apple's recognizer can't work: voice mode stops and says so, instead of showing Listening and hearing nothing.
    func deaf(_ why: String) {
        core?.msgs.append(Msg(.note, "Voice mode stopped: macOS's speech recognition isn't working (\(why)). Check that Dictation is on in System Settings → Keyboard, then start voice mode again."))
        stopAll()
    }

    func partial(_ t: String) {
        if speaking > 0 {  // Chief is talking: its echo, or you cutting in
            guard vp && bargeIn && (isBargeIn(t, lastSpoken) || voiceCommand(t) != nil) else { return }
            hush()
        }
        if heard.isEmpty && !t.isEmpty { core?.prewarmChatMux() }
        heard = t
        endTurn?.cancel()
        if pttOn && holding { return }  // push to talk: release ends your turn, not a mid-sentence pause
        let w = DispatchWorkItem { [weak self] in self?.turn() }
        endTurn = w
        DispatchQueue.main.asyncAfter(deadline: .now() + pause, execute: w)  // ponytail: silence ends your turn; a turn-taking model if it cuts you off
    }

    func turn() {
        endTurn?.cancel()
        let t = heard.trimmingCharacters(in: .whitespacesAndNewlines)
        if pttOn && !holding { heard = "" } else { listen() }  // push to talk on release: setMicMuted(true) follows, don't start a doomed recognizer
        guard !t.isEmpty, let c = core else { return }
        if let cmd = voiceCommand(t) { return run(cmd) }  // "stop" cuts Chief off; it isn't a newer message
        c.newerMessage()  // a newer message (Core.carryOn), even one dwim answers itself
        lastHeard = t
        caption = ""
        if c.files.isEmpty && c.refused.isEmpty && c.reading == 0 && dwimCandidate(t) { return c.dwim(t, source: "voice") { note in c.spoken(t, note: note) } }  // files go to Chief
        c.spoken(t)
    }

    /// The instant card (dwim.py stage): a table, timeline, diff or lifecycle drawn from the snapshot while Chief thinks. It only
    /// replaces the held card or skeleton: anything drawn since it was asked for (Chief's own) wins.
    func instant(_ heard: String) {
        guard on, let c = core, !c.pucks.isEmpty else { return }
        let seq = drawSeq, t0 = Date(), mark = turnMark
        let body = (try? JSONSerialization.data(withJSONObject: ["text": heard, "focus": c.focusName ?? "", "pucks": dwimPucks(dwimScopedPucks(c.pucks, c.scope()))])).map { String(decoding: $0, as: UTF8.self) } ?? "{}"
        var out = ""
        ssh("\(py)/dwim.py stage", stdin: body, onLine: { out += $0 }, onExit: { [weak self] _ in
            guard let self, self.on, seq == self.drawSeq, mark.turn == self.turnNo, !self.shown, !self.chiefDrew,  // this turn's, nothing drawn yet
                  let o = try? JSONSerialization.jsonObject(with: Data(out.utf8)) as? [String: Any], o["kind"] is String else { return }
            self.shown = true; self.instantUp = true; self.put("stage.spec", [o], by: "dwim", mark: mark, extra: ["req_secs": (Date().timeIntervalSince(t0) * 1000).rounded() / 1000])
            NSLog("dwim: stage %@ in %d ms (dwim.py %@ ms)", o["kind"] as? String ?? "", Int(Date().timeIntervalSince(t0) * 1000), "\(o["ms"] ?? "?")")
        })
    }

    func run(_ cmd: VoiceCmd) {
        switch cmd {
        case .bye: if core?.run == nil { core?.queue.removeAll { $0.spoken } }; stopAll()  // a turn still waiting on its file doesn't go
        case .undo: if let t = core?.latestUndoableToast { core?.undoToast(t.id) } else { core?.spoken("undo") }  // nothing of ours to undo: Chief's
        case .stop, .cancel: core?.cancelPlans()  // a plan may be pending while Chief has a different turn running
            if voiceStopsPending(cmd, chiefRunning: core?.run != nil, pending: core?.toasts.contains(where: { $0.pending }) == true),
               let pending = core?.toasts.last(where: { $0.pending }) { return core!.undoToast(pending.id) }
            hush(); if core?.run == nil { core?.queue.removeAll { $0.spoken } }; core?.stop()  // the answer, or a turn waiting on its file; never what was said during the answer
            turnsGone()
        case .captions(let b): captions = b
        case .reset: hush(); core?.clear()
        case .back: js("stage.back", [])  // the stage's card history, in the page (#208)
        case .forward: js("stage.forward", [])
        }
    }

    // Core's turn, from start to finish

    func began(_ r: Run) {
        said = 0; chiefDrew = false; shown = false; instantUp = false; idleStage = false; boardUp = false; muted = false; ending = false; endStream(); stageOptions = []
        waitWord = waitWords.randomElement()!
        Voice.turnSeq += 1; turnNo = Voice.turnSeq; turnAt = Date(); turnDraws = 0  // per process: each session's Voice shares the trail's `run`
        sweepCalls()
        guard on else { return }
        startStatus(r)
        put("stage.hold", [byline(r, now: Date(), lead: true)], by: "app")  // dissolve into the thinking field (or skeleton with motion off)
        statusUp = true
        pushVoiceFX(force: true, thinking: true)
        if r.spoken { instant(r.question) }
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in
            guard let self, self.core?.run === r, self.said == 0, self.speaking == 0 else { return }
            self.say(self.waitWord, filler: true)
        }
    }

    /// What the turn is doing (its newest step, its plan), on the strip under the held card, the skeleton or the instant card,
    /// until Chief draws or speaks, or a quiet-time line takes the strip over. Only for a turn began() saw. Not a draw for the trail.
    func status(_ s: String) {
        guard on, turnAt != nil, !chiefDrew, said == 0, speaking == 0, lines.isEmpty, statusShown.isEmpty, core?.run != nil else { return }
        statusSeq += 1; quietSince = Date()  // a quiet-time line on its way doesn't land over this newer one, nor is one re-asked: it's fresh
        statusUp = true; js("stage.status", [s])
    }

    /// The status line's clock for a turn: from its start, or from voice mode starting partway through it. One clock at a time.
    func startStatus(_ r: Run) {
        clearStatus(); statusShown = []; tickGen += 1
        statusTick(r, tickGen)
    }

    /// Every 2 s of a turn: after `statusQuiet` seconds with nothing said, a fresh line on the stage's strip. Never spoken.
    func statusTick(_ r: Run, _ g: Int) {
        guard on, g == tickGen else { return }
        guard core?.run === r, !r.stopping else { if core?.run == nil || r.stopping { clearStatus() }; return }  // cleared, switched away or stopped: no stale line
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.statusTick(r, g) }
        if screenStreaming(r) { return clearStatus() }  // its [screen] detail is streaming: the reply
        // still saying something; the wait word alone doesn't count, so the first line isn't pushed back by it
        if lines.contains(where: { $0 != waitWord }) || (lines.isEmpty && speaking > 0) { quietSince = Date(); return }
        guard !statusAsking, Date().timeIntervalSince(quietSince) >= statusQuiet else { return }
        askStatus(r)
    }

    /// A line from Chief's activity (the newest step's title on failure or a repeat), in place on the strip.
    func askStatus(_ r: Run) {
        statusAsking = true
        let shown = statusShown, seq = statusSeq, activity = statusActivity(r)
        let done = { [weak self] (raw: String?) in
            guard let self else { return }
            self.statusAsking = false
            guard self.on, seq == self.statusSeq, self.core?.run === r, !r.stopping, !screenStreaming(r) else { return }  // it spoke, or the turn ended or stopped, meanwhile
            self.quietSince = Date()  // the next after another quiet stretch, a line or not
            guard let line = raw.flatMap({ statusLine($0, shown: shown) }) ?? statusFallback(r, shown: shown) else { return }
            self.statusShown.append(line); self.statusUp = true
            self.js("stage.status", [line])
        }
        if activity.isEmpty { return done(nil) }
        statusSpec(r.spoken ? String(r.question.prefix(300)) : "", activity, shown: shown, core: core, done: done)  // what was said, never a typed paste
    }

    /// Something was said, or the turn or voice mode ended: the strip goes, and the quiet clock starts again.
    func clearStatus() {
        statusSeq += 1; quietSince = Date()
        guard statusUp else { return }
        statusUp = false; js("stage.status", [""])
    }

    func live(_ r: Run) {
        guard on else { return }
        let st = staged(r.live), p = spokenSoFar(st.text)  // the gist only: a [screen] part is shown as it streams, never said
        if let h = st.stage { stage(h, lead: st.text) } else if let o = st.stageOpen { stageEarly(o, lead: st.text) }
        let (ss, to) = sentences(p, from: said)
        said = to
        if !ss.isEmpty || st.screen != nil { clearStatus() }  // the reply is here, said or (after you cut in) not, or its [screen] detail
        ss.forEach { say(forEar($0)) }  // per sentence, so `said` stays an offset into text that only grows
        guard st.stage == nil, st.stageOpen == nil, !chiefDrew || streamed else { return }
        // the [screen] text as it's written, under the gist; before it (or with none), the gist's whole sentences as the lead.
        // The instant card (or a card you picked) stays until Chief's own detail comes: the gist alone says no more than it.
        let md = st.screen.map(streamable) ?? "", lead = st.screen != nil ? st.text : sentences(shownSoFar(st.text), from: 0).said.joined(separator: " ")
        if !md.isEmpty || (!lead.isEmpty && !instantUp) { stream(lead, md) }
    }

    /// A ```stage block still being written (#208): JSON is drawn as soon as it parses as a chart or a card, plain notes stream
    /// as markdown, and HTML waits for its fence to close (a half page could show anything).
    func stageEarly(_ o: String, lead: String) {
        guard !chiefDrew || streamed, o.range(of: #"^[._:-]?[A-Za-z][A-Za-z0-9_-]*$"#, options: .regularExpression) == nil else { return }  // just its label ("json") so far
        if let j = stageJSON(o) {
            if let d = try? JSONSerialization.jsonObject(with: Data(j.utf8)) as? [String: Any], isStageChart(d) || stageCard(o) != nil { stage(o, lead: lead) }
        } else if stageHTML(o) == nil, !streamable(o).isEmpty { stream(lead, streamable(o)) }
    }

    /// The [screen] text to the stage as it's written (#208), under the gist as its lead. The first part goes at once and takes
    /// the stage (the instant card doesn't land on it); later ones are sent at most every `streamEvery` seconds, the newest only.
    func stream(_ gist: String, _ md: String) {
        streamNext = ["lead": plain(splitOptions(gist).0), "md": md, "live": true]; streamLast = streamNext
        let first = !streamed
        if first { took(); streamed = true }
        guard !streamDue else { return }
        streamDue = true
        let g = streamGen
        DispatchQueue.main.asyncAfter(deadline: .now() + (first ? 0 : streamEvery)) { [weak self] in
            guard let self, g == self.streamGen else { return }  // its stream ended meanwhile
            self.streamDue = false
            guard self.on, self.streamed, let o = self.streamNext else { return }
            self.streamNext = nil
            if first { self.put("stage.text", [o], by: "chief", extra: ["live": true]) } else { self.js("stage.text", [o]) }  // the trail: its first part only
        }
    }

    /// The stream is over (its turn ended, failed or a new one began): a send still on its way doesn't land.
    func endStream() { streamed = false; streamNext = nil; streamLast = nil; streamDue = false; streamGen += 1 }

    /// The text block was replaced by a later one (Codex's progress note): a stream ends where it got to, caret gone, and the
    /// turn's own reply draws the stage again, as if the replaced block had drawn nothing.
    func textReset() {
        if streamed, var o = streamLast { o["live"] = false; js("stage.text", [o]) }
        endStream(); chiefDrew = false  // what the replaced block drew doesn't stop the reply drawing its own
    }

    /// The turn's end: say the rest of the gist (the reply before any [screen] line), and show the detail.
    /// With only detail, a short pointer is said, so voice mode never goes silent.
    func finished(_ st: Staged, _ gist: String, detail: String? = nil) {
        defer { chiefDrew = false; instantUp = false; turnAt = nil }  // watch/checkIn turns skip began(); clear so the next turn can draw
        guard on else { return }
        defer {  // after whichever card this turn ends on: the reply's options as buttons under it (#208)
            stageOptions = st.parts.options
            js("stage.options", [stageOptions])  // [] too: no earlier row can outlive this turn
            pushVoiceFX(force: true, thinking: false)
        }
        clearStatus()
        if let h = st.stage { stage(h, lead: gist) } else if let o = st.stageOpen { stage(o, lead: gist) }  // a block never closed: drawn as it stands
        let spoken = gist.isEmpty && detail != nil ? "It's on your screen." : gist, p = spokenSoFar(spoken) + "\n"  // as live() counted `said`
        sentences(p, from: min(said, p.count)).said.forEach { say(forEar($0)) }
        said = 0
        liveReplyDone()
        if st.end && isLive {  // its goodbye was only just handed over: stop once it has said it (or soon, if it never does)
            ending = true
            DispatchQueue.main.asyncAfter(deadline: .now() + 20) { [weak self] in if let self, self.on, self.ending { self.stopAll() } }
        } else if st.end { ending = true; if speaking == 0 && lines.isEmpty { stopAll() } }
        let wasStreaming = streamed
        endStream()
        guard !chiefDrew || wasStreaming else { return }
        if let detail { took(); put("stage.text", [["lead": plain(gist), "md": detail]], by: "chief") }  // a stream ends on the whole text, its caret gone
        else if instantUp { return }  // the instant card (or one you picked) stays: the gist alone says no more
        else { took(); put("stage.text", [["lead": plain(spoken), "md": ""]], by: "chief") }  // no [screen] part: the gist is the card, no second request
    }

    /// Present Chief's morning brief or end-of-day handoff on the voice stage and speak its spoken summary (when voice is on).
    func presentBrief(title: String, markdown: String, spoken: String) {
        guard on, !holdsFloor, core?.run == nil else { return }
        let md = markdown.trimmingCharacters(in: .whitespacesAndNewlines)
        let sp = spoken.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !md.isEmpty || !sp.isEmpty else { return }
        defer { chiefDrew = false }  // watch/checkIn turns skip began(); clear so the next turn can draw
        endStream()
        took()
        put("stage.text", [["lead": plain(title), "md": md]], by: "chief")
        stageOptions = []
        js("stage.options", [[]])
        pushVoiceFX(force: true, thinking: false)
        // Live backends (GPT-Live / Gemini Live) can only speak inside an active user-initiated readCall, never unsolicited.
        if !isLive, !sp.isEmpty {
            sentences(sp + "\n", from: 0).said.forEach { say(forEar($0), own: true) }
        }
    }

    /// Chief's own drawing (a ```stage block, the [screen] text or the gist) takes the stage: the instant card, even on its way, doesn't land.
    func took() { chiefDrew = true; shown = true; instantUp = false; idleStage = false; boardUp = false; drawSeq += 1; clearStatus() }  // Chief's own drawing (a watch turn's too) is the reply: the strip goes, and the board

    /// The turn was stopped or failed: back to listening, saying why (unless you said stop).
    func failed(_ text: String) {
        chiefDrew = false; endStream()
        defer { turnAt = nil }
        guard on else { return }
        clearStatus()
        said = 0
        wait("Listening", plain(text))
        pushVoiceFX(force: true, thinking: false)
        say(forEar(text))
        liveReplyDone()
    }

    /// Chief's own ```stage block: a chart or a catalog card drawn natively, HTML as is, plain notes as markdown (#208: no second
    /// request), and JSON that doesn't parse as what can be read of it. It outranks the [screen] text and the instant card.
    func stage(_ h: String, lead: String = "") {
        guard !chiefDrew || streamed else { return }  // a block that closes after the [screen] text began still outranks it
        endStream(); took()
        let c = stageCall(h, lead: lead); put(c.f, [c.arg], by: c.by)
    }

    // GPT-Live and Gemini Live turn & call routing

    func openLive() {
        toldLive = []; newCaption = true; quietFor = 0; liveDrop = false; forgetCalls(); lastResume = .distantPast
        let api = live.api
        if api.kind == "live", let known = cachedOpenAIKey() { return finishOpenLive(known) }
        let g = startGen
        wait("Connecting", "Starting a \(api.name) session…")
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let key = api.key()  // may wait on the login shell
            DispatchQueue.main.async {
                guard let self, self.on, self.isLive, self.startGen == g else { return }
                self.finishOpenLive(key)
            }
        }
    }

    private func finishOpenLive(_ key: String?) {
        let api = live.api
        guard let key else { return liveFailed("needs the \(api.keyName) key: Settings → Chat & voice → \(api.keyName) key, or export \(api.env.name) and relaunch") }
        wait("Connecting", "Starting a \(api.name) session…")
        live.configureAudio(format: speechFormat) { [weak self] n, aud, buf in
            self?.liveAudioReady(byteCount: n, isAudible: aud, buf: buf)
        }
        live.open(key) { [weak self] e in self?.onLive(e) }
    }

    func onLive(_ e: LiveEvent) {
        guard on, isLive else { return }
        switch e {
        case .started: if !liveUp { liveUp = true; listening() }  // a resumed connection is the same conversation
        case .heard where micMuted: break  // still transcribing what it got before the mute: not your turn any more
        case .heard(let d):
            if heard.isEmpty && !d.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { core?.prewarmChatMux() }
            heard = heard.isEmpty ? String(d.drop { $0.isWhitespace }) : heard + d; lastIn = Date()
        case .said(let d):
            if let c = awaiting { liveSaid += d; if c.isEmpty || cueHeard(c, liveSaid) { awaiting = nil; flushLive(); moveIfIdle() } }  // its transcript can trail the turn's end
            guard !liveDrop else { return }
            if newCaption { caption = ""; newCaption = false }
            caption = String(liveCaption(caption.isEmpty ? String(d.drop { $0.isWhitespace }) : caption + d).suffix(240))
        case .audio(let d): liveAudio(d)
        case .delegated(let id): handOffSoon(id)
        case .asked(let id, _): asking.insert(id); handOffSoon(id)  // open from now: a move waits for it
        case .cancelled(let id):  // Google closed it: nothing more goes to it, and what you said for it isn't your next turn's
            if asking.remove(id) != nil, asking.isEmpty { heard = "" }  // a twin call for the same words still takes them
            calls.remove(id); reads.removeAll { $0.call == id }
            let hadPending = livePendingReads.contains { $0.call == id }
            livePendingReads.removeAll { $0.call == id }
            if awaitCall == id {
                awaitCall = nil
                if !liveTurnOpen && livePendingReads.isEmpty { liveDrop = false }
                if awaiting != nil { awaiting = nil; flushLive() }  // it won't say the batch it was waiting to begin
            } else if hadPending && !liveTurnOpen && livePendingReads.isEmpty {
                liveDrop = false
            }
            moveIfIdle()
        case .interrupted:
            liveDrop = false; liveTurnOpen = false; livePendingReads = []
            if speaking > 0 { player.stop(); liveAudioSeq += 1; speaking = 0; newCaption = true }  // you cut in: what's queued isn't played
        case .turnDone: liveTurnDone()
        case .goAway:
            liveMoving = true; moveIfIdle()
        case .failed(let code, let m):
            liveLog.error("\(self.live.api.name, privacy: .public): \(code, privacy: .public) \(m, privacy: .public)")
            guard liveUp else { return liveFailed("refused the session: \(m)") }  // e.g. a voice it doesn't have
            if toldLive.insert(code).inserted { core?.msgs.append(Msg(.note, "\(live.api.name): \(m)")) }
        case .closed(let why):
            // Gemini Live: told it would end, or dropped (a network blip, a server restart): the same conversation on a new connection,
            // unless that's what just closed. ponytail: calls die with their connection: what Chief still has to say stays on the stage, unsaid
            if live.resumable && Date().timeIntervalSince(lastResume) > 60 {  // twice in a minute (a new one that never came up too): not a blip, say why
                if !calls.isEmpty { core?.msgs.append(Msg(.note, "\(live.api.name) reconnected. Answers to what you asked before show here but aren't read aloud.")) }
                forgetCalls(); liveTurnDone()  // what it was saying plays out; then you're heard again
                lastResume = Date()
                return live.resume()
            }
            liveFailed(why == "close_requested" ? "closed the session" : why == "expired" ? "ended the session (it ran out of time)" : why)
        case .resumable: if calls.isEmpty && asking.isEmpty && awaiting == nil { handleFresh = true; moveIfIdle() }  // not one that came in behind a reading it hasn't begun
        case .other: break
        }
    }

    /// Its transcript of your turn can trail the hand-off a little (Gemini Live's call can come first: it waits up to 1.2 s for your words).
    /// A call that came with your words already heard (`took`: heardTakes then) whose words another call took is its twin: it closes
    /// (waiting on, it would take the start of your next sentence).
    private func handOffSoon(_ id: String, tries: Int = 1, since: (gen: Int, sw: Int, mutes: Int, muted: Bool, took: Int?)? = nil) {
        // as it was when the call came: a mute or tab switch since then makes it the previous turn's
        let s = since ?? (startGen, tabSwitchGen, mutes, micMuted, heard.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : heardTakes)
        DispatchQueue.main.asyncAfter(deadline: .now() + handOffDelay) { [weak self] in
            guard let self, self.startGen == s.gen else { return }
            if self.tabSwitchGen != s.sw { return self.endCall(id) }
            if let w = s.took, self.heardTakes != w, self.asking.contains(id) { return self.endCall(id) }
            if tries < 3, self.heard.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty, self.asking.contains(id) {
                return self.handOffSoon(id, tries: tries + 1, since: s)
            }
            self.handOff(id, dropped: s.muted || self.mutes != s.mutes)
        }
    }

    /// The voice handed your turn off: Chief gets it (or voice mode does, for a command), and Chief's answer is read under this hand-off.
    /// A hand-off while muted, or one that came while muted or before a mute (`dropped`), is the muted turn's: it changes nothing,
    /// so what you've said since unmuting stays for your next turn's hand-off. Only what you said goes to Chief, never the words
    /// Gemini Live put in its call (they can echo what it read out). A call that won't get Chief's answer is closed with nothing said;
    /// one Google closed (or that went with its connection) meanwhile is left alone.
    func handOff(_ id: String, dropped: Bool = false) {
        guard on, isLive, let c = core else { return }
        let holds = live.api.holdsCalls
        guard !holds || asking.contains(id) else { return }
        guard !micMuted, !dropped else { return endCall(id) }
        let t = heard.trimmingCharacters(in: .whitespacesAndNewlines)
        heard = ""; heardTakes += 1; delegation = id; if !live.api.holdsCalls { lastDelegation = id }; liveDrop = false
        guard !t.isEmpty else { return endCall(id) }
        // Gemini Live: "undo" with nothing of ours to undo is Chief's, read under this call (GPT-Live's run(.undo) asks Chief itself)
        let cmd = voiceCommand(t)
        if let cmd, cmd != .undo || c.latestUndoableToast != nil || !holds { endCall(id); return run(cmd) }
        if c.run != nil, cmd == nil {  // a new request mid-answer: the rest of the old one goes unsaid (spoken() queues the new one), and its call closes ("undo" waits its turn, as GPT-Live's does)
            muted = true
            if holds { dropReads() } else { liveBuf = [] }
            if let old = c.run?.handOff { endCall(old) }
        } else if holds, cmd == nil, !reads.isEmpty { dropReads() }  // a finished answer's lines still waiting go unsaid too (GPT-Live's go under the new hand-off)
        if holds { asking.remove(id); calls.insert(id) }
        lastHeard = t
        c.spoken(t, call: holds ? id : nil)
    }

    /// The hand-off Chief's lines go out under now: GPT-Live's latest; Gemini Live's, the running turn's own call while it's open.
    var readCall: String? {
        guard live.api.holdsCalls else { return delegation }
        return core?.run?.handOff.flatMap { calls.contains($0) ? $0 : nil }
    }

    /// Gemini Live: a line (or a reply's end) to read under `id`, after everything before it.
    func queueRead(_ id: String, _ lines: [String], over: Bool = false) {
        if let r = reads.last, r.call == id, !r.over {
            reads[reads.count - 1].lines += lines
            reads[reads.count - 1].over = over
        } else { reads.append((id, lines, over)) }
    }

    /// Nothing still waiting is read (as GPT-Live drops its lines mid-answer): Gemini Live's replies that are over close their calls;
    /// a running one's closes at its end.
    func dropReads() {
        let done = reads.filter(\.over).map(\.call)
        liveBuf = []; awaiting = nil; livePendingReads = []; reads = []
        done.forEach { endCall($0) }
    }

    /// Gemini Live: closes a call nothing more will answer (it said nothing back). `move`: a connection that's ending may go now.
    func endCall(_ id: String, move: Bool = true) {
        guard let done = live.api.done, calls.remove(id) != nil || asking.remove(id) != nil else { return }
        live.send(done(id))
        if move { moveIfIdle() }
    }

    /// Clear or a project switch: a call still waiting for your words isn't the new conversation's (it closes), nor are the words.
    /// GPT-Live and Gemini Live only: Apple's speech keeps its half-heard turn, as before.
    func dropPending() { guard isLive else { return }; asking.forEach { endCall($0, move: false) }; heard = "" }

    /// Switched to another Chief chat tab while voice mode stays connected: silence any playback from the old tab,
    /// close old-tab hand-offs, notify the voice service so conversations don't mix, and refresh the stage for the new tab.
    func switchTab(to title: String) {
        guard on else { return }
        tabSwitchGen &+= 1
        hush()
        clearStatus()
        endStream()
        stageOptions = []
        js("stage.options", [[String]()])
        if isLive {
            let prevDelegation = delegation ?? lastDelegation
            dropPending()
            calls.forEach { endCall($0, move: false) }
            liveBuf = []; reads = []; awaiting = nil
            liveDrop = true  // suppress any stray speech if the provider responds to the switch notice
            if let note = live.api.switchTab(prevDelegation, title) {
                live.send(note)
            }
            delegation = nil
            moveIfIdle()
        } else {
            endTurn?.cancel()
            heard = ""; words = Transcript()
            if !micMuted { listen() }
        }
        listening()
        if let r = core?.run, !r.watch, !r.checkIn { startStatus(r) }
    }

    /// Turns went without an answer (Clear, a project switch, "stop"): their calls close now, and a move that waited on them can go.
    /// A cleared turn's lines still waiting are its last: they close its call.
    func turnsGone() {
        reads.indices.forEach { reads[$0].over = true }  // they're all the gone turns' ("stop" dropped them already)
        sweepCalls(); moveIfIdle()
    }

    /// Gemini Live: calls whose turn is gone (cleared from the queue, or its run ended without a reply) are closed: nothing will answer them.
    func sweepCalls() {
        guard live.api.holdsCalls, let c = core else { return }
        let alive = Set(c.queue.compactMap(\.call) + reads.map(\.call) + [c.run?.handOff].compactMap { $0 })
        calls.subtracting(alive).forEach { endCall($0, move: false) }
    }

    /// The connection's gone, or voice mode is: its calls go with it, and so does whatever was waiting to be read or handed off.
    func forgetCalls() { calls = []; asking = []; reads = []; liveBuf = []; awaiting = nil; awaitCall = nil; liveTurnOpen = false; livePendingReads = []; liveMoving = false; heard = ""; handleFresh = true }

    /// The reply is over: Gemini Live's last lines close its call (or, with none left, an empty response does). Only a turn that
    /// answers a call: core.run is still the run that's ending.
    func liveReplyDone() {
        guard isLive, live.api.holdsCalls, let id = readCall else { return }
        queueRead(id, [], over: true)
        DispatchQueue.main.async { [weak self] in self?.flushLive() }  // after say()'s own flush of the reply's last lines
    }

    /// Hand over the waiting lines, unless it hasn't begun the last ones (then once it has, or after 8 s). Gemini Live: in order,
    /// each under its own call; a reply that's over closes its call (with its last lines, or with nothing said); lines for a call
    /// that's closed meanwhile go nowhere.
    func flushLive() {
        guard on, isLive, awaiting == nil else { return }
        guard live.api.holdsCalls else {
            guard let d = delegation, !liveBuf.isEmpty else { return }
            defer { liveBuf = [] }
            return send(liveBuf.joined(separator: " "), under: d, last: false)
        }
        while !reads.isEmpty {
            let r = reads.removeFirst()
            guard calls.contains(r.call) else { continue }
            if r.lines.isEmpty { endCall(r.call); continue }  // only a reply's end is queued with no lines
            return send(r.lines.joined(separator: " "), under: r.call, last: r.over)
        }
    }

    private func send(_ text: String, under d: String, last: Bool) {
        awaiting = liveCue(text) ?? (live.api.holdsCalls ? "" : nil); awaitCall = d; liveSaid = ""; liveSeq += 1; handleFresh = false  // Gemini Live: numbers only wait for any of its speech (ponytail: the batch before's trailing transcript counts; GPT-Live's don't wait at all)
        let n = liveSeq
        if live.api.holdsCalls { livePendingReads.append((n, d)) }
        live.send(live.api.read(d, text, last))
        if last { calls.remove(d) }
        DispatchQueue.main.asyncAfter(deadline: .now() + awaitTimeout) { [weak self] in
            if let self, self.liveSeq == n, self.awaiting != nil {
                self.awaiting = nil
                if !self.liveTurnOpen { self.livePendingReads.removeAll { $0.seq <= n } }
                self.flushLive(); self.moveIfIdle()
            }
        }
    }

    /// Gemini Live said its connection ends soon: move to a new one (the same conversation, by its handle) between turns, with no
    /// call open and, once something was read, a handle from after it (a session can't resume while a call is open: it would go back
    /// to before the call), waiting up to handleWait for one; and not while you're talking (up to inPause after your last words).
    func moveIfIdle() {
        guard liveMoving else { return }
        sweepCalls()
        guard calls.isEmpty, asking.isEmpty, speaking == 0, awaiting == nil, live.resumable else { return }  // its last lines read first (their turn's end moves it)
        guard handleFresh else {  // only the handle missing: wait a while for one from after the latest reading, then go with the one it has
            let g = startGen, n = liveSeq
            return DispatchQueue.main.asyncAfter(deadline: .now() + handleWait) { [weak self] in
                guard let self, self.startGen == g, self.liveSeq == n, self.liveMoving, !self.handleFresh, self.calls.isEmpty, self.asking.isEmpty else { return }  // a call since: its close waits anew
                self.handleFresh = true; self.moveIfIdle()
            }
        }
        // you're talking, or its call for what you said hasn't come: not yet (the rest of your turn would go with the old connection).
        // ponytail: only its transcript tells, so the half-second before your first words can still go; words with no call wait inPause
        let talking = lastIn.addingTimeInterval(inPause).timeIntervalSinceNow
        if !heard.isEmpty, talking > 0 {
            let g = startGen
            return DispatchQueue.main.asyncAfter(deadline: .now() + talking) { [weak self] in if let self, self.startGen == g { self.moveIfIdle() } }
        }
        liveMoving = false
        live.resume()
    }

    /// The voice can't go on: say why and end voice mode (no other voice takes over, so two never talk at once).
    func liveFailed(_ why: String) {
        guard on else { return }
        let n = live.api.name
        core?.msgs.append(Msg(.note, "Voice mode stopped: \(n) \(why). Settings → Chat & voice → \(n) voice → ▶ checks it."))
        stopAll()
    }
}
