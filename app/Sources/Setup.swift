import SwiftUI

/// The first install (issue 815): a downloaded Greenlight carries its backend (Resources/backend.tar.gz) and puts it on the host it
/// runs on, once that host has what the backend needs. A build from a checkout carries none, so none of this runs there.

/// What the host has, read by `script` in plain sh: the backend's own checks can't run before there's a Python to run them.
struct SetupFacts: Equatable {
    var os = "", arch = "", at = [String: String]()  // a tool → its path there
    var bare = false  // `python3` on its own is the one in `at`
    var oldPython = "", apt = false
    var versions = [String: String]()  // gh, glab, wt → parsed version string
    var brewOwned = Set<String>()  // Darwin tools whose binary symlinks into Homebrew's Cellar
    var code = ""  // what's at the skill's path: "versions" (Setup's own), a "git" checkout, a "link", a "copy", or "other": something that isn't Greenlight
    var auth = [String]()  // gh and glab, when signed in
    var slowAuth = [String]()  // gh or glab whose auth status timed out
    var serves = [1], reads = [1, 1], state = 1, version = ""  // `diag.py version`; one from before it said so has the first of each

    static let tag = "GLSETUP "
    static let agents = ["claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode", "pi": "Pi", "gemini": "Gemini", "agy": "Antigravity"]
    /// Minimum CLI versions matching scripts/diag.py's `_OLDEST` (tests/test_setup_app.py keeps them in sync).
    static let minVersions: [String: (Int, Int)] = ["gh": (2, 48), "glab": (1, 37), "wt": (0, 35)]
    /// bins.py's DIRS, in its order (tests/test_setup_app.py keeps them the same).
    static let dirs = ["~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.cargo/bin", "/opt/local/bin", "~/.nix-profile/bin",
                       "/nix/var/nix/profiles/default/bin", "~/bin"]

    /// bins.py's NODE_DIRS: agents that npm, pnpm, mise or asdf installed. Its own list, so no Node folder is searched for a Python.
    static let nodeDirs = ["~/.npm-global/bin", "~/.volta/bin", "~/.bun/bin", "~/.local/share/fnm/aliases/default/bin",
                           "~/.nvm/versions/node/*/bin", "~/.local/share/mise/shims", "~/.asdf/shims", "~/Library/pnpm/bin", "~/Library/pnpm",
                           "~/.local/share/pnpm/bin", "~/.local/share/pnpm", "~/.claude/bin", "~/.claude/local"]

    /// A Mac without Apple's Command Line Tools has stand-ins at /usr/bin/python3 and /usr/bin/git that only ask you to install
    /// them, so there they count as missing and are never run. Each `gh`/`glab auth status` runs last under a portable POSIX
    /// watchdog so a slow or rate-limited forge never starves the Python check or blows the outer probe deadline.
    static func script(code: String, home: String = "~/.greenlight", authTimeout: Int = 5) -> String {
        // the Node folders stay unquoted: sh expands their `*`, one folder per version
        let folders = (dirs.map(shellPath) + nodeDirs.map { "\"$HOME\"" + $0.dropFirst() }).joined(separator: " "), c = shellPath(code), h = shellPath(home), lim = max(1, authTimeout)
        let sh = """
        exec 2>/dev/null </dev/null
        p() { printf '\(tag)%s %s\\n' "$1" "$2"; }
        os=$(uname -s); p os "$os"; p arch "$(uname -m)"
        c=\(c); h=\(h); h=${h%/}
        own() { t=$(readlink "$c") && { [ "$t" = "$h/code/current" ] || { [ "$os" = Darwin ] && [ "$t" = "/private$h/code/current" ]; }; }; }
        if [ -f "$c/scripts/greenlight.py" ]; then
          if own; then p code versions; elif [ -L "$c" ]; then p code link; elif [ -e "$c/.git" ]; then p code git; else p code copy; fi
        elif [ -L "$c" ]; then
          own || p code other  # ours: an install that stopped halfway
        elif [ -e "$c" ]; then p code other; fi
        stub=
        if [ "$os" = Darwin ]; then t=$(xcode-select -p) && [ -d "$t" ] || stub=1; fi
        real() { case $1 in /usr/bin/python3|/usr/bin/git) [ -z "$stub" ] || return 1;; /*) ;; *) return 1;; esac; [ -f "$1" ] && [ -x "$1" ]; }
        locate() { q=$(command -v "$1") && real "$q" && { printf '%s\\n' "$q"; return; }; for d in \(folders); do real "$d/$1" && { printf '%s\\n' "$d/$1"; return; }; done; return 1; }
        run_lim() {
          _lim=$1; shift
          "$@" 2>&1 &
          _cpid=$!
          (
            _spid=
            trap '[ -n "$_spid" ] && kill "$_spid"; exit 0' TERM
            sleep "$_lim" &
            _spid=$!
            wait "$_spid"
            trap '[ -n "$_spid" ] && kill "$_spid"; exit 124' TERM
            pkill -P "$_cpid"; kill "$_cpid"
            sleep 1 &
            _spid=$!
            wait "$_spid"
            pkill -9 -P "$_cpid"; kill -9 "$_cpid"
            exit 124
          ) >/dev/null 2>/dev/null &
          _wpid=$!
          wait "$_cpid"; _rc=$?
          kill "$_wpid" 2>/dev/null; wait "$_wpid" 2>/dev/null; _wrc=$?
          [ "$_wrc" -eq 124 ] && return 124
          return "$_rc"
        }
        q=$(command -v python3) || q=
        for x in "$q" \(dirs.map { shellPath($0 + "/python3") }.joined(separator: " ")) /usr/bin/python3; do
          real "$x" || continue
          if "$x" -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
            p python3 "$x"; [ "$x" != "$q" ] || p bare yes
            [ -f "$c/scripts/diag.py" ] && p speaks "$(GREENLIGHT_HOME=$h "$x" "$c/scripts/diag.py" version)"
            break
          fi
          p oldpython "$x"
        done
        command -v apt-get >/dev/null && p apt yes
        _p_wt= _p_gh= _p_glab=
        for n in brew tmux git wt gh glab \(agents.keys.sorted().joined(separator: " ")); do
          q=$(locate "$n") || continue
          p "$n" "$q"
          case "$n" in wt) _p_wt=$q;; gh) _p_gh=$q;; glab) _p_glab=$q;; esac
          case "$n" in wt|gh|glab)
            if [ "$os" = Darwin ]; then
              t=$(readlink "$q") && case "$t" in ../Cellar/*|*/Cellar/*) p brewowned "$n";; esac
            fi
          ;; esac
        done
        _slow=" "
        for n in gh glab; do
          case "$n" in gh) q=$_p_gh;; glab) q=$_p_glab;; esac
          [ -n "$q" ] || continue
          run_lim \(lim) "$q" auth status >/dev/null; _rc=$?
          if [ "$_rc" -eq 0 ]; then p auth "$n"; elif [ "$_rc" -eq 124 ]; then p slowauth "$n"; _slow="$_slow$n "; fi
        done
        for n in wt gh glab; do
          case "$_slow" in *" $n "*) continue;; esac
          case "$n" in wt) q=$_p_wt;; gh) q=$_p_gh;; glab) q=$_p_glab;; esac
          [ -n "$q" ] || continue
          v=$(run_lim \(lim) "$q" --version)
          v=$(printf '%s\\n' "$v" | awk 'match($0, /[0-9]+\\.[0-9]+(\\.[0-9]+)?/) { print substr($0, RSTART, RLENGTH); exit }')
          [ -n "$v" ] && p ver "$n $v"
        done
        p end yes
        """
        return "/bin/sh -c " + shellQuote(sh)
    }

