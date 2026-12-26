import Foundation
import os

/// Resolves the local `tmux` binary once off the main thread and configures server-global options/hooks once
/// per live tmux server PID so localhost panes can exec `tmux` directly via `Pty.start` without spawning
/// `/bin/sh`, re-running `tmux_server.py ensure`, or re-sending all `App.tmuxOpts` on every pane.
final class LocalTmux: Sendable {
    static let tmuxMarkData = Data("\u{1b}]6973;greenlight-tmux\u{07}".utf8)
    static let tmuxMarkBase64 = tmuxMarkData.base64EncodedString()

    private struct State: Sendable {
        var binResolved = false
        var resolvedBin: String?
        var configuredSocket = ""
        var configuredOptsSig = ""
        var serverPid: pid_t = 0
        var socketPath = ""
        var socketIno: UInt64?
        var serverDeaf = false
        var warming = false
    }

    private let state = OSAllocatedUnfairLock(initialState: State())
    private let q = DispatchQueue(label: "greenlight.localtmux", qos: .userInitiated)

    /// Resolves `tmux` from `env["PATH"]` (defaulting to `Pty.ptyEnv()`). Pure and thread-safe.
    static func findBinary(env: [String: String] = Pty.ptyEnv()) -> String? {
        let pathStr = env["PATH"] ?? ""
        let fm = FileManager.default
        for rawDir in pathStr.split(separator: ":") {
            let dir = String(rawDir)
            guard !dir.isEmpty else { continue }
            let cand = dir.hasSuffix("/") ? "\(dir)tmux" : "\(dir)/tmux"
            var isDir: ObjCBool = false
            if fm.fileExists(atPath: cand, isDirectory: &isDir), !isDir.boolValue, fm.isExecutableFile(atPath: cand) {
                return cand
            }
        }
        return nil
    }

    /// POSIX shell tokenization matching Python `shlex.split` for `App.tmuxOpts` and `App.paneRecorderHooks`.
    static func shlexSplit(_ input: String) -> [String]? {
        var tokens = [String]()
        var cur = ""
        var inToken = false
        var inSingle = false
        var inDouble = false
        var escaped = false
        for ch in input {
            if escaped {
                if inDouble && ch != "\"" && ch != "\\" && ch != "$" && ch != "`" {
                    cur.append("\\")
                }
                cur.append(ch)
                escaped = false
                inToken = true
                continue
            }
            if inSingle {
                if ch == "'" { inSingle = false } else { cur.append(ch) }
                continue
            }
            if inDouble {
                if ch == "\\" { escaped = true }
                else if ch == "\"" { inDouble = false }
                else { cur.append(ch) }
                continue
            }
            if ch == "\\" { escaped = true; inToken = true }
            else if ch == "'" { inSingle = true; inToken = true }
            else if ch == "\"" { inDouble = true; inToken = true }
            else if ch == " " || ch == "\t" || ch == "\n" || ch == "\r" {
                if inToken { tokens.append(cur); cur = ""; inToken = false }
            } else {
                cur.append(ch); inToken = true
            }
        }
        if escaped || inSingle || inDouble { return nil }
        if inToken { tokens.append(cur) }
        return tokens
    }

    /// Converts tmux command strings (`App.tmuxOpts + App.paneRecorderHooks`) into `";"`-separated tmux argv tokens.
    static func splitTmuxCommands(_ cmds: [String]) -> [String] {
        var argv = [String]()
        for raw in cmds {
            let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty, let toks = shlexSplit(trimmed), !toks.isEmpty else { continue }
            argv.append(";")
            argv.append(contentsOf: toks)
        }
        return argv
    }

    /// Direct `tmux` argv for `Pty.start(exe:args:cwd:)` on localhost: no `/bin/sh` wrapper, no repeated server opts.
    /// Passes `-N` so tmux NEVER spawns a rogue non-launchd/256-fd server or a second server over a deaf socket if
    /// the cached server exited or stopped answering between `fastPathBinary` and `execve` (falls back cleanly to `paneLaunch`).
    /// Keeps explicit `cd <dir>` inside the pane shell command so tmux 3.7 still opens in `dir` even if the server's own cwd was removed.
    static func directSessionArgs(socket: String, session: String, cwd: String, shell: String) -> [String] {
        let dir = cwd.isEmpty ? NSHomeDirectory() : cwd
        let resolvedShell = shell.isEmpty ? "/bin/zsh" : shell
        let paneShellCmd = "cd \(shellQuote(dir)) || cd; exec \(shellQuote(resolvedShell)) -l"
        return [
            "-N", "-L", socket, "-f", "/dev/null",
            "new-session", "-A", "-s", session,
            "-c", App.tmuxFormatEscape(dir),  // tmux expands it as a format: a "#(…)" in a folder's name would run
            "-e", "GREENLIGHT_SESSION=\(session)",
            "-e", "GREENLIGHT_TMUX_SOCKET=\(socket)",
            "/bin/sh", "-c", paneShellCmd,  // separate words: tmux runs a lone string through $SHELL -c, and xonsh and nu can't read it
        ]
    }

