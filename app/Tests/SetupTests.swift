import Foundation

/// The first install: what a host's probe finds (its sh run for real, in a home of its own), what the screen then asks for, and
/// how an install can end. tests/ssh_loopback.py's --sshtest installs a real one over ssh.
func checkSetup(check: (String, Bool) -> Void) {
    let fm = FileManager.default, dir = fm.temporaryDirectory.appendingPathComponent("greenlight-setuptest-\(getpid())").path
    let home = dir + "/home", skill = home + "/.claude/skills/greenlight"
    defer { try? fm.removeItem(atPath: dir); setPythonDir("", on: "box") }
    func tool(_ path: String, _ body: String) {
        try? fm.createDirectory(atPath: (path as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
        fm.createFile(atPath: path, contents: Data("#!/bin/sh\n\(body)\n".utf8), attributes: [.posixPermissions: 0o755])
    }
    func probe() -> SetupFacts? {
        let r = Subprocess.runBounded(exe: "/usr/bin/env", args: ["-i", "HOME=\(home)", "PATH=\(dir)/first:/usr/bin:/bin", "/bin/sh", "-c",
            "echo 'motd: welcome'; " + SetupFacts.script(code: "~/.claude/skills/greenlight")], timeout: 30)
        return SetupFacts(r.stdout)
    }
    tool("\(dir)/first/python3", "exit 1"); tool("\(home)/.local/bin/python3", "exit 0")
    tool("\(home)/.local/bin/gh", "exit 0"); tool("\(dir)/first/glab", "exit 1"); tool("\(home)/.local/bin/wt", "exit 0"); tool("\(dir)/first/claude", "exit 0")
    let a = probe()
    check("setup: an old python3 first on the PATH is passed over for a newer one in a folder we know: \(String(describing: a))",
          a?.at["python3"] == "\(home)/.local/bin/python3" && a?.oldPython == "\(dir)/first/python3" && a?.pythonDir == "\(home)/.local/bin")
    check("setup: finds tools on the PATH and in those folders, and who's signed in",
          a?.at["wt"] == "\(home)/.local/bin/wt" && a?.at["claude"] == "\(dir)/first/claude" && a?.at["glab"] == "\(dir)/first/glab" && a?.auth == ["gh"] && a?.code == "")
    tool("\(dir)/first/python3", "exit 0")
    let bare = probe()
    check("setup: a good python3 on the PATH needs no folder", bare?.pythonDir == "" && bare?.at["python3"] == "\(dir)/first/python3" && bare?.oldPython == "")
    func code(_ make: () -> Void) -> String? { try? fm.removeItem(atPath: skill); make(); return probe()?.code }
    let copy = { tool(skill + "/scripts/greenlight.py", "") }
    try? fm.createDirectory(atPath: home + "/.claude/skills", withIntermediateDirectories: true)
    let kinds = [code(copy), code { copy(); try? fm.createDirectory(atPath: skill + "/.git", withIntermediateDirectories: true) },
                 code { tool(skill + "/notes.txt", "") }, code { try? fm.createSymbolicLink(atPath: skill, withDestinationPath: home + "/.greenlight/code/current") },
                 code { try? fm.createSymbolicLink(atPath: skill, withDestinationPath: home + "/gone") }]
    check("setup: tells a copy, a checkout, something else, and its own unfinished install apart: \(kinds)", kinds == ["copy", "git", "other", "", "other"])

    func facts(_ s: String) -> SetupFacts { SetupFacts(s + "\nend yes")! }
    let mac = facts("os Darwin"), ready = "python3 /opt/homebrew/bin/python3\ntmux /opt/homebrew/bin/tmux\ngit /usr/bin/git\nwt /opt/homebrew/bin/wt\ngh /opt/homebrew/bin/gh\nclaude /x/claude"
    check("setup: a new Mac gets Homebrew, the tools, an agent, then the sign-in: \(mac.command)",
          mac.command.components(separatedBy: " &&\n") == ["/bin/bash -c \"$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)\"",
              "/opt/homebrew/bin/brew install python tmux git worktrunk gh", "curl -fsSL https://claude.ai/install.sh | bash", "/opt/homebrew/bin/gh auth login"]
          && mac.rows.allSatisfy { !$0.ok })
    let most = facts("os Darwin\nbrew /b/brew\n\(ready)"), all = facts("os Darwin\n\(ready)\nauth gh")
    check("setup: only what's missing is asked for", most.command == "/opt/homebrew/bin/gh auth login" && all.command.isEmpty && all.rows.allSatisfy(\.ok))
    let ubuntu = facts("os Linux\napt yes\noldpython /usr/bin/python3\ngit /usr/bin/git\nglab /usr/bin/glab\nauth glab\ncodex /x/codex")
    check("setup: an Ubuntu with an old Python gets uv's: \(ubuntu.command)", ubuntu.command.components(separatedBy: " &&\n") == [
        "sudo apt-get update", "sudo apt-get install -y curl xz-utils tmux", "curl -LsSf https://astral.sh/uv/install.sh | sh", "~/.local/bin/uv python install 3.13 --default",
        "curl -LsSf https://github.com/max-sixty/worktrunk/releases/latest/download/worktrunk-installer.sh | sh"])
    check("setup: no commands for a package manager we don't know", facts("os Linux").command.isEmpty)

    let run = "python3 \(shellPath(greenlightCode))/scripts/dash.py stream"
    func waits(_ cmd: String, _ there: [String], server: String = "local", bundled: Bool = true) -> Bool { waitsForSetup(cmd, server: server, bundled: bundled, home: "/h", exists: there.contains) }
    let scripts = (greenlightCode.hasPrefix("~/") ? "/h" + greenlightCode.dropFirst(1) : greenlightCode) + "/scripts/greenlight.py"
    check("setup: before it, this Mac runs none of the scripts, and never Apple's stand-in python3",
          waits(run, ["/opt/homebrew/bin/python3"]) && waits(run, [scripts]) && waits(run, [], server: "box") && !waits("echo hi", [])
          && !waits(run, [scripts, "/opt/homebrew/bin/python3"]) && !waits(run, [scripts, "/var/db/xcode_select_link"]) && !waits(run, [], bundled: false))
    let apple = "/usr/bin/python3"
    check("setup: Apple's stand-in python3 is never this Mac's Python",
          localPython(exists: [apple].contains) == nil && localPython(exists: [apple, "/var/db/xcode_select_link"].contains) == apple)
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
    reply = RPCResult(stdout: "os Linux\npython3 /o p/bin/python3\nend yes\n", exitCode: 0)
    ui.activated(after: -1)
    check("setup: coming back asks a host that didn't answer again", ui.error.isEmpty && ui.facts != nil)
    check("setup: later commands there use the Python it found: \(pyCmd(on: "box"))", ui.canInstall && pyCmd(on: "box").contains(" PATH='/o p/bin':\"$PATH\" python3 ") && !pyCmd(on: "other").contains(" PATH="))
    reply = RPCResult(stdout: "{\"ok\": false, \"reason\": \"smoke_failed\", \"detail\": \"boom\"}\n", exitCode: 0)
    ui.install()
    check("setup: an install that's refused says why, and can be tried again", ui.stage == .check && ui.detail == "smoke_failed: boom" && ui.canInstall
          && ex.calls.last?.stdin == Data("tar".utf8).base64EncodedString() && ex.calls.last?.remote.contains("PATH='/o p/bin'") == true)
    ex.reset(); ui.activated(after: -1)
    check("setup: coming back leaves an install's error up to be read", ui.detail == "smoke_failed: boom" && ex.calls.isEmpty)
    reply = RPCResult(stdout: "noise\n{\"ok\": true, \"current\": \"main-1-abcdef0\"}\n", exitCode: 0)
    ui.install()
    check("setup: installed", ui.stage == .done && ui.error.isEmpty)
    reply = RPCResult(stdout: "os Linux\ncode git\npython3 /usr/bin/python3\nbare yes\nend yes\n", exitCode: 0)
    ui.stage = .check; ui.check(on: "box"); ex.reset(); ui.install()
    check("setup: a checkout is never installed over, and a good plain python3 clears the folder", !ui.canInstall && ex.calls.isEmpty && !pyCmd(on: "box").contains(" PATH="))
}
