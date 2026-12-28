import Foundation

// MARK: ssh & RPC execution

/// Test seam for `ssh(...)` / `SSHExecutor`: when non-nil (only in `--unittest`/`--uitest`), intercepts commands without spawning real processes.
var sshOverride: ((_ remote: String, _ host: String, _ stdin: String, _ onLine: @escaping (String) -> Void, _ onExit: @escaping (Int32) -> Void) -> Process?)?

/// Streams a pipe's read handle on a serial queue via non-blocking Darwin.read (never FileHandle's ObjC-exception
/// availableData/readDataToEndOfFile); finish() or cancel() stops reading and closes h once any in-flight read has returned.
final class PipeReader {
    private let src: DispatchSourceRead
    private let done = DispatchGroup()
    init(_ h: FileHandle, on q: DispatchQueue, onData: @escaping (Data) -> Void) {
        let fd = h.fileDescriptor
        let fl = fcntl(fd, F_GETFL)
        if fl >= 0 { _ = fcntl(fd, F_SETFL, fl | O_NONBLOCK) }
        src = DispatchSource.makeReadSource(fileDescriptor: fd, queue: q)
        done.enter()
        let g = done
        src.setEventHandler { [weak self] in
            guard let self, !self.src.isCancelled else { return }
            let want = max(Int(min(self.src.data, 65536)), 4096)
            var chunk = [UInt8](repeating: 0, count: want)
            let n = Darwin.read(fd, &chunk, chunk.count)
            if n > 0 { onData(Data(chunk[0..<n])); return }
            if n < 0 && (errno == EINTR || errno == EAGAIN) { return }
            self.src.cancel()
        }
        src.setCancelHandler {
            try? h.close()
            g.leave()
        }
        src.resume()
    }
    deinit { src.cancel() }
    /// Waits until `deadline` for EOF, then cancels and waits for any in-flight read and close() to finish.
    func finish(until deadline: DispatchTime) {
        if done.wait(timeout: deadline) == .timedOut { src.cancel() }
        done.wait()
    }
    /// Waits up to `secs` for EOF (<= 0 cancels immediately), then waits for close() to finish.
    func finish(within secs: Double = 0.3) {
        if secs <= 0 { src.cancel(); done.wait(); return }
        finish(until: .now() + secs)
    }
    /// Stops reading without blocking the caller; cancelHandler closes h on its queue.
    func cancel() { src.cancel() }
}

/// Shell-style exit status for a finished `Process`: normal exit code as-is, uncaught signal as `128 + signal`.
func processExitStatus(_ p: Process) -> (exitCode: Int32, terminatedBySignal: Bool) {
    let bySignal = p.terminationReason == .uncaughtSignal
    return (bySignal ? 128 + p.terminationStatus : p.terminationStatus, bySignal)
}

/// Structured result of a remote or local RPC execution.
struct RPCResult: Equatable, Sendable {
    let stdout: String
    let stderrTail: String
    let exitCode: Int32
    let isUsageError: Bool
    let terminatedBySignal: Bool

    init(stdout: String = "", stderrTail: String = "", exitCode: Int32, isUsageError: Bool? = nil, terminatedBySignal: Bool = false) {
        self.stdout = stdout
        self.stderrTail = stderrTail
        self.exitCode = exitCode
        self.terminatedBySignal = terminatedBySignal
        // dash.py lists its commands ("    dash.py snapshot …") only when it doesn't know the one it was given
        self.isUsageError = isUsageError ?? (!terminatedBySignal && exitCode == 1 && stderrTail.contains("\n    dash.py "))
    }

    var succeeded: Bool { !terminatedBySignal && exitCode == 0 }

    /// Decodes `stdout` as a JSON dictionary, if valid.
    func jsonObject() -> [String: Any]? {
        guard let data = stdout.data(using: .utf8) else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }

    /// Decodes `stdout` as a JSON array of dictionaries, if valid.
    func jsonArray() -> [[String: Any]]? {
        guard let data = stdout.data(using: .utf8) else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [[String: Any]]
    }

