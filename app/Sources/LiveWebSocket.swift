import AVFoundation
import CryptoKit
import Foundation
import Network
import os

// MARK: GPT-Live: OpenAI's full-duplex voice model holds voice mode's conversation; Chief does the work
//
// gpt-live-1.2 (wss://api.openai.com/v1/live/sessions) isn't a text-to-speech service: it speaks only in a conversation, after it hears
// you. So in this mode it gets the mic (voice-processed, so its own voice is cancelled out), takes the turns, and hands each request
// off (a delegation); Greenlight sends your words to Chief and gives Chief's sentences back under that hand-off to be read exactly.
// Measured 2026-11-20: text with no hand-off is refused ("Missing required parameter: 'delegation_id'"), lines appended while it
// speaks queue in order, and its audio is a continuous 24 kHz stream with silence between turns (no "done speaking" event).

/// What a GPT-Live server event means to voice mode (Gemini Live's: geminiEvents).
enum LiveEvent: Equatable {
    case started, heard(String), said(String), audio(Data), delegated(String), closed(String), failed(String, String), other
    /// Gemini Live's own: a hand-off with what it heard asked, its speech cut off, its turn over, a handle to resume with, a warning that the connection ends soon
    case asked(String, String), interrupted, turnDone, resumable(String), goAway
    case cancelled(String)  // Google closed a hand-off itself
}
func liveEvent(_ d: Data) -> LiveEvent {
    guard let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any], let t = j["type"] as? String else { return .other }
    switch t {
    case "session.started": return .started
    case "session.input_transcript.delta": return .heard(j["delta"] as? String ?? "")
    case "session.output_transcript.delta": return .said(j["delta"] as? String ?? "")
    case "session.output_audio.delta": return (j["delta"] as? String).flatMap { Data(base64Encoded: $0) }.map { .audio($0) } ?? .other
    case "session.delegation.created": return ((j["delegation"] as? [String: Any])?["id"] as? String).map { .delegated($0) } ?? .other
    case "session.closed": return .closed(j["reason"] as? String ?? "")
    case "error": let e = j["error"] as? [String: Any]; return .failed(e?["code"] as? String ?? "", e?["message"] as? String ?? "")
    default: return .other
    }
}
let liveRule = "You are the voice of Chief, an assistant whose answers come from a backend that can see the user's work. "
    + "Delegate every request the user makes to the backend, including small talk, goodbyes, and asking you to stop or to reset: "
    + "never answer from your own knowledge. While you wait, at most a few words of acknowledgement. "
    + "When given text in <say> tags, read it aloud exactly, word for word, with nothing added, then stop. Stop speaking when the user interrupts. "
    + "When told the user switched tabs, treat earlier turns as a separate conversation and stay silent until the user speaks."