    /// nil: it didn't run to its end. A login shell can print lines of its own first: only lines carrying `tag` are read.
    init?(_ out: String) {
        var ended = false
        for l in out.split(separator: "\n") {
            guard l.hasPrefix(Self.tag) else { continue }
            let body = l.dropFirst(Self.tag.count)
            let p = body.split(separator: " ", maxSplits: 1).map(String.init)
            guard p.count == 2 else { continue }
            switch p[0] {
            case "os": os = p[1]
            case "arch": arch = p[1]
            case "code": code = p[1]
            case "bare": bare = p[1] == "yes"
            case "oldpython": oldPython = p[1]
            case "apt": apt = p[1] == "yes"
            case "auth": auth.append(p[1])
            case "slowauth": slowAuth.append(p[1])
            case "ver":
                let kv = p[1].split(separator: " ", maxSplits: 1).map(String.init)
                if kv.count == 2 { versions[kv[0]] = kv[1] }
            case "brewowned": brewOwned.insert(p[1])
            case "speaks":
                let j = (try? JSONSerialization.jsonObject(with: Data(p[1].utf8))) as? [String: Any] ?? [:]
                if let s = j["serves"] as? [Int] ?? (j["protocol"] as? Int).map({ [$0] }), !s.isEmpty { serves = s }
                if let r = j["compat"] as? [Int], r.count == 2 { reads = r }
                state = j["state"] as? Int ?? state
                version = j["version"] as? String ?? version
            case "end": if p[1] == "yes" { ended = true }
            case "brew", "python3", "tmux", "git", "wt", "gh", "glab": at[p[0]] = p[1]
            case let a where Self.agents[a] != nil: at[a] = p[1]
            default: break
            }
        }
        if !ended || os.isEmpty { return nil }
    }