    /// Decodes `stdout` using `JSONDecoder`.
    func decode<T: Decodable>(_ type: T.Type) -> T? {
        guard let data = stdout.data(using: .utf8) else { return nil }
        return try? JSONDecoder().decode(type, from: data)
    }
}

/// Pure error message for a `dash.py` call that gave no JSON: an out-of-date host says so, anything else gives the exit code.
func noAnswer(host h: String, result: RPCResult) -> String {
    result.isUsageError
        ? "\(hostDisplayName(h))'s Greenlight scripts are older than this app: update them, then try again"
        : "\(hostDisplayName(h)) didn't answer (exit \(result.exitCode))"
}

/// Typed builder for `dash.py` subcommands, centralizing `pyCmd(on:)`, `shellQuote(_:)`, and `shellPath(_:)`.
struct DashCommand: Equatable, Sendable {
    let subcommand: String
    let args: [String]
    let env: String

    init(subcommand: String, args: [String] = [], env: String = "") {
        self.subcommand = subcommand
        self.args = args
        self.env = env
    }

    /// Renders the shell command string for `targetHost`.
    func command(on targetHost: String = host) -> String {
        let base = "\(pyCmd(on: targetHost, env: env))/dash.py \(subcommand)"
        guard !args.isEmpty else { return base }
        return base + " " + args.joined(separator: " ")
    }

    static func task(_ op: String, _ arg: String = "-") -> DashCommand {
        DashCommand(subcommand: "task", args: [shellQuote(op), shellQuote(arg)])
    }

    static func fullsendConfig(model: String? = nil, effort: String? = nil) -> DashCommand {
        var a = ["config"]
        if let model { a += ["--model", shellQuote(model)] }
        if let effort { a += ["--effort", shellQuote(effort)] }
        return DashCommand(subcommand: "fullsend", args: a)
    }

    static func page(_ name: String, fresh: Bool = false, quick: Bool = false,
                     model: String? = nil, effort: String? = nil, extraFlags: [String] = []) -> DashCommand {
        var a = [shellQuote(name)]
        if fresh { a.append("--fresh") }
        if quick { a.append("--quick") }
        if let model { a += ["--model", shellQuote(model)] }
        if let effort { a += ["--effort", shellQuote(effort)] }
        a.append(contentsOf: extraFlags)
        return DashCommand(subcommand: "page", args: a)
    }

    static func transcript(_ name: String, before: String? = nil) -> DashCommand {
        var a = [shellQuote(name)]
        if let before, !before.isEmpty { a += ["--before", shellQuote(before)] }
        return DashCommand(subcommand: "transcript", args: a)
    }

    static func tree(_ op: String, path: String, force: Bool = false) -> DashCommand {
        var a = [op, shellPath(path)]
        if force { a.append("--force") }
        return DashCommand(subcommand: "tree", args: a)
    }

    static func stats(since window: String) -> DashCommand {
        DashCommand(subcommand: "stats", args: ["--since", shellQuote(window)])
    }

    static func turn(_ session: String) -> DashCommand {
        DashCommand(subcommand: "turn", args: [shellQuote(session)])
    }

    static func stream(interval: Int, trees: Bool = false, env: String = "") -> DashCommand {
        var a = ["\(interval)"]
        if trees { a.append("--trees") }
        return DashCommand(subcommand: "stream", args: a, env: env)
    }
}

/// Shared concurrent pool backing per-RPC serial `ioQ` queues so `ssh()` does not spin up a new root queue per invocation.
private let sharedSshIOQueue = DispatchQueue(label: "greenlight.ssh.io.pool", attributes: .concurrent)

/// Dedicated ControlMaster pool for short-lived remote RPCs (`dash.py`, `dwim.py`, `autonomy.py`, etc.),
/// kept separate from terminal panes' `sshMux` so RPC bursts never starve interactive tabs. Main-thread only.
nonisolated(unsafe) var sshRpcMux: SshMux?

