import Foundation

/// The first install: what a host's probe finds (its sh run for real, in a home of its own), what the screen then asks for, and
/// how an install can end. tests/ssh_loopback.py's --sshtest installs a real one over ssh.
func checkSetup(check: (String, Bool) -> Void) {
    let fm = FileManager.default, dir = fm.temporaryDirectory.appendingPathComponent("greenlight-setuptest-\(getpid())").path
    let home = dir + "/home", skill = home + "/.claude/skills/greenlight"
    let savedLocalDir = pythonDir(on: "local"), savedLocalPy = localPythonPath()
    defer {
        try? fm.removeItem(atPath: dir)
        setPythonDir("", on: "box")
        setPythonDir(savedLocalDir, on: "local")
        setLocalPythonPath(savedLocalPy)
    }
    func tool(_ path: String, _ body: String) {
        try? fm.createDirectory(atPath: (path as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
        fm.createFile(atPath: path, contents: Data("#!/bin/sh\n\(body)\n".utf8), attributes: [.posixPermissions: 0o755])
    }
    func probe() -> SetupFacts? {
        let noise = "echo 'motd: welcome'; echo 'end of motd'; echo 'code git'; echo 'auth gh'; echo 'brew /fake/brew'; echo 'git tip'; "
        let r = Subprocess.runBounded(exe: "/usr/bin/env", args: ["-i", "HOME=\(home)", "PATH=\(dir)/first:/usr/bin:/bin", "/bin/sh", "-c",
            noise + SetupFacts.script(code: "~/.claude/skills/greenlight", home: "~/.greenlight")], timeout: 30)
        return r.exitCode == 0 ? SetupFacts(r.stdout) : nil
    }
    tool("\(dir)/first/python3", "exit 1"); tool("\(home)/.local/bin/python3", "exit 0")
    tool("\(home)/.local/bin/gh", "exit 0"); tool("\(dir)/first/glab", "exit 1"); tool("\(home)/.local/bin/wt", "exit 0"); tool("\(dir)/first/claude", "exit 0")
    let a = probe()
    check("setup: an old python3 first on the PATH is passed over for a newer one in a folder we know: \(String(describing: a))",
          a?.at["python3"] == "\(home)/.local/bin/python3" && a?.oldPython == "\(dir)/first/python3" && a?.pythonDir == "\(home)/.local/bin")
    check("setup: finds tools on the PATH and in those folders, ignores noisy MOTD lines, and checks sign-in",
          a?.at["wt"] == "\(home)/.local/bin/wt" && a?.at["claude"] == "\(dir)/first/claude" && a?.at["glab"] == "\(dir)/first/glab"
          && a?.auth == ["gh"] && a?.code == "" && a?.at["brew"] != "/fake/brew" && !(a?.arch ?? "").isEmpty)
    check("setup: truncated output with a noisy 'end' line is rejected", SetupFacts("end of motd\nos Darwin\n") == nil && SetupFacts("GLSETUP end yes\n") == nil)
    tool("\(dir)/first/python3", "exit 0")
    let bare = probe()
    check("setup: a good python3 on the PATH needs no folder", bare?.pythonDir == "" && bare?.at["python3"] == "\(dir)/first/python3" && bare?.oldPython == "")
    func code(_ make: () -> Void) -> String? { try? fm.removeItem(atPath: skill); make(); return probe()?.code }
    let copy = { tool(skill + "/scripts/greenlight.py", "") }
    try? fm.createDirectory(atPath: home + "/.claude/skills", withIntermediateDirectories: true)
    let kinds = [code(copy), code { copy(); try? fm.createDirectory(atPath: skill + "/.git", withIntermediateDirectories: true) },
                 code { tool(skill + "/notes.txt", "") },
                 code { try? fm.createSymbolicLink(atPath: skill, withDestinationPath: home + "/.greenlight/code/current") },
                 code { try? fm.createSymbolicLink(atPath: skill, withDestinationPath: "/private" + home + "/.greenlight/code/current") },
                 code { try? fm.createSymbolicLink(atPath: skill, withDestinationPath: "/other/project/code/current") },
                 code { try? fm.createSymbolicLink(atPath: skill, withDestinationPath: home + "/gone") }]
    check("setup: tells a copy, a checkout, something else, unrelated /code/current links, and its own unfinished install apart: \(kinds)",
          kinds == ["copy", "git", "other", "", "", "other", "other"])
    // On Linux, a dangling /private-prefixed link is NOT treated as Greenlight's unfinished install
    tool("\(dir)/first/uname", "if [ \"$1\" = -s ]; then echo Linux; else echo x86_64; fi")
    let linuxPriv = code { try? fm.createSymbolicLink(atPath: skill, withDestinationPath: "/private" + home + "/.greenlight/code/current") }
    let linuxCanon = code { try? fm.createSymbolicLink(atPath: skill, withDestinationPath: home + "/.greenlight/code/current") }
    try? fm.removeItem(atPath: "\(dir)/first/uname")
    check("setup: Linux rejects /private-prefixed dangling links while keeping canonical ones", linuxPriv == "other" && linuxCanon == "")

    func facts(_ s: String) -> SetupFacts {
        let tagged = s.split(separator: "\n", omittingEmptySubsequences: true).map { SetupFacts.tag + $0 }.joined(separator: "\n")
        return SetupFacts(tagged + "\n\(SetupFacts.tag)end yes")!
    }
    let mac = facts("os Darwin\narch arm64"), ready = "python3 /opt/homebrew/bin/python3\ntmux /opt/homebrew/bin/tmux\ngit /usr/bin/git\nwt /opt/homebrew/bin/wt\ngh /opt/homebrew/bin/gh\nclaude /x/claude"
    check("setup: a new Apple Silicon Mac gets Homebrew, the tools, an agent, then the sign-in: \(mac.command)",
          mac.command.components(separatedBy: " &&\n") == ["/bin/bash -c \"$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)\"",
              "/opt/homebrew/bin/brew install python tmux git worktrunk gh", "curl -fsSL https://claude.ai/install.sh | bash", "/opt/homebrew/bin/gh auth login"]
          && mac.rows.allSatisfy { !$0.ok })
    let intel = facts("os Darwin\narch x86_64")
    check("setup: an Intel Mac without Homebrew uses /usr/local/bin: \(intel.command)",
          intel.command.contains("/usr/local/bin/brew install python tmux git worktrunk gh") && intel.command.hasSuffix("/usr/local/bin/gh auth login"))
    let spaced = facts("os Darwin\nbrew /opt/my tools/bin/brew\nglab /tmp/a'b;id/glab")
    check("setup: tool paths with spaces or shell metacharacters are quoted: \(spaced.command)",
          spaced.command.contains("'/opt/my tools/bin/brew' install ") && spaced.command.hasSuffix("'/tmp/a'\\''b;id/glab' auth login"))
    let most = facts("os Darwin\nbrew /b/brew\n\(ready)"), all = facts("os Darwin\n\(ready)\nauth gh")
    check("setup: only what's missing is asked for", most.command == "/opt/homebrew/bin/gh auth login" && all.command.isEmpty && all.rows.allSatisfy(\.ok))
    let ubuntu = facts("os Linux\napt yes\noldpython /usr/bin/python3\ngit /usr/bin/git\nglab /usr/bin/glab\nauth glab\ncodex /x/codex")
    check("setup: an Ubuntu with an old Python gets uv's: \(ubuntu.command)", ubuntu.command.components(separatedBy: " &&\n") == [
        "sudo apt-get update", "sudo apt-get install -y curl xz-utils tmux", "curl -LsSf https://astral.sh/uv/install.sh | sh", "~/.local/bin/uv python install 3.13 --default",
        "curl -LsSf https://github.com/max-sixty/worktrunk/releases/latest/download/worktrunk-installer.sh | sh"])
    let strippedApt = facts("os Linux\napt yes\ngit /usr/bin/git\ntmux /usr/bin/tmux\ngh /usr/bin/gh\nauth gh\nclaude /x/claude\nwt /x/wt")
    check("setup: a stripped apt host with no initial Python still installs 3.13 via uv: \(strippedApt.command)",
          strippedApt.command.contains("~/.local/bin/uv python install 3.13 --default") && !strippedApt.command.contains("apt-get install -y curl xz-utils python3"))
    check("setup: no commands for a package manager we don't know", facts("os Linux").command.isEmpty)

    setPythonDir("", on: "local"); setLocalPythonPath("")
    let run = "python3 \(shellPath(greenlightCode))/scripts/dash.py stream"
    func waits(_ cmd: String, _ there: [String], server: String = "local", bundled: Bool = true) -> Bool { waitsForSetup(cmd, server: server, bundled: bundled, home: "/h", exists: there.contains) }
    let scripts = (greenlightCode.hasPrefix("~/") ? "/h" + greenlightCode.dropFirst(1) : greenlightCode) + "/scripts/greenlight.py"
    check("setup: before it, this Mac runs none of the scripts, never Apple's stand-in, and doesn't trust unverified ~/.local/bin",
          waits(run, ["/opt/homebrew/bin/python3"]) && waits(run, [scripts]) && waits(run, [scripts, "/h/.local/bin/python3"])
          && waits(run, [], server: "box") && !waits("echo hi", [])
          && !waits(run, [scripts, "/opt/homebrew/bin/python3"]) && !waits(run, [scripts, "/var/db/xcode_select_link"]) && !waits(run, [], bundled: false))
    let apple = "/usr/bin/python3"
    check("setup: Apple's stand-in python3 is never this Mac's Python",
          localPython(exists: [apple].contains) == nil && localPython(exists: [apple, "/var/db/xcode_select_link"].contains) == apple)
    // A bare local Python outside Homebrew/SetupFacts.dirs is persisted for localPython() and waitsForSetup()
    let nonExec = dir + "/nonexec-python3"
    fm.createFile(atPath: nonExec, contents: Data("not executable".utf8), attributes: [.posixPermissions: 0o644])
    check("setup: non-executable files and directories are rejected by isExecutableBinary", !isExecutableBinary(nonExec) && !isExecutableBinary(dir))
    let localUi = SetupState()
    localUi.executor = MockExecutor { _, _, _ in RPCResult(stdout: "\(SetupFacts.tag)os Darwin\n\(SetupFacts.tag)python3 /h/.pyenv/shims/python3\n\(SetupFacts.tag)bare yes\n\(SetupFacts.tag)end yes\n", exitCode: 0) }
    localUi.check(on: "local")
    check("setup: a bare local Python keeps localPythonPath without adding PATH=, unblocks waitsForSetup, and wins in localPython",
          pythonDir(on: "local").isEmpty && localPythonPath() == "/h/.pyenv/shims/python3"
          && localPython(exists: ["/h/.pyenv/shims/python3", apple, "/var/db/xcode_select_link"].contains) == "/h/.pyenv/shims/python3"
          && !waits(run, [scripts, "/h/.pyenv/shims/python3"]))
    // Persisted ~/ path expands relative to home in localPython
    setLocalPythonPath("~/.pyenv/shims/python3")
    check("setup: localPython expands ~/ against home", localPython(home: "/h", exists: ["/h/.pyenv/shims/python3"].contains) == "/h/.pyenv/shims/python3")
    // Persisted /usr/bin/python3 still respects appleTools() if Command Line Tools are later removed
    setLocalPythonPath(apple)
    check("setup: persisted /usr/bin/python3 is rejected once Command Line Tools are absent",
          localPython(exists: [apple].contains) == nil && waits(run, [scripts, apple]))
    // Negative probe clears stale localPythonPath
    localUi.executor = MockExecutor { _, _, _ in RPCResult(stdout: "\(SetupFacts.tag)os Darwin\n\(SetupFacts.tag)oldpython /usr/bin/python3\n\(SetupFacts.tag)end yes\n", exitCode: 0) }
    localUi.check(on: "local")
    check("setup: a completed probe with no qualifying Python clears stale localPythonPath", localPythonPath().isEmpty && pythonDir(on: "local").isEmpty)
    check("setup: a download has to move out of Downloads, a disk image or macOS's own copy of it",
          misplaced("/h/Downloads/Greenlight.app", readOnly: false, home: "/h") && misplaced("/Volumes/Greenlight/Greenlight.app", readOnly: true, home: "/h")
          && misplaced("/private/var/folders/x/AppTranslocation/y/d/Greenlight.app", readOnly: false, home: "/h")
          && !misplaced("/Applications/Greenlight.app", readOnly: false, home: "/h") && !misplaced("/h/Applications/Greenlight.app", readOnly: false, home: "/h"))

    let ui = SetupState(), archive = dir + "/backend.tar.gz"
    fm.createFile(atPath: archive, contents: Data("tar".utf8))
    ui.archive = URL(fileURLWithPath: archive)
    var reply = RPCResult(stdout: "", stderrTail: "timed out", exitCode: 255)
    let ex = MockExecutor { _, _, _ in reply }
    ui.executor = ex
    ui.check(on: "box")
    check("setup: a host that doesn't answer says so, and nothing can be installed", ui.error.contains("box") && ui.detail == "timed out" && !ui.canInstall)
    // Nonzero exit with plausible stdout still fails check
    reply = RPCResult(stdout: "\(SetupFacts.tag)os Linux\n\(SetupFacts.tag)end yes\n", stderrTail: "ssh died", exitCode: 255)
    ui.check(on: "box")
    check("setup: a nonzero exit is rejected even with valid probe lines", ui.facts == nil && ui.detail == "ssh died")
    reply = RPCResult(stdout: "\(SetupFacts.tag)os Linux\n\(SetupFacts.tag)python3 /o p/bin/python3\n\(SetupFacts.tag)end yes\n", exitCode: 0)
    ui.activated(after: -1)
    check("setup: coming back asks a host that didn't answer again", ui.error.isEmpty && ui.facts != nil)
    check("setup: later commands there use the Python it found: \(pyCmd(on: "box"))", ui.canInstall && pyCmd(on: "box").contains(" PATH='/o p/bin':\"$PATH\" python3 ") && !pyCmd(on: "other").contains(" PATH="))
    // Missing archive reports a clear error instead of silently returning
    ui.archive = URL(fileURLWithPath: dir + "/missing.tar.gz")
    ex.reset(); ui.install()
    check("setup: an unreadable archive reports an error instead of doing nothing", !ui.error.isEmpty && !ui.detail.isEmpty && ex.calls.isEmpty)
    ui.archive = URL(fileURLWithPath: archive)
    // Nonzero exit on install with {"ok": true} fails instead of reaching .done
    reply = RPCResult(stdout: "{\"ok\": true}\n", stderrTail: "killed", exitCode: 1)
    ui.install()
    check("setup: nonzero exit on install is rejected even if stdout had ok:true", ui.stage == .check && ui.detail == "killed")
    // Empty detail produces no trailing ": "
    reply = RPCResult(stdout: "{\"ok\": false, \"reason\": \"crashed\", \"detail\": \"\"}\n", exitCode: 0)
    ui.install()
    check("setup: empty detail has no trailing colon", ui.stage == .check && ui.detail == "crashed")
    reply = RPCResult(stdout: "{\"ok\": false, \"reason\": \"smoke_failed\", \"detail\": \"boom\"}\n", exitCode: 0)
    ui.install()
    check("setup: an install that's refused says why, and can be tried again", ui.stage == .check && ui.detail == "smoke_failed: boom" && ui.canInstall
          && ex.calls.last?.stdin == Data("tar".utf8).base64EncodedString() && ex.calls.last?.remote.contains("PATH='/o p/bin'") == true)
    ex.reset(); ui.activated(after: -1)
    check("setup: coming back leaves an install's error up to be read", ui.detail == "smoke_failed: boom" && ex.calls.isEmpty)
    reply = RPCResult(stdout: "noise\n{\"ok\": true, \"current\": \"main-1-abcdef0\"}\n", exitCode: 0)
    ui.install()
    check("setup: installed", ui.stage == .done && ui.error.isEmpty)
    // Completed negative probe clears stale pythonDir on remote host
    reply = RPCResult(stdout: "\(SetupFacts.tag)os Linux\n\(SetupFacts.tag)oldpython /usr/bin/python3\n\(SetupFacts.tag)end yes\n", exitCode: 0)
    ui.stage = .check; ui.check(on: "box")
    check("setup: a negative probe clears stale pythonDir on remote host", !pyCmd(on: "box").contains(" PATH="))
    reply = RPCResult(stdout: "\(SetupFacts.tag)os Linux\n\(SetupFacts.tag)code git\n\(SetupFacts.tag)python3 /usr/bin/python3\n\(SetupFacts.tag)bare yes\n\(SetupFacts.tag)end yes\n", exitCode: 0)
    ui.stage = .check; ui.check(on: "box"); ex.reset(); ui.install()
    check("setup: a checkout is never installed over, and a good plain python3 clears the folder", !ui.canInstall && ex.calls.isEmpty && !pyCmd(on: "box").contains(" PATH="))

    // Hanging probe process times out, terminates child, clears busy, and calls then(nil)
    final class HangingExecutor: RemoteExecutor {
        var proc: Process?
        func run(_ remote: String, on h: String, stdin: String, mux: Bool, onFinish: @escaping (RPCResult) -> Void) -> Process {
            let p = Process(); p.executableURL = URL(fileURLWithPath: "/bin/sleep"); p.arguments = ["30"]
            try? p.run(); proc = p
            return p
        }
        func stream(_ remote: String, on h: String, stdin: String, mux: Bool, keepStdin: Bool, onReplace: ((Process) -> Void)?,
                    onLine: @escaping (String) -> Void, onFinish: @escaping (RPCResult) -> Void) -> Process {
            run(remote, on: h, stdin: stdin, mux: mux, onFinish: onFinish)
        }
    }
    let hung = SetupState(), hex = HangingExecutor()
    hung.executor = hex; hung.checkDeadline = 0.25
    var gotNil = false
    hung.check(on: "box") { gotNil = ($0 == nil) }
    let deadline = Date().addingTimeInterval(3)
    while (!hung.busy.isEmpty || hex.proc?.isRunning == true) && Date() < deadline { RunLoop.current.run(until: Date().addingTimeInterval(0.05)) }
    let killed = hex.proc?.isRunning == false && hex.proc?.terminationReason == .uncaughtSignal
    if let p = hex.proc, p.isRunning { p.terminate(); p.waitUntilExit() }
    check("setup: a hanging probe times out, terminates the child within deadline, and clears busy",
          hung.busy.isEmpty && gotNil && hung.detail.contains("Timed out") && killed)
    // Dropping a SetupState mid-probe terminates its active child in deinit
    let dex = HangingExecutor()
    weak var weakState: SetupState?
    do {
        let dropped = SetupState(); weakState = dropped
        dropped.executor = dex; dropped.checkDeadline = 30
        dropped.check(on: "box")
    }
    let deinitDeadline = Date().addingTimeInterval(3)
    while dex.proc?.isRunning == true && Date() < deinitDeadline { RunLoop.current.run(until: Date().addingTimeInterval(0.05)) }
    let deinitKilled = dex.proc?.isRunning == false && dex.proc?.terminationReason == .uncaughtSignal
    if let p = dex.proc, p.isRunning { p.terminate(); p.waitUntilExit() }
    check("setup: releasing SetupState mid-probe terminates its active child", weakState == nil && deinitKilled)
}