    private static func safeToken(_ s: String) -> String {
        !s.isEmpty && s.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || "_./+-".contains($0)) } ? s : shellQuote(s)
    }

    static func parseVersion(_ s: String) -> (Int, Int)? {
        let parts = s.split(separator: ".")
        guard parts.count >= 2, let major = Int(parts[0]), let minor = Int(parts[1]) else { return nil }
        return (major, minor)
    }
    func isOld(_ tool: String) -> Bool {
        guard at[tool] != nil, let min = Self.minVersions[tool], let raw = versions[tool], let v = Self.parseVersion(raw) else { return false }
        return v < min
    }
    private func oldDetail(_ tool: String) -> String? {
        guard isOld(tool), let path = at[tool], let raw = versions[tool], let min = Self.minVersions[tool] else { return nil }
        return "\(tool) \(raw) is older than \(min.0).\(min.1) (\(path))"
    }
    private enum UpgradeAction: Equatable { case brew(String), worktrunkInstaller, aptGh, manual }
    private func upgradeAction(_ tool: String) -> UpgradeAction {
        let isBrew = os == "Darwin" && at["brew"] != nil && brewOwned.contains(tool)
        switch tool {
        case "wt":
            if isBrew { return .brew("worktrunk") }
            if (os == "Darwin" || apt) && at["wt"]?.hasSuffix("/.local/bin/wt") == true { return .worktrunkInstaller }
            return .manual
        case "gh":
            if isBrew { return .brew("gh") }
            if os != "Darwin" && apt && at["gh"] == "/usr/bin/gh" { return .aptGh }
            return .manual
        case "glab":
            return isBrew ? .brew("glab") : .manual
        default: return .manual
        }
    }
    private var hasUsableForge: Bool { ["gh", "glab"].contains { at[$0] != nil && !isOld($0) } }
    /// Outdated tools Setup can't upgrade in place on a known package manager (for example glab on apt Linux, or a binary outside Homebrew/apt).
    var manualUpgrades: [String] {
        guard os == "Darwin" || apt else { return [] }
        var out = [String]()
        if isOld("wt") && upgradeAction("wt") == .manual { out.append("wt") }
        if !hasUsableForge, !["gh", "glab"].contains(where: { isOld($0) && upgradeAction($0) != .manual }) {
            out += ["gh", "glab"].filter { isOld($0) }
        }
        return out
    }
    var manualUpgradeNote: String {
        let tools = manualUpgrades
        guard !tools.isEmpty else { return "" }
        func desc(_ tool: String) -> String? {
            guard let path = at[tool], let min = Self.minVersions[tool] else { return nil }
            return "\(tool) at \(path) to \(min.0).\(min.1)+"
        }
        var clauses = [String]()
        if tools.contains("wt"), let d = desc("wt") { clauses.append(d) }
        let forgeItems = ["gh", "glab"].filter { tools.contains($0) }.compactMap(desc)
        if !forgeItems.isEmpty { clauses.append(forgeItems.joined(separator: " or ")) }
        guard !clauses.isEmpty else { return "" }
        let plural = clauses.count > 1
        return "Update \(clauses.joined(separator: " and ")) where you installed \(plural ? "them" : "it") (or remove the older \(plural ? "copies" : "copy")), then check again."
    }

    var installed: Bool { !code.isEmpty && code != "other" }
    var checkout: Bool { code == "git" }
    var allAuthTimedOut: Bool {
        let foundForges = ["gh", "glab"].filter { at[$0] != nil && !isOld($0) }
        return !foundForges.isEmpty && foundForges.allSatisfy { slowAuth.contains($0) }
    }
    var unknownManager: Bool {
        os != "Darwin" && !apt && rows.contains { !$0.ok && ($0.id != "auth" || !allAuthTimedOut) }
    }
    enum Fit { case fits, appOld, backendOld }
    /// Which side has to be updated before the two can talk. Unknown without a Python: that comes first.
    var fit: Fit {
        guard installed, at["python3"] != nil else { return .fits }
        if serves.max()! < appProtocol || state > reads[1] { return .backendOld }
        return serves.contains(appProtocol) ? .fits : .appOld
    }
    /// The folder every later `python3` has to come from; "" when the plain name finds the right one.
    var pythonDir: String { bare ? "" : at["python3"].map { ($0 as NSString).deletingLastPathComponent } ?? "" }

    struct Row: Equatable { let id: String, title: String, detail: String, ok: Bool; var lack = "Missing" }
    var rows: [Row] {
        let found = Self.agents.filter { at[$0.key] != nil }.values.sorted()
        let wtOldDetail = oldDetail("wt")
        let wtDetail = wtOldDetail ?? at["wt"] ?? "Gives each branch its own folder"
        let usableAuth = auth.filter { !isOld($0) }
        let usableSlow = slowAuth.filter { !isOld($0) }
        let usableCli = ["gh", "glab"].first { at[$0] != nil && !isOld($0) }.flatMap { at[$0] }
        let oldForgeDetails = ["gh", "glab"].compactMap { oldDetail($0) }
        let authDetail = !usableAuth.isEmpty ? usableAuth.joined(separator: " and ") + (usableAuth.count > 1 ? " are signed in" : " is signed in")
            : !usableSlow.isEmpty ? usableSlow.joined(separator: " and ") + " didn’t answer in time"
            : usableCli ?? (!oldForgeDetails.isEmpty ? oldForgeDetails.joined(separator: "; ") : "Needs gh or glab, signed in")
        let authLack = !usableSlow.isEmpty ? "Timed out" : usableCli != nil ? "Not signed in" : !oldForgeDetails.isEmpty ? "Too old" : "Missing"
        return [
            Row(id: "python", title: "Python 3.12 or later", detail: at["python3"] ?? (oldPython.isEmpty ? "Runs Greenlight’s scripts" : "\(oldPython) is an older version"), ok: at["python3"] != nil),
            Row(id: "tmux", title: "tmux", detail: at["tmux"] ?? "Keeps agents running when Greenlight closes", ok: at["tmux"] != nil),
            Row(id: "git", title: "git", detail: at["git"] ?? "Reads and writes your repositories", ok: at["git"] != nil),
            Row(id: "wt", title: "Worktrunk", detail: wtDetail, ok: at["wt"] != nil && wtOldDetail == nil, lack: wtOldDetail != nil ? "Too old" : "Missing"),
            Row(id: "auth", title: "GitHub or GitLab", detail: authDetail, ok: !usableAuth.isEmpty, lack: authLack),
            Row(id: "agent", title: "A coding agent", detail: found.isEmpty ? "Claude Code, Codex, Gemini or another" : found.joined(separator: ", "), ok: !found.isEmpty),
        ]
    }

    /// What installs the missing ones, from nothing: one block, each step only after the one before it worked. "" when there's nothing
    /// to install, or no package manager here whose commands we know. Each line was run on a clean machine (docs/UPDATES.md).
    var command: String {
        var steps = [String]()
        let missing = { (n: String) in self.at[n] == nil }
        let usableAuth = auth.filter { !isOld($0) }
        let installingGh = missing("gh") && missing("glab")
        let wtAction: UpgradeAction? = isOld("wt") ? upgradeAction("wt") : nil
        let ghAction: UpgradeAction? = !hasUsableForge && isOld("gh") ? upgradeAction("gh") : nil
        let glabAction: UpgradeAction? = !hasUsableForge && isOld("glab") ? upgradeAction("glab") : nil
        let autoUpgradeGh = ghAction != nil && ghAction != .manual
        let autoUpgradeGlab = glabAction != nil && glabAction != .manual
        let needGh = installingGh || autoUpgradeGh
        let agent = !at.keys.contains { Self.agents[$0] != nil }
        let defaultBrew = arch == "x86_64" ? "/usr/local/bin/brew" : "/opt/homebrew/bin/brew"
        let brewBin = ((at["brew"] ?? defaultBrew) as NSString).deletingLastPathComponent
        if os == "Darwin" {
            let installWant = [("python3", "python"), ("tmux", "tmux"), ("git", "git"), ("wt", "worktrunk")].filter { missing($0.0) }.map(\.1)
                + (installingGh ? ["gh"] : [])
            let upgradeWant = [wtAction, ghAction, glabAction].compactMap { if case .brew(let pkg) = $0 { return pkg }; return nil }
            if !installWant.isEmpty || !upgradeWant.isEmpty {
                if missing("brew") { steps.append("/bin/bash -c \"$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)\"") }
                let brew = Self.safeToken(at["brew"] ?? defaultBrew)
                if !installWant.isEmpty { steps.append("\(brew) install " + installWant.joined(separator: " ")) }
                if !upgradeWant.isEmpty { steps.append("\(brew) upgrade " + upgradeWant.joined(separator: " ")) }
            }
            if wtAction == .worktrunkInstaller {
                steps.append("curl -LsSf https://github.com/max-sixty/worktrunk/releases/latest/download/worktrunk-installer.sh | sh")
            }
        } else if apt {
            let want = [("tmux", "tmux"), ("git", "git")].filter { missing($0.0) }.map(\.1)
            let uv = missing("python3")
            let needWt = missing("wt") || wtAction == .worktrunkInstaller
            if !want.isEmpty || uv || needWt || needGh || agent {
                steps += ["sudo apt-get update", "sudo apt-get install -y curl xz-utils" + (want.isEmpty ? "" : " " + want.joined(separator: " "))]
            }
            if needGh {
                steps += [
                    "sudo mkdir -p -m 755 /etc/apt/keyrings /etc/apt/sources.list.d",
                    "(out=$(mktemp) || exit 1; trap 'rm -f \"$out\"' EXIT; curl -fsSL -o \"$out\" https://cli.github.com/packages/githubcli-archive-keyring.gpg && sudo install -m 644 \"$out\" /etc/apt/keyrings/githubcli-archive-keyring.gpg)",
                    "echo \"deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main\" | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null && sudo chmod go+r /etc/apt/sources.list.d/github-cli.list",
                    "sudo apt-get update",
                    "sudo apt-get install -y gh",
                ]
            }
            if uv { steps += ["curl -LsSf https://astral.sh/uv/install.sh | sh", "~/.local/bin/uv python install 3.13 --default"] }
            if needWt { steps.append("curl -LsSf https://github.com/max-sixty/worktrunk/releases/latest/download/worktrunk-installer.sh | sh") }
        } else { return "" }
        if agent { steps.append("curl -fsSL https://claude.ai/install.sh | bash") }
        let upgradingSignedIn = (autoUpgradeGh && auth.contains("gh")) || (autoUpgradeGlab && auth.contains("glab"))
        let willHaveForge = hasUsableForge || needGh || autoUpgradeGlab
        if usableAuth.isEmpty && !allAuthTimedOut && !upgradingSignedIn && willHaveForge {  // last: it asks questions; skip if every usable forge CLI only timed out or is already signed in
            let cli: String
            if let usable = ["gh", "glab"].first(where: { at[$0] != nil && !isOld($0) && !slowAuth.contains($0) }).flatMap({ at[$0] }) {
                cli = usable
            } else if needGh {
                cli = at["gh"] ?? (os == "Darwin" ? brewBin + "/gh" : "gh")
            } else {
                cli = at["glab"] ?? "glab"
            }
            steps.append("\(Self.safeToken(cli)) auth login")
        }
        return steps.map { $0.trimmingCharacters(in: .whitespaces) }.joined(separator: " &&\n")
    }
}