/// Synchronous bounded subprocess execution built on `PipeReader` (non-blocking Darwin.read, never FileHandle's ObjC-throwing APIs).
enum Subprocess {
    static func runBounded(exe: String, args: [String] = [], stdin: String = "", timeout: TimeInterval = 10) -> RPCResult {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: exe)
        p.arguments = args
        let inPipe = Pipe(), outPipe = Pipe(), errPipe = Pipe()
        p.standardInput = inPipe
        p.standardOutput = outPipe
        p.standardError = errPipe

        final class Accum { var data = Data() }  // only mutated on serial ioQ, then read after finish()
        let ioQ = DispatchQueue(label: "greenlight.subprocess.io", target: sharedSshIOQueue)
        let outBuf = Accum(), errBuf = Accum()
        let outReader = PipeReader(outPipe.fileHandleForReading, on: ioQ) { d in
            outBuf.data.append(d)
        }
        let errReader = PipeReader(errPipe.fileHandleForReading, on: ioQ) { d in
            errBuf.data.append(d)
            if errBuf.data.count > 4096 { errBuf.data = Data(errBuf.data.suffix(4096)) }
        }

        let exited = DispatchSemaphore(value: 0)
        p.terminationHandler = { _ in exited.signal() }

        do {
            try p.run()
        } catch {
            outReader.cancel(); errReader.cancel()
            p.terminationHandler = nil
            try? inPipe.fileHandleForWriting.close()
            return RPCResult(stdout: "", stderrTail: error.localizedDescription, exitCode: -1)
        }

        let w = inPipe.fileHandleForWriting, d = Data(stdin.utf8)
        DispatchQueue.global(qos: .userInitiated).async {
            if !d.isEmpty { try? w.write(contentsOf: d) }
            try? w.close()
        }

        let waitSecs = max(0.05, timeout)
        if exited.wait(timeout: .now() + waitSecs) == .timedOut {
            p.terminate()
            if exited.wait(timeout: .now() + 0.5) == .timedOut {
                kill(p.processIdentifier, SIGKILL)
                _ = exited.wait(timeout: .now() + 0.5)
            }
            outReader.finish(within: 0.1)
            errReader.finish(within: 0.1)
            return RPCResult(
                stdout: String(decoding: outBuf.data, as: UTF8.self),
                stderrTail: String(decoding: errBuf.data, as: UTF8.self),
                exitCode: -2
            )
        }

        let drainDeadline = DispatchTime.now() + 0.3
        outReader.finish(until: drainDeadline)
        errReader.finish(until: drainDeadline)
        let (rc, terminatedBySignal) = processExitStatus(p)
        return RPCResult(
            stdout: String(decoding: outBuf.data, as: UTF8.self),
            stderrTail: String(decoding: errBuf.data, as: UTF8.self),
            exitCode: rc,
            terminatedBySignal: terminatedBySignal
        )
    }
}

/// Abstraction for running remote/local commands on a target host, returning structured `RPCResult` or streaming lines.
protocol RemoteExecutor {
    /// Runs a command to completion and delivers its structured `RPCResult` (with accumulated `stdout`) on the main thread.
    @discardableResult
    func run(_ remote: String, on h: String, stdin: String, mux: Bool,
             onFinish: @escaping (RPCResult) -> Void) -> Process

    /// Streams stdout lines on the main thread and delivers the final `RPCResult` (stderrTail, exitCode, isUsageError) on exit.
    /// `onReplace` fires if a fast-failing multiplexed slave falls back to a direct process.
    @discardableResult
    func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                onFinish: @escaping (RPCResult) -> Void) -> Process
}

extension RemoteExecutor {
    @discardableResult
    func run(_ remote: String, on h: String = host, stdin: String = "", mux: Bool = true,
             onFinish: @escaping (RPCResult) -> Void = { _ in }) -> Process {
        run(remote, on: h, stdin: stdin, mux: mux, onFinish: onFinish)
    }

