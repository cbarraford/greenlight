import Foundation

/// A pseudo-terminal child process, for the Basement's terminal.
final class Pty {
    private(set) var pid: pid_t = 0, exe = "", paused = false  // exe: what it runs (--uitest's state: never a real ssh in a fixture)
    private var fd: Int32 = -1, src: DispatchSourceRead?
    private let writeQ = DispatchQueue(label: "greenlight.pty.write")
    private let readQ = DispatchQueue(label: "greenlight.pty.read", qos: .userInteractive)
    var onOutput: (Data) -> Void = { _ in }
    /// Optional off-main base64 callback invoked on MainActor with already-encoded PTY output (skips MainActor base64 work).
    var onOutputBase64: ((String) -> Void)?
    var onExit: (Int32) -> Void = { _ in }  // the exit status: 255 is ssh's "couldn't connect / connection lost"

    /// Environment for PTY children and SSH mux masters: ensures Homebrew/local/Nix bins are on PATH without spawning a login shell.
    static func ptyEnv() -> [String: String] {
        let home = NSHomeDirectory()
        var env = ProcessInfo.processInfo.environment
        env.removeValue(forKey: "TMUX")  // a launch from inside tmux must not refuse to nest when execing tmux directly
        env["TERM"] = "xterm-256color"; env["COLORTERM"] = "truecolor"; env["TERM_PROGRAM"] = "Greenlight"
        let extra = ["\(home)/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin",
                     "/nix/var/nix/profiles/default/bin", "\(home)/.nix-profile/bin"]
        let cur = (env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin").split(separator: ":").map(String.init)
        let prefix = extra.filter { !cur.contains($0) }
        env["PATH"] = (prefix + cur).joined(separator: ":")
        if env["LANG"] == nil && env["LC_ALL"] == nil && env["LC_CTYPE"] == nil { env["LANG"] = "en_US.UTF-8" }
        return env
    }

    /// Runs `exe` directly on a pseudo-terminal without wrapping in a login shell.
    func start(cols: Int, rows: Int, exe: String, args: [String], cwd: String? = nil, argv0: String? = nil) {
        guard pid == 0 else { return }
        self.exe = exe
        let dir = cwd ?? NSHomeDirectory()
        let env = Self.ptyEnv()
        // Everything the child needs is built before the fork: after it, the child only chdirs and execs (async-signal-safe).
        let cDir = strdup(dir), cExe = strdup(exe)
        let argv = [strdup(argv0 ?? exe)] + args.map { strdup($0) } + [nil]
        let envp = env.map { strdup("\($0.key)=\($0.value)") } + [nil]
        defer { free(cDir); free(cExe); argv.forEach { free($0) }; envp.forEach { free($0) } }
        var ws = winsize(ws_row: UInt16(min(max(rows, 2), Int(UInt16.max))), ws_col: UInt16(min(max(cols, 10), Int(UInt16.max))), ws_xpixel: 0, ws_ypixel: 0)
        var master: Int32 = -1
        let p = forkpty(&master, nil, nil, &ws)
        if p == 0 {
            if let cDir { _ = chdir(cDir) }
            if let cExe { execve(cExe, argv, envp) }
            _exit(127)
        }
        guard p > 0 else { return }
        let fl = fcntl(master, F_GETFL)
        if fl >= 0 { _ = fcntl(master, F_SETFL, fl | O_NONBLOCK) }
        pid = p; fd = master
        // Capture base64 mode once before resuming readQ so readQ never touches mutable MainActor-owned `onOutputBase64`.
        let encodeBase64 = (onOutputBase64 != nil)
        let s = DispatchSource.makeReadSource(fileDescriptor: master, queue: readQ)
        s.setEventHandler { [weak self] in
            guard let self else { s.cancel(); return }
            var combined = Data()
            var buf = [UInt8](repeating: 0, count: 16384)
            var eof = false
            while combined.count < 65536 {
                let n = Darwin.read(master, &buf, buf.count)
                if n > 0 {
                    combined.append(contentsOf: buf[0..<n])
                    if n < buf.count { break }
                    continue
                }
                if n < 0 && errno == EINTR { continue }
                if n < 0 && errno == EAGAIN { break }
                eof = true
                break
            }
            if !combined.isEmpty {
                let data = combined
                let b64: String? = encodeBase64 ? data.base64EncodedString() : nil
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.fd == master else { return }
                    if let b64, let cb = self.onOutputBase64 { cb(b64) } else { self.onOutput(data) }
                }
                if !eof { return }
            }
            guard eof else { return }
            s.cancel()
            DispatchQueue.main.async { [weak self] in
                guard let self, self.fd == master else { return }
                let child = self.pid
                self.pause(false)
                self.pid = 0; self.src = nil; self.fd = -1
                guard child > 0 else { return }
                DispatchQueue.global(qos: .utility).async { [weak self] in
                    var st: Int32 = 0
                    var r: pid_t = -1
                    repeat { r = waitpid(child, &st, 0) } while r < 0 && errno == EINTR
                    let code: Int32 = r == child ? ((st & 0x7f) == 0 ? (st >> 8) & 0xff : 128 + (st & 0x7f)) : -1
                    DispatchQueue.main.async { self?.onExit(code) }
                }
            }
        }
        s.setCancelHandler { [writeQ] in writeQ.async { close(master) } }
        s.resume(); src = s
    }