/// The folder a host's `python3` comes from, when its plain name isn't 3.12 or later there (a Homebrew one next to Apple's).
func pythonDir(on h: String = host) -> String { (ud.dictionary(forKey: "pythonDirs") as? [String: String])?[hostNorm(h)] ?? "" }
/// The same as a prefix for its commands.
func pythonPath(on h: String) -> String { let d = pythonDir(on: h); return d.isEmpty ? "" : "PATH=\(shellQuote(d)):\"$PATH\" " }
func setPythonDir(_ d: String, on h: String) {
    var all = ud.dictionary(forKey: "pythonDirs") as? [String: String] ?? [:]
    all[hostNorm(h)] = d.isEmpty ? nil : d
    all.isEmpty ? ud.removeObject(forKey: "pythonDirs") : ud.set(all, forKey: "pythonDirs")
}
/// The exact verified `python3` executable on this Mac (kept even when `bare == true` clears `pythonDir`, for shell-free launches).
func localPythonPath() -> String { ud.string(forKey: "localPythonPath") ?? "" }
func setLocalPythonPath(_ p: String) { p.isEmpty ? ud.removeObject(forKey: "localPythonPath") : ud.set(p, forKey: "localPythonPath") }
/// True for a regular/symlinked executable file (never a directory or non-executable file).
func isExecutableBinary(_ p: String) -> Bool {
    var dir: ObjCBool = false
    return FileManager.default.fileExists(atPath: p, isDirectory: &dir) && !dir.boolValue && FileManager.default.isExecutableFile(atPath: p)
}
/// Apple's developer tools are here, so /usr/bin/python3 is a Python and not the stand-in that asks to install them.
func appleTools(_ exists: (String) -> Bool = FileManager.default.fileExists) -> Bool {
    exists("/Library/Developer/CommandLineTools/usr/bin/python3") || exists("/var/db/xcode_select_link")
}
private func expandTilde(_ p: String, home: String) -> String { p.hasPrefix("~/") ? home + p.dropFirst(1) : p }
/// Where a command-line tool is on this Mac, for what's started without a shell: the first of `dirs` that has it.
func toolPath(_ name: String, home: String = NSHomeDirectory(), dirs: [String] = SetupFacts.dirs, exists: (String) -> Bool = isExecutableBinary) -> String? {
    dirs.lazy.flatMap { versionDirs(expandTilde($0, home: home), home: home) }.map { $0 + "/" + name }.first(where: exists)
}
/// The folders a `*` in `dir` stands for, in bins.py's order (_versions): nvm's default version first when its alias names
/// one, then the newest first. A folder without a `*` is itself.
private func versionDirs(_ dir: String, home: String) -> [String] {
    guard let star = dir.range(of: "/*/") else { return [dir] }
    let root = dir[..<star.lowerBound], rest = dir[star.upperBound...]
    let entries = ((try? FileManager.default.contentsOfDirectory(atPath: String(root))) ?? []).filter { !$0.hasPrefix(".") }
    guard !entries.isEmpty else { return [] }
    let alias = (try? String(contentsOfFile: home + "/.nvm/alias/default", encoding: .utf8)) ?? ""
    let want = alias.trimmingCharacters(in: .whitespacesAndNewlines).drop { $0 == "v" }.split(separator: ".", omittingEmptySubsequences: false).map(String.init)
    return entries.map { name in
        let v = name.split { !("0"..."9").contains($0) }.compactMap { Int($0) }
        return (name: name, isDefault: v.prefix(want.count).map(String.init) == want, v: v)
    }.sorted { $0.isDefault != $1.isDefault ? $0.isDefault : $1.v.lexicographicallyPrecedes($0.v) }.map { "\(root)/\($0.name)/\(rest)" }
}
/// This Mac's Python for what's started without a shell.
func localPython(home: String = NSHomeDirectory(), dirs: [String] = SetupFacts.dirs, exists: ((String) -> Bool)? = nil) -> String? {
    let binOk = exists ?? isExecutableBinary
    let fileOk = exists ?? { FileManager.default.fileExists(atPath: $0) }
    let hasApple = appleTools(fileOk)
    let saved = localPythonPath(), d = pythonDir(on: "local")
    let cands = (saved.isEmpty ? [] : [expandTilde(saved, home: home)]) + (d.isEmpty ? [] : [expandTilde(d, home: home) + "/python3"])
        + dirs.map { expandTilde($0, home: home) + "/python3" } + (hasApple ? ["/usr/bin/python3"] : [])
    return cands.first { ($0 != "/usr/bin/python3" || hasApple) && binOk($0) }
}