func liveStart(voice: String, instructions: String = liveRule) -> [String: Any] {
    ["type": "session.start", "session": ["model": LiveAPI.openAI.model, "instructions": instructions,
                                          "audio": ["format": ["type": "audio/pcm", "rate": 24000], "output": ["voice": voice]]]]
}
/// Chief's lines, to be read exactly under the hand-off they answer (the prompting guide's read-aloud wording, plus: "(exit 2)" was
/// read as "open parenthesis exit two close parenthesis" without the last sentence).
func liveRead(_ delegation: String, _ text: String) -> [String: Any] {
    ["type": "session.instructions.append", "delegation_id": delegation, "content": sayExactly(text)]
}
/// Context note sent to a live voice service when switching chat tabs mid-call so earlier turns don't mix into the new tab.
func tabSwitchNote(_ tabTitle: String) -> String {
    let clean = tabTitle.trimmingCharacters(in: .whitespacesAndNewlines)
    let name = clean.isEmpty ? "another tab" : "“\(clean)”"
    return "The user switched to a different conversation tab (\(name)). Earlier turns belonged to the previous tab; "
        + "treat this as a separate conversation and do not carry over or answer from earlier turns. Stay silent until the user speaks."
}
func liveSwitchTab(_ delegation: String, _ tabTitle: String) -> [String: Any] {
    ["type": "session.instructions.append", "delegation_id": delegation, "content": tabSwitchNote(tabTitle)]
}
private let sayTagRe = try! NSRegularExpression(pattern: #"<\s*/?\s*say\b[^>]*>"#, options: [.caseInsensitive])
private let liveCaptionRe = try! NSRegularExpression(pattern: #"\s*\[[^\]]*\]"#)

/// The read-aloud wording around Chief's lines. No say tag of their own, even one a strip would make (</s</say>ay>), so the block ends only where it should.
func sayExactly(_ text: String) -> String {
    var t = text
    while let m = sayTagRe.firstMatch(in: t, range: NSRange(t.startIndex..., in: t)), let r = Range(m.range, in: t) { t.replaceSubrange(r, with: "") }
    return "Say the following aloud exactly as written, word for word, without an introduction or explanation. "
        + "Punctuation and symbols are for phrasing; never read them out: <say>\(t)</say>"
}
/// Two appends before it starts on either can lose one (measured), so the next waits until it is saying this one:
/// the first two plain words of what was sent (numbers are spoken as words, so they don't count), heard in its transcript.
func liveCue(_ text: String) -> String? {
    let w = text.lowercased().components(separatedBy: CharacterSet.letters.inverted).filter { !$0.isEmpty }
    return w.isEmpty ? nil : w.prefix(2).joined(separator: " ")
}
func cueHeard(_ cue: String, _ said: String) -> Bool {
    said.lowercased().components(separatedBy: CharacterSet.letters.inverted).filter { !$0.isEmpty }.joined(separator: " ").contains(cue)
}
/// Its transcript, as a caption: without the sound notes it adds ("[mouth noise]").
func liveCaption(_ s: String) -> String { liveCaptionRe.stringByReplacingMatches(in: s, range: NSRange(s.startIndex..., in: s), withTemplate: "") }
/// 16-bit PCM loud enough to be speech, not the silence GPT-Live streams between turns.
func audible(_ pcm: Data) -> Bool {
    let n = pcm.count / 2
    guard n > 0 else { return false }
    let sum = pcm.withUnsafeBytes { p in (0..<n).reduce(0.0) { let v = Double(Int16(littleEndian: p.loadUnaligned(fromByteOffset: $1 * 2, as: Int16.self))); return $0 + v * v } }
    return (sum / Double(n)).squareRoot() > 150
}
/// Direct 24 kHz Int16 mono -> Float32 mono conversion (zero AVAudioConverter/resampler latency).
func floatBuf24k(_ d: Data, format: AVAudioFormat) -> AVAudioPCMBuffer? {
    let frames = d.count / 2
    guard frames > 0, let out = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames)),
          let dst = out.floatChannelData?[0] else { return nil }
    out.frameLength = AVAudioFrameCount(frames)
    d.withUnsafeBytes { raw in
        let scale: Float = 1.0 / 32768.0
        for i in 0..<frames {
            let sample = Int16(littleEndian: raw.loadUnaligned(fromByteOffset: i * 2, as: Int16.self))
            dst[i] = Float(sample) * scale
        }
    }
    return out
}

// The socket is our own RFC 6455 client on an NWConnection, not URLSessionWebSocketTask. Measured 2026-11-20: api.openai.com
// upgrades over HTTP/1.1 only. Carried over HTTP/2 as an extended CONNECT (RFC 8441), the same request gets Cloudflare's
// "400 Bad Request" page (its SETTINGS lack ENABLE_CONNECT_PROTOCOL). URLSession picks the protocol itself and hides a refused
// upgrade's body. Here TLS offers only http/1.1, and a refusal's status, message and request id are read off the reply.

