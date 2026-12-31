import Foundation

/// The first install: what a host's probe finds (its sh run for real, in a home of its own), what the screen then asks for, and
/// how an install can end. tests/ssh_loopback.py's --sshtest installs a real one over ssh.
func checkSetup(check: (String, Bool) -> Void) {
    let fm = FileManager.default, dir = fm.temporaryDirectory.appendingPathComponent("greenlight-setuptest-\(getpid())").path
    let home = dir + "/home", skill = home + "/.claude/skills/greenlight"
    let savedLocalDir = pythonDir(on: "local"), savedLocalPy = localPythonPath(), savedHost = ud.object(forKey: "host")
    defer {
        try? fm.removeItem(atPath: dir)
        setPythonDir("", on: "box")
        setPythonDir(savedLocalDir, on: "local")
        setLocalPythonPath(savedLocalPy)
        if let savedHost { ud.set(savedHost, forKey: "host") } else { ud.removeObject(forKey: "host") }
    }
    func tool(_ path: String, _ body: String) {
        try? fm.createDirectory(atPath: (path as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
        fm.createFile(atPath: path, contents: Data("#!/bin/sh\n\(body)\n".utf8), attributes: [.posixPermissions: 0o755])
    }
    func probe(authTimeout: Int = 5) -> SetupFacts? {
        let noise = "echo 'motd: welcome'; echo 'end of motd'; echo 'code git'; echo 'auth gh'; echo 'brew /fake/brew'; echo 'git tip'; "
        let r = Subprocess.runBounded(exe: "/usr/bin/env", args: ["-i", "HOME=\(home)", "PATH=\(dir)/first:/usr/bin:/bin", "/bin/sh", "-c",
            noise + SetupFacts.script(code: "~/.claude/skills/greenlight", home: "~/.greenlight", authTimeout: authTimeout)], timeout: 30)
        return r.exitCode == 0 ? SetupFacts(r.stdout) : nil
    }
    tool("\(dir)/first/python3", "exit 1"); tool("\(home)/.local/bin/python3", "exit 0")
    tool("\(home)/.local/bin/gh", "exit 0"); tool("\(dir)/first/glab", "exit 1"); tool("\(home)/.local/bin/wt", "exit 0"); tool("\(dir)/first/claude", "exit 0")
    // one this machine doesn't have in a system folder, which is searched before the Node ones
    let viaNvm = SetupFacts.agents.keys.sorted().first { a in a != "claude" && !SetupFacts.dirs.contains { $0.hasPrefix("/") && fm.isExecutableFile(atPath: "\($0)/\(a)") } }
    if let viaNvm { tool("\(home)/.nvm/versions/node/v22.4.0/bin/\(viaNvm)", "exit 0") }
    let a = probe()
    check("setup: an old python3 first on the PATH is passed over for a newer one in a folder we know: \(String(describing: a))",
          a?.at["python3"] == "\(home)/.local/bin/python3" && a?.oldPython == "\(dir)/first/python3" && a?.pythonDir == "\(home)/.local/bin")
    check("setup: finds tools on the PATH and in those folders, ignores noisy MOTD lines, and checks sign-in",
          a?.at["wt"] == "\(home)/.local/bin/wt" && a?.at["claude"] == "\(dir)/first/claude" && a?.at["glab"] == "\(dir)/first/glab"
          && a?.auth == ["gh"] && a?.slowAuth == [] && a?.code == "" && a?.at["brew"] != "/fake/brew" && !(a?.arch ?? "").isEmpty)
    if let viaNvm {
        check("setup: finds an agent npm installed under nvm (\(viaNvm))", a?.at[viaNvm] == "\(home)/.nvm/versions/node/v22.4.0/bin/\(viaNvm)")
    }
    // no other claude in reach of the probe, so only where this machine has none in a system folder
    if !SetupFacts.dirs.contains(where: { $0.hasPrefix("/") && fm.isExecutableFile(atPath: "\($0)/claude") }) {
        try? fm.removeItem(atPath: "\(dir)/first/claude")
        tool("\(home)/.claude/local/claude", "exit 0")
        let older = probe()
        tool("\(home)/.claude/bin/claude", "exit 0")
        let current = probe()
        tool("\(home)/.npm-global/bin/claude", "exit 0")
        let newer = probe()
        check("setup: finds Claude Code's older install, and any other one before it",
              older?.at["claude"] == "\(home)/.claude/local/claude" && current?.at["claude"] == "\(home)/.claude/bin/claude"
              && newer?.at["claude"] == "\(home)/.npm-global/bin/claude")
        try? fm.removeItem(atPath: home + "/.claude/local"); try? fm.removeItem(atPath: home + "/.claude/bin"); try? fm.removeItem(atPath: home + "/.npm-global")
        tool("\(dir)/first/claude", "exit 0")
    }
    // A hanging glab (normal sleep) is cut off by authTimeout while gh and python3 still report cleanly, and its child sleep exits
    let childPidFile = "\(dir)/glab-child.pid"
    tool("\(dir)/first/glab", "sleep 30 & echo $! > \(shellQuote(childPidFile)); wait")
    let tHang0 = Date()
    let hangGlab = probe(authTimeout: 1)
    let hangGlabSecs = Date().timeIntervalSince(tHang0)
    let childPid = (try? String(contentsOfFile: childPidFile, encoding: .utf8)).flatMap { Int32($0.trimmingCharacters(in: .whitespacesAndNewlines)) }
    let childGone = childPid.map { pid in
        let end = Date().addingTimeInterval(1)
        while kill(pid, 0) == 0 && Date() < end { RunLoop.current.run(until: Date().addingTimeInterval(0.05)) }
        return kill(pid, 0) != 0
    } ?? false
    check("setup: a hanging glab is bounded, its child exits, and gh + python3 still report: \(String(describing: hangGlab)) (\(hangGlabSecs)s, childPid=\(String(describing: childPid)))",
          hangGlabSecs < 8 && childGone && hangGlab?.at["python3"] == "\(home)/.local/bin/python3" && hangGlab?.at["glab"] == "\(dir)/first/glab"
          && hangGlab?.auth == ["gh"] && hangGlab?.slowAuth == ["glab"]
          && hangGlab?.rows.first(where: { $0.id == "auth" })?.ok == true)
    // A hanging gh on the first loop iteration does not prevent glab from succeeding on the second
    tool("\(home)/.local/bin/gh", "sleep 30")
    tool("\(dir)/first/glab", "exit 0")
    let tGh0 = Date()
    let hangGh = probe(authTimeout: 1)
    check("setup: a hanging gh is bounded while glab still signs in: \(String(describing: hangGh))",
          Date().timeIntervalSince(tGh0) < 8 && hangGh?.auth == ["glab"] && hangGh?.slowAuth == ["gh"]
          && hangGh?.rows.first(where: { $0.id == "auth" })?.ok == true)
    // A SIGTERM-ignoring hanging glab with a deterministic failing gh stub (never falling through to host gh) still finishes via SIGKILL,
    // reports python3, marks auth Timed out, and suggests auth login for the CLI that answered not-signed-in
    tool("\(home)/.local/bin/gh", "exit 1")
    tool("\(dir)/first/glab", "trap '' TERM; sleep 30")
    let tKill0 = Date()
    let hangOnly = probe(authTimeout: 1)
    let hangOnlySecs = Date().timeIntervalSince(tKill0)
    let authRow = hangOnly?.rows.first(where: { $0.id == "auth" })
    check("setup: a SIGTERM-ignoring hanging glab is SIGKILLed and reports python3 with Timed out auth: \(String(describing: hangOnly)) (\(hangOnlySecs)s)",
          hangOnlySecs < 8 && hangOnly?.at["python3"] == "\(home)/.local/bin/python3" && hangOnly?.at["glab"] == "\(dir)/first/glab"
          && hangOnly?.auth == [] && hangOnly?.slowAuth == ["glab"]
          && authRow?.ok == false && authRow?.lack == "Timed out" && (authRow?.detail.contains("glab") == true)
          && (hangOnly?.command.contains("gh auth login") == true))
    // When every installed forge CLI times out, command does not ask to log in again
    tool("\(home)/.local/bin/gh", "sleep 30")
    tool("\(dir)/first/glab", "sleep 30")
    let tBoth0 = Date()
    let hangAll = probe(authTimeout: 1)
    let bothRow = hangAll?.rows.first(where: { $0.id == "auth" })
    check("setup: when both gh and glab hang, both report Timed out and command omits auth login: \(String(describing: hangAll))",
          Date().timeIntervalSince(tBoth0) < 10 && hangAll?.auth == [] && hangAll?.slowAuth == ["gh", "glab"]
          && bothRow?.ok == false && bothRow?.lack == "Timed out" && (bothRow?.detail.contains("gh and glab didn’t answer in time") == true)
          && !(hangAll?.command.contains("auth login") ?? true))
    tool("\(home)/.local/bin/gh", "exit 0"); tool("\(dir)/first/glab", "exit 1")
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
                 code { try? fm.createSymbolicLink(atPath: skill, withDestinationPath: home + "/gone") },
                 code { tool(home + "/mine/scripts/greenlight.py", ""); try? fm.createSymbolicLink(atPath: skill, withDestinationPath: home + "/mine") },
                 code { tool(home + "/theirs/code/current/scripts/greenlight.py", ""); try? fm.createSymbolicLink(atPath: skill, withDestinationPath: home + "/theirs/code/current") },
                 code { tool(home + "/.greenlight/code/versions/1/scripts/greenlight.py", ""); try? fm.createSymbolicLink(atPath: home + "/.greenlight/code/current", withDestinationPath: "versions/1")
                        try? fm.createSymbolicLink(atPath: skill, withDestinationPath: home + "/.greenlight/code/current") }]
    check("setup: tells a copy, a checkout, something else, unrelated /code/current links, your own link, and its own install, finished or not, apart: \(kinds)",
          kinds == ["copy", "git", "other", "", "", "other", "other", "link", "link", "versions"])
    try? fm.removeItem(atPath: home + "/.greenlight/code/current")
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
    // Clean apt Linux host installs gh from GitHub's official apt repo, never bare `apt-get install -y ... gh`
    let cleanApt = facts("os Linux\napt yes")
    let cleanSteps = cleanApt.command.components(separatedBy: " &&\n")
    check("setup: clean apt Linux host adds GitHub's official apt repo before installing gh instead of bare apt-get install gh: \(cleanApt.command)",
          cleanSteps.contains("sudo apt-get install -y curl xz-utils tmux git")
          && !cleanSteps.contains(where: { $0.contains("curl xz-utils") && $0.contains(" gh") })
          && cleanApt.command.contains("https://cli.github.com/packages/githubcli-archive-keyring.gpg")
          && cleanApt.command.contains("https://cli.github.com/packages stable main")
          && cleanSteps.contains("sudo apt-get install -y gh")
          && cleanSteps.last == "gh auth login")
    // Version checks via real probe(): old gh (< 2.48), old wt (< 0.35 on stderr), old glab (< 1.37) are flagged as Too old
    tool("\(home)/.local/bin/gh", "if [ \"$1\" = --version ]; then echo 'gh version 2.45.0 (2024-03-04)'; exit 0; fi; exit 0")
    tool("\(home)/.local/bin/wt", "if [ \"$1\" = --version ]; then echo 'wt 0.34.1' >&2; exit 0; fi; exit 0")
    tool("\(dir)/first/glab", "if [ \"$1\" = --version ]; then echo 'glab version 1.36.0 (2024-01-01)'; exit 0; fi; exit 1")
    let oldProbed = probe()
    let oldAuthRow = oldProbed?.rows.first(where: { $0.id == "auth" })
    let oldWtRow = oldProbed?.rows.first(where: { $0.id == "wt" })
    check("setup: probe catches old gh (< 2.48) and old wt (< 0.35 on stderr) as Too old instead of green Ready: \(String(describing: oldProbed))",
          oldAuthRow?.ok == false && oldAuthRow?.lack == "Too old" && (oldAuthRow?.detail.hasPrefix("gh 2.45.0 is older than 2.48") == true)
          && oldWtRow?.ok == false && oldWtRow?.lack == "Too old" && (oldWtRow?.detail.hasPrefix("wt 0.34.1 is older than 0.35") == true))
    // Current versions (>= 2.48, >= 0.35, >= 1.37) pass probe cleanly
    tool("\(home)/.local/bin/gh", "if [ \"$1\" = --version ]; then echo 'gh version 2.48.0 (2024-04-17)'; exit 0; fi; exit 0")
    tool("\(home)/.local/bin/wt", "if [ \"$1\" = --version ]; then echo 'wt 0.35.0'; exit 0; fi; exit 0")
    tool("\(dir)/first/glab", "if [ \"$1\" = --version ]; then echo 'glab version 1.37.0'; exit 0; fi; exit 1")
    let okProbed = probe()
    check("setup: probe accepts current gh (2.48.0) and wt (0.35.0) as Ready: \(String(describing: okProbed))",
          okProbed?.rows.first(where: { $0.id == "auth" })?.ok == true
          && okProbed?.rows.first(where: { $0.id == "wt" })?.ok == true)
    // Print-then-hang --version is bounded by watchdog AND still catches an outdated version instead of reporting Ready
    tool("\(home)/.local/bin/wt", "if [ \"$1\" = --version ]; then echo 'wt 0.34.1' >&2; sleep 30; fi; exit 0")
    let tHangVer = Date()
    let hangVerProbed = probe(authTimeout: 1)
    let hangWtRow = hangVerProbed?.rows.first(where: { $0.id == "wt" })
    check("setup: --version print-then-hang is bounded and still flags Too old: \(String(describing: hangWtRow))",
          Date().timeIntervalSince(tHangVer) < 8 && hangWtRow?.ok == false && hangWtRow?.lack == "Too old" && (hangWtRow?.detail.contains("0.34.1") == true))
    // Real Cellar symlink probe distinguishes Homebrew-owned binaries from manual ones in the same directory on Darwin
    let fakeBrewBin = dir + "/fakebrew/bin", fakeCellar = dir + "/fakebrew/Cellar/gh/2.45.0/bin"
    tool("\(fakeCellar)/gh", "if [ \"$1\" = --version ]; then echo 'gh version 2.45.0'; exit 0; fi; exit 0")
    try? fm.createDirectory(atPath: fakeBrewBin, withIntermediateDirectories: true)
    try? fm.createSymbolicLink(atPath: "\(fakeBrewBin)/gh", withDestinationPath: "../Cellar/gh/2.45.0/bin/gh")
    tool("\(fakeBrewBin)/wt", "if [ \"$1\" = --version ]; then echo 'wt 0.34.0'; exit 0; fi; exit 0")
    let brewProbeRes = Subprocess.runBounded(exe: "/usr/bin/env", args: ["-i", "HOME=\(home)", "PATH=\(fakeBrewBin):\(dir)/first:/usr/bin:/bin", "/bin/sh", "-c",
        SetupFacts.script(code: "~/.claude/skills/greenlight", home: "~/.greenlight", authTimeout: 2)], timeout: 20)
    let brewProbed = brewProbeRes.exitCode == 0 ? SetupFacts(brewProbeRes.stdout) : nil
    check("setup: probe marks Cellar-symlinked binaries brewOwned and leaves manual binaries in the same bin dir unowned: \(String(describing: brewProbed?.brewOwned))",
          brewProbed?.os != "Darwin" || (brewProbed?.brewOwned.contains("gh") == true && brewProbed?.brewOwned.contains("wt") == false))
    // Executable shell check of generated apt keyring subshell (cleans up mktemp on failure) and github-cli.list chmod under umask 077
    do {
        let aptDir = dir + "/apt-exec", stubBin = aptDir + "/bin", tmpExec = aptDir + "/tmp"
        try? fm.createDirectory(atPath: stubBin, withIntermediateDirectories: true)
        try? fm.createDirectory(atPath: tmpExec, withIntermediateDirectories: true)
        try? fm.createDirectory(atPath: aptDir + "/keyrings", withIntermediateDirectories: true)
        try? fm.createDirectory(atPath: aptDir + "/sources.list.d", withIntermediateDirectories: true)
        tool("\(stubBin)/sudo", "exec \"$@\"")
        tool("\(stubBin)/dpkg", "echo amd64")
        let cleanStepsList = cleanApt.command.components(separatedBy: " &&\n")
        let rawKeyringStep = cleanStepsList.first { $0.contains("githubcli-archive-keyring.gpg") && $0.contains("mktemp") } ?? ""
        let rawListStep = cleanStepsList.first { $0.contains("github-cli.list") } ?? ""
        let keyringStep = rawKeyringStep.replacingOccurrences(of: "/etc/apt", with: aptDir)
        let listStep = rawListStep.replacingOccurrences(of: "/etc/apt", with: aptDir)
        // Failure path: curl exits 22 -> step exits non-zero and trap deletes mktemp file
        tool("\(stubBin)/curl", "exit 22")
        let failRes = Subprocess.runBounded(exe: "/usr/bin/env", args: ["-i", "PATH=\(stubBin):/usr/bin:/bin", "TMPDIR=\(tmpExec)", "/bin/sh", "-c", keyringStep], timeout: 10)
        let leftoverFail = (try? fm.contentsOfDirectory(atPath: tmpExec)) ?? ["err"]
        // Success path under umask 077: keyring is 0644 and github-cli.list is world-readable (go+r)
        tool("\(stubBin)/curl", "out=''; while [ $# -gt 0 ]; do if [ \"$1\" = -o ]; then out=$2; shift 2; else shift; fi; done; printf 'KEY' > \"$out\"")
        let okRes = Subprocess.runBounded(exe: "/usr/bin/env", args: ["-i", "PATH=\(stubBin):/usr/bin:/bin", "TMPDIR=\(tmpExec)", "/bin/sh", "-c", "umask 077 && \(keyringStep) && \(listStep)"], timeout: 10)
        let leftoverOk = (try? fm.contentsOfDirectory(atPath: tmpExec)) ?? ["err"]
        let listPerms = ((try? fm.attributesOfItem(atPath: aptDir + "/sources.list.d/github-cli.list")[.posixPermissions] as? NSNumber)?.intValue ?? 0) & 0o777
        let keyPerms = ((try? fm.attributesOfItem(atPath: aptDir + "/keyrings/githubcli-archive-keyring.gpg")[.posixPermissions] as? NSNumber)?.intValue ?? 0) & 0o777
        check("setup: generated apt keyring subshell cleans mktemp on failure and sets readable permissions under umask 077: fail=\(failRes.exitCode) leftover=\(leftoverFail) ok=\(okRes.exitCode) key=\(String(keyPerms, radix: 8)) list=\(String(listPerms, radix: 8))",
              !rawKeyringStep.isEmpty && !rawListStep.isEmpty
              && failRes.exitCode != 0 && leftoverFail.isEmpty
              && okRes.exitCode == 0 && leftoverOk.isEmpty
              && keyPerms == 0o644 && (listPerms & 0o044) == 0o044)
    }
    // Outdated apt /usr/bin/gh on Ubuntu 24.04 (signed in or not) upgrades via GitHub's official apt repo; skips auth login if already signed in
    let aptReady = "python3 /usr/bin/python3\ntmux /usr/bin/tmux\ngit /usr/bin/git\nwt /h/.local/bin/wt\ngh /usr/bin/gh\nclaude /x/claude"
    let oldAptGhSigned = facts("os Linux\napt yes\n\(aptReady)\nver gh 2.45.0\nauth gh")
    let oldAptGhUnsigned = facts("os Linux\napt yes\n\(aptReady)\nver gh 2.45.0")
    check("setup: apt host with old /usr/bin/gh 2.45.0 flags Too old and emits GitHub apt repo upgrade (omitting auth login when signed in): \(oldAptGhSigned.command) | \(oldAptGhUnsigned.command)",
          oldAptGhSigned.rows.first(where: { $0.id == "auth" })?.ok == false
          && oldAptGhSigned.rows.first(where: { $0.id == "auth" })?.lack == "Too old"
          && oldAptGhSigned.command.contains("https://cli.github.com/packages/githubcli-archive-keyring.gpg")
          && oldAptGhSigned.command.contains("sudo chmod go+r /etc/apt/sources.list.d/github-cli.list")
          && oldAptGhSigned.command.contains("sudo apt-get install -y gh")
          && !oldAptGhSigned.command.contains("auth login")
          && oldAptGhSigned.manualUpgrades.isEmpty
          && oldAptGhUnsigned.command.contains("https://cli.github.com/packages/githubcli-archive-keyring.gpg")
          && oldAptGhUnsigned.command.hasSuffix("/usr/bin/gh auth login"))
    // Apt host with only old glab (< 1.37), shadowed ~/.local/bin/gh, cargo wt, or multiple manual tools guides cleanly without dead-ends
    let oldAptGlabOnly = facts("os Linux\napt yes\npython3 /usr/bin/python3\ntmux /usr/bin/tmux\ngit /usr/bin/git\nwt /h/.local/bin/wt\nglab /usr/bin/glab\nver glab 1.36.0\nauth glab\nclaude /x/claude")
    let oldAptShadowGh = facts("os Linux\napt yes\npython3 /usr/bin/python3\ntmux /usr/bin/tmux\ngit /usr/bin/git\nwt /h/.local/bin/wt\ngh /h/.local/bin/gh\nver gh 2.45.0\nauth gh\nclaude /x/claude")
    let oldAptLocalWt = facts("os Linux\napt yes\n\(aptReady)\nver wt 0.34.1\nauth gh")
    let oldAptCargoWt = facts("os Linux\napt yes\npython3 /usr/bin/python3\ntmux /usr/bin/tmux\ngit /usr/bin/git\nwt /h/.cargo/bin/wt\ngh /usr/bin/gh\nver wt 0.34.1\nauth gh\nclaude /x/claude")
    let oldAptMultiManual = facts("os Linux\napt yes\npython3 /usr/bin/python3\ntmux /usr/bin/tmux\ngit /usr/bin/git\nwt /h/.cargo/bin/wt\ngh /h/.local/bin/gh\nglab /usr/bin/glab\nver wt 0.34.1\nver gh 2.45.0\nver glab 1.36.0\nclaude /x/claude")
    check("setup: apt host handles old glab, shadowed gh, local wt, cargo wt, and multi-tool guidance cleanly: glab=\(oldAptGlabOnly.manualUpgradeNote) multi=\(oldAptMultiManual.manualUpgradeNote)",
          oldAptGlabOnly.rows.first(where: { $0.id == "auth" })?.lack == "Too old"
          && oldAptGlabOnly.command.isEmpty && oldAptGlabOnly.manualUpgrades == ["glab"] && oldAptGlabOnly.manualUpgradeNote.contains("/usr/bin/glab")
          && oldAptShadowGh.command.isEmpty && oldAptShadowGh.manualUpgrades == ["gh"] && oldAptShadowGh.manualUpgradeNote.contains("/h/.local/bin/gh")
          && oldAptLocalWt.command.contains("worktrunk-installer.sh") && oldAptLocalWt.manualUpgrades.isEmpty
          && oldAptCargoWt.command.isEmpty && oldAptCargoWt.manualUpgrades == ["wt"] && oldAptCargoWt.manualUpgradeNote.contains("/h/.cargo/bin/wt")
          && oldAptMultiManual.manualUpgradeNote.contains(" or ") && oldAptMultiManual.manualUpgradeNote.contains("them"))
    // Outdated gh/wt/glab on macOS emit brew upgrade only when brewOwned; manual binaries in brew's bin dir (e.g. Intel /usr/local/bin) never emit failing brew upgrade
    let oldMacTools = facts("os Darwin\nbrew /opt/homebrew/bin/brew\n\(ready)\nbrewowned gh\nbrewowned wt\nver gh 2.45.0\nver wt 0.34.0\nauth gh")
    let oldMacGlab = facts("os Darwin\nbrew /opt/homebrew/bin/brew\npython3 /opt/homebrew/bin/python3\ntmux /opt/homebrew/bin/tmux\ngit /usr/bin/git\nwt /opt/homebrew/bin/wt\nglab /opt/homebrew/bin/glab\nbrewowned glab\nver glab 1.36.0\nauth glab\nclaude /x/claude")
    let oldMacNoBrewCargoWt = facts("os Darwin\narch arm64\nwt /h/.cargo/bin/wt\nver wt 0.34.0")
    let oldMacLocalWt = facts("os Darwin\nbrew /opt/homebrew/bin/brew\npython3 /opt/homebrew/bin/python3\ntmux /opt/homebrew/bin/tmux\ngit /usr/bin/git\nwt /h/.local/bin/wt\ngh /opt/homebrew/bin/gh\nver wt 0.34.0\nauth gh\nclaude /x/claude")
    let oldMacNonBrewGh = facts("os Darwin\narch x86_64\nbrew /usr/local/bin/brew\npython3 /usr/local/bin/python3\ntmux /usr/local/bin/tmux\ngit /usr/bin/git\nwt /usr/local/bin/wt\ngh /usr/local/bin/gh\nver gh 2.45.0\nauth gh\nclaude /x/claude")
    let oldGhGoodGlab = facts("os Linux\napt yes\n\(aptReady)\nver gh 2.45.0\nglab /usr/bin/glab\nver glab 1.37.0\nauth glab")
    let numericVer = facts("os Linux\napt yes\n\(aptReady)\nver gh 2.100.0\nver wt 0.100.0\nauth gh")
    check("setup: macOS upgrades only brewOwned tools via brew upgrade, updates ~/.local/bin/wt in place, flags non-brew Intel /usr/local/bin/gh for manual upgrade, and handles 2.100 >= 2.48: \(oldMacTools.command) | \(oldMacNoBrewCargoWt.command)",
          oldMacTools.command == "/opt/homebrew/bin/brew upgrade worktrunk gh" && oldMacTools.manualUpgrades.isEmpty
          && oldMacGlab.rows.first(where: { $0.id == "auth" })?.ok == false
          && oldMacGlab.rows.first(where: { $0.id == "auth" })?.lack == "Too old"
          && oldMacGlab.command == "/opt/homebrew/bin/brew upgrade glab" && oldMacGlab.manualUpgrades.isEmpty
          && !oldMacNoBrewCargoWt.command.contains("brew upgrade") && oldMacNoBrewCargoWt.manualUpgrades == ["wt"] && oldMacNoBrewCargoWt.manualUpgradeNote.contains("/h/.cargo/bin/wt")
          && oldMacLocalWt.command.contains("worktrunk-installer.sh") && !oldMacLocalWt.command.contains("brew upgrade") && oldMacLocalWt.manualUpgrades.isEmpty
          && oldMacNonBrewGh.command.isEmpty && oldMacNonBrewGh.manualUpgrades == ["gh"] && oldMacNonBrewGh.manualUpgradeNote.contains("/usr/local/bin/gh")
          && oldGhGoodGlab.rows.first(where: { $0.id == "auth" })?.ok == true
          && oldGhGoodGlab.command.isEmpty && oldGhGoodGlab.manualUpgrades.isEmpty
          && numericVer.rows.allSatisfy(\.ok) && numericVer.command.isEmpty)
    // Restore simple stubs for subsequent tests
    tool("\(home)/.local/bin/gh", "exit 0"); tool("\(home)/.local/bin/wt", "exit 0"); tool("\(dir)/first/glab", "exit 1")
    check("setup: no commands for a package manager we don't know", facts("os Linux").command.isEmpty && facts("os Linux").unknownManager)
    let linuxSlow = facts("os Linux\n\(ready)\nslowauth gh")
    let linuxNoTmux = facts("os Linux\npython3 /usr/bin/python3\ngit /usr/bin/git\nwt /usr/bin/wt\ngh /usr/bin/gh\nclaude /x/claude\nslowauth gh")
    let linuxNoAuth = facts("os Linux\n\(ready)")
    let macSlow = facts("os Darwin\n\(ready)\nslowauth gh")
    let aptSlow = facts("os Linux\napt yes\n\(ready)\nslowauth gh")
    check("setup: unknownManager banner hides when only auth timed out, and shows when a tool or sign-in is missing on non-apt Linux",
          linuxSlow.command.isEmpty && !linuxSlow.unknownManager
          && linuxNoTmux.command.isEmpty && linuxNoTmux.unknownManager
          && linuxNoAuth.command.isEmpty && linuxNoAuth.unknownManager
          && macSlow.command.isEmpty && !macSlow.unknownManager
          && aptSlow.command.isEmpty && !aptSlow.unknownManager)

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
    check("setup: localPython checks SetupFacts.dirs (uv, MacPorts, Nix, ~/bin) before /usr/bin/python3",
          localPython(home: "/h", exists: ["/h/.local/bin/python3", apple, "/var/db/xcode_select_link"].contains) == "/h/.local/bin/python3"
          && localPython(home: "/h", exists: ["/opt/local/bin/python3", apple, "/var/db/xcode_select_link"].contains) == "/opt/local/bin/python3"
          && localPython(home: "/h", exists: ["/h/.nix-profile/bin/python3", apple, "/var/db/xcode_select_link"].contains) == "/h/.nix-profile/bin/python3"
          && localPython(home: "/h", exists: ["/nix/var/nix/profiles/default/bin/python3", apple, "/var/db/xcode_select_link"].contains) == "/nix/var/nix/profiles/default/bin/python3"
          && localPython(home: "/h", exists: ["/h/bin/python3", apple, "/var/db/xcode_select_link"].contains) == "/h/bin/python3"
          && localPython(home: "/h", exists: ["/h/.local/bin/python3", "/opt/homebrew/bin/python3", "/opt/local/bin/python3"].contains) == "/h/.local/bin/python3")
    let pyHome = dir + "/py-home"
    tool("\(pyHome)/.local/bin/python3", "exit 0")
    let fakePorts = dir + "/fake-macports/bin", fakeNix = dir + "/fake-nix/bin", fakeNonExec = dir + "/fake-nonexec/bin"
    try? fm.createDirectory(atPath: fakeNonExec, withIntermediateDirectories: true)
    fm.createFile(atPath: "\(fakeNonExec)/python3", contents: Data("#!/bin/sh\nexit 0\n".utf8), attributes: [.posixPermissions: 0o644])
    tool("\(fakePorts)/python3", "exit 0")
    tool("\(fakeNix)/python3", "exit 0")
    setPythonDir(fakeNix, on: "local")
    let savedDirWins = localPython(home: pyHome, dirs: [fakeNonExec, fakePorts, fakeNix])
    setPythonDir("", on: "local")
    check("setup: localPython finds real executables across uv, MacPorts, and Nix dirs, skips non-executables, and prefers configured pythonDir",
          localPython(home: pyHome) == "\(pyHome)/.local/bin/python3"
          && localPython(home: pyHome, dirs: [fakeNonExec, fakePorts, fakeNix]) == "\(fakePorts)/python3"
          && localPython(home: pyHome, dirs: [fakeNonExec, fakeNix]) == "\(fakeNix)/python3"
          && savedDirWins == "\(fakeNix)/python3")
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
    check("setup: a tool is found in every folder setup searches, in its order, and nowhere else",
          toolPath("uv", home: "/h", exists: ["/h/.cargo/bin/uv", "/opt/local/bin/uv"].contains) == "/h/.cargo/bin/uv"
          && toolPath("uv", home: "/h", exists: ["/opt/homebrew/bin/uv"].contains) == "/opt/homebrew/bin/uv"
          && toolPath("uv", home: "/h", exists: ["/elsewhere/uv"].contains) == nil)
    let savedClaudeBin = ud.object(forKey: "claudeBin")
    ud.removeObject(forKey: "claudeBin")
    check("setup: the app's own helper calls find Claude Code's older install, after any other one",
          localHarnessBin("claude", home: "/h", exists: ["/h/.claude/local/claude"].contains) == "/h/.claude/local/claude"
          && localHarnessBin("claude", home: "/h", exists: ["/h/.claude/local/claude", "/h/.npm-global/bin/claude"].contains) == "/h/.npm-global/bin/claude"
          && localHarnessBin("claude", home: "/h", exists: ["/h/.npm-global/bin/claude", "/usr/local/bin/claude"].contains) == "/usr/local/bin/claude"
          && localHarnessBin("claude", home: "/h", exists: { _ in false }) == "/h/.local/bin/claude")
    // the cases of test_bins.py's test_find_sees_agents_installed_with_a_node_version_manager, on real folders
    let nvmHome = dir + "/nvm-home", nvm = nvmHome + "/.nvm/versions/node"
    func underNvm() -> String { localHarnessBin("claude", home: nvmHome) { $0.hasPrefix(nvmHome) && isExecutableBinary($0) } }
    tool("\(nvmHome)/.claude/local/claude", "exit 0")
    let noNvm = underNvm()
    tool("\(nvm)/v9.11.2/bin/claude", "exit 0"); tool("\(nvm)/v22.4.0/bin/claude", "exit 0"); tool("\(nvm)/v24.1.0/bin/node", "exit 0")
    tool("\(nvm)/.v24.0.0/bin/claude", "exit 0")  // hidden, as a backup is: bins.py's glob skips it
    check("setup: the app's own helper calls find an npm Claude under nvm, the newest by number, before the older install",
          noNvm == "\(nvmHome)/.claude/local/claude" && underNvm() == "\(nvm)/v22.4.0/bin/claude")
    try? fm.createDirectory(atPath: "\(nvmHome)/.nvm/alias", withIntermediateDirectories: true)
    for (alias, want) in [("v9\n", "v9.11.2"), ("9.11\n", "v9.11.2"), ("22\n", "v22.4.0"), ("2\n", "v22.4.0"), ("lts/*\n", "v22.4.0")] {
        try? alias.write(toFile: "\(nvmHome)/.nvm/alias/default", atomically: true, encoding: .utf8)
        check("setup: nvm's default version comes first (\(alias.dropLast()))", underNvm() == "\(nvm)/\(want)/bin/claude")
    }
    if let savedClaudeBin { ud.set(savedClaudeBin, forKey: "claudeBin") }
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
    let boxBridge = remoteShUnwrap(TermBridgePool.launchSpec(for: "box")?.args.last ?? "") ?? ""
    let otherBridge = remoteShUnwrap(TermBridgePool.launchSpec(for: "other")?.args.last ?? "") ?? ""
    let boxHooks = App.paneRecorderHooks(for: "box")
    let otherHooks = App.paneRecorderHooks(for: "other")
    let boxHookToks = LocalTmux.splitTmuxCommands(boxHooks)
    check("setup: remote TermBridgePool and paneRecorderHooks use the host's pythonPath",
          boxBridge.contains(#"PATH='/o p/bin':"$PATH" exec python3 "#) && !otherBridge.contains("/o p/bin")
          && boxHookToks.filter { $0 == ";" }.count == boxHooks.count
          && boxHookToks.filter { $0.contains(#"PATH='/o p/bin':\\\"\\\$PATH\\\" exec python3 "#) }.count == boxHooks.count
          && otherHooks.allSatisfy { !$0.contains("/o p/bin") })
    setPythonDir("/o'p #1/bin", on: "box")
    let hashHooks = App.paneRecorderHooks(for: "box")
    let hashHookToks = LocalTmux.splitTmuxCommands(hashHooks)
    check("setup: paneRecorderHooks escapes # and quotes in pythonDir for tmux",
          hashHooks.allSatisfy { $0.contains("##1/bin") }
          && hashHookToks.filter { $0 == ";" }.count == hashHooks.count
          && hashHookToks.filter { $0.contains(#"PATH='/o'\\\\''p ##1/bin':\\\"\\\$PATH\\\" exec python3 "#) }.count == hashHooks.count)
    setPythonDir("/o p/bin", on: "box")
    let st = AppSettings(); st.runHost = "box"; var testHostCmd = ""
    st.testHost(executor: MockExecutor { cmd, _, _ in testHostCmd = cmd; return RPCResult(stdout: "ok\n", exitCode: 0) })
    check("setup: AppSettings.testHost uses the host's pythonPath", testHostCmd.hasPrefix("PATH='/o p/bin':\"$PATH\" python3 -c"))
    // Verify both `PATH=... exec python3` and `PATH=... command -v python3` select the discovered python3 over an older/missing one on PATH
    let customPyDir = dir + "/custom bin", oldPyDir = dir + "/oldbin"
    tool(oldPyDir + "/python3", "echo old")
    tool(customPyDir + "/python3", "echo custom")
    setPythonDir(customPyDir, on: "box")
    let execRes = Subprocess.runBounded(exe: "/bin/sh", args: ["-c", "PATH=\(shellQuote(oldPyDir + ":/usr/bin:/bin")); \(pythonPath(on: "box"))exec python3"], timeout: 10)
    let cmdvRes = Subprocess.runBounded(exe: "/bin/sh", args: ["-c", "PATH=/bin; \(pythonPath(on: "box"))command -v python3"], timeout: 10)
    check("setup: pythonPath before exec python3 and command -v python3 resolves the discovered binary",
          execRes.exitCode == 0 && execRes.stdout.trimmingCharacters(in: .whitespacesAndNewlines) == "custom"
          && cmdvRes.exitCode == 0 && cmdvRes.stdout.trimmingCharacters(in: .whitespacesAndNewlines) == customPyDir + "/python3")
    // Test's version check asks the python3 setup chose, not an older one first on the host's PATH
    let tooOldDir = dir + "/tooold", newEnoughDir = dir + "/new enough"
    tool(tooOldDir + "/python3", "exit 1")
    tool(newEnoughDir + "/python3", "exit 0")
    let versionCheck: (String) -> String = { chosen in
        setPythonDir(chosen, on: "box")
        st.testHost(executor: MockExecutor { cmd, _, _ in testHostCmd = cmd; return RPCResult(stdout: "ok\n", exitCode: 0) }, dirs: [])
        return Subprocess.runBounded(exe: "/bin/sh", args: ["-c", "PATH=\(shellQuote(tooOldDir + ":/usr/bin:/bin")); \(testHostCmd)"], timeout: 10).stdout
    }
    check("setup: AppSettings.testHost checks the version of the python3 setup chose",
          versionCheck("").contains("oldpy") && !versionCheck(newEnoughDir).contains("oldpy"))
    setPythonDir("", on: "box")
    st.testHost(executor: MockExecutor { _, _, _ in RPCResult(stdout: "pydir /srv/py/bin\nok\n", exitCode: 0) })
    check("setup: Test keeps the folder of a newer python3 it found off PATH",
          pythonDir(on: "box") == "/srv/py/bin" && st.hostCheck.contains("is ready"))
    setPythonDir("/o p/bin", on: "box")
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
    check("setup: a negative probe clears stale pythonDir on remote host", !pyCmd(on: "box").contains(" PATH=")
          && !(remoteShUnwrap(TermBridgePool.launchSpec(for: "box")?.args.last ?? "") ?? "").contains("/o p/bin")
          && App.paneRecorderHooks(for: "box").allSatisfy { !$0.contains("/o p/bin") })
    reply = RPCResult(stdout: "\(SetupFacts.tag)os Linux\n\(SetupFacts.tag)code git\n\(SetupFacts.tag)python3 /usr/bin/python3\n\(SetupFacts.tag)bare yes\n\(SetupFacts.tag)speaks {\"protocol\": 2, \"serves\": [1, 2]}\n\(SetupFacts.tag)end yes\n", exitCode: 0)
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

    // Ubuntu 22.04 ships tmux 3.2a (no allow-passthrough): App.tmuxOpts must use -q so startup never aborts on older tmux
    check("setup: App.tmuxOpts uses -q on allow-passthrough for tmux < 3.3 compatibility",
          App.tmuxOpts.contains("set -gq allow-passthrough on"))
    if let realTmux = LocalTmux.findBinary() {
        let compatSock = "gl-setup-compat-\(getpid())", ctrlSock = "gl-setup-ctrl-\(getpid())"
        defer {
            _ = LocalTmux.runWithTimeout(exe: realTmux, args: ["-L", compatSock, "kill-server"], env: Pty.ptyEnv(), timeout: 3)
            _ = LocalTmux.runWithTimeout(exe: realTmux, args: ["-L", ctrlSock, "kill-server"], env: Pty.ptyEnv(), timeout: 3)
        }
        let absentOpts = App.tmuxOpts.map { $0.replacingOccurrences(of: "allow-passthrough", with: "allow-passthrough-absent") }
        let ctrlOpts = App.tmuxOpts.map { $0.replacingOccurrences(of: "set -gq allow-passthrough on", with: "set -g allow-passthrough-absent on") }
        let okRes = LocalTmux.runWithTimeout(
            exe: realTmux,
            args: ["-L", compatSock, "-f", "/dev/null", "start-server"] + LocalTmux.splitTmuxCommands(absentOpts) + [";", "new-session", "-d", "-s", "mc-compat", "/bin/sh"],
            env: Pty.ptyEnv(), timeout: 5)
        let sessions = LocalTmux.runWithTimeout(exe: realTmux, args: ["-L", compatSock, "list-sessions", "-F", "#{session_name}"], env: Pty.ptyEnv(), timeout: 3)
        let modeStyle = LocalTmux.runWithTimeout(exe: realTmux, args: ["-L", compatSock, "show-option", "-gv", "mode-style"], env: Pty.ptyEnv(), timeout: 3)
        let ctrlRes = LocalTmux.runWithTimeout(
            exe: realTmux,
            args: ["-L", ctrlSock, "-f", "/dev/null", "start-server"] + LocalTmux.splitTmuxCommands(ctrlOpts) + [";", "new-session", "-d", "-s", "mc-ctrl", "/bin/sh"],
            env: Pty.ptyEnv(), timeout: 5)
        check("setup: App.tmuxOpts opens a session when allow-passthrough is absent (and fails without -q): okRc=\(okRes.rc) sessions=\(sessions.stdout) mode=\(modeStyle.stdout) ctrlRc=\(ctrlRes.rc)",
              okRes.rc == 0 && sessions.stdout.contains("mc-compat") && modeStyle.stdout.contains("reverse") && ctrlRes.rc != 0)
    }

    checkFit(ui, ex, answer: { reply = $0 }, check: check)
    checkProtocolGate(dir: dir + "/gate", check: check)
}

/// Which side is older, who may update it, and that a refused command brings the screen up once.
private func checkFit(_ ui: SetupState, _ ex: MockExecutor, answer: (RPCResult) -> Void, check: (String, Bool) -> Void) {
    let was = appProtocol
    defer { appProtocol = was }
    func found(_ code: String, _ speaks: String) -> RPCResult {
        RPCResult(stdout: probed("os Linux", "code \(code)", "python3 /usr/bin/python3", "bare yes", "speaks \(speaks)", "end yes"), exitCode: 0)
    }
    func fit(_ app: Int, _ speaks: String) -> SetupFacts.Fit? { appProtocol = app; return SetupFacts(found("versions", speaks).stdout)?.fit }
    let both = "{\"protocol\": 3, \"serves\": [2, 3], \"compat\": [1, 2], \"state\": 2}"
    check("compat: a backend serves its own app and the one before; past that the older side updates",
          fit(1, both) == .appOld && fit(2, both) == .fits && fit(3, both) == .fits && fit(4, both) == .backendOld)
    check("compat: a backend from before the list serves its own, and one that doesn't answer the first",
          fit(1, "{\"protocol\": 1}") == .fits && fit(2, "{\"protocol\": 1}") == .backendOld && fit(1, "") == .fits && fit(2, "") == .backendOld)
    check("compat: scripts that can't read the state saved there are the older side", fit(3, both.replacingOccurrences(of: "\"state\": 2", with: "\"state\": 3")) == .backendOld)

    func can(_ code: String, app: Int) -> Bool { appProtocol = app; answer(found(code, both)); ui.stage = .check; ui.check(on: "box"); return ui.canInstall }
    check("compat: the app updates only an older install of its own, never a checkout, a copy or a link, or a newer one",
          can("versions", app: 4) && !can("git", app: 4) && !can("copy", app: 4) && !can("link", app: 4) && !can("versions", app: 3) && !can("versions", app: 1))
    let archive = ui.archive; ui.archive = nil
    check("compat: an app you built yourself updates nothing", !can("versions", app: 4))
    ui.archive = archive

    var shown = 0
    appProtocol = 4; answer(found("versions", both))
    ui.misfit(on: "box") { shown += 1 }; ui.misfit(on: "box") { shown += 1 }
    check("compat: a refused command shows why, once", shown == 1 && ui.facts?.fit == .backendOld)
    appProtocol = 3; ui.check(on: "box"); ui.misfit(on: "box") { shown += 1 }
    check("compat: nothing to show once they fit", shown == 1)
    appProtocol = 4; ui.misfit(on: "box") { shown += 1 }
    check("compat: and again if they stop fitting", shown == 2)
    check("compat: a chat says which screen explains it", Core.lostText("box", misfit).contains("Set Up Greenlight") && Core.lostText("box", 1).contains("exit 1"))
}

/// The gate for real, in sh: which commands run, against backends that serve this app, another, or don't say.
private func checkProtocolGate(dir: String, check: (String, Bool) -> Void) {
    let fm = FileManager.default, was = appProtocol
    defer { appProtocol = was }
    func rc(_ app: Int, _ script: String = "dash.py") -> Int32 {
        appProtocol = app
        let cmd = "python3 \(shellPath(dir))/scripts/\(script) x"
        return Subprocess.runBounded(exe: "/bin/sh", args: ["-c", protocolGate(cmd, on: "box", code: dir) + "exit 0; " + cmd], timeout: 10).exitCode
    }
    check("compat: with no scripts there, the command itself says so", rc(1) == 0 && rc(2) == 0)
    try? fm.createDirectory(atPath: dir + "/scripts", withIntermediateDirectories: true)
    fm.createFile(atPath: dir + "/scripts/greenlight.py", contents: Data())
    check("compat: a backend from before the list runs the first app's commands only", rc(1) == 0 && rc(2) == misfit)
    try? Data("1\n".utf8).write(to: URL(fileURLWithPath: dir + "/PROTOCOLS"))
    check("compat: current app refuses decisions.py answer against a protocol-1-only backend", was >= 2 && rc(was, "decisions.py") == misfit && rc(1, "decisions.py") == 0)
    try? Data("1\n2\n".utf8).write(to: URL(fileURLWithPath: dir + "/PROTOCOLS"))
    check("compat: protocol 1 and 2 backends both allow decisions.py answer for old and new clients", rc(1, "decisions.py") == 0 && rc(2, "decisions.py") == 0)
    try? Data("# 4\n2\n3\n".utf8).write(to: URL(fileURLWithPath: dir + "/PROTOCOLS"))
    check("compat: a backend runs the commands of the apps it lists", rc(1) == misfit && rc(2) == 0 && rc(3) == 0 && rc(4) == misfit)
    check("compat: what reports on a backend or updates it always runs", rc(4, "diag.py") == 0 && rc(4, "update.py") == 0 && protocolGate("echo hi", on: "box").isEmpty)
    let args = remoteArgv("python3 \(shellPath(greenlightCode))/scripts/dash.py x", on: "box").1
    let gated = args.last ?? ""
    check("compat: every command over ssh carries it", remoteShUnwrap(gated)?.hasPrefix("[ ! -f ") == true)
    // sshd hands remoteCmd to the remote login shell: the outer wrap must avoid \' / \\ (fish, xonsh), '\'' (nu), ! and newlines (tcsh)
    let tricky = "X=it\\'s\nY='a\\\\b !foo'\nprintf '%s|%s|%s\\n' \"$X\" \"$Y\" \"$(cat)\" 2>/dev/null"
    let odd = remoteArgv(tricky, on: "box").1.last ?? ""
    let shellSafe: (String) -> Bool = { s in
        !s.contains("\\") && !s.contains("!") && !s.contains("\n") && s.filter { $0 == "'" }.count == 4
    }
    check("ssh: remote wrap carries only plain single-quoted ASCII (safe for fish, nu, xonsh, csh/tcsh) even with protocolGate and tricky chars",
          shellSafe(gated) && shellSafe(odd) && remoteShUnwrap(odd) == "echo \(replyMark); " + tricky)
    // Exercise both the tricky multiline/quote/bang/stdin payload and a real protocolGate command through tcsh (and fish when installed)
    appProtocol = 1
    let gateCmd = "python3 \(shellPath(dir))/scripts/dash.py x"
    let gateRun = remoteShWrap(protocolGate(gateCmd, on: "box", code: dir) + "exit 0; " + gateCmd)
    var shells: [(String, String, [String])] = [("tcsh", "/bin/tcsh", ["-f"])]
    if let fish = ["/opt/homebrew/bin/fish", "/usr/local/bin/fish", "/usr/bin/fish"].first(where: { fm.isExecutableFile(atPath: $0) }) {
        shells.append(("fish", fish, ["--no-config"]))
    }
    for (label, exe, flags) in shells {
        let oddRes = Subprocess.runBounded(exe: exe, args: flags + ["-c", odd], stdin: "stdin-ok", timeout: 10)
        let gateRes = Subprocess.runBounded(exe: exe, args: flags + ["-c", gateRun], timeout: 10)
        check("ssh: \(label) login shell runs tricky multiline sh commands and protocolGate intact",
              oddRes.exitCode == 0 && oddRes.stdout.trimmingCharacters(in: .whitespacesAndNewlines) == "\(replyMark)\nit's|a\\\\b !foo|stdin-ok"
              && gateRes.exitCode == misfit)
    }
}