    /// True once a direct-tmux PTY stream emits an ESC (0x1b) terminal init sequence (distinguishing a real
    /// attached tmux redraw from plain-text `error connecting to ...` / `no server running` stderr output).
    static func containsTerminalInit(base64 b64: String) -> Bool {
        guard let data = Data(base64Encoded: b64) else { return false }
        return data.contains(0x1b)
    }

    /// Runs a child process with a hard deadline, using SIGKILL on timeout (a tmux client blocked on the socket lock ignores SIGTERM).
    @discardableResult
    static func runWithTimeout(exe: String, args: [String], env: [String: String], timeout: TimeInterval) -> (rc: Int32, stdout: String) {
        let p = Process(), outPipe = Pipe()
        p.executableURL = URL(fileURLWithPath: exe)
        p.arguments = args
        p.environment = env
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = outPipe
        p.standardError = FileHandle.nullDevice
        let outBuf = OSAllocatedUnfairLock(initialState: Data())
        let ioQ = DispatchQueue(label: "greenlight.localtmux.io")
        let reader = PipeReader(outPipe.fileHandleForReading, on: ioQ) { chunk in
            outBuf.withLock { $0.append(chunk) }
        }
        let sem = DispatchSemaphore(value: 0)
        p.terminationHandler = { _ in sem.signal() }
        do { try p.run() } catch {
            p.terminationHandler = nil
            reader.cancel()
            return (127, "")
        }
        if sem.wait(timeout: .now() + timeout) == .timedOut {
            let pid = p.processIdentifier
            if pid > 0 { kill(pid, SIGKILL) }
            _ = sem.wait(timeout: .now() + 0.5)
            reader.cancel()
            return (-1, "")
        }
        reader.finish(until: .now() + 0.25)
        let data = outBuf.withLock { $0 }
        return (p.terminationStatus, String(decoding: data, as: UTF8.self))
    }

    static func optsSignature(socket: String, opts: [String], hooks: [String]) -> String {
        ([socket] + opts + hooks).joined(separator: "\0")
    }

    /// Ensures the local tmux server (via `tmux_server.py ensure` so macOS uses launchd and deaf servers never spawn
    /// a second server) and applies server-global options/hooks once, off the main thread.
    func warm(socket: String, opts: [String], hooks: [String], ensureScript: String?, pyBin: String?, greenlightHome: String?,
              env: [String: String]? = nil, completion: (@Sendable (Bool) -> Void)? = nil) {
        let sig = Self.optsSignature(socket: socket, opts: opts, hooks: hooks)
        enum WarmDecision { case busy, alreadyWarm, start }
        let decision: WarmDecision = state.withLock { s in
            if s.warming { return .busy }
            if !s.serverDeaf, let bin = s.resolvedBin, s.configuredSocket == socket, s.configuredOptsSig == sig,
               s.serverPid > 0, !s.socketPath.isEmpty, kill(s.serverPid, 0) == 0,
               let curIno = fileStatKey(s.socketPath)?.ino, curIno == s.socketIno,
               FileManager.default.isExecutableFile(atPath: bin) {
                return .alreadyWarm
            }
            s.warming = true
            return .start
        }
        switch decision {
        case .busy: return
        case .alreadyWarm: completion?(true); return
        case .start: break
        }

        q.async { [weak self] in
            guard let self else { return }
            let ok = self.warmSync(socket: socket, opts: opts, hooks: hooks, sig: sig,
                                   ensureScript: ensureScript, pyBin: pyBin, greenlightHome: greenlightHome,
                                   env: env ?? Pty.ptyEnv())
            self.state.withLock { $0.warming = false }
            completion?(ok)
        }
    }