    /// Runs a typed `DashCommand` and delivers its structured `RPCResult` on the main thread.
    @discardableResult
    func run(_ cmd: DashCommand, on h: String = host, stdin: String = "", mux: Bool = true,
             onFinish: @escaping (RPCResult) -> Void = { _ in }) -> Process {
        run(cmd.command(on: h), on: h, stdin: stdin, mux: mux, onFinish: onFinish)
    }

    @discardableResult
    func stream(_ remote: String, on h: String = host, stdin: String = "", mux: Bool = true, keepStdin: Bool = false,
                onReplace: ((Process) -> Void)? = nil,
                onLine: @escaping (String) -> Void = { _ in }, onFinish: @escaping (RPCResult) -> Void = { _ in }) -> Process {
        stream(remote, on: h, stdin: stdin, mux: mux, keepStdin: keepStdin, onReplace: onReplace, onLine: onLine, onFinish: onFinish)
    }
}

/// Told, on the main thread, which host's Greenlight turned a command down as a different version's (`misfit`). The app sets it.
nonisolated(unsafe) var onMisfit: (String) -> Void = { _ in }

/// Default production `RemoteExecutor` backed by `remoteArgv`, `sshRpcMux`, and `PipeReader`.
final class SSHExecutor: RemoteExecutor {
    @discardableResult
    func run(_ remote: String, on h: String, stdin: String, mux: Bool,
             onFinish: @escaping (RPCResult) -> Void) -> Process {
        exec(remote, on: h, stdin: stdin, mux: mux, keepStdin: false, captureStdout: true, onReplace: nil, onLine: { _ in }, onFinish: onFinish)
    }