    /// `cmd`: run via `/bin/sh -c` (fast, no login profile overhead; tmux spawns the user's login shell inside); nil: plain login shell.
    func start(cols: Int, rows: Int, cmd: String? = nil) {
        if let cmd {
            start(cols: cols, rows: rows, exe: "/bin/sh", args: ["-c", cmd])
            return
        }
        let shell = ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh"
        start(cols: cols, rows: rows, exe: shell, args: [], argv0: "-" + (shell as NSString).lastPathComponent)
    }

    func write(_ text: String) {
        let curFd = fd
        guard curFd >= 0 else { return }
        let bytes = Array(text.utf8)
        writeQ.async { [weak self] in
            guard let self, self.fd == curFd else { return }
            var off = 0
            while off < bytes.count {
                let n = bytes.withUnsafeBytes { ptr in Darwin.write(curFd, ptr.baseAddress!.advanced(by: off), bytes.count - off) }
                if n > 0 { off += n; continue }
                if n < 0 && errno == EINTR { continue }
                if n < 0 && errno == EAGAIN {
                    var pfd = pollfd(fd: curFd, events: Int16(POLLOUT), revents: 0)
                    // A suspended reader can resume well after two seconds. Keep the
                    // tail ahead of subsequent keys, but stop promptly on pane close.
                    let result = poll(&pfd, 1, 250)
                    guard self.fd == curFd else { return }
                    if result == 0 || (result < 0 && errno == EINTR) || (result > 0 && (pfd.revents & Int16(POLLOUT)) != 0) { continue }
                }
                break
            }
        }
    }

    /// Stops or goes on reading what the program writes (it blocks once the terminal's own buffer is full).
    /// A suspended source must be resumed before it's let go: libdispatch crashes on it otherwise.
    func pause(_ on: Bool) {
        guard let src, on != paused else { return }
        paused = on
        if on { src.suspend() } else { src.resume() }
    }
    deinit { src?.cancel(); pause(false) }

    func resize(cols: Int, rows: Int) {
        guard fd >= 0 else { return }
        var ws = winsize(ws_row: UInt16(min(max(rows, 2), Int(UInt16.max))), ws_col: UInt16(min(max(cols, 10), Int(UInt16.max))), ws_xpixel: 0, ws_ypixel: 0)
        _ = ioctl(fd, TIOCSWINSZ, &ws)
    }

    func stop() {
        onOutputBase64 = nil
        onOutput = { _ in }
        onExit = { _ in }
        let child = pid
        guard child > 0 else { return }
        src?.cancel(); pause(false)
        pid = 0; src = nil; fd = -1
        kill(child, SIGHUP)
        DispatchQueue.global(qos: .utility).async {
            var st: Int32 = 0
            for _ in 0..<20 {
                let r = waitpid(child, &st, WNOHANG)
                if r == child || (r < 0 && errno == ECHILD) { return }
                usleep(50_000)
            }
            kill(child, SIGKILL)
            var r: pid_t = -1
            repeat { r = waitpid(child, &st, 0) } while r < 0 && errno == EINTR
        }
    }
}