    /// Synchronous core used by `warm(...)` (off-main-thread) and unit tests.
    @discardableResult
    func warmSync(socket: String, opts: [String], hooks: [String], sig: String? = nil,
                  ensureScript: String?, pyBin: String?, greenlightHome: String?,
                  env: [String: String] = Pty.ptyEnv()) -> Bool {
        let targetSig = sig ?? Self.optsSignature(socket: socket, opts: opts, hooks: hooks)
        let (alreadyResolved, existingBin) = state.withLock { ($0.binResolved, $0.binResolved ? $0.resolvedBin : nil) }

        let bin: String?
        if alreadyResolved, let existingBin, FileManager.default.isExecutableFile(atPath: existingBin) {
            bin = existingBin
        } else {
            let found = Self.findBinary(env: env)
            state.withLock { s in
                s.binResolved = true
                s.resolvedBin = found
            }
            bin = found
        }
        guard let tmuxBin = bin else { return false }

        var runEnv = env
        runEnv["GREENLIGHT_TMUX_SOCKET"] = socket
        if let greenlightHome { runEnv["GREENLIGHT_HOME"] = greenlightHome }

        // Ensure the server through tmux_server.py first: on macOS `greenlight` starts under launchd;
        // rc 3 means a deaf server already holds the socket and we must not start a second server.
        var ensureHealthy = false
        if let pyBin, let ensureScript, FileManager.default.fileExists(atPath: ensureScript) {
            let res = Self.runWithTimeout(exe: pyBin, args: [ensureScript, "ensure"], env: runEnv, timeout: 10)
            if res.rc == 3 {
                state.withLock { s in
                    s.serverDeaf = true
                    s.serverPid = 0
                    s.socketPath = ""
                    s.socketIno = nil
                }
                return false
            }
            if res.rc == 0 { ensureHealthy = true }
        }

        // Only configure options on an already-running server that has live sessions — never leave a 0-session
        // server behind with `exit-empty off`, because `tmux list-panes -a` fails with "no current target" on empty servers.
        let probe = Self.runWithTimeout(exe: tmuxBin, args: ["-L", socket, "display-message", "-p", "#{pid}\t#{socket_path}"], env: runEnv, timeout: 4)
        guard probe.rc == 0 else {
            if ensureHealthy {
                state.withLock { $0.serverDeaf = false }
            }
            return false
        }
        let line = probe.stdout.trimmingCharacters(in: .whitespacesAndNewlines)
        let parts = line.split(separator: "\t", maxSplits: 1).map(String.init)
        guard parts.count == 2, let pid = pid_t(parts[0]), pid > 0, !parts[1].isEmpty,
              let st = fileStatKey(parts[1]) else { return false }

        // If this exact server PID + socket inode already had targetSig applied, skip re-sending opts.
        let alreadyApplied = state.withLock { s in
            s.configuredSocket == socket && s.configuredOptsSig == targetSig
                && s.serverPid == pid && s.socketPath == parts[1] && s.socketIno == st.ino
        }
        if !alreadyApplied {
            let toks = Self.splitTmuxCommands(opts + hooks)
            if !toks.isEmpty {
                // Drop the leading ";" separator because there is no preceding command.
                let optArgs = ["-L", socket, "-f", "/dev/null"] + Array(toks.dropFirst())
                let res = Self.runWithTimeout(exe: tmuxBin, args: optArgs, env: runEnv, timeout: 8)
                guard res.rc == 0 else { return false }
            }
        }

        state.withLock { s in
            s.configuredSocket = socket
            s.configuredOptsSig = targetSig
            s.serverPid = pid
            s.socketPath = parts[1]
            s.socketIno = st.ino
            s.serverDeaf = false
        }
        return true
    }

    /// Fast (<5us) lock + pid/inode check on MainActor: returns the resolved `tmux` path if and only if
    /// the exact ensured, options-configured server is alive on `socket`. Returns `nil` if cold, dead, or deaf.
    func fastPathBinary(socket: String, optsSig: String) -> String? {
        state.withLock { s in
            guard !s.serverDeaf,
                  let bin = s.resolvedBin,
                  s.configuredSocket == socket,
                  s.configuredOptsSig == optsSig,
                  s.serverPid > 0,
                  !s.socketPath.isEmpty else { return nil }
            if kill(s.serverPid, 0) == 0, let cur = fileStatKey(s.socketPath), cur.ino == s.socketIno {
                return bin
            }
            s.serverPid = 0
            s.socketPath = ""
            s.socketIno = nil
            return nil
        }
    }

    var isDeaf: Bool {
        state.withLock { $0.serverDeaf }
    }