    @discardableResult
    func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                onFinish: @escaping (RPCResult) -> Void) -> Process {
        exec(remote, on: h, stdin: stdin, mux: mux, keepStdin: keepStdin, captureStdout: false, onReplace: onReplace, onLine: onLine, onFinish: onFinish)
    }

    private func exec(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool, captureStdout: Bool,
                      onReplace: ((Process) -> Void)?,
                      onLine: @escaping (String) -> Void, onFinish: @escaping (RPCResult) -> Void) -> Process {
        if let over = sshOverride {
            var captured = [String]()
            if let p = over(remote, h, stdin, { line in
                if captureStdout { captured.append(line) } else { onLine(line) }
            }, { code in
                onFinish(RPCResult(stdout: captureStdout ? captured.joined(separator: "\n") : "", stderrTail: "", exitCode: code))
            }) {
                return p
            }
        }
        let verb = Diag.verb(remote), counts = LiveActions.counts(verb, streams: !captureStdout) ? 1 : 0
        LiveActions.shared.add(counts)
        let op = "rpc:" + verb  // op: the handler token while its onLine/onExit run on main (a hang's op)
        let rpcSlot: SshMux.Slot? = (mux && Thread.isMainThread && !isLocalHost(h)) ? sshRpcMux?.acquire(host: h) : nil
        let p = Process()
        let (exe, args) = remoteArgv(remote, on: h, muxSocket: rpcSlot?.sockPath)
        let cmdBytes = (args.last ?? remote).utf8.count
        p.executableURL = URL(fileURLWithPath: exe)
        p.arguments = args
        let inPipe = Pipe(), out = Pipe()
        p.standardInput = inPipe
        p.standardOutput = out
        final class Buf { var s = Data(); var sawLine = false; var preamble = true }  // only mutated on serial ioQ, then read after finish()
        let ioQ = DispatchQueue(label: "greenlight.ssh.io", target: sharedSshIOQueue)
        let buf = Buf(), err = Pipe(), tail = Buf(), t0 = Date()
        let mark = Data((replyMark + "\n").utf8)
        // stderr's last 4 KB, in memory only: classified into the diag trail, never written
        p.standardError = err
        let errReader = PipeReader(err.fileHandleForReading, on: ioQ) { d in
            tail.s.append(d)
            if tail.s.count > 4096 { tail.s = Data(tail.s.suffix(4096)) }
        }
        let outReader = PipeReader(out.fileHandleForReading, on: ioQ) { d in
            var d = d
            if buf.preamble {  // what a login profile printed, up to the mark; without one (the command never started) it all goes out at the end
                buf.s.append(d)
                guard let r = buf.s.range(of: mark) else { return }
                d = Data(buf.s[r.upperBound...]); buf.s = Data(); buf.preamble = false
                if d.isEmpty { return }
            }
            if captureStdout {
                buf.s.append(d)
                if !d.isEmpty { buf.sawLine = true }
                return
            }
            var lines = [String]()
            buf.s.append(d)
            var start = buf.s.startIndex
            while let nl = buf.s[start...].firstIndex(of: 10) {
                lines.append(String(decoding: buf.s[start..<nl], as: UTF8.self))
                start = buf.s.index(after: nl)
            }
            if start > buf.s.startIndex { buf.s.removeSubrange(buf.s.startIndex..<start) }
            if !lines.isEmpty {
                buf.sawLine = true
                DispatchQueue.main.async { Diag.enter(op); defer { Diag.leave() }; for l in lines { onLine(l) } }
            }
        }
        p.terminationHandler = { p in
            let (rc, terminatedBySignal) = processExitStatus(p)
            if rc != 0 {  // a fast failure's stderr may not have been read yet: drain both pipes, but never wait long on a pipe a daemon kept
                let deadline = DispatchTime.now() + 0.3
                errReader.finish(until: deadline)
                Diag.event("ssh_exit", ["verb": verb, "rc": Int(rc), "secs": (Date().timeIntervalSince(t0) * 1000).rounded() / 1000,
                                        "cmd_bytes": cmdBytes,
                                        "msg_class": Diag.classify(String(decoding: tail.s, as: UTF8.self))])
                outReader.finish(until: deadline)
            } else {
                Diag.event("ssh_exit", ["verb": verb, "rc": 0, "secs": (Date().timeIntervalSince(t0) * 1000).rounded() / 1000,
                                        "cmd_bytes": cmdBytes])
                errReader.finish(within: 0)
                outReader.finish(within: 0.3)
            }
            let leftover = buf.s; buf.s.removeAll()
            let noOutput = !buf.sawLine && leftover.isEmpty
            let stderrStr = String(decoding: tail.s, as: UTF8.self)
            let stdoutStr = captureStdout ? String(decoding: leftover, as: UTF8.self) : ""
            let result = RPCResult(stdout: stdoutStr, stderrTail: stderrStr, exitCode: rc, terminatedBySignal: terminatedBySignal)
            let elapsed = Date().timeIntervalSince(t0)
            DispatchQueue.main.async {
                Diag.enter(op); defer { Diag.leave() }
                LiveActions.shared.add(-counts)
                if let rpcSlot {
                    sshRpcMux?.release(rpcSlot)
                    if rc == 255 && noOutput && !terminatedBySignal && elapsed < 3.0 {
                        // Multiplexed slave failed fast before producing output (stale/wedged master): mark failed & fall back directly once.
                        sshRpcMux?.fail(rpcSlot)
                        let fallback = self.exec(remote, on: h, stdin: stdin, mux: false, keepStdin: keepStdin, captureStdout: captureStdout, onReplace: nil, onLine: onLine, onFinish: onFinish)
                        onReplace?(fallback)
                        return
                    }
                }
                if !captureStdout {
                    for l in String(decoding: leftover, as: UTF8.self).split(separator: "\n") { onLine(String(l)) }
                }
                onFinish(result)
                if rc == misfit && !terminatedBySignal, !protocolGate(remote, on: h).isEmpty { onMisfit(h) }
            }
        }
        do { try p.run() } catch {
            LiveActions.shared.add(-counts)
            outReader.cancel(); errReader.cancel()
            p.terminationHandler = nil
            try? inPipe.fileHandleForWriting.close()
            if let rpcSlot { DispatchQueue.main.async { sshRpcMux?.release(rpcSlot) } }
            Diag.event("ssh_exit", ["verb": verb, "rc": -1, "cmd_bytes": cmdBytes, "msg_class": "spawn"])
            let res = RPCResult(stdout: "", stderrTail: error.localizedDescription, exitCode: -1, isUsageError: false)
            DispatchQueue.main.async { Diag.enter(op); defer { Diag.leave() }; onFinish(res) }
            return p
        }
        let w = inPipe.fileHandleForWriting, d = Data(stdin.utf8)
        // off the main thread: a pipe holds 16 KB, and ssh reads stdin only once it's connected (attached files are MBs).
        // The throwing write: a dead ssh's EPIPE isn't a crash
        // keepStdin: left open for the caller to write to later (a stream's pokes, App.pokeStream); it closes with the Process
        if keepStdin && d.isEmpty { return p }
        DispatchQueue.global(qos: .userInitiated).async { try? w.write(contentsOf: d); if !keepStdin { try? w.close() } }
        return p
    }
}

