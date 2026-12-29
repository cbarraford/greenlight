import AppKit
import Foundation
import Security

/// Reads (or with `set`, stores) a secret in the login Keychain under service "greenlight".
/// Reads are cached for the launch: Settings asks on every redraw, voice mode every sentence, and each Keychain read can ask your password.
/// A missing key and a read you denied stay cached (so a Deny isn't asked again a moment later) until you set the key again;
/// a locked Keychain that couldn't ask, or any other error, is read again next time.
@discardableResult
func keychain(_ account: String, set value: String? = nil) -> String? {
    keyLock.lock(); defer { keyLock.unlock() }
    let sec = keychainOps
    let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: "greenlight", kSecAttrAccount as String: account]
    if let value {
        if value.isEmpty {
            let st = sec.delete(q as CFDictionary)
            guard st == errSecSuccess || st == errSecItemNotFound else {
                NSLog("keychain delete %@: %d", account, st)
                return nil
            }
            keys[account] = .some(nil)
            return value
        }
        let data = Data(value.utf8)
        var st = sec.update(q as CFDictionary, [kSecValueData as String: data] as CFDictionary)
        if st == errSecItemNotFound {
            st = sec.add(q.merging([kSecValueData as String: data]) { $1 } as CFDictionary, nil)
            if st == errSecDuplicateItem { st = sec.update(q as CFDictionary, [kSecValueData as String: data] as CFDictionary) }
        }
        guard st == errSecSuccess else {
            NSLog("keychain save %@: %d", account, st)
            return nil
        }
        keys[account] = .some(value)
        return value
    }
    if let k = keys[account] { return k }
    var out: CFTypeRef?
    let st = sec.copy(q.merging([kSecReturnData as String: true]) { $1 } as CFDictionary, &out)
    if st == errSecSuccess, let data = out as? Data {
        let value = String(decoding: data, as: UTF8.self)
        keys[account] = .some(value)
        return value
    }
    if st != errSecItemNotFound { NSLog("keychain read %@: %d", account, st) }
    if st == errSecItemNotFound || st == errSecUserCanceled || st == errSecAuthFailed { keys[account] = .some(nil) }
    return nil
}
/// The OpenAI key Greenlight uses: the one set in Settings (Keychain) first, else OPENAI_API_KEY from the environment.
/// It may wait on the login shell (see EnvKey); Settings' text doesn't (openAIKeySource).
func openAIKey() -> String? { settingsOpenAIKey() ?? openAIEnv.get() }
/// The key set in Settings, trimmed; nil if there's none (or only whitespace).
func settingsOpenAIKey() -> String? { keychain("openai")?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty }
/// Where openAIKey() finds its key, for Settings. Never waits: before the shell has answered, it says it's looking.
func openAIKeySource() -> String { keySource(settingsOpenAIKey() != nil, openAIEnv) }
/// The Gemini key: Settings' (Keychain) first, else GEMINI_API_KEY from the app's environment or the login shell's (EnvKey).
/// It may wait on the shell: call it off the main thread.
func geminiKey() -> String? { settingsGeminiKey() ?? geminiEnv.get() }
func settingsGeminiKey() -> String? { keychain("gemini")?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty }
/// Where geminiKey() finds its key, for Settings. Never waits on the shell.
func geminiKeySource() -> String { keySource(settingsGeminiKey() != nil, geminiEnv) }
extension LiveAPI {
    var env: EnvKey { kind == "gemini" ? geminiEnv : openAIEnv }  // the variable the key comes from without one in Settings
    func key() -> String? { kind == "gemini" ? geminiKey() : openAIKey() }
    var voice: String { ud.string(forKey: voiceKey).flatMap { voices.contains($0) ? $0 : nil } ?? defaultVoice }
}
/// Settings' line for a key: the Keychain's, else the environment's (once the shell has answered), else how to set one.
func keySource(_ stored: Bool, _ e: EnvKey) -> String {
    if stored { return "Stored in your Keychain." }
    guard let env = e.peek() else { return "Looking for \(e.name) in your shell…" }
    return env == nil ? "No key: set one here, or export \(e.name) in your shell and relaunch Greenlight."
        : "Using \(e.name); a key set here comes first."
}
/// A key from this app's environment, else your login shell's: an app opened from the Finder or the Dock gets launchd's
/// environment, without your shell's exports. Read once a launch on `queue`, so a caller that needs the key waits for the one
/// read and Settings (peek) never does. A shell that didn't answer (a slow login right after boot) isn't an answer: the next caller
/// reads again (`unanswered`), so one timeout doesn't leave the app keyless until it's relaunched. The selftest sets the state.
final class EnvKey: @unchecked Sendable {  // its state only under `lock`
    let name: String, shell: Bool, queue: DispatchQueue, lock = NSLock()
    let onChange: () -> Void
    var read: (done: Bool, key: String?) = (false, nil), unanswered = false
    var started = false  // peek started the read: Settings redraws ask once, not on every render
    init(_ name: String, shell: Bool = true, onChange: @escaping () -> Void = { (NSApp.delegate as? App)?.greenlight.objectWillChange.send() }) {
        self.name = name; self.shell = shell; self.onChange = onChange; queue = DispatchQueue(label: "env-key-\(name)")
    }
    /// The key if already known without blocking on a shell read: .some(key or nil) if resolved, nil if a shell read is needed.
    func cached() -> String?? { lock.lock(); let r = read, u = unanswered; lock.unlock(); return r.done && !u ? .some(r.key) : nil }
    func get(_ env: [String: String] = ProcessInfo.processInfo.environment) -> String? { queue.sync { load(env) } }
    /// On `queue`: the stored answer, else the read.
    private func load(_ env: [String: String]) -> String? {
        lock.lock(); let r = read, retry = unanswered; lock.unlock()
        if r.done && !retry { return r.key }
        var k = env[name]?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty, answered = true
        if k == nil && shell {
            let s = shellVariable(name, shell: env["SHELL"] ?? loginShell())
            answered = s != nil  // ponytail: a shell that always times out costs each caller the timeout; a Keychain key skips this
            k = (s ?? nil)?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty
        }
        lock.lock(); read = (true, k); unanswered = !answered; lock.unlock()
        return k
    }
    /// The read's result without waiting: .some(key or nil) once read; before that nil, and the read starts (Settings redraws when it's in).
    func peek() -> String?? {
        lock.lock()
        let r = read, retry = r.done && unanswered && !started
        let start = (!r.done || retry) && !started
        if start { started = true; if retry { read = (false, nil) } }
        lock.unlock()
        if r.done && !retry { return .some(r.key) }
        guard start else { return nil }
        queue.async { _ = self.load(ProcessInfo.processInfo.environment); DispatchQueue.main.async { self.onChange() } }
        return nil
    }
    /// Read it again on next use: you may have exported one since launch (Set key… does this). Settings redraws to start it.
    /// When `done` is provided, re-reads at once on `queue` and calls `done(hasKey)` on the main queue.
    func forget(_ done: (@Sendable (Bool) -> Void)? = nil) {
        queue.async {
            self.lock.lock(); self.read = (false, nil); self.unanswered = false; self.started = done != nil; self.lock.unlock()
            let found = done != nil ? self.load(ProcessInfo.processInfo.environment) != nil : false
            DispatchQueue.main.async {
                self.onChange()
                done?(found)
            }
        }
    }
}
let openAIEnv = EnvKey("OPENAI_API_KEY"), geminiEnv = EnvKey("GEMINI_API_KEY", shell: !unittest)  // no login-shell lookup under --unittest
// OPENAI_API_KEY's read, as the selftest sets it
var envKeyRead: (done: Bool, key: String?) {
    get { openAIEnv.lock.lock(); defer { openAIEnv.lock.unlock() }; return openAIEnv.read }
    set { openAIEnv.lock.lock(); openAIEnv.read = newValue; openAIEnv.lock.unlock() }
}
var envKeyUnanswered: Bool {
    get { openAIEnv.lock.lock(); defer { openAIEnv.lock.unlock() }; return openAIEnv.unanswered }
    set { openAIEnv.lock.lock(); openAIEnv.unanswered = newValue; openAIEnv.lock.unlock() }
}
var envKeyStarted: Bool {
    get { openAIEnv.lock.lock(); defer { openAIEnv.lock.unlock() }; return openAIEnv.started }
    set { openAIEnv.lock.lock(); openAIEnv.started = newValue; openAIEnv.lock.unlock() }
}
var envKeyQueue: DispatchQueue { openAIEnv.queue }
func cachedOpenAIKey() -> String?? { settingsOpenAIKey().map { .some($0) } ?? openAIEnv.cached() }
func environmentOpenAIKey(_ env: [String: String] = ProcessInfo.processInfo.environment) -> String? { openAIEnv.get(env) }
func peekEnvironmentOpenAIKey() -> String?? { openAIEnv.peek() }
/// Your account's login shell (an app launched by launchd may have no SHELL).
func loginShell() -> String { getpwuid(getuid())?.pointee.pw_shell.map { String(cString: $0) }.flatMap { $0.isEmpty ? nil : $0 } ?? "/bin/zsh" }
extension String { var nilIfEmpty: String? { isEmpty ? nil : self } }
/// A variable as your interactive login shell sets it (~/.zprofile and ~/.zshrc): .some(nil) if the shell answered without it,
/// nil if it never answered (it didn't start, or was killed at `timeout`). Whatever the rc files print is skipped:
/// the value sits between markers made for this read, and reading stops at the end one (a prompt's background helper may hold the
/// pipe open for good). A shell that hasn't answered in `timeout` s is killed (an interactive shell ignores SIGTERM); helpers it
/// started are left, as a closed Terminal tab leaves them (Process can't give the shell a group of its own to kill).
func shellVariable(_ name: String, shell: String, timeout: Double = 5) -> String?? {
    let p = Process(), out = Pipe(), lock = NSLock(), got = DispatchSemaphore(value: 0), tag = UUID().uuidString
    let open = "<<\(tag)>>", close = "<</\(tag)>>"
    p.executableURL = URL(fileURLWithPath: shell)
    p.arguments = ["-ilc", "printf '\\n\(open)%s\(close)' \"$\(name)\""]
    p.standardInput = FileHandle.nullDevice; p.standardOutput = out; p.standardError = FileHandle.nullDevice
    var data = Data(), signaled = false
    let q = DispatchQueue(label: "greenlight.shellvar")
    let reader = PipeReader(out.fileHandleForReading, on: q) { d in
        lock.lock(); defer { lock.unlock() }
        data += d
        let done = data.range(of: Data(close.utf8)) != nil
        if !done && data.count > 1 << 20 { data = data.suffix(64 << 10) }  // a noisy rc: keep the tail (the open marker is in it, or still to come)
        if done && !signaled { signaled = true; got.signal() }
    }
    p.terminationHandler = { _ in
        lock.lock(); defer { lock.unlock() }
        if !signaled { signaled = true; got.signal() }
    }
    do { try p.run() } catch { reader.finish(within: 0); return nil }
    let answered = got.wait(timeout: .now() + timeout) == .success
    if p.isRunning { kill(p.processIdentifier, SIGKILL) }  // done with it either way: the value is read, or it never came
    reader.finish(within: answered ? 0.2 : 0)
    let t = lock.withLock { String(decoding: data, as: UTF8.self) }
    guard answered else { return nil }
    guard let a = t.range(of: open, options: .backwards), let b = t.range(of: close, range: a.upperBound..<t.endIndex) else { return .some(nil) }  // it exited without printing
    return .some(String(t[a.upperBound..<b.lowerBound]).nilIfEmpty)
}
/// The Keychain calls `keychain` makes; the selftest swaps in fakes.
struct KeychainOps {
    var copy: (CFDictionary, UnsafeMutablePointer<CFTypeRef?>?) -> OSStatus = SecItemCopyMatching
    var update: (CFDictionary, CFDictionary) -> OSStatus = SecItemUpdate
    var add: (CFDictionary, UnsafeMutablePointer<CFTypeRef?>?) -> OSStatus = SecItemAdd
    var delete: (CFDictionary) -> OSStatus = SecItemDelete
}
var keychainOps = KeychainOps()
var keys: [String: String?] = [:]
let keyLock = NSLock()