let bundledBackend = Bundle.main.url(forResource: "backend.tar", withExtension: "gz")

/// A command for this Mac that can't run yet: before setup there are no scripts to run, and running Apple's stand-in
/// for python3 puts up its "install the command line developer tools" dialog, once for every command.
func waitsForSetup(_ remote: String, server: String = host, bundled: Bool = bundledBackend != nil, home: String = NSHomeDirectory(),
                   exists: ((String) -> Bool)? = nil) -> Bool {
    let code = hostPaths(for: "local", defaultHost: server).code
    guard bundled, remote.contains("python3 \(shellPath(code))/scripts") else { return false }
    let fileOk = exists ?? { FileManager.default.fileExists(atPath: $0) }
    if isLocalHost(server), !fileOk(expandTilde(code, home: home) + "/scripts/greenlight.py") { return true }
    // Only trust a probe-verified Python or standard macOS prefixes — not unverified SetupFacts.dirs before a probe.
    return !appleTools(fileOk) && localPython(home: home, dirs: ["/opt/homebrew/bin", "/usr/local/bin"], exists: exists) == nil
}

/// Greenlight has to be somewhere it can stay: macOS runs a fresh download from a random read-only copy, and a disk image goes away.
func misplaced(_ path: String, readOnly: Bool, home: String = NSHomeDirectory()) -> Bool {
    readOnly || path.contains("/AppTranslocation/") || path.hasPrefix(home + "/Downloads/")
}

final class SetupState: ObservableObject {
    static let shared = SetupState()
    enum Stage: Equatable { case move, check, done }
    @Published var stage = Stage.check
    @Published private(set) var facts: SetupFacts?
    @Published private(set) var busy = ""
    @Published private(set) var error = "" { didSet { detail = ""; detailOpen = false } }
    @Published private(set) var detail = ""
    @Published var detailOpen = false
    private(set) var on = host, updating = false
    private var checkedAt = Date.distantPast, turn = 0
    private var activeProcess: Process?, timeoutItem: DispatchWorkItem?
    // what leaves the app; the tests swap these
    var executor: RemoteExecutor = defaultExecutor
    var archive = bundledBackend
    var checkDeadline: TimeInterval = 30
    var installDeadline: TimeInterval = 180, updateDeadline: TimeInterval = 285
    var close: () -> Void = {}
    var reopen: () -> Void = {}

    deinit {
        if let p = activeProcess, p.isRunning { p.terminate() }
        clearPending()
    }

    private func clearPending() {
        timeoutItem?.cancel(); timeoutItem = nil
        activeProcess = nil
    }
    private func armTimeout(_ secs: TimeInterval, turn t: Int, why: String, onTimeout: (() -> Void)? = nil) {
        timeoutItem?.cancel()
        guard secs > 0 else { timeoutItem = nil; return }
        let item = DispatchWorkItem { [weak self] in
            guard let self, t == self.turn, !self.busy.isEmpty else { return }
            self.turn += 1
            if let p = self.activeProcess, p.isRunning { p.terminate() }
            self.clearPending()
            self.busy = ""; self.checkedAt = Date()
            self.fail(why, "Timed out after \(Int(ceil(secs)))s.")
            onTimeout?()
        }
        timeoutItem = item
        DispatchQueue.main.asyncAfter(deadline: .now() + secs, execute: item)
    }

    /// Nothing there yet, or an older one Setup put there. A checkout, a copy or a link has an updater of its own, and a newer one
    /// is never replaced by an older.
    var canInstall: Bool { busy.isEmpty && archive != nil && facts.map { $0.at["python3"] != nil && ($0.code.isEmpty || $0.code == "versions" && $0.fit == .backendOld) } == true }
    private var asked = Set<String>()  // the hosts whose misfit has been shown

    /// A command to `h` was turned down: look at why, and show it once.
    func misfit(on h: String, show: @escaping () -> Void) {
        guard stage == .check, busy.isEmpty, facts == nil || on == h || facts?.fit == .fits, asked.insert(h).inserted else { return }
        check(on: h) { [weak self] f in if let f, f.fit != .fits { show() } else { self?.asked.remove(h) } }
    }