    func invalidateServer() {
        state.withLock { s in
            s.serverPid = 0
            s.socketPath = ""
            s.socketIno = nil
        }
    }
}

/// Gates direct `tmux -N` output until tmux emits terminal-init ESC bytes (`0x1b`),
/// holding pre-ESC bytes (up to 4 KiB) so plain-text stderr failures never emit a false
/// `TMUX_MARK` or leak into the terminal, while preserving pre-attach output across handoff.
final class DirectTmuxGate {
    static let maxHeldBytes = 4096
    private(set) var attached = false
    private var held: [String] = []
    private var heldBytes = 0

    /// Processes one base64 chunk. Returns `nil` while waiting for tmux terminal init,
    /// `[tmuxMarkBase64] + held + [b64]` on the first ESC chunk, or `[b64]` once attached.
    func accept(_ b64: String) -> [String]? {
        if attached { return [b64] }
        if LocalTmux.containsTerminalInit(base64: b64) {
            attached = true
            var out = [LocalTmux.tmuxMarkBase64]
            out.append(contentsOf: held)
            out.append(b64)
            held.removeAll()
            heldBytes = 0
            return out
        }
        let n = b64.utf8.count
        if heldBytes + n <= Self.maxHeldBytes {
            held.append(b64)
            heldBytes += n
        }
        return nil
    }

    func reset() {
        held.removeAll()
        heldBytes = 0
    }
}

/// Buffers output from a first local PTY pre-forked while a cold terminal WKWebView loads (Tier 3),
/// so `openPane` can adopt the already-running PTY and flush its output on mount without re-spawning.
final class PreopenedPane {
    static let maxBufferBytes = 512 * 1024  // cap base64 bytes; overflow drops the preopen so openPane gets a clean tmux redraw
    static let lifetime: TimeInterval = 10

    let wid: Int
    let host: String
    let session: String
    let ws: String
    let cols: Int
    let rows: Int
    let directGate: DirectTmuxGate?
    let pty: Pty
    var chunks: [String] = []
    var bufferedBytes = 0
    var gotRealOutput = false
    var exitedCode: Int32?
    var overflowed = false
    var expiry: DispatchWorkItem?

    init(wid: Int, host: String, session: String, ws: String, cols: Int, rows: Int, directGate: DirectTmuxGate?, pty: Pty) {
        self.wid = wid
        self.host = host
        self.session = session
        self.ws = ws
        self.cols = cols
        self.rows = rows
        self.directGate = directGate
        self.pty = pty
    }

    /// Appends one base64 chunk; returns false if buffer cap was exceeded (caller should discard the preopen).
    @discardableResult
    func appendChunk(_ b64: String, realOutput: Bool = true) -> Bool {
        guard !overflowed else { return false }
        let n = b64.utf8.count
        if bufferedBytes + n > Self.maxBufferBytes {
            overflowed = true
            chunks.removeAll()
            bufferedBytes = 0
            return false
        }
        chunks.append(b64)
        bufferedBytes += n
        if realOutput { gotRealOutput = true }
        return true
    }

    func cancelAndStop() {
        expiry?.cancel()
        expiry = nil
        directGate?.reset()
        pty.stop()  // detaches client and clears callbacks; never kills the tmux session
        chunks.removeAll()
        bufferedBytes = 0
    }

    /// Extracts the first active tab's leaf `(session, ws)` from a saved `terminals*.json` object,
    /// skipping tabs with `resume`/`agent` metadata (which rely on `FRESH_MARK` checks).
    static func firstSavedPane(from stateObj: Any?) -> (session: String, ws: String)? {
        guard let root = stateObj as? [String: Any],
              let tabs = root["tabs"] as? [[String: Any]], !tabs.isEmpty else { return nil }
        let curIdx = min(max(0, root["cur"] as? Int ?? 0), tabs.count - 1)
        let tab = tabs[curIdx]
        guard let ws = tab["ws"] as? String else { return nil }
        func firstLeaf(_ node: Any?) -> [String: Any]? {
            guard let n = node as? [String: Any] else { return nil }
            if n["s"] is String { return n }
            if let kids = n["kids"] as? [Any], let first = kids.first { return firstLeaf(first) }
            return nil
        }
        guard let leaf = firstLeaf(tab["tree"]),
              let session = leaf["s"] as? String, isValidSessionName(session) else { return nil }
        if leaf["resume"] != nil || leaf["agent"] != nil { return nil }
        return (session, ws)
    }
}
