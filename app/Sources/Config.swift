// Greenlight: dashboard, terminal, chat, and voice app (on this Mac or an ssh host), with live activity and replyable notifications.
// Chat: `chat.py send|compact|new|stop` streams JSON events (see chat.py's Norm).
// Pings: greenlight appends JSON lines to <greenlightHome>/outbox.jsonl (`greenlight.py ping`); we tail it.
// Where greenlight runs: Settings › Hosts (or `defaults write <bundle id> <key> <value>`), read at launch:
//   host       "local" (default) runs greenlight's Python here; anything else is an ssh host (GREENLIGHT_HOST overrides)
//   greenlightHome  greenlight's state dir on that host (default ~/.greenlight)
//   greenlightCode  where greenlight's *.py live there (default ~/.claude/skills/greenlight)
// A dev copy (greenlight-<workspace>, scripts/dev.py) is this app under another name with settings of its own: see devDir.
// No @State/@Observable: those are macros, and the Command Line Tools swiftc has no SwiftUI macro plugin.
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

let localDefault: String = { var b = [CChar](repeating: 0, count: 256); gethostname(&b, 255); return String(cString: b).components(separatedBy: ".")[0] }()  // "Local" in the Basement, until you rename it
let uitest = CommandLine.arguments.contains("--uitest")
/// --sshtest: a --unittest process whose remote commands really run, over real ssh to a loopback sshd (tests/ssh_loopback.py exec).
let sshtest = CommandLine.arguments.contains("--sshtest")
let unittest = CommandLine.arguments.contains("--unittest") || sshtest
/// --uitest: its own defaults, per process; GREENLIGHT_UITEST_SUITE (a dev.greenlight.uitest.* name) keeps them across a relaunch.
let uitestSuiteKept: String? = ProcessInfo.processInfo.environment["GREENLIGHT_UITEST_SUITE"].flatMap {
    uitest && $0.range(of: #"^dev\.greenlight\.uitest\.[\w-]{1,64}$"#, options: .regularExpression) != nil ? $0 : nil
}
let uitestSuiteName: String? = (uitest || unittest) ? uitestSuiteKept ?? "dev.greenlight.\(unittest ? "unittest" : "uitest").\(ProcessInfo.processInfo.processIdentifier)" : nil
/// Test defaults a killed or `exit()`ed run left behind: a dev.greenlight.(uitest|unittest).<pid> whose process is gone, or a
/// uitest.py cached binary's AppKit autosave domain (Greenlight-<key>), or a kept suite (…uitest.s<hex>) a killed session never deleted, untouched for a day.
func staleTestDomains(_ files: [(name: String, modified: Date)], alive: (Int32) -> Bool, now: Date = Date()) -> [String] {
    files.compactMap { f in
        guard f.name.hasSuffix(".plist") else { return nil }
        let d = String(f.name.dropLast(6))
        if d.range(of: #"^dev\.greenlight\.(uitest|unittest)\.\d+$"#, options: .regularExpression) != nil, let pid = Int32(d.split(separator: ".").last ?? "") {
            return alive(pid) ? nil : d
        }
        return d.range(of: #"^(Greenlight-[0-9a-f]{16}|dev\.greenlight\.uitest\.s[0-9a-f]{8})$"#, options: .regularExpression) != nil && now.timeIntervalSince(f.modified) > 86400 ? d : nil
    }
}

/// A test launch clears what earlier test launches leaked (the app's own removal only runs on a clean quit).
func sweepTestDomains() {
    let dir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Preferences")
    let urls = (try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: [.contentModificationDateKey])) ?? []
    let files = urls.map { (name: $0.lastPathComponent, modified: (try? $0.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate ?? Date()) }
    for d in staleTestDomains(files, alive: { kill($0, 0) == 0 || errno == EPERM }) { dropDomain(d) }
}

/// removePersistentDomain empties a domain but leaves its plist on disk (an empty dict, one file per test run): remove both.
func dropDomain(_ d: String) {
    UserDefaults.standard.removePersistentDomain(forName: d)
    try? FileManager.default.removeItem(at: FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Preferences/\(d).plist"))
}
let uitestSocketPath: String? = {
    if let i = CommandLine.arguments.firstIndex(of: "--uitest-socket"), i + 1 < CommandLine.arguments.count {
        return CommandLine.arguments[i + 1]
    }
    return ProcessInfo.processInfo.environment["GREENLIGHT_UITEST_SOCKET"]
}()
let ud: UserDefaults = uitestSuiteName.flatMap { UserDefaults(suiteName: $0) } ?? UserDefaults.standard
let host = ProcessInfo.processInfo.environment["GREENLIGHT_HOST"] ?? ud.string(forKey: "host") ?? "local"
/// "~/x" for a path under this Mac's home, so a host reads it against its own $HOME (shellPath sends "~/" as "$HOME"/).
/// Only for an inherited env var (a LaunchAgent's absolute GREENLIGHT_HOME), a local path; Settings' paths are the host's, as typed.
func homeRelative(_ p: String) -> String { (p as NSString).abbreviatingWithTildeInPath }
let greenlightHome = ProcessInfo.processInfo.environment["GREENLIGHT_HOME"].map(homeRelative) ?? ud.string(forKey: "greenlightHome") ?? "~/.greenlight"
let greenlightCode = ProcessInfo.processInfo.environment["GREENLIGHT_CODE"].map(homeRelative) ?? ud.string(forKey: "greenlightCode") ?? "~/.claude/skills/greenlight"
let tmuxSocketName = ProcessInfo.processInfo.environment["GREENLIGHT_TMUX_SOCKET"] ?? (uitest ? "gl-uitest-\(ProcessInfo.processInfo.processIdentifier)" : "greenlight")
/// Quotes a filesystem path for a POSIX shell while preserving leading `~` expansion on local or remote hosts.
func shellPath(_ p: String) -> String {
    if p == "~" { return "\"$HOME\"" }
    if p.hasPrefix("~/") { return "\"$HOME\"/" + shellQuote(String(p.dropFirst(2))) }
    return shellQuote(p)
}

var py: String { "GREENLIGHT_HOME=\(shellPath(greenlightHome)) GREENLIGHT_TMUX_SOCKET=\(shellQuote(tmuxSocketName)) \(pythonPath(on: host))python3 \(shellPath(greenlightCode))/scripts" }  // + "/greenlight.py ..."; computed: setup can find another python3
let selftest = CommandLine.arguments.contains("--selftest") || CommandLine.arguments.contains("--attachtest") || (unittest && !sshtest)  // scratch chat session + transcript, see selfTest()
/// --uitest as a Mac whose greenlight runs on a server (uitest.py's dual-host `server` session): GREENLIGHT_HOST is the
/// fixture's remote, reached through its offline ssh shim (GREENLIGHT_SSH_BIN), and the Mac's side runs in the fixture's home.
let uitestOnServer = uitest && ProcessInfo.processInfo.environment["GREENLIGHT_UITEST_SERVER"] == "1"
/// The ssh every remote command, pane and tunnel runs: under uitestOnServer the fixture's offline shim, under --sshtest ssh with
/// only the loopback machine in its config (both refuse any other host).
let sshBin = sshBinary(uitestOnServer: uitestOnServer || sshtest, env: ProcessInfo.processInfo.environment)
func sshBinary(uitestOnServer: Bool, env: [String: String]) -> String {
    uitestOnServer ? env["GREENLIGHT_SSH_BIN"] ?? "/usr/bin/false" : "/usr/bin/ssh"
}
/// Greenlight runs on a server and this Mac rides beside it: the Mac's own scan, stream and trees. Never in a test run but
/// uitestOnServer's, whose every command stays in its fixture.
let macSide = macSideOn(host: host, uitest: uitest, selftest: selftest || sshtest, uitestOnServer: uitestOnServer)
func macSideOn(host: String, uitest: Bool, selftest: Bool, uitestOnServer: Bool) -> Bool {
    !isLocalHost(host) && !selftest && (!uitest || uitestOnServer)
}


let appName = Bundle.main.object(forInfoDictionaryKey: "CFBundleName") as? String ?? "Greenlight"  // "greenlight-<workspace>" in a copy
/// A dev copy's folder on this Mac (Info.plist's GreenlightDev, from build.sh), nil in Greenlight itself. A copy loads its pages
/// from there and reloads one when it changes, sends its ssh through dev.py's tunnel, and posts no banners (Greenlight does).
let devDir = Bundle.main.object(forInfoDictionaryKey: "GreenlightDev") as? String
/// A dev copy's workspace ("faster-qa"): on its menubar item and in its window bar, so you can tell the copies and Greenlight apart.
let devName = devDir.map { URL(fileURLWithPath: $0).lastPathComponent }
/// The window bar's "Dev" tag and its gap to the floors, at the largest Text size: the word, the hammer, Label's gap (8, measured),
/// its padding and the HStack's s8. 0 in Greenlight.
let devTagWidth: CGFloat = devName == nil ? 0 : ceil(("Dev" as NSString).size(withAttributes:
    [.font: NSFont.systemFont(ofSize: DS.TypeRole.labelSm.size * textSizes.upperBound / 13, weight: .medium)]).width)
    + iconSize(DS.TypeRole.labelSm.size, scaled: false) + 8 + DS.Space.s4 * 2 + DS.Space.s8
/// A dev copy's extra ssh options to a host dev.py has a tunnel to: the tunnel's socket, so nothing connects in the copy's
/// name and a firewall (Little Snitch) has no new app to ask about, however many copies there are. Empty otherwise.
func devSsh(_ h: String) -> [String] {
    guard let devDir, !h.isEmpty, !h.contains("/"), !h.contains(".."), !h.hasPrefix("-") else { return [] }
    let sock = URL(fileURLWithPath: devDir).deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("ssh/\(h).sock").path
    return FileManager.default.fileExists(atPath: sock) ? ["-o", "ProxyCommand=/usr/bin/nc -U \(shellQuote(sock))"] : []
}
/// A bundled page (dashboard, terminal, stage): in a dev copy or --uitest, the workspace's live one.
func page(_ name: String) -> URL? {
    if let webDir = ProcessInfo.processInfo.environment["GREENLIGHT_WEB_DIR"], FileManager.default.fileExists(atPath: "\(webDir)/\(name).html") {
        return URL(fileURLWithPath: "\(webDir)/\(name).html")
    }
    if let devDir, FileManager.default.fileExists(atPath: "\(devDir)/web/\(name).html") { return URL(fileURLWithPath: "\(devDir)/web/\(name).html") }
    return Bundle.main.url(forResource: name, withExtension: "html")
}

/// A JSON object string already validated and re-serialized by `safeJSON(_:fallback:)`.
struct ValidatedJSON: Sendable {
    fileprivate let raw: String
    var text: String { raw }  // read-only: only this file can mint one
}

/// Validates a backend stdout string as a single JSON object (re-serialized cleanly), or serializes `fallback`.
func safeJSON(_ out: String, fallback: [String: Any] = [:]) -> String {
    if out.hasPrefix("{"), let d = out.data(using: .utf8),
       let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
       JSONSerialization.isValidJSONObject(obj),
       let clean = try? JSONSerialization.data(withJSONObject: obj),
       let s = String(data: clean, encoding: .utf8) { return s }
    if JSONSerialization.isValidJSONObject(fallback),
       let d = try? JSONSerialization.data(withJSONObject: fallback),
       let s = String(data: d, encoding: .utf8) { return s }
    return "{}"
}

/// Validates a backend stdout string as a `ValidatedJSON` payload (avoids redundant main-thread re-parsing in `callJSRawJSON`).
func safeJSONPayload(_ out: String, fallback: [String: Any] = [:]) -> ValidatedJSON {
    ValidatedJSON(raw: safeJSON(out, fallback: fallback))
}

/// Encodes a validated Foundation JSON object/array once, as a `ValidatedJSON` payload for multi-webview broadcasts.
func encodeJSONLiteral(_ obj: Any) -> ValidatedJSON? {
    guard JSONSerialization.isValidJSONObject(obj),
          let data = try? JSONSerialization.data(withJSONObject: obj),
          let json = String(data: data, encoding: .utf8) else { return nil }
    return ValidatedJSON(raw: json)
}

/// Optional test observer for `WKWebView.callJS` / `callJSRawJSON` calls (`(web, fn, json)`).
var callJSObserver: ((WKWebView, String, String) -> Void)?

extension WKWebView {
    /// Forwards a `callAsyncJavaScript` result to an `evaluateJavaScript`-compatible callback, mapping JS `undefined` to `nil`.
    private static func forwardAsyncJSResult(_ result: Result<Any, Error>, to done: ((Any?, Error?) -> Void)?) {
        guard let done else { return }
        switch result {
        case let .success(val):
            if val is Void {
                done(nil, nil)
            } else if case Optional<Any>.none = val {
                done(nil, nil)
            } else {
                done(val, nil)
            }
        case let .failure(err):
            done(nil, err)
        }
    }

    /// Safely invokes a JS function path (e.g. "window.mc && mc.openPage") with JSON-serialized arguments.
    /// Passes JSON payloads via `callAsyncJavaScript` arguments + `JSON.parse` so WebKit caches a tiny constant
    /// function body instead of compiling large JSON literals as JS source code.
    func callJS(_ fn: String, _ args: [Any] = [], done: ((Any?, Error?) -> Void)? = nil) {
        if args.isEmpty {
            callJSObserver?(self, fn, "[]")
            let body = done == nil
                ? "const __gl_fn = (\(fn)); if (typeof __gl_fn === 'function') __gl_fn();"
                : "const __gl_fn = (\(fn)); return typeof __gl_fn === 'function' ? __gl_fn() : undefined;"
            callAsyncJavaScript(body, arguments: [:], in: nil, in: .page) { result in
                Self.forwardAsyncJSResult(result, to: done)
            }
            return
        }
        guard JSONSerialization.isValidJSONObject(args),
              let data = try? JSONSerialization.data(withJSONObject: args),
              let json = String(data: data, encoding: .utf8) else { return }
        callJSObserver?(self, fn, json)
        let body = done == nil
            ? "const __gl_fn = (\(fn)); if (typeof __gl_fn === 'function') __gl_fn(...JSON.parse(__gl_json));"
            : "const __gl_fn = (\(fn)); return typeof __gl_fn === 'function' ? __gl_fn(...JSON.parse(__gl_json)) : undefined;"
        callAsyncJavaScript(body, arguments: ["__gl_json": json], in: nil, in: .page) { result in
            Self.forwardAsyncJSResult(result, to: done)
        }
    }

    /// Safely invokes a JS function path with a pre-validated JSON payload (zero extra parse/serialize round-trips).
    /// Passes the JSON string via `callAsyncJavaScript` arguments + `JSON.parse` so JSC uses its native C++ JSON parser
    /// instead of compiling multi-MB JSON literals as JS source AST/bytecode.
    func callJSRawJSON(_ fn: String, _ payload: ValidatedJSON, done: ((Any?, Error?) -> Void)? = nil) {
        callJSObserver?(self, fn, payload.raw)
        let body = done == nil
            ? "const __gl_fn = (\(fn)); if (typeof __gl_fn === 'function') __gl_fn(JSON.parse(__gl_json));"
            : "const __gl_fn = (\(fn)); return typeof __gl_fn === 'function' ? __gl_fn(JSON.parse(__gl_json)) : undefined;"
        callAsyncJavaScript(body, arguments: ["__gl_json": payload.raw], in: nil, in: .page) { result in
            Self.forwardAsyncJSResult(result, to: done)
        }
    }

    /// Safely invokes a JS function path with a pre-serialized JSON object/array string (validated via JSONSerialization).
    func callJSRawJSON(_ fn: String, _ rawJSON: String, done: ((Any?, Error?) -> Void)? = nil) {
        guard let data = rawJSON.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data),
              JSONSerialization.isValidJSONObject(obj),
              let clean = try? JSONSerialization.data(withJSONObject: obj),
              let json = String(data: clean, encoding: .utf8) else { return }
        callJSRawJSON(fn, ValidatedJSON(raw: json), done: done)
    }

    /// Pauses or resumes page animations, rAF loops, and non-essential timers when hidden, occluded, or screen-off.
    func setPagePaused(_ paused: Bool) {
        callAsyncJavaScript(
            "if (typeof window.glSetPaused === 'function') window.glSetPaused(__gl_paused); else document.body?.classList.toggle('paused', __gl_paused);",
            arguments: ["__gl_paused": paused],
            in: nil,
            in: .page,
            completionHandler: nil
        )
    }

    /// Dispatches one or more validated `(tid, base64)` terminal output chunks in a single IPC call.
    /// Uses `term.feedBatch` when available with transparent fallback to `term.feed`.
    /// `done` runs once the page has taken them (or can't: its process ended). No chunks just asks for that answer.
    func callJSTermFeedBatch(_ chunks: [(Int, String)], done: @escaping () -> Void) {
        let valid = chunks.filter { TermBridgePool.isBase64($0.1) }
        if valid.count <= 1 {
            let js = valid.first.map { "window.term && term.feed(\($0.0),'\($0.1)'); 0" } ?? "0"
            evaluateJavaScript(js) { _, _ in done() }  // safety-ok: Int tid + validated base64 alphabet only
            return
        }
        let body = valid.map { "[\($0.0),'\($0.1)']" }.joined(separator: ",")
        evaluateJavaScript("(() => { if (!window.term) return; const b = [\(body)]; if (term.feedBatch) term.feedBatch(b); else for (const [t, d] of b) term.feed(t, d); })()") { _, _ in done() }  // safety-ok: Int tid + validated base64 alphabet only
    }
}

/// The process that runs a command where greenlight lives: a login shell here (so PATH and the user's exported tokens reach
/// glab/gh/orca and the agents), or ssh (via ControlMaster when `muxSocket` is ready).
/// Under --uitest/--selftest/--attachtest on local host, use plain `/bin/sh -c` so profile path_helper cannot reorder stub or Homebrew binaries on PATH.
let nonPosixShells: [String] = ["fish", "csh", "tcsh", "nu", "xonsh"]

func posixLoginShell() -> String {
    let sh = ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh"
    let base = URL(fileURLWithPath: sh).lastPathComponent.lowercased()
    return nonPosixShells.contains(base) ? "/bin/zsh" : sh
}

/// The app <-> backend command contract this app speaks (docs/UPDATES.md). The backend lists the ones it serves in its PROTOCOLS file.
nonisolated(unsafe) var appProtocol = 1  // the tests change it
/// Exit code of a command the backend there can't serve: it's a different version from this app, or from the state saved there (diag.MISFIT).
let misfit: Int32 = 96

/// What goes before a command that runs the backend's scripts: exit `misfit` unless that backend serves this app's protocol. It
/// travels with the command, so there's no round trip and no answer to go stale when a host is updated under a running app. A
/// backend from before the file serves 1. No scripts there at all is the command's own to report. `diag.py` and `update.py`
/// run whatever the versions are: they say what's wrong and fix it.
func protocolGate(_ remote: String, on h: String, code: String? = nil) -> String {
    let code = shellPath(code ?? hostPaths(for: h).code)
    guard remote.components(separatedBy: "python3 \(code)/scripts/").dropFirst().contains(where: { !$0.hasPrefix("diag.py") && !$0.hasPrefix("update.py") }) else { return "" }
    let says = shellQuote("echo 'greenlight: this app and the Greenlight here are different versions: Help > Set Up Greenlight' >&2; exit 1")
    return "[ ! -f \(code)/\(appProtocol == 1 ? "PROTOCOLS" : "scripts/greenlight.py") ] || grep -qsx \(appProtocol) \(code)/PROTOCOLS || sh -c \(says) || exit \(misfit); "
}

/// What goes before a command that runs python3 on this Mac. A login shell reads .zprofile and not .zshrc, so a PATH set only there
/// leaves Apple's Python 3.9, too old for the scripts, while a newer one sits in a usual folder: that folder goes first then, which
/// brings the gh, tmux and agents beside it too. Nothing is run to find out.
func findPython(_ remote: String, dirs: [String] = SetupFacts.dirs, apple: String = "/usr/bin/python3") -> String {
    guard remote.contains("python3 ") else { return "" }
    return "case \"$(command -v python3)\" in ''|\(apple)) for gl_p in \(dirs.map(shellPath).joined(separator: " ")); do "
        + "if [ -x \"$gl_p/python3\" ]; then PATH=\"$gl_p:$PATH\"; export PATH; break; fi; done;; esac; "
}

private let remoteShBootstrap = #"exec /bin/sh -c '_gl=$(printf %s "$1" | base64 -d 2>/dev/null || printf %s "$1" | base64 -D) && { shift; eval "$_gl"; }' gl '"#

/// Wraps a POSIX sh command for `ssh` so any remote login shell (sh, bash, zsh, fish, csh, tcsh, nu, xonsh) runs it intact:
/// only single-quoted ASCII with no `'`, `\`, `!`, or newlines reaches the login shell, and stdin stays untouched.
func remoteShWrap(_ cmd: String) -> String {
    remoteShBootstrap + Data(cmd.utf8).base64EncodedString() + "'"
}

#if GREENLIGHT_TESTS
/// Decodes a `remoteShWrap` command back to its original POSIX sh text (used by tests).
func remoteShUnwrap(_ wrapped: String) -> String? {
    guard wrapped.hasPrefix(remoteShBootstrap), wrapped.hasSuffix("'") else { return nil }
    let b64 = String(wrapped.dropFirst(remoteShBootstrap.count).dropLast())
    guard let data = Data(base64Encoded: b64) else { return nil }
    return String(data: data, encoding: .utf8)
}
#endif

/// Printed right before a command's own output: whatever a login profile or a host's .bashrc printed comes before it ("Agent pid 123",
/// a welcome), and is no part of the answer.
let replyMark = "greenlight-reply-starts"

func remoteArgv(_ remote: String, on host: String = host, muxSocket: String? = nil) -> (String, [String]) {
    let marked = "echo \(replyMark); " + remote
    if host.isEmpty || host == "local" {
        if uitest || selftest { return ("/bin/sh", ["-c", marked]) }
        if waitsForSetup(remote) { return ("/bin/sh", ["-c", "echo \"greenlight: this Mac isn't set up yet: Help > Set Up Greenlight\" >&2; exit 1"]) }
        return (posixLoginShell(), ["-lc", localBackendPrefix() + findPython(remote) + protocolGate(remote, on: host) + marked])
    }
    let remote = remoteShWrap(protocolGate(remote, on: host) + marked)
    if let muxSocket {
        return (sshBin, SshMux.rpcArgs(host: host, sockPath: muxSocket, devArgs: devSsh(host), remoteCmd: remote))
    }
    // The way out when a shared connection is broken, so never through the user's own ControlMaster either (as SshMux.directArgs)
    return (sshBin, ["-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no",
                     "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30"] + devSsh(host) + ["--", host, remote])
}

private let sshHostsLock = NSLock()
private struct SshHostsCache {
    var path = ""
    var keys: [String: String] = [:]  // the config, what it includes and those files' folders: each one's stat
    var hosts: [String] = []
    var loaded = false
}
nonisolated(unsafe) private var sshHostsCache = SshHostsCache()

func fileStatKey(_ path: String) -> (ino: UInt64, mtimeSec: Int, mtimeNsec: Int, size: Int64)? {
    var st = stat()
    guard stat(path, &st) == 0 else { return nil }
    return (st.st_ino, st.st_mtimespec.tv_sec, st.st_mtimespec.tv_nsec, st.st_size)
}

func invalidateSshHostsCache() {
    sshHostsLock.lock(); sshHostsCache = SshHostsCache(); sshHostsLock.unlock()
}

private func readRegularFile(_ path: String) -> String? {
    let fd = open(path, O_RDONLY | O_NONBLOCK)
    guard fd >= 0 else { return nil }
    defer { Darwin.close(fd) }
    var st = stat()
    guard fstat(fd, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG else { return nil }
    var data = Data()
    var buf = [UInt8](repeating: 0, count: 4096)
    while true {
        let n = Darwin.read(fd, &buf, buf.count)
        if n > 0 { data.append(buf, count: n) } else if n == 0 { break } else if errno != EINTR { return nil }
    }
    return String(data: data, encoding: .utf8)
}

private func isDirectory(_ path: String) -> Bool {
    var st = stat()
    return stat(path, &st) == 0 && (st.st_mode & S_IFMT) == S_IFDIR
}

private func sshConfigTokens(_ line: Substring) -> [String] {
    var out = [String](), cur = "", inToken = false, quote: Character? = nil, escaped = false, sawEq = false
    for ch in line {
        if escaped {
            if !(ch == "'" || ch == "\"" || ch == "\\" || (quote == nil && (ch == " " || ch == "\t"))) { cur.append("\\") }
            cur.append(ch); inToken = true; escaped = false; continue
        }
        if let q = quote {
            if ch == q { quote = nil } else if ch == "\\" { escaped = true } else { cur.append(ch) }
            continue
        }
        if ch == "#" && !inToken { break }
        if ch == "\"" || ch == "'" { quote = ch; inToken = true; continue }
        if ch == "\\" { escaped = true; continue }
        if ch == " " || ch == "\t" {
            if inToken { out.append(cur); cur = ""; inToken = false }
        } else if ch == "=" && !sawEq && (out.isEmpty || (out.count == 1 && !inToken)) {
            if inToken { out.append(cur); cur = ""; inToken = false }
            sawEq = true
        } else {
            cur.append(ch); inToken = true
        }
    }
    if escaped { cur.append("\\"); inToken = true }
    if inToken { out.append(cur) }
    return out
}

private let forgeExactHosts: Set<String> = [
    "ssh.dev.azure.com", "vs-ssh.visualstudio.com", "source.developers.google.com",
]
private let forgeRootDomains = ["github.com", "gitlab.com", "bitbucket.org", "codeberg.org", "sr.ht"]

private func isForgeHost(_ raw: String) -> Bool {
    var h = raw.lowercased()
    while h.hasSuffix(".") { h.removeLast() }
    return forgeExactHosts.contains(h) || forgeRootDomains.contains { h == $0 || h.hasSuffix("." + $0) }
}

/// OpenSSH `match_pattern` semantics: only `*` and `?` are wildcards (`[...]` and `\` match literally).
private func sshWildcardMatch(_ pattern: String, _ text: String) -> Bool {
    let p = Array(pattern), t = Array(text)
    var pi = 0, ti = 0, starIdx = -1, matchIdx = 0
    while ti < t.count {
        if pi < p.count && (p[pi] == "?" || p[pi] == t[ti]) {
            pi += 1; ti += 1
        } else if pi < p.count && p[pi] == "*" {
            starIdx = pi; matchIdx = ti; pi += 1
        } else if starIdx != -1 {
            pi = starIdx + 1; matchIdx += 1; ti = matchIdx
        } else {
            return false
        }
    }
    while pi < p.count && p[pi] == "*" { pi += 1 }
    return pi == p.count
}

/// The terminal sidebar's Hosts: ~/.ssh/config's Host names, minus wildcards, git forge hosts and the -ts (Tailscale) twin of a listed host.
/// Follows `Include`. Cached in memory keyed on each file's `(ino, mtime_ns, size)` to avoid repeated synchronous disk reads on MainActor.
func sshHosts(configPath: String = NSHomeDirectory() + "/.ssh/config") -> [String] {
    func stamp(_ p: String) -> String { fileStatKey(p).map { "\($0)" } ?? "" }
    func globMatches(_ pattern: String) -> [String] {
        var g = glob_t()
        defer { globfree(&g) }
        guard glob(pattern, 0, nil, &g) == 0, let paths = g.gl_pathv else { return [] }
        return (0..<Int(g.gl_pathc)).compactMap { paths[$0].map { String(cString: $0) } }
    }
    sshHostsLock.lock()
    let cached = (sshHostsCache.loaded && sshHostsCache.path == configPath)
        ? (keys: sshHostsCache.keys, hosts: sshHostsCache.hosts) : nil
    sshHostsLock.unlock()
    if let cached, cached.keys.allSatisfy({ stamp($0.key) == $0.value }) {
        return cached.hosts
    }
    var names = [String](), firstHostName = [String: String](), firstUser = [String: String](), keys = [String: String]()
    var visiting = Set<String>(), seenVisits = Set<String>(), fileCache = [String: String?](), visits = 0
    let baseDir = (configPath as NSString).deletingLastPathComponent
    func trackGlobDirs(_ pattern: String) {
        var dir = (pattern as NSString).deletingLastPathComponent, chain = [String]()
        while dir.contains("*") || dir.contains("?") || dir.contains("[") {
            chain.append(dir)
            let up = (dir as NSString).deletingLastPathComponent
            if up == dir { break }
            dir = up
        }
        if keys[dir] == nil { keys[dir] = stamp(dir) }  // stamp ancestor before enumerating children, keeping earliest stamp
        for pat in chain.reversed() {
            for m in globMatches(pat) where keys[m] == nil && isDirectory(m) { keys[m] = stamp(m) }
        }
    }
    func read(_ path: String, depth: Int, inheritedHosts: [String] = [], scope: Set<String>? = nil) {
        guard visits < 256 else { return }
        let scopeKey = scope.map { $0.sorted().joined(separator: "\0") } ?? "*"
        let visitKey = path + "\0" + inheritedHosts.joined(separator: "\0") + "\u{1}" + scopeKey
        guard seenVisits.insert(visitKey).inserted, visiting.insert(path).inserted else { return }
        visits += 1
        defer { visiting.remove(path) }
        if keys[path] == nil { keys[path] = stamp(path) }
        let text: String?
        if let cachedText = fileCache[path] {
            text = cachedText
        } else {
            let loaded = readRegularFile(path)
            fileCache[path] = loaded
            text = loaded
        }
        guard let text else { return }
        var currentHosts = inheritedHosts
        for l in text.split(whereSeparator: \.isNewline) {
            let w = sshConfigTokens(l)
            guard let kw = w.first?.lowercased() else { continue }
            if kw == "include", depth < 16 {  // ssh's own limit; a relative path is from ~/.ssh
                let childScope: Set<String>? = currentHosts.isEmpty ? scope : Set(currentHosts)
                for raw in w.dropFirst() where !raw.isEmpty {
                    let q = (raw as NSString).expandingTildeInPath
                    let p = q.hasPrefix("/") ? q : baseDir + "/" + q
                    trackGlobDirs(p)
                    for f in globMatches(p) where !visiting.contains(f) {
                        read(f, depth: depth + 1, inheritedHosts: currentHosts, scope: childScope)
                    }
                }
                continue
            }
            if kw == "match" {
                currentHosts = []
                continue
            }
            if kw == "host" {
                currentHosts = []
                let patterns = w.dropFirst()
                let negated = patterns.filter { $0.hasPrefix("!") }.map { String($0.dropFirst()) }
                for n in patterns where n.range(of: #"^\w[\w.-]{0,63}$"#, options: .regularExpression) != nil {
                    if let scope, !scope.contains(n) { continue }
                    if negated.contains(where: { sshWildcardMatch($0, n) }) { continue }
                    currentHosts.append(n)
                    if !isForgeHost(n) && !names.contains(n) { names.append(n) }
                }
                continue
            }
            if kw == "hostname", let target = w.dropFirst().first {
                for h in currentHosts where firstHostName[h] == nil { firstHostName[h] = target }
            } else if kw == "user", let user = w.dropFirst().first {
                for h in currentHosts where firstUser[h] == nil { firstUser[h] = user }
            }
        }
    }
    read(configPath, depth: 0)
    let kept = names.filter { !(firstHostName[$0].map(isForgeHost) == true || firstUser[$0] == "git") }
    let result = kept.filter { !($0.hasSuffix("-ts") && kept.contains(String($0.dropLast(3)))) }
    sshHostsLock.lock()
    sshHostsCache = SshHostsCache(path: configPath, keys: keys, hosts: result, loaded: true)
    sshHostsLock.unlock()
    return result
}

/// Refreshes the SSH host cache off the main thread; invokes `onChange` on the background queue if the list changed.
func warmSshHostsAsync(configPath: String = NSHomeDirectory() + "/.ssh/config", onChange: (@Sendable ([String]) -> Void)? = nil) {
    DispatchQueue.global(qos: .utility).async {
        sshHostsLock.lock()
        let prevLoaded = sshHostsCache.loaded && sshHostsCache.path == configPath
        let prev = prevLoaded ? sshHostsCache.hosts : nil
        sshHostsLock.unlock()
        let cur = sshHosts(configPath: configPath)
        if let onChange, prev != cur { onChange(cur) }
    }
}

/// ~/.ssh/config's path, made first (empty, for this user only, as ssh wants it) on a Mac that has none: `open` can't open a missing file.
func ensureSshConfig(home: String = NSHomeDirectory()) -> String {
    let dir = home + "/.ssh", f = dir + "/config", fm = FileManager.default
    if !fm.fileExists(atPath: dir) { try? fm.createDirectory(atPath: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700]) }
    let fd = open(f, O_CREAT | O_EXCL | O_WRONLY, 0o600)
    if fd >= 0 {
        fchmod(fd, 0o600)
        close(fd)
    }
    return f
}

/// Greenlight's page in System Settings › Notifications.
let notificationSettingsURL = URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=\(Bundle.main.bundleIdentifier ?? "")")!

/// Whether a Basement tab's home runs greenlight's scripts (dash.py turn can read its pane there): a workspace or the home on
/// the scripts' host (also as @<host>, a tab saved before GREENLIGHT_HOST moved there), and @local (this Mac). Another @host has none. terminal.html's scriptsOn is the same rule.
func runsScripts(_ ws: String) -> Bool { !ws.hasPrefix("@") || ws == "@local" || ws == "@" + host }
/// A pane's host and folder: "@name" is a host's home (the Hosts rows), anything else a folder on GREENLIGHT_HOST.
func paneWhere(_ ws: String) -> (host: String, cwd: String)? {
    if ws.hasPrefix("@") { return ws.range(of: #"^@\w[\w.-]{0,63}$"#, options: .regularExpression) != nil ? (String(ws.dropFirst()), "") : nil }
    return ws.isEmpty || isValidPosixPath(ws) ? (host, ws) : nil
}