/// Shared default `RemoteExecutor` instance used by `ssh(...)`, `Core`, and `RulesStore`.
var defaultExecutor: RemoteExecutor = SSHExecutor()

/// Deterministic in-memory `RemoteExecutor` for unit tests: records every call and replies via a handler without spawning processes.
final class MockExecutor: RemoteExecutor {
    struct Call: Equatable {
        let remote: String
        let host: String
        let stdin: String
        let mux: Bool
        let isStream: Bool
    }

    private(set) var calls = [Call]()
    var handler: (_ remote: String, _ host: String, _ stdin: String) -> RPCResult
    var streamHandler: ((_ remote: String, _ host: String, _ stdin: String,
                         _ onLine: @escaping (String) -> Void, _ onFinish: @escaping (RPCResult) -> Void) -> Void)?

    init(handler: @escaping (_ remote: String, _ host: String, _ stdin: String) -> RPCResult = { _, _, _ in RPCResult(exitCode: 0) }) {
        self.handler = handler
    }

    func reset() { calls.removeAll() }

    @discardableResult
    func run(_ remote: String, on h: String, stdin: String, mux: Bool,
             onFinish: @escaping (RPCResult) -> Void) -> Process {
        calls.append(Call(remote: remote, host: h, stdin: stdin, mux: mux, isStream: false))
        onFinish(handler(remote, h, stdin))
        return Process()
    }

    @discardableResult
    func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool,
                onReplace: ((Process) -> Void)?, onLine: @escaping (String) -> Void,
                onFinish: @escaping (RPCResult) -> Void) -> Process {
        calls.append(Call(remote: remote, host: h, stdin: stdin, mux: mux, isStream: true))
        if let sh = streamHandler {
            sh(remote, h, stdin, onLine, onFinish)
        } else {
            let res = handler(remote, h, stdin)
            if !res.stdout.isEmpty {
                for line in res.stdout.split(separator: "\n", omittingEmptySubsequences: false) {
                    onLine(String(line))
                }
            }
            onFinish(res)
        }
        return Process()
    }
}

/// Terminates `p` and its own process group (when `p` leads a group other than ours), so a shell wrapper and its child
/// (e.g., `/bin/sh` + `tail -F`) die together instead of leaving the child orphaned under PID 1.
func terminateProcessGroup(_ p: Process?) {
    guard let p, p.isRunning else { return }
    let pid = p.processIdentifier
    if pid > 1 {
        let pgid = getpgid(pid)
        if pgid == pid && pgid != getpgrp() {
            kill(-pgid, SIGTERM)
        }
    }
    p.terminate()
}

/// Compatibility wrapper: runs `<remote>` where greenlight lives (`remoteArgv`), calling `onLine` (main thread) per stdout line and `onExit` when it ends.
@discardableResult
func ssh(_ remote: String, on h: String = host, stdin: String = "", mux: Bool = true, keepStdin: Bool = false,
         onLine: @escaping (String) -> Void = { _ in }, onExit: @escaping (Int32) -> Void = { _ in }) -> Process {
    defaultExecutor.stream(remote, on: h, stdin: stdin, mux: mux, keepStdin: keepStdin, onLine: onLine) { result in
        onExit(result.exitCode)
    }
}