    /// `then` gets what was found, nil when the host didn't answer.
    func check(on h: String = host, then: ((SetupFacts?) -> Void)? = nil) {
        guard busy.isEmpty else { return }
        turn += 1; let t = turn, p = hostPaths(for: h)
        let why = isLocalHost(h) ? "Couldn’t check this Mac" : "Couldn’t reach \(h) over ssh"
        on = h; busy = "Checking \(hostDisplayName(h))…"; error = ""; checkedAt = Date()
        armTimeout(checkDeadline, turn: t, why: why) { [weak self] in self?.facts = nil; then?(nil) }
        let proc = executor.run(SetupFacts.script(code: p.code, home: p.home), on: h, stdin: "", mux: false) { [weak self] r in
            guard let self, t == self.turn else { return }
            self.clearPending(); self.busy = ""; self.checkedAt = Date()
            if r.exitCode == 0, let f = SetupFacts(r.stdout) {
                self.facts = f
                if f.fit == .fits { self.asked.remove(h) }
                setPythonDir(f.pythonDir, on: h)
                if isLocalHost(h) { setLocalPythonPath(f.at["python3"] ?? "") }
            } else {
                self.facts = nil
                self.fail(why, r.stderrTail)
            }
            then?(self.facts)
        }
        if t == turn && !busy.isEmpty { activeProcess = proc }
    }
    /// Back from the Terminal: look again, unless it only just did or an install's error is still up to be read.
    func activated(after: TimeInterval = 2) { if stage == .check, busy.isEmpty, facts == nil || error.isEmpty, checkedAt.timeIntervalSinceNow < -after { check(on: on) } }

    private func fail(_ why: String, _ more: String) {
        error = why
        detail = more.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// Unpacks the archive on stdin and runs its own update.py: `install`, then `swap --fresh`, which refuses to touch a checkout,
    /// a copy, or an already-active managed install. The first scan is for the dashboard; it can fail or time out without undoing an install.
    /// Step budgets sum to 175s (15 + 45 + 85 + 30) < installDeadline (180s).
    /// With any argument it updates an older managed install instead: a plain `swap`, which waits up to 120s for a running tick and
    /// goes back if the new one doesn't run, and no scan (15 + 45 + 215 = 275s < updateDeadline).
    static let boot = """
    import base64, binascii, glob, json, math, os, subprocess, sys, tarfile, tempfile, zlib
    def _limit(k, d):
        try:
            v = float(os.environ.get(k) or d)
            return min(v, d) if math.isfinite(v) and v > 0 else d
        except ValueError:
            return d
    OVER = bool(sys.argv[1:])
    STEP_LIMIT = _limit("GREENLIGHT_SETUP_TIMEOUT", 215.0 if OVER else 85.0)
    SCAN_LIMIT = _limit("GREENLIGHT_SETUP_SCAN_TIMEOUT", 30.0)
    def run(script, *args, timeout):
        try:
            p = subprocess.run([sys.executable, script, *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=min(timeout, STEP_LIMIT))
        except subprocess.TimeoutExpired:
            return {"ok": False, "reason": "timeout", "detail": f"{args[0] if args else os.path.basename(script)} timed out"}
        try:
            data = json.loads(p.stdout)
        except ValueError:
            return {"ok": False, "reason": "crashed", "detail": p.stderr[-2000:] or f"invalid updater output (exit {p.returncode})"}
        if not isinstance(data, dict):
            return {"ok": False, "reason": "crashed", "detail": "unexpected updater output"}
        if p.returncode != 0 and data.get("ok") is not False:
            return {"ok": False, "reason": "crashed", "detail": p.stderr[-2000:] or f"exit {p.returncode}"}
        return data
    def main(tmp):
        tar = os.path.join(tmp, "backend.tar.gz")
        try:
            with open(tar, "wb") as f:
                f.write(base64.b64decode("".join(sys.stdin.read().split()), validate=True))
            with tarfile.open(tar) as t:
                t.extractall(tmp, filter="data")
        except (OSError, EOFError, ValueError, binascii.Error, tarfile.TarError, zlib.error) as e:
            return {"ok": False, "reason": "bad_archive", "detail": str(e)}
        found = glob.glob(os.path.join(tmp, "greenlight-*", "scripts", "update.py"))
        if not found:
            return {"ok": False, "reason": "bad_archive", "detail": "update.py missing from archive"}
        update = found[0]
        st = run(update, "status", timeout=15)
        if st.get("ok") is False:
            return st
        if "managed" not in st:
            return {"ok": False, "reason": "crashed", "detail": "status had no managed field"}
        kind = st["managed"]
        if kind not in ("none", "versions") or (kind == "versions" and st.get("current") and not OVER):
            return {"ok": False, "reason": "already_installed" if kind == "versions" else "managed", "detail": str(st.get("current") or kind)}
        r = run(update, "install", tar, timeout=45)
        if r.get("ok"):
            ver = r.get("version")
            if not isinstance(ver, str) or not ver:
                return {"ok": False, "reason": "crashed", "detail": "install had no version field"}
            r = run(update, "swap", ver, timeout=215) if OVER else run(update, "swap", "--fresh", "--wait", "15", ver, timeout=85)
        if r.get("ok") and not OVER:
            try:
                subprocess.run([sys.executable, os.path.join(os.path.expanduser(os.environ["GREENLIGHT_SKILL"]), "scripts", "greenlight.py"), "scan"],
                               capture_output=True, stdin=subprocess.DEVNULL, timeout=SCAN_LIMIT)
            except (OSError, subprocess.SubprocessError):
                pass
        return r
    with tempfile.TemporaryDirectory(prefix="greenlight-setup-") as tmp:
        print("\\n" + json.dumps(main(tmp)))
    """

    /// `boot` on host `h`, with an archive in base64 on stdin.
    static func command(on h: String, args: String = "") -> String {
        let p = hostPaths(for: h)
        return "GREENLIGHT_HOME=\(shellPath(p.home)) GREENLIGHT_SKILL=\(shellPath(p.code)) \(pythonPath(on: h))python3 -I -c \(shellQuote(boot))\(args)"
    }
    /// What it said: the last line, after whatever a login shell printed.
    static func answer(_ r: RPCResult) -> [String: Any] {
        (try? JSONSerialization.jsonObject(with: Data((r.stdout.split(separator: "\n").last ?? "").utf8))) as? [String: Any] ?? [:]
    }

    func install() {
        guard canInstall, let archive else { return }
        let data: Data
        do { data = try Data(contentsOf: archive) } catch {
            fail("Couldn’t read Greenlight’s bundled backend", error.localizedDescription)
            return
        }
        turn += 1; let t = turn, h = on
        updating = facts?.installed == true
        let why = "Couldn’t \(updating ? "update Greenlight" : "install") on \(hostDisplayName(h))"
        busy = "\(updating ? "Updating Greenlight" : "Installing") on \(hostDisplayName(h))…"; error = ""
        armTimeout(updating ? updateDeadline : installDeadline, turn: t, why: why)
        let proc = executor.run(Self.command(on: h, args: updating ? " update" : ""), on: h, stdin: data.base64EncodedString(), mux: false) { [weak self] r in
            guard let self, t == self.turn else { return }
            self.clearPending(); self.busy = ""
            let j = Self.answer(r)
            if r.exitCode == 0, j["ok"] as? Bool == true { self.stage = .done; return }
            let msg = [j["reason"], j["detail"]].compactMap { $0 as? String }.filter { !$0.isEmpty }.joined(separator: ": ")
            let fallback = r.stderrTail.isEmpty && r.exitCode != 0 ? "Exited with status \(r.exitCode)" : r.stderrTail
            self.fail(why, msg.isEmpty ? fallback : msg)
        }
        if t == turn && !busy.isEmpty { activeProcess = proc }
    }
}

struct SetupView: View {
    @ObservedObject var settings: AppSettings
    @ObservedObject var ui = SetupState.shared

