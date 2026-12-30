import AppKit
import AVFoundation
import Foundation

/// Output format for `mainMixerNode -> outputNode` under voice processing: matches `inputRate` while preserving the output
/// channel count/layout, so AUVoiceProcessor doesn't fail with -10875 on mixed-rate devices (e.g. 48 kHz mic + 44.1 kHz headphones).
func matchedVoiceOutputFormat(inputRate: Double, outputFormat: AVAudioFormat) -> AVAudioFormat? {
    guard inputRate > 0, outputFormat.channelCount > 0 else { return nil }
    if outputFormat.channelCount <= 2 {
        return AVAudioFormat(standardFormatWithSampleRate: inputRate, channels: outputFormat.channelCount)
    }
    if let layout = outputFormat.channelLayout {
        return AVAudioFormat(standardFormatWithSampleRate: inputRate, channelLayout: layout)
    }
    return AVAudioFormat(standardFormatWithSampleRate: inputRate, channels: 2)
}

/// A voice better than AVSpeechSynthesizer: Kokoro on this Mac (app/kokoro.py under uv) or ElevenLabs Flash.
/// pcm() blocks, on q; nil means Apple's voice says that line (not ready yet, no key, a failure).
final class Speech {
    static let shared = Speech()
    static let kinds = [("apple", "Apple"), ("kokoro", "Kokoro (on this Mac)"), ("eleven", "ElevenLabs Flash"), ("live", "OpenAI GPT-Live 1.2"), ("gemini", "Google Gemini 4 Live")]
    init() { Speech.switchToLive(ud) }
    static let kokoroVoices = ["af_heart", "af_bella", "af_nicole", "af_sarah", "af_sky", "am_michael", "am_fenrir", "am_puck", "bf_emma", "bm_george", "bm_fable"]
    let q = DispatchQueue(label: "speech"), fmt = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 24000, channels: 1, interleaved: true)!
    var kind: String { ud.string(forKey: "speech") ?? "apple" }
    var kokoroVoice: String { ud.string(forKey: "kokoroVoice") ?? "af_heart" }
    var elevenVoice: String { ud.string(forKey: "elevenVoice").flatMap { $0.isEmpty ? nil : $0 } ?? "EXAVITQu4vr4xnSDxMaL" }  // "Sarah", a premade voice
    private let procLock = NSLock()
    private var _proc: Process?
    private var _ready = false  // Kokoro has loaded (the first start installs ~1 GB through uv)
    private var _stopGen = 0
    var proc: Process? {
        get { procLock.withLock { _proc } }
        set { procLock.withLock { _proc = newValue } }
    }
    var kin: FileHandle?, kout: FileHandle?
    var ready: Bool {
        get { procLock.withLock { _ready } }
        set { procLock.withLock { _ready = newValue } }
    }
    var stopGen: Int { procLock.withLock { _stopGen } }
    /// Test seams to launch a stub Kokoro process and synchronize restart races.
    var kokoroLaunch: (() -> (executable: String, arguments: [String], stderrPath: String?))?
    var beforeKokoroRestart: (() -> Void)?
    private let statusLock = NSLock()
    private var _status = ""  // why the last line wasn't in the chosen voice, "" when it was
    var status: String {
        get { statusLock.withLock { _status } }
        set { statusLock.withLock { _status = newValue } }
    }
    /// A failure that won't fix itself (no key, the key refused, no such voice, no credits): later lines skip ElevenLabs,
    /// instead of each waiting on the same error, until warm() (voice mode starting, a new key, voice or engine).
    var stuck: String?

    func data(_ text: String) -> Data? {
        switch kind {
        case "kokoro": if ready { return kokoro(text) }; if status.isEmpty { status = "Kokoro is still loading" }; return nil
        case "eleven": return eleven(text)
        case "live", "gemini": status = "\(LiveAPI.of(kind)!.name) starts with voice mode: turn voice mode off and on"; return nil  // picked mid-conversation
        default: return nil
        }
    }
    func buffer(_ d: Data) -> AVAudioPCMBuffer? {
        guard d.count > 1, let b = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(d.count / 2)) else { return nil }
        b.frameLength = b.frameCapacity
        d.withUnsafeBytes { _ = memcpy(b.int16ChannelData![0], $0.baseAddress!, Int(b.frameLength) * 2) }
        return b
    }

    func eleven(_ text: String) -> Data? {
        if let stuck { status = stuck; return nil }
        let fail = { (why: String, hard: Bool) -> Data? in
            NSLog("ElevenLabs: %@", why)
            self.status = why; if hard { self.stuck = why }
            return nil
        }
        guard let key = keychain("elevenlabs"), !key.isEmpty else {
            return fail("No ElevenLabs key, or the Keychain didn't let Greenlight read it: Set key… again", true)
        }
        let id = elevenVoice.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? ""
        guard var u = URLComponents(string: "https://api.elevenlabs.io/v1/text-to-speech/\(id)") else { return fail("ElevenLabs voice ID “\(elevenVoice)” isn't valid", true) }
        u.queryItems = [URLQueryItem(name: "output_format", value: "pcm_24000")]
        var r = URLRequest(url: u.url!, timeoutInterval: 10)
        r.httpMethod = "POST"
        r.setValue(key, forHTTPHeaderField: "xi-api-key")
        r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        r.httpBody = try? JSONSerialization.data(withJSONObject: ["text": text, "model_id": "eleven_flash_v2_5"])
        var got: Data?, code = 0, body: Data?, err: Error?
        let sem = DispatchSemaphore(value: 0)
        URLSession.shared.dataTask(with: r) { d, resp, e in
            code = (resp as? HTTPURLResponse)?.statusCode ?? 0; body = d; err = e
            if code == 200, let d, d.count > 1 { got = d }
            sem.signal()
        }.resume()
        sem.wait()
        if got != nil { status = ""; return got }
        let (why, hard) = Speech.elevenWhy(code, body, err, voice: elevenVoice)
        return fail(why, hard)
    }
    /// ElevenLabs' failure in words, and whether it is hard (retrying the next line would only fail again).
    static func elevenWhy(_ code: Int, _ body: Data?, _ err: Error?, voice: String) -> (String, Bool) {
        if let e = err as? URLError {
            return (e.code == .timedOut ? "ElevenLabs didn't answer in time" : "Can't reach ElevenLabs (\(e.localizedDescription)); a firewall like Little Snitch may be blocking api.elevenlabs.io", false)
        }
        let j = body.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        let detail = j?["detail"] as? [String: Any]
        let said = ((detail?["message"] as? String) ?? (j?["detail"] as? String) ?? body.flatMap { String(data: $0, encoding: .utf8) } ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines).prefix(160)
        let tail = said.isEmpty ? "" : ": \(said)"
        switch code {
        case 401: return ("ElevenLabs refused the key (401\(tail))", true)
        case 402: return ("ElevenLabs needs a paid plan or more credits (402\(tail))", true)
        case 404: return ("ElevenLabs has no voice “\(voice)” (404\(tail))", true)
        case 429: return ("ElevenLabs is busy or over its rate limit (429\(tail))", false)
        case 200: return ("ElevenLabs sent no audio", false)
        case 0: return ("ElevenLabs didn't answer", false)
        default: return ("ElevenLabs failed (\(code)\(tail))", code >= 400 && code < 500)
        }
    }

    /// Runs `go` on q once Kokoro has loaded or failed to, or at `by` if it's still loading (its first start downloads about 1 GB).
    private func whenLoaded(by: Date, _ go: @escaping () -> Void) {
        q.async {
            if self.kind != "kokoro" || self.ready || self.proc == nil || Date() > by { return go() }
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.2) { self.whenLoaded(by: by, go) }
        }
    }

    /// Settings' Test: one line in the chosen voice, played now (voice mode needn't be on). done(nil) when it played, else why.
    var tester: AVAudioPlayer?
    func test(_ line: String, _ done: @escaping (String?) -> Void) {
        if kind == "kokoro" { warm() }  // not running (it failed, or was never started): try again, so what's shown is why it can't
        whenLoaded(by: Date() + 20) {
            self.stuck = nil; if self.kind != "kokoro" || self.ready { self.status = "" }
            let d = self.data(line), errStatus = self.status
            DispatchQueue.main.async {
                guard let d else { return done(errStatus.isEmpty ? "No audio" : errStatus) }
                self.tester = try? AVAudioPlayer(data: wav(d, rate: 24000))
                if AudioPick.output.connected != nil { self.tester?.currentDevice = AudioPick.output.uid }  // Settings' speakers, while connected
                done(self.tester?.play() == true ? nil : "Got audio but couldn't play it")
            }
        }
    }

    private func readExact(_ fh: FileHandle, count: Int) throws -> Data {
        var out = Data()
        out.reserveCapacity(count)
        while out.count < count {
            guard let chunk = try fh.read(upToCount: count - out.count), !chunk.isEmpty else {
                throw CocoaError(.fileReadUnknown)
            }
            out.append(chunk)
        }
        return out
    }

    private func kokoroRead(_ text: String, kin: FileHandle, kout: FileHandle, voice: String) throws -> Data? {
        guard let line = try? JSONSerialization.data(withJSONObject: ["text": text, "voice": voice]) else { return nil }
        try kin.write(contentsOf: line + Data("\n".utf8))
        let n = try readExact(kout, count: 4)
        let len = n.withUnsafeBytes { Int(UInt32(littleEndian: $0.loadUnaligned(as: UInt32.self))) }
        guard len <= 32 << 20 else { throw CocoaError(.fileReadUnknown) }
        return len == 0 ? nil : try readExact(kout, count: len)
    }

    func kokoro(_ text: String) -> Data? {
        guard let kin, let kout else { return nil }
        let (p, g, isReady) = procLock.withLock { (_proc, _stopGen, _ready) }
        guard isReady else { return nil }
        do {
            return try kokoroRead(text, kin: kin, kout: kout, voice: kokoroVoice)
        } catch {  // it died: restart it once it had been working (a failed start stays failed, no respawn loop)
            let owned: (matched: Bool, wasReady: Bool) = procLock.withLock {
                guard _stopGen == g, _proc === p else { return (false, false) }
                let was = _ready
                _ready = false
                _proc = nil
                return (true, was)
            }
            if owned.matched {
                status = owned.wasReady ? "Kokoro stopped, restarting" : "Kokoro didn't start: ~/Library/Logs/Greenlight-kokoro.log says why"
                if let p, p.isRunning { p.terminate() }
                try? self.kin?.close(); try? self.kout?.close()
                self.kin = nil; self.kout = nil
                if owned.wasReady { beforeKokoroRestart?(); warm(expectedGen: g) }
            }
            return nil
        }
    }

    /// Start Kokoro if it's the voice (at launch, on picking it, and as voice mode starts); a warm-up line loads the model before the first real one.
    /// It also clears a stuck ElevenLabs failure: you may have fixed it (a new key, voice ID or plan).
    func warm(expectedGen: Int? = nil) {
        let warmG = expectedGen ?? procLock.withLock { _stopGen }
        q.async {
            guard self.procLock.withLock({ self._stopGen == warmG }) else { return }
            if self.stuck != nil { self.stuck = nil; self.status = "" }
            let k = self.kind
            if let a = LiveAPI.of(k) { _ = a.key(); return }
            if k == "eleven" { _ = keychain("elevenlabs"); return }  // any Keychain prompt at launch, not with the first line
            guard k == "kokoro", self.proc == nil else { return }
            let launch: (executable: String, arguments: [String], stderrPath: String?)
            if let custom = self.kokoroLaunch {
                launch = custom()
            } else {
                guard let uv = toolPath("uv"), let script = Bundle.main.path(forResource: "kokoro", ofType: "py") else {
                    self.status = "Kokoro needs uv (brew install uv)"; return
                }
                launch = (uv, ["run", "-q", script], NSHomeDirectory() + "/Library/Logs/Greenlight-kokoro.log")
            }
            let p = Process(), i = Pipe(), o = Pipe()
            // Keep parent pipe ends out of child processes (e.g. a second warm() launched before a stale one closes wIn).
            for h in [i.fileHandleForWriting, o.fileHandleForReading] {
                let fd = h.fileDescriptor
                if fd >= 0 { _ = fcntl(fd, F_SETFD, fcntl(fd, F_GETFD) | FD_CLOEXEC) }
            }
            p.executableURL = URL(fileURLWithPath: launch.executable)
            p.arguments = launch.arguments
            p.standardInput = i; p.standardOutput = o
            if let log = launch.stderrPath {
                FileManager.default.createFile(atPath: log, contents: nil)
                p.standardError = FileHandle(forWritingAtPath: log)
            } else {
                p.standardError = FileHandle.nullDevice
            }
            self.status = "Kokoro is loading (the first time downloads about 1 GB)"
            do { try p.run() } catch { self.status = "Kokoro: \(error.localizedDescription)"; return }
            let wIn = i.fileHandleForWriting, wOut = o.fileHandleForReading, v = self.kokoroVoice
            // Publish proc under procLock so stop() can terminate p immediately even if q is blocked in kokoroRead.
            // kin/kout stay owned by warm() until kokoroRead finishes so stop() never closes handles while readExact is blocked on them.
            let installed: Bool = self.procLock.withLock {
                guard self._stopGen == warmG else { return false }
                self._proc = p
                return true
            }
            guard installed else {
                if p.isRunning { p.terminate() }
                try? wIn.close(); try? wOut.close()
                return
            }
            DispatchQueue.global().async {
                let ok = (try? self.kokoroRead("Ready.", kin: wIn, kout: wOut, voice: v)) != nil
                self.q.async {
                    let keep: Bool = self.procLock.withLock {
                        guard self._stopGen == warmG, self._proc === p else { return false }
                        if ok {
                            self._ready = true
                        } else {
                            self._ready = false
                            self._proc = nil
                        }
                        return true
                    }
                    guard keep else {
                        if p.isRunning { p.terminate() }
                        try? wIn.close(); try? wOut.close()
                        return
                    }
                    if ok {
                        self.kin = wIn; self.kout = wOut
                        self.status = ""
                    } else {
                        self.status = "Kokoro didn't start: ~/Library/Logs/Greenlight-kokoro.log says why"
                        if p.isRunning { p.terminate() }
                        try? wIn.close(); try? wOut.close()
                        self.kin = nil; self.kout = nil
                    }
                }
            }
        }
    }
    func stop() {
        let (p, stopG): (Process?, Int) = procLock.withLock {
            _stopGen += 1
            _ready = false
            let old = _proc
            _proc = nil
            return (old, _stopGen)
        }
        status = ""
        if let p, p.isRunning { p.terminate() }
        q.async {
            guard self.procLock.withLock({ self._stopGen == stopG && self._proc == nil }) else { return }
            try? self.kin?.close(); try? self.kout?.close()
            self.kin = nil; self.kout = nil
            self.status = ""
        }
    }

    /// Once, ElevenLabs users move to GPT-Live (what they asked for); picking ElevenLabs again afterwards sticks.
    static func switchToLive(_ d: UserDefaults) {
        guard !d.bool(forKey: "liveSwitched") else { return }
        if d.string(forKey: "speech") == "eleven" { d.set("live", forKey: "speech") }
        d.set(true, forKey: "liveSwitched")
    }
}