let liveALPN = ["http/1.1"]
/// The upgrade request: plain HTTP/1.1, the key in `header` (GPT-Live's: a bearer token).
func wsHandshake(host: String, path: String, key: String, nonce: String, header: String = "Authorization: Bearer ") -> Data {
    let clean = { (s: String) in s.replacingOccurrences(of: #"[\r\n\0]"#, with: "", options: .regularExpression) }
    return Data(("GET \(clean(path)) HTTP/1.1\r\nHost: \(clean(host))\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: \(clean(nonce))\r\n"
        + "Sec-WebSocket-Version: 13\r\n\(clean(header))\(clean(key))\r\nUser-Agent: Greenlight\r\n\r\n").utf8)
}
/// What a server must answer to `nonce` in Sec-WebSocket-Accept.
func wsAccept(_ nonce: String) -> String { Data(Insecure.SHA1.hash(data: Data((nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").utf8))).base64EncodedString() }
/// A reply's head once it has all come in (nil before): status, headers by lowercase name, and the bytes after it.
func wsReply(_ d: Data) -> (status: Int, headers: [String: String], rest: Data)? {
    guard let r = d.range(of: Data("\r\n\r\n".utf8)) else { return nil }
    let head = String(decoding: d[..<r.lowerBound], as: UTF8.self)  // never nil: a stray byte can't hide the status
    var lines = head.components(separatedBy: "\r\n"), h = [String: String]()
    let st = lines.removeFirst().split(separator: " ")
    for l in lines { if let c = l.firstIndex(of: ":") { h[l[..<c].lowercased()] = l[l.index(after: c)...].trimmingCharacters(in: .whitespaces) } }
    return (st.count > 1 ? Int(st[1]) ?? 0 : 0, h, Data(d[r.upperBound...]))
}
/// Whether a refusal's body has all come in: by its length, the last chunk, or (neither) when the server closes.
func wsBodyDone(_ h: [String: String], _ body: Data) -> Bool {
    if let n = h["content-length"].flatMap(Int.init) { return body.count >= n }
    return h["transfer-encoding"]?.lowercased() == "chunked" && unchunk(body).done
}
/// A chunked body's data, and whether its last (zero) chunk has come.
func unchunk(_ body: Data) -> (data: Data, done: Bool) {
    var out = Data(), at = body.startIndex
    while let eol = body[at...].range(of: Data("\r\n".utf8)),
          let n = Int(String(decoding: body[at..<eol.lowerBound], as: UTF8.self).split(separator: ";").first.map { $0.trimmingCharacters(in: .whitespaces) } ?? "", radix: 16) {
        if n == 0 { return (out, true) }
        guard n > 0, n <= 64 << 10, body.distance(from: eol.upperBound, to: body.endIndex) - 2 >= n else { break }
        let end = body.index(eol.upperBound, offsetBy: n)
        out += body[eol.upperBound..<end]
        at = body.index(end, offsetBy: 2)
    }
    return (out, false)
}
/// A reply's body as sent: a chunked one without its chunk sizes (an error's JSON can span chunks).
func httpBody(_ h: [String: String], _ body: Data) -> Data { h["transfer-encoding"]?.lowercased() == "chunked" ? unchunk(body).data : body }
/// A refused upgrade's reason: OpenAI's error message (from the body, else its base64 `x-error-json` header), an HTML page's
/// title ("400 Bad Request" from Cloudflare), or the body's text. Never empty: a reply with none of these is named by its server
/// and type, so whatever answered can still be told apart (OpenAI, Cloudflare, or something in between).
func liveRefusal(_ body: Data, _ h: [String: String] = [:]) -> String {
    func message(_ t: String) -> String? {
        guard let a = t.firstIndex(of: "{"), let b = t.lastIndex(of: "}"), a < b,
              let j = try? JSONSerialization.jsonObject(with: Data(t[a...b].utf8)) as? [String: Any] else { return nil }
        let e = j["error"] as? [String: Any], m = (e?["message"] as? String ?? j["message"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        if let m, !m.isEmpty { return m }
        let code = [e?["code"], e?["type"]].compactMap { ($0 as? String)?.trimmingCharacters(in: .whitespaces).nilIfEmpty }.first
        return code.map { "error \($0)" }  // OpenAI's code when its message is blank
    }
    let t = String(decoding: body, as: UTF8.self)
    if let m = message(t) { return m }
    if let x = h["x-error-json"].flatMap({ Data(base64Encoded: $0) }), let m = message(String(decoding: x, as: UTF8.self)) { return m }
    let title = t.range(of: #"(?i)(?<=<title)(\s[^>]*)?>[^<]*"#, options: .regularExpression).map { t[$0].drop { $0 != ">" }.dropFirst().trimmingCharacters(in: .whitespacesAndNewlines) }
    if let title, !title.isEmpty { return title }
    let plain = title != nil ? "" : t.trimmingCharacters(in: .whitespacesAndNewlines)  // a page with a blank title: no markup
    if !plain.isEmpty { return String(plain.prefix(120)) }
    let from = [h["server"], h["content-type"]].compactMap { $0 }.joined(separator: ", ")
    return "an empty reply" + (from.isEmpty ? "" : " from \(from)")
}
/// What identifies a reply in a support request or a server log: OpenAI's request id, else Cloudflare's ray.
func liveReplyRef(_ h: [String: String]) -> String? {
    if let r = h["x-request-id"], !r.isEmpty { return "request \(r)" }
    if let r = h["cf-ray"], !r.isEmpty, r != "-" { return "cf-ray \(r)" }
    return nil
}
enum WSMessage: Equatable { case text(Data), binary(Data), ping(Data), pong, close(Int, String) }
/// One frame. A client masks its frames (RFC 6455 5.3); pass no mask for a server's.
func wsFrame(_ op: UInt8, _ payload: Data, mask: [UInt8]? = (0..<4).map { _ in UInt8.random(in: 0...255) }, fin: Bool = true) -> Data {
    let n = payload.count, m: UInt8 = mask == nil ? 0 : 0x80
    var f = Data()
    f.reserveCapacity(n + 14)
    f.append((fin ? 0x80 : 0) | op)
    if n < 126 { f.append(m | UInt8(n)) }
    else if n <= 0xFFFF { f.append(m | 126); f.append(contentsOf: [UInt8(n >> 8), UInt8(n & 0xFF)]) }
    else { f.append(m | 127); f.append(contentsOf: (0..<8).reversed().map { UInt8((n >> ($0 * 8)) & 0xFF) }) }
    guard let k = mask else { f.append(payload); return f }
    f.append(contentsOf: k)
    var masked = payload
    let k0 = k[0], k1 = k[1], k2 = k[2], k3 = k[3]
    masked.withUnsafeMutableBytes { raw in
        guard let ptr = raw.baseAddress?.assumingMemoryBound(to: UInt8.self) else { return }
        var i = 0
        let lim = raw.count - (raw.count & 3)
        while i < lim {
            ptr[i] ^= k0; ptr[i + 1] ^= k1; ptr[i + 2] ^= k2; ptr[i + 3] ^= k3
            i += 4
        }
        while i < raw.count { ptr[i] ^= k[i & 3]; i += 1 }
    }
    f.append(masked)
    return f
}
/// Frames, however the bytes arrive: whole messages out (fragments joined), with pings and closes.
/// Uses a cursor offset with amortized compaction instead of O(N) `removeFirst` per frame.
struct WSReader {
    private var buf = [UInt8](), offset = 0, frag = Data(), fragOp: UInt8 = 0
    static let limit = 16 << 20
    var broken = false  // a frame over the limit: the socket is closed
    mutating func feed(_ d: Data) -> [WSMessage] {
        buf.append(contentsOf: d)
        var out = [WSMessage]()
        while !broken, buf.count - offset >= 2 {
            let b0 = buf[offset], b1 = buf[offset + 1]
            let fin = b0 & 0x80 != 0, op = b0 & 0x0F, masked = b1 & 0x80 != 0
            var n = Int(b1 & 0x7F), at = offset + 2
            if n == 126 { guard buf.count - offset >= 4 else { break }; n = Int(buf[offset + 2]) << 8 | Int(buf[offset + 3]); at = offset + 4 }
            else if n == 127 { guard buf.count - offset >= 10 else { break }; n = buf[(offset + 2)..<(offset + 10)].reduce(0) { $0 << 8 | Int($1) }; at = offset + 10 }
            if n > WSReader.limit || n < 0 { broken = true; break }
            let k = masked ? at : -1
            if masked { at += 4 }
            guard buf.count >= at + n else { break }
            var p = Data(buf[at..<(at + n)])
            if k >= 0 {
                let k0 = buf[k], k1 = buf[k + 1], k2 = buf[k + 2], k3 = buf[k + 3]
                p.withUnsafeMutableBytes { raw in
                    guard let ptr = raw.baseAddress?.assumingMemoryBound(to: UInt8.self) else { return }
                    for i in 0..<raw.count {
                        switch i & 3 {
                        case 0: ptr[i] ^= k0
                        case 1: ptr[i] ^= k1
                        case 2: ptr[i] ^= k2
                        default: ptr[i] ^= k3
                        }
                    }
                }
            }
            offset = at + n
            switch op {
            case 0x8: let c = p.count >= 2 ? Int(p[p.startIndex]) << 8 | Int(p[p.startIndex + 1]) : 1005
                out.append(.close(c, String(decoding: p.dropFirst(2), as: UTF8.self)))
            case 0x9: out.append(.ping(p))
            case 0xA: out.append(.pong)
            case 0x0, 0x1, 0x2:
                if op != 0 { frag = Data(); fragOp = op }
                frag += p
                if frag.count > WSReader.limit { broken = true; break }
                if fin { out.append(fragOp == 0x2 ? .binary(frag) : .text(frag)); frag = Data() }
            default: break
            }
        }
        if offset == buf.count {
            buf.removeAll(keepingCapacity: buf.count <= 65536)
            offset = 0
        } else if offset >= 4096 && offset * 2 >= buf.count {
            buf.removeFirst(offset)
            offset = 0
        }
        return out
    }
}

let liveLog = Logger(subsystem: "dev.greenlight.app", category: "live")

/// One GPT-Live or Gemini Live session over a WebSocket. Events come to `on` on the main queue; `send` and `mic` are safe from any thread.
final class LiveVoice {
    /// Which voice it talks to: set before open() (and before the engine's mic tap reads `fmt`).
    var api = LiveAPI.openAI { didSet { fmt = LiveVoice.pcm(api.micRate) } }
    private(set) var fmt = LiveVoice.pcm(24000)  // what the mic goes as; both voices speak 24 kHz (Speech.fmt)
    static func pcm(_ rate: Double) -> AVAudioFormat { AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: rate, channels: 1, interleaved: true)! }
    let q = DispatchQueue(label: "live")
    /// One socket's state, touched only on q. Callbacks from a socket that isn't `sock` any more are ignored.
    private final class Sock {
        let c: NWConnection, nonce: String, key: String, gen: Int, api: LiveAPI
        var waited: NWError?, up = false, started = false, dead = false, head = Data(), reply: (status: Int, headers: [String: String])?, body = Data(), reader = WSReader(), queued = [Data]()
        var open: Bool { up && (started || !api.waitsForStart) }  // past the hello: anything may go
        init(_ c: NWConnection, _ key: String, _ gen: Int, _ api: LiveAPI) { self.c = c; self.key = key; self.gen = gen; self.api = api; nonce = Data((0..<16).map { _ in UInt8.random(in: 0...255) }).base64EncodedString() }
    }
    private let genLock = NSLock()
    private var liveGen = 0
    private func isCurrent(_ g: Int) -> Bool { genLock.lock(); defer { genLock.unlock() }; return liveGen == g }
    private var sock: Sock?
    var pending = Data(), on: ((LiveEvent) -> Void)?
    /// Optional off-main-thread PCM decode target: when set, `audible()` + 24 kHz Float32 conversion run on `live.q` before main dispatch.
    /// Guarded by `genLock` so main-thread configuration and `live.q` reads never race.
    private var _audioFormat: AVAudioFormat?
    private var _onAudio: ((Int, Bool, AVAudioPCMBuffer?) -> Void)?
    func configureAudio(format: AVAudioFormat?, onAudio: ((Int, Bool, AVAudioPCMBuffer?) -> Void)?) {
        genLock.lock()
        _audioFormat = format
        _onAudio = onAudio
        genLock.unlock()
    }
    /// Where the socket goes: the API's host over TLS; the selftest's fake server is plain TCP on this Mac.
    var endpoint: (host: String, port: UInt16, tls: Bool)?
    /// The endpoint is the user's own host, which passes the socket on (the iPhone app's): what goes wrong on the way there isn't the voice's doing.
    var relayed = false
    /// The last open's, to resume it (Gemini Live: Google documents connections of about 10 minutes) with the newest handle.
    private var last: (key: String, voice: String, preview: Bool)?, handle: String?
    private var hasHandle = false
    var resumable: Bool {
        genLock.lock(); let h = hasHandle; genLock.unlock()
        return h && last != nil
    }

    func open(_ key: String, voice: String? = nil, preview: Bool = false, _ on: @escaping (LiveEvent) -> Void) {
        genLock.lock(); liveGen += 1; hasHandle = false; genLock.unlock()
        q.async { self.handle = nil }
        start(key, voice ?? api.voice, preview, nil, on)
    }
    /// The same session on a new connection, from where the last handle left it (its .started doesn't restart voice mode).
    func resume() {
        guard let l = last, let on, let h = q.sync(execute: { handle }) else { return }
        start(l.key, l.voice, l.preview, h, on)
    }
    private func start(_ key: String, _ voice: String, _ preview: Bool, _ h: String?, _ on: @escaping (LiveEvent) -> Void) {
        close()
        last = (key, voice, preview)
        let tls = NWProtocolTLS.Options()
        for p in liveALPN { sec_protocol_options_add_tls_application_protocol(tls.securityProtocolOptions, p) }
        let e = endpoint ?? (api.host, 443, true)
        let tcp = NWProtocolTCP.Options()  // a connection whose network went away says nothing by itself: ask, and it ends within about 25 s
        (tcp.enableKeepalive, tcp.keepaliveIdle, tcp.keepaliveInterval, tcp.keepaliveCount) = (true, 10, 5, 3)
        genLock.lock(); liveGen += 1; let g = liveGen; genLock.unlock()
        let s = Sock(NWConnection(host: .init(e.host), port: .init(rawValue: e.port)!, using: NWParameters(tls: e.tls ? tls : nil, tcp: tcp)), key, g, api)
        // Queue the hello frame before starting the connection so a fast loopback 101 upgrade
        // can never run flush(s) before hello is enqueued (which would leave Gemini setup stuck).
        if let d = try? JSONSerialization.data(withJSONObject: api.hello(voice, preview, h)),
           let text = String(data: d, encoding: .utf8) {
            s.queued.append(wsFrame(0x1, Data(text.utf8)))
        }
        self.on = on
        s.c.stateUpdateHandler = { [weak self, weak s] st in if let s { self?.state(s, st) } }  // weak: the connection keeps its handler
        q.async {
            self.sock = s
            self.pending = Data()
            s.c.start(queue: self.q)
        }
        q.asyncAfter(deadline: .now() + 10) { [weak self] in if let self, !s.open { self.end(s, s.waited.map { self.lost(s, $0) } ?? "didn't answer in time") } }
    }
    private func state(_ s: Sock, _ st: NWConnection.State) {
        switch st {
        case .ready:
            s.waited = nil  // it got through: a later timeout is the server's
            s.c.send(content: wsHandshake(host: s.api.host, path: s.api.path, key: s.key, nonce: s.nonce, header: s.api.keyHeader), completion: .contentProcessed { _ in })
            read(s)
        case .waiting(let e): s.waited = e  // Network retries from here (a path that's down, a refused connection); the deadline says why
        case .failed(let e): end(s, lost(s, e))
        default: break
        }
    }
    private func read(_ s: Sock) {
        s.c.receive(minimumIncompleteLength: 1, maximumLength: 1 << 16) { [weak self] d, _, done, err in
            guard let self, !s.dead else { return }
            if let d, !d.isEmpty { s.up ? self.frames(s, d) : self.upgrade(s, d) }
            if s.dead { return }
            if done || err != nil {
                if !s.up, let r = s.reply { return self.refused(s, r.status, r.headers) }
                return self.end(s, err.map { self.lost(s, $0) } ?? (s.up ? "lost the connection" : "closed the connection before answering"))
            }
            self.read(s)
        }
    }
    /// The reply to the upgrade: 101 and the right accept opens the socket; anything else is a refusal, read to its end.
    private func upgrade(_ s: Sock, _ d: Data) {
        if s.reply != nil {
            if s.body.count < 64 << 10 { s.body += d.prefix((64 << 10) - s.body.count) }
            if s.body.count >= 64 << 10 || wsBodyDone(s.reply!.headers, s.body) { refused(s, s.reply!.status, s.reply!.headers) }
            return
        }
        s.head += d
        guard let r = wsReply(s.head) else { if s.head.count > 64 << 10 { end(s, "sent a reply Greenlight can't read") }; return }
        s.head = Data()
        guard r.status == 101 else {
            s.reply = (r.status, r.headers); s.body = r.rest
            if wsBodyDone(r.headers, s.body) { refused(s, r.status, r.headers) }
            else { q.asyncAfter(deadline: .now() + 2) { [weak self] in self?.refused(s, r.status, r.headers) } }
            return
        }
        guard r.headers["sec-websocket-accept"] == wsAccept(s.nonce) else { return end(s, "answered the upgrade wrongly (a proxy in the way?)") }
        s.up = true
        flush(s)
        if !r.rest.isEmpty { frames(s, r.rest) }
    }
    private func refused(_ s: Sock, _ status: Int, _ h: [String: String]) {
        guard !s.dead else { return }
        let m = liveRefusal(httpBody(h, s.body), h), ref = liveReplyRef(h)
        // the headers that tell one server from another, for Console (not x-error-json or cookies: they can carry account details)
        let shown = ["server", "content-type", "content-length", "transfer-encoding", "connection", "via", "cf-ray", "x-request-id"]
        let hdrs = shown.compactMap { k in h[k].map { "\(k): \($0)" } }.joined(separator: "; ")
        let refText = ref ?? "no request id"
        liveLog.error("\(s.api.name, privacy: .public): upgrade refused, HTTP \(status, privacy: .public), \(refText, privacy: .public): \(m, privacy: .public) [\(hdrs, privacy: .public)]")
        end(s, relayed && h["server"]?.hasPrefix("greenlight-phone") == true ? "couldn't be reached. \(m)" : LiveVoice.why(status, m, ref: ref, api: s.api))
    }
    private func lost(_ s: Sock, _ e: NWError) -> String {
        if !relayed { return LiveVoice.why(0, "", e, api: s.api) }
        return s.up ? "lost the connection" : "couldn't be reached. Check that Tailscale is on here and on the host."
    }
    private func frames(_ s: Sock, _ d: Data) {
        for m in s.reader.feed(d) {
            switch m {
            case .text(let p), .binary(let p):
                guard isCurrent(s.gen) else { return }
                let es = s.api.events(p)
                for e in es {
                    if case .resumable(let h) = e {
                        handle = h
                        genLock.lock()
                        if liveGen == s.gen { hasHandle = true }
                        genLock.unlock()
                    }
                    if e == .started, !s.started { s.started = true; flush(s) }
                }
                if !es.isEmpty {
                    genLock.lock()
                    let fmt = self._audioFormat, audioCb = self._onAudio
                    genLock.unlock()
                    if let fmt, let audioCb, es.contains(where: { if case .audio = $0 { return true }; return false }) {
                        // Decode PCM (audible RMS + Int16->Float32) off the main thread on `live.q`.
                        enum Dispatched { case event(LiveEvent), audio(Int, Bool, AVAudioPCMBuffer?) }
                        let batch: [Dispatched] = es.map { e in
                            if case .audio(let pcm) = e {
                                return .audio(pcm.count, audible(pcm), floatBuf24k(pcm, format: fmt))
                            }
                            return .event(e)
                        }
                        DispatchQueue.main.async {
                            guard self.isCurrent(s.gen) else { return }
                            for item in batch {
                                switch item {
                                case .event(let e): self.on?(e)
                                case .audio(let n, let aud, let buf): audioCb(n, aud, buf)
                                }
                            }
                        }
                    } else {
                        DispatchQueue.main.async { if self.isCurrent(s.gen) { es.forEach { self.on?($0) } } }
                    }
                }
            case .ping(let p): s.c.send(content: wsFrame(0xA, p), completion: .contentProcessed { _ in })
            case .pong: break
            case .close(let c, let why):
                if c != 1000 { liveLog.notice("\(s.api.name, privacy: .public) closed: \(c, privacy: .public) \(why, privacy: .public)") }
                return end(s, s.api.closed(c, why) ?? (c == 1000 || c == 1005 ? "closed the connection" : "closed the connection (\(c)\(why.isEmpty ? "" : ": \(why)"))"),
                           last: wsFrame(0x8, Data([0x03, 0xE8])))  // the close's answer, sent before the socket goes
            }
        }
        if s.reader.broken { end(s, "sent a message over 16 MB") }
    }
    /// On q: the socket is done; voice mode hears why, unless it has moved on to another.
    private func end(_ s: Sock, _ why: String, last: Data? = nil) {
        guard !s.dead else { return }
        s.dead = true
        if sock === s { sock = nil }
        if let last { s.c.send(content: last, completion: .contentProcessed { _ in s.c.cancel() }) } else { s.c.cancel() }
        DispatchQueue.main.async { if self.isCurrent(s.gen) { self.on?(.closed(why)) } }
    }
    /// On q: a text frame, now or once the upgrade (and, for Gemini Live, its setupComplete) is through.
    private func write(_ s: Sock, _ text: String) {
        let f = wsFrame(0x1, Data(text.utf8))
        if s.open { s.c.send(content: f, completion: .contentProcessed { _ in }) } else { s.queued.append(f) }
    }
    /// On q: what waited goes, the hello first; Gemini Live gets the rest once it has answered the hello.
    private func flush(_ s: Sock) {
        let n = s.open ? s.queued.count : min(1, s.queued.count)
        s.queued.prefix(n).forEach { s.c.send(content: $0, completion: .contentProcessed { _ in }) }
        s.queued.removeFirst(n)
    }
    func send(_ o: [String: Any]) {
        guard let d = try? JSONSerialization.data(withJSONObject: o), let s = String(data: d, encoding: .utf8) else { return }
        q.async { if let k = self.sock, !k.dead { self.write(k, s) } }
    }
    /// Mic audio, already in `fmt` (16-bit mono), sent in 100 ms pieces once the WebSocket upgrade (and Gemini Live's setup) is through.
    /// Dropped before upgrade so a slow TCP/TLS connect never flushes a >5 s burst that trips input_audio_rate_limit_exceeded.
    /// `silent`: voice mode is muted, so zeros of the same length go instead (as they do for any buffer reaching `q` after the mute).
    func mic(_ b: AVAudioPCMBuffer, silent: Bool = false) {
        guard let p = b.int16ChannelData, b.frameLength > 0 else { return }
        let n = Int(b.frameLength) * 2, d = silent ? Data(count: n) : Data(bytes: p[0], count: n)
        q.async {
            guard let k = self.sock, !k.dead, k.open else { self.pending = Data(); return }
            self.pending += self.muted ? Data(count: n) : d
            guard self.pending.count >= Int(k.api.micRate) / 25 else { return }  // 20 ms of 16-bit samples
            let o = k.api.audio(self.pending.base64EncodedString())
            self.pending = Data()
            if let j = try? JSONSerialization.data(withJSONObject: o), let s = String(data: j, encoding: .utf8) { self.write(k, s) }
        }
    }
    /// Voice mode's mute, on `q` like the audio itself: a buffer the tap let through just before the mute, queued after this, goes as
    /// silence, and whatever wasn't sent yet is dropped.
    private var muted = false
    func mute(_ m: Bool) { q.async { self.muted = m; if m { self.pending = Data() } } }
    func close() {
        genLock.lock(); liveGen += 1; genLock.unlock()
        on = nil
        q.async {
            guard let s = self.sock else { return }
            self.sock = nil
            guard !s.dead else { return }
            s.dead = true
            guard s.up else { return s.c.cancel() }
            if let b = s.api.bye { s.c.send(content: wsFrame(0x1, Data(b.utf8)), completion: .contentProcessed { _ in }) }
            s.c.send(content: wsFrame(0x8, Data([0x03, 0xE8])), completion: .contentProcessed { _ in s.c.cancel() })
            self.q.asyncAfter(deadline: .now() + 2) { s.c.cancel() }
        }
    }
    /// Why the socket failed, in words: an HTTP status with the server's reason, or a network error.
    /// `ref` (a request id) goes on every refusal, so a screenshot of one is enough to look it up.
    static func why(_ code: Int, _ detail: String = "", _ err: Error? = nil, ref: String? = nil, api: LiveAPI = .openAI) -> String {
        let d = detail.hasPrefix("\(code) ") ? String(detail.dropFirst("\(code) ".count)) : detail  // Cloudflare's title has the code
        let r = d.hasSuffix(".") ? String(d.dropLast()) : d
        let more = (r.isEmpty ? "" : ": \(r)") + (ref.map { "; \($0)" } ?? "")
        switch code {
        case 401: return "refused the \(api.keyName) key (401\(ref.map { "; \($0)" } ?? ""))"
        case 403, 404: return "isn't available to this \(api.keyName) key's project (\(code)\(more)): it needs access to \(api.model)"
        case 429: return "is over its rate or concurrent-session limit (429\(more))"
        case 0: break
        default: return "refused the connection (\(code)\(more))"
        }
        if let e = err as? NWError {
            if case .posix(let c) = e, c == .ETIMEDOUT { return "didn't answer in time" }
            if case .dns = e { return "couldn't look up \(api.host) (\(e.localizedDescription)); is this Mac online?" }
            if case .tls = e { return "couldn't make a secure connection to \(api.host) (\(e.localizedDescription)); a proxy or security tool may be intercepting it" }
            return "couldn't reach \(api.host) (\(e.localizedDescription)); a firewall like Little Snitch may be blocking it"
        }
        return err.map { "lost the connection (\($0.localizedDescription))" } ?? "lost the connection"
    }
}

// MARK: Settings' GPT-Live and Gemini Live voice preview
//
// GPT-Live has no text-to-speech endpoint, and OpenAI's TTS has only two of its voices (marin, cedar), so a preview is a short session
// of its own. Told to speak first, it says one line with no hand-off. It speaks only while it hears something, so it hears silence.
// Measured 2026-11-20: 3 of 3 sessions said the line exactly, with the first audio ~1.9 s after opening.

let livePreviewLine = "Hello. This is how I sound."
let livePreviewRule = "You are a voice preview. As soon as the session starts, before the user says anything, say exactly: \(livePreviewLine) Then stay silent."

/// Which of a preview's audio to play, and when it's over: nothing before the first speech (GPT-Live streams silence), then all of it
/// until 0.8 s of quiet, or 8 s of it in all (it shouldn't ramble, but a preview stays short).
struct PreviewTrack {
    var spoke = false, quiet = 0.0, length = 0.0
    mutating func take(_ pcm: Data) -> (play: Bool, done: Bool) {
        let loud = audible(pcm), secs = Double(pcm.count) / 48000
        if !spoke { guard loud else { return (false, false) }; spoke = true }
        quiet = loud ? 0 : quiet + secs
        length += secs
        return (true, quiet > 0.8 || length >= 8)
    }
}