    var body: some View {
        let _ = settings.look
        VStack(spacing: 0) {
            Rectangle().fill(line).frame(height: 1)
            switch ui.stage {
            case .move: message("download", "Move Greenlight to Applications", "It’s running from a place macOS can take away. Quit Greenlight, drag it into your Applications folder, then open it from there.")
            case .done: ui.updating ? message("done", "Greenlight is up to date on \(here)", "Reopen Greenlight to go on.")
                : message("done", "Greenlight is installed", "It’s on \(here). Reopen Greenlight to start.")
            case .check:
                if unanswered {
                    message("crashed", ui.error, isLocalHost(ui.on) ? ui.detail.isEmpty ? "The check didn’t finish. Check again in a moment." : "The check didn’t finish. Details has what came back." : "Make sure “ssh \(ui.on)” works in Terminal, then check again.")
                } else if let f = ui.facts, f.fit != .fits {
                    message(f.fit == .appOld ? "download" : "refresh", f.fit == .appOld ? "Update this app" : "\(ui.updating && !ui.busy.isEmpty ? "Updating" : "Update") Greenlight on \(here)", why(f))
                } else { ScrollView { list.padding(DS.Space.s16) } }
            }
            Rectangle().fill(line).frame(height: 1)
            footer
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity).background(bg).tint(accent)
        .background(Button("") { ui.close() }.keyboardShortcut(.cancelAction).opacity(0).accessibilityHidden(true))
    }

    private var here: String { hostDisplayName(ui.on) }
    private var unanswered: Bool { ui.facts == nil && !ui.error.isEmpty }
    /// Why the two can't talk, and who updates the older one.
    private func why(_ f: SetupFacts) -> String {
        let scripts = "Greenlight’s scripts on \(here)", at = hostPaths(for: ui.on).code
        if f.fit == .appOld {
            return "It’s older than \(scripts), so they can’t work together. " + (ui.archive == nil ? "Build it again from a newer checkout, then open it." : "Download the latest Greenlight, then open it.")
        }
        let old = scripts + (f.serves.max()! < appProtocol ? " are older than this app, so they can’t work together. " : " are older than the data saved there, so they can’t read it. ")
        switch f.code {
        case "versions": return old + (ui.archive == nil ? "This app was built without a copy to install. Update them from a downloaded Greenlight, then check again." : "Updating keeps your settings and history.")
        case "git": return old + "They’re a git checkout at \(at). Pull there, then check again."
        default: return old + "You put them at \(at) yourself. Update them the same way, then check again."
        }
    }
    private var list: some View {
        VStack(alignment: .leading, spacing: DS.Space.s16) {
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                Text(isLocalHost(ui.on) ? "Set up this Mac" : "Set up \(ui.on)").font(ds(DS.TypeRole.titleSm)).foregroundColor(fg).accessibilityAddTraits(.isHeader)
                Text("Greenlight uses these tools on \(here).").font(ds(DS.TypeRole.body)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true)
            }
            if let f = ui.facts {
                if f.installed {
                    banner("Greenlight’s scripts are already on \(here), at \(hostPaths(for: ui.on).code)\(f.checkout ? ", as a git checkout" : ""). Setup leaves them alone.")
                } else if f.code == "other" {
                    banner("Something that isn’t Greenlight is at \(hostPaths(for: ui.on).code) on \(here). Setup leaves it alone: move it, then check again.", needs: true)
                }
                VStack(spacing: DS.Space.s4) { ForEach(f.rows, id: \.id) { row($0) } }
                if !f.command.isEmpty { commandBox(f.command) }
                if !f.manualUpgradeNote.isEmpty {
                    banner(f.manualUpgradeNote, needs: true)
                } else if f.command.isEmpty && f.unknownManager {
                    banner("Greenlight doesn’t know the package manager on \(here). Install what’s missing and sign in to gh or glab, then check again.")
                }
            } else {
                let rest = Color(DS.Palette.elementRest, dark: isDark)  // out here: a ForEach that captures nothing keeps the old theme's
                VStack(spacing: DS.Space.s4) {
                    ForEach(0..<6, id: \.self) { _ in RoundedRectangle(cornerRadius: DS.Radius.sm).fill(rest).frame(height: DS.Space.s48) }
                }.accessibilityHidden(true)
            }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
    private func row(_ r: SetupFacts.Row) -> some View {
        HStack(spacing: DS.Space.s8) {
            Image(ds: r.ok ? "done" : "needs", size: iconSize(DS.TypeRole.body.size))
                .foregroundColor(Color(r.ok ? DS.Palette.statusDoneFg : DS.Palette.statusNeedsFg, dark: isDark)).accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 0) {
                Text(r.title).font(ds(DS.TypeRole.body)).foregroundColor(fg)
                Text(r.detail).font(ds(DS.TypeRole.caption)).foregroundColor(dim).lineLimit(1).truncationMode(.middle)
            }
            Spacer(minLength: DS.Space.s8)
            if !r.ok { Text(r.lack).font(ds(DS.TypeRole.caption)).foregroundColor(Color(DS.Palette.statusNeedsFg, dark: isDark)).accessibilityHidden(true) }
        }.padding(.horizontal, DS.Space.s12).frame(minHeight: DS.Space.s48)
            .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(DS.Palette.elementHover, dark: isDark)))
            .accessibilityElement(children: .combine).accessibilityValue(r.ok ? "Ready" : r.lack)
            .background(UITestTag(id: "setup:row:\(r.id):\(r.ok ? "ok" : "missing")"))
    }
    private func commandBox(_ c: String) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack {
                Text(isLocalHost(ui.on) ? "Run this in Terminal, then come back" : "Run this on \(ui.on), then come back").font(ds(DS.TypeRole.label)).foregroundColor(fg)
                Spacer()
                Button { NSPasteboard.general.clearContents(); NSPasteboard.general.setString(c, forType: .string) } label: {
                    Label { Text("Copy") } icon: { Image(ds: "copy", size: iconSize(DS.TypeRole.label.size)) }
                }.controlSize(.small).background(UITestTag(id: "setup:copy"))
            }
            Text(c).font(ds(DS.TypeRole.code, mono: true)).foregroundColor(fg).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                .padding(DS.Space.s12).frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(Color(DS.Palette.bgSunken, dark: isDark)))
                .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(edge))
        }
    }
    private func banner(_ t: String, needs: Bool = false) -> some View {
        HStack(alignment: .top, spacing: DS.Space.s8) {
            Image(ds: needs ? "needs" : "info", size: iconSize(DS.TypeRole.body.size)).foregroundColor(needs ? Color(DS.Palette.statusNeedsFg, dark: isDark) : sub).accessibilityHidden(true)
            Text(t).font(ds(DS.TypeRole.body)).foregroundColor(fg).fixedSize(horizontal: false, vertical: true)
        }.padding(DS.Space.s12).frame(maxWidth: .infinity, alignment: .leading).background(RoundedRectangle(cornerRadius: DS.Radius.md).fill(needs ? Color(DS.Palette.statusNeedsBg, dark: isDark) : surface))
    }
    private func message(_ icon: String, _ title: String, _ text: String) -> some View {
        VStack(spacing: DS.Space.s8) {
            Image(ds: icon, size: DS.Space.s16 + DS.Space.s4).foregroundColor(faint).accessibilityHidden(true)
            Text(title).font(ds(DS.TypeRole.titleSm)).foregroundColor(fg)
            Text(text).font(ds(DS.TypeRole.body)).foregroundColor(dim).frame(maxWidth: 400).fixedSize(horizontal: false, vertical: true)
        }.multilineTextAlignment(.center).padding(DS.Space.s16).frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private var hint: String {
        guard let f = ui.facts, f.code.isEmpty else { return "" }
        if f.at["python3"] == nil { return "Installing needs Python 3.12 or later" }
        return ui.canInstall && f.rows.contains { !$0.ok } ? "You can install now and add the rest later" : ""
    }
    private var footer: some View {
        HStack(spacing: DS.Space.s8) {
            if !ui.busy.isEmpty {
                ProgressView().controlSize(.small)
                Text(ui.busy).font(ds(DS.TypeRole.caption)).foregroundColor(dim)
            } else if !ui.error.isEmpty {
                if !unanswered { Label { Text(ui.error).fixedSize(horizontal: false, vertical: true) } icon: { Image(ds: "crashed", size: iconSize(DS.TypeRole.caption.size)) }
                    .font(ds(DS.TypeRole.caption)).foregroundColor(Color(DS.Palette.statusCrashedFg, dark: isDark)) }
                if !ui.detail.isEmpty {
                    Button("Details") { ui.detailOpen = true }.buttonStyle(.borderless).foregroundColor(dim).background(UITestTag(id: "setup:details"))
                        .popover(isPresented: $ui.detailOpen, arrowEdge: .top) {
                            ScrollView { Text(ui.detail).font(ds(DS.TypeRole.code, mono: true)).foregroundColor(fg).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading).padding(DS.Space.s12) }
                                .frame(width: 360, height: 120)
                        }
                }
            } else if ui.stage == .check, !hint.isEmpty {
                Text(hint).font(ds(DS.TypeRole.caption)).foregroundColor(dim)
            }
            Spacer(minLength: DS.Space.s8)
            switch ui.stage {
            case .move:
                Button("Continue here") { ui.stage = .check; ui.check() }.background(UITestTag(id: "setup:stay"))
                primary("Quit Greenlight", "setup:quit") { NSApp.terminate(nil) }
            case .done:
                primary("Reopen Greenlight", "setup:reopen") { ui.reopen() }
            case .check:
                let fit = ui.facts?.fit ?? .fits, mine = ui.archive != nil && (fit == .appOld || ui.facts?.code == "versions")
                if fit != .fits, !mine {  // only its owner can end this one
                    Button("Close") { ui.close() }.background(UITestTag(id: "setup:close"))
                    primary("Check again", "setup:check") { ui.check(on: ui.on) }.disabled(!ui.busy.isEmpty)
                } else if fit == .appOld {
                    primary("Get the latest Greenlight", "setup:releases") { NSWorkspace.shared.open(URL(string: "https://github.com/cbarraford/greenlight/releases")!) }
                } else {
                    Button("Check again") { ui.check(on: ui.on) }.disabled(!ui.busy.isEmpty).background(UITestTag(id: "setup:check"))
                    if fit == .fits, ui.facts?.installed == true { primary("Done", "setup:close") { ui.close() } } else {
                        primary(fit == .fits ? "Install Greenlight" : "Update Greenlight", "setup:install") { ui.install() }.disabled(!ui.canInstall)
                    }
                }
            }
        }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12)
    }
    private func primary(_ t: String, _ tag: String, _ act: @escaping () -> Void) -> some View {
        Button(t, action: act).buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction).background(UITestTag(id: tag))
    }
}
