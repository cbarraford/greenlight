import AppKit
import Combine
import Foundation

// MARK: Settings: repo lifecycles, instructions, memory

/// Matches `scripts/gl_core/lifecycle.py`'s `flag_on`: bare (`""`) or any value other than false/no/off/0.
func lifecycleFlagOn(_ value: String?) -> Bool {
    guard let value else { return false }
    let norm = value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return norm != "false" && norm != "no" && norm != "off" && norm != "0"
}

/// One lifecycle stage as dash.py's lifecycle-get gives it: a built-in check, or the user's own (done: "signoff" | "label=x" | "check=x").
struct Stage: Identifiable, Equatable { let id = UUID(); var key: String, req: String, done: String, run = "", owner = "", phase = "", own = false }  // own: yours, even while its key reads like a built-in's

/// One key of a repo's checked-in config (.greenlight/config.json over .greenlight.json) as dash.py's repo-config-get gives it:
/// its effective value, where that came from (built-in, repo, global, lifecycle, you), the repo's value and your override.
/// Values are JSON text (a string bare) so one row shows any type.
struct RepoConfigKey: Identifiable, Equatable {
    var id: String { key }
    let key: String, value: String, source: String, kind: String, choices: [String]
    let repo: String?, yours: String?, managed: String, held: Bool
    /// What the row's field edits: of an object (its layers merge) your part alone, none yet if unset, or a save would make the repo's yours too.
    var editable: String { kind == "json" && value.hasPrefix("{") ? yours ?? "" : value }

    init(_ j: [String: Any]) {
        key = j["key"] as? String ?? ""; source = j["source"] as? String ?? ""; kind = j["kind"] as? String ?? "text"
        choices = j["choices"] as? [String] ?? []; managed = j["managed"] as? String ?? ""; held = j["held"] as? Bool ?? false
        value = Self.text(j["value"]); repo = j.keys.contains("repo") ? Self.text(j["repo"]) : nil
        yours = j.keys.contains("yours") ? Self.text(j["yours"]) : nil
    }
    /// A value as the row shows and edits it: a string as itself, null as "", anything else as compact JSON.
    static func text(_ v: Any?) -> String {
        switch v {
        case nil, is NSNull: return ""
        case let s as String: return s
        case let n as NSNumber where CFGetTypeID(n) == CFBooleanGetTypeID(): return n.boolValue ? "true" : "false"
        default:
            guard let v, let d = try? JSONSerialization.data(withJSONObject: v, options: [.fragmentsAllowed, .sortedKeys, .withoutEscapingSlashes]),
                  let s = String(data: d, encoding: .utf8) else { return "" }
            return s
        }
    }
}

/// Injected bridge to the app's live repo-host routing table (avoids hard-coupling RulesStore to the App singleton).
struct RepoHostSync {
    var current: () -> [String: RepoHostInfo] = { delegate.repoHosts }
    var merge: ([String: RepoHostInfo]) -> Void = { delegate.mergeRepoHosts($0) }
    var update: (String, RepoHostInfo, Bool) -> Void = { delegate.updateRepoHost($0, $1, clearOnChange: $2) }
    var remove: (String, String?) -> Void = { delegate.removeRepoHost($0, forgePath: $1) }
}

/// Settings → Repositories / Memory and the chat's instructions: each read and saved with `dash.py task <op> <arg>` where greenlight runs.
final class RulesStore: ObservableObject {
    var hostSync: RepoHostSync
    var executor: RemoteExecutor
    var targetHost: String = host
    var mirrorLocal: Bool = !isLocalHost(host) && !uitest && !selftest
    init(hostSync: RepoHostSync = RepoHostSync(), executor: RemoteExecutor = defaultExecutor) {
        self.hostSync = hostSync
        self.executor = executor
    }
    @Published var repos = [String]()
    @Published var repo = ""
    @Published var stages = [Stage]()
    @Published var openStages = Set<String>()  // expanded built-in stages in Settings
    @Published var options = [String: String]()
    var loadedOptions = [String: String]()  // last served options from lifecycle-get/set, used to preserve explicit `=false` opt-outs on toggle-off
    @Published var rules = ""
    @Published var checklist = ""  // the lifecycle's ## Checklist: diff-triggered reliability checks every agent brief carries
    @Published var intro = ""
    @Published var source = ""
    @Published var builtins = [String: String]()
    var loadedDoc = [String: Any]()  // the parts this page loaded as their base's (tracks_base), as loaded, and that base's kind (src):
                                     // a save sends them back, so one you never touched keeps following its base (dash.py lifecycle-set)
    /// What the page shows belongs to these: a save goes only to the repo (and prompt) its text was loaded from, never to one still
    /// loading or whose load failed. Else an empty page, or the last repo's, replaces what's on the host.
    @Published var lifecycleRepo = ""
    @Published var promptFor = ""  // "repo/kind"
    @Published var autoRepo = ""
    @Published var cfgRepo = ""
    var lifecycleLoaded: Bool { lifecycleRepo == repo }
    var promptLoaded: Bool { promptFor == "\(repo)/\(kind)" }
    var autoLoaded: Bool { autoRepo == repo }
    var cfgLoaded: Bool { cfgRepo == repo }
    @Published var repoError = ""  // why the host didn't send this repo's lifecycle, prompt or Auto-run
    var repoUnloaded: Bool { !lifecycleLoaded || !promptLoaded || !autoLoaded }
    @Published var instructions = ""
    @Published var instructionsLoaded = false
    @Published var instructionsError = ""
    @Published var chatAllow = [String]()  // the rules Chief's Always allow kept (chat-allow.json, chief_perms)
    @Published var notes = [(name: String, text: String)]()
    @Published var note = ""
    @Published var noteText = ""
    @Published var noteNew = false  // being written, not one of notes yet
    @Published var notesLoaded = false
    @Published var notesError = ""
    /// A new note under a name in use would replace that note. Case apart too: a Mac's disk holds one file for both.
    var noteTaken: Bool { noteNew && notes.contains { $0.name.lowercased() == note.lowercased() } }
    /// What's typed but not saved. Another repo, prompt or note in its place drops it, so those ask first (mayDrop).
    private var savedLifecycle = NSDictionary(), savedPrompt = [String](), savedNote = "", savedInstructions = ""
    private var lifecycleNow: NSDictionary {  // but for the host: its picker saves by itself
        var d = lifecycleDoc(); d["options"] = options.filter { $0.key != "host" }
        return d as NSDictionary
    }
    private var promptNow: [String] { [reviewOwn ? "own" : "", reviewOwn ? review : "", promptModel, promptEffort] }
    var lifecycleEdited: Bool { !repo.isEmpty && lifecycleLoaded && lifecycleNow != savedLifecycle }
    var promptEdited: Bool { promptLoaded && promptNow != savedPrompt }
    var noteEdited: Bool { noteText != savedNote || (noteNew && !note.isEmpty) }
    var repoEdits: [String] {
        (lifecycleEdited ? ["lifecycle and rules"] : []) + (promptEdited ? ["prompt"] : [])
            + (cfgKeys.contains { k in cfgDraft[k.key].map { $0 != k.editable } ?? false } ? ["config"] : [])
    }
    var instructionsEdited: Bool { instructions != savedInstructions }
    /// Closing Settings drops its page, so a store with edits waits here for the next open, while it's still for the same host.
    private static var kept: RulesStore?
    static func reopened() -> RulesStore {
        defer { kept = nil }
        return kept.flatMap { $0.targetHost == host ? $0 : nil } ?? RulesStore()
    }
    private var pendingLoad: DispatchWorkItem?
    func closed() {
        pendingLoad?.cancel()
        pendingLoad = nil
        Self.kept = !repoEdits.isEmpty || noteEdited || instructionsEdited ? self : nil
    }
    /// Defer initial RPC spawns off the first Settings layout pass, cancelling cleanly if Settings closes before it runs.
    func scheduleLoad(if shouldLoad: @escaping () -> Bool) {
        pendingLoad?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.pendingLoad = nil
            if shouldLoad() { self.load() }
        }
        pendingLoad = work
        DispatchQueue.main.async(execute: work)
    }
    var askDrop: (String) -> Bool = { what in
        if uitest || selftest { return true }
        let a = NSAlert(); a.messageText = "Discard your unsaved changes?"
        a.informativeText = "Not saved yet: \(what)."
        a.addButton(withTitle: "Discard changes").hasDestructiveAction = true; a.addButton(withTitle: "Cancel")
        return a.runModal() == .alertFirstButtonReturn
    }
    private func mayDrop(_ edits: [String], of owner: String = "") -> Bool {
        if edits.isEmpty || askDrop(edits.joined(separator: ", ") + (owner.isEmpty ? "" : " of \(owner)")) { return true }
        objectWillChange.send()  // a picker already shows the choice you just took back
        return false
    }
    @Published var projs = [[String: Any]]()  // the Basement's projects (projects.json): Settings › Projects edits them
    @Published var projNote = ""
    @Published var review = ""  // your own prompt for repo's kind (review, verify, threads, ci, conflicts); reviewOwn false = the default
    @Published var reviewDefault = ""
    @Published var reviewOwn = false
    @Published var reviewVars = [String]()
    @Published var promptModel = ""  // the agent and model this kind's button runs on ("" = the default agent); dash.py's prompts/<repo>/agents.json
    @Published var promptEffort = ""
    @Published var reviewInheritedFrom = ""  // read-only legacy bare fallback when a qualified org/repo has no explicit prompt override
    @Published var reviewInheritedText = ""
    @Published var promptInheritedAgentFrom = ""  // read-only legacy bare fallback when a qualified org/repo has no explicit agent pick
    @Published var promptInheritedModel = ""
    @Published var promptInheritedEffort = ""
    @Published var kind = "review"
    static let kinds = [("review", "Review"), ("verify", "Verify"), ("threads", "Resolve threads"), ("ci", "Fix CI"), ("conflicts", "Fix conflicts")]
    @Published var autoKinds = [(kind: String, when: String, gates: [String])]()  // Auto-run: dash.py's AUTO, and this repo's {kind: gate}
    @Published var autoOn = [String: Int]()
    @Published var cfgKeys = [RepoConfigKey]()  // Settings › Repositories › Config: dash.py's repo-config-get for repo
    @Published var cfgWarnings = [String]()
    @Published var cfgError = ""  // why the host can't show repo's config (no checkout of it, a name two repositories share)
    var cfgStatus: String { status == cfgError ? "" : status }  // the status line beside cfgError: another setting's own trouble, never the same reason twice
    @Published var cfgFiles = [String]()  // which of .greenlight.json / .greenlight/config.json the repo has
    @Published var cfgDraft = [String: String]()  // key → the override being typed (text keys only)
    @Published var repoHostMode = "server"  // Settings → Repositories: server (default) | mac | auto
    @Published var repoHostTarget = "server"
    @Published var repoNeedsMac = false
    @Published var repoNeedsMacReason = ""
    @Published var repoHosts = [String: RepoHostInfo]()
    @Published var status = ""
    @Published var busy = false
    @Published var saving = false
    @Published var repoPaths = [String: String]()  // repo → its path in orca, under its name in Repositories
    @Published var repoForges = [String: String]()  // repo → "github" or "gitlab"
    var mrWord: String { repoForges[repo] == "github" ? "PR" : "MR" }
    @Published var repoCheckouts = [String: String]()  // repo → its registered main checkout path on host
    var localRepoCheckouts = [String: String]()  // repo → its registered main checkout path on this Mac (when host is remote)
    @Published var adeBackend = "native"
    // Settings' own UI state: the sidebar's search, the open project and repo tab, the add forms' drafts
    @Published var q = ""
    @Published var showChatPreview = false
    enum AppearanceDetail { case fonts, themes, dashboard, colors }
    @Published var appearanceDetail: AppearanceDetail?
    @Published var proj = ""
    @Published var rtab = "stages"
    @Published var adding = false
    @Published var draftRepo = ""
    @Published var draftProj = ""
    @Published var draftDir = ""
    // Settings → Import (#195): which ADEs are on the host, the ones picked, folders to scan, and the last preview
    @Published var importFound = [String: Bool]()
    @Published var importOn = Set<String>()
    var importTouched = false  // the user picked sources: a later detect keeps their picks (minus any gone)
    @Published var importPaths = ""
    @Published var importPlan: [String: Any]?
    @Published var importDone = ""
    static let importSources = [("orca", "Orca"), ("t3", "T3 Code"), ("cmux", "cmux"), ("herdr", "herdr")]
    var loaded = false
    private var pending = 0
    private var pendingSaves = 0
    private var hostSeqByRepo = [String: Int]()
    private var cfgSeqByRepo = [String: Int]()
    private var lifecycleLoadSeq = 0, lifecycleLoading = "", lifecycleHostSeq = 0
    private var promptLoadSeq = 0, promptLoading = ""
    private var autoLoadSeq = 0, autoLoading = ""
    private var cfgLoading = ""

    private func nextHostSeq(for r: String) -> Int {
        let s = (hostSeqByRepo[r] ?? 0) + 1
        hostSeqByRepo[r] = s
        return s
    }
    private func nextCfgSeq(for r: String) -> Int {
        let s = (cfgSeqByRepo[r] ?? 0) + 1
        cfgSeqByRepo[r] = s
        return s
    }

    /// Settings → Import: the ADEs dash.py finds on the host, each picked by default.
    func importDetect() {
        status = ""
        call("import-detect", "-") { j in
            self.importFound = (j["sources"] as? [String: Bool]) ?? [:]
            let found = Set(Self.importSources.map(\.0).filter { self.importFound[$0] == true })
            let on = self.importTouched ? self.importOn.intersection(found) : found
            if on != self.importOn { self.importOn = on; self.importPlan = nil }  // Import imports only what was previewed
        }
    }
    /// Preview (apply false: changes nothing) or import what's picked; the answer is the plan either way.
    /// The request for what the pane has picked: the sources on, and the folders typed.
    var importBody: String {
        let paths = importPaths.split(whereSeparator: { $0 == "," || $0.isNewline }).map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
        let from = Self.importSources.map(\.0).filter(importOn.contains) + (paths.isEmpty ? [] : ["folder"])
        return (try? JSONSerialization.data(withJSONObject: ["from": from, "paths": paths], options: [.sortedKeys])).flatMap { String(data: $0, encoding: .utf8) } ?? "{}"
    }
    private enum InvalidRepoReason: Hashable {
        case badName, leadingDot, nameTooLong, dotDot, pathTooLong, badParent

        func clause(plural: Bool) -> String {
            switch self {
            case .badName: return "folder names must be letters, digits and ._- only"
            case .leadingDot: return "folder names starting with “.” aren’t supported"
            case .nameTooLong: return plural ? "folder names over 100 characters aren’t supported" : "the folder name is over 100 characters"
            case .dotDot: return "paths with “..” aren’t supported"
            case .pathTooLong: return plural ? "paths over 301 characters aren’t supported" : "the path is over 301 characters"
            case .badParent: return "a folder above \(plural ? "them" : "it") has a character other than letters, digits, spaces and ._@+~(),#=%-'&[]"
            }
        }
    }
    /// Classify one entry from `invalid_repos` into what to show (name vs full path) and why it can't be added.
    private nonisolated static func classifyInvalidRepo(_ path: String) -> (label: String, reason: InvalidRepoReason) {
        let name = repoFolderName(path)
        let validNameChars = path != "/" && name != "/" && name.range(of: #"\A[\p{L}\p{N}_.-]+\z"#, options: .regularExpression) != nil
        if !validNameChars { return (name, .badName) }
        if hasParentTraversalSegment(path) { return (path, .dotDot) }
        if name.hasPrefix(".") { return (name, .leadingDot) }
        if name.unicodeScalars.count > 100 { return (name, .nameTooLong) }
        if path.unicodeScalars.count > 301 { return (path, .pathTooLong) }
        return (path, .badParent)
    }
    /// Single-folder refusal message for one entry from `invalid_repos`.
    nonisolated static func singleInvalidRepoError(_ path: String) -> String {
        let (label, reason) = classifyInvalidRepo(path)
        switch reason {
        case .badName: return "Greenlight needs a folder name of letters, digits and ._- only."
        case .nameTooLong: return "Greenlight needs a folder name of 100 characters or fewer."
        case .leadingDot, .dotDot, .pathTooLong, .badParent: return "Greenlight can’t open \(label): \(reason.clause(plural: false))."
        }
    }
    /// One or more skipped invalid repos grouped by their exact reason, so a bad folder name isn't lumped with bad paths.
    nonisolated static func skippedInvalidReposNote(_ rawPaths: [String]) -> String? {
        guard !rawPaths.isEmpty else { return nil }
        var order: [InvalidRepoReason] = []
        var grouped: [InvalidRepoReason: [String]] = [:]
        for raw in rawPaths {
            let (label, reason) = classifyInvalidRepo(raw)
            if grouped[reason] == nil { order.append(reason) }
            grouped[reason, default: []].append(label)
        }
        if order.count == 1, let reason = order.first, let items = grouped[reason] {
            return "Skipped \(items.joined(separator: ", ")): \(reason.clause(plural: items.count > 1))."
        }
        let clauses = order.compactMap { reason -> String? in
            guard let items = grouped[reason] else { return nil }
            return "\(items.joined(separator: ", ")) (\(reason.clause(plural: items.count > 1)))"
        }
        return "Skipped \(clauses.joined(separator: "; "))."
    }
    static func skippedRepoNamesNote(_ j: [String: Any]) -> String? {
        skippedInvalidReposNote((j["invalid_repos"] as? [String]) ?? [])
    }
    func importRun(apply: Bool) {
        let body = importBody
        importDone = ""; status = ""
        call(apply ? "import-apply" : "import-preview", "-", body) { j in
            // a preview answered after the picks changed is for something else: Import must only follow its own preview
            if !apply && body != self.importBody { return }
            self.importPlan = j
            let n = (j["repos"] as? [Any])?.count ?? 0, g = (j["goals"] as? [String: Any])?.count ?? 0
            if apply {  // the preview goes; a source that failed during the import itself still says so
                let srcs = (j["sources"] as? [String: Any]) ?? [:]
                let failed = srcs.compactMap { k, v in k != "folder" && (v as? [String: Any])?["error"] != nil ? k : nil }.sorted()
                let folder = (srcs["folder"] as? [String: Any])?["error"] as? String
                self.importDone = "Imported \(n) repo\(n == 1 ? "" : "s") and \(g) goal\(g == 1 ? "" : "s")."
                    + (failed.isEmpty ? "" : " Couldn't read \(failed.joined(separator: ", ")): run it again once \(failed.count == 1 ? "it's" : "they're") up.")
                    + (folder.map { " Skipped \($0.contains("; ") ? "folders" : "a folder"): \($0)." } ?? "")
                    + (Self.skippedRepoNamesNote(j).map { " \($0)" } ?? "")
                    + ((j["hints"] as? [String]) ?? []).map { "\n\($0)" }.joined()
                self.importPlan = nil
            }
        }
    }

    func call(_ op: String, _ arg: String, _ stdin: String = "", saving isSave: Bool = false, onError: (() -> Void)? = nil, report: ((String) -> Void)? = nil,
              _ done: @escaping ([String: Any]) -> Void) {  // report: takes the error in place of the status line every tab shows
        pending += 1; busy = true
        if isSave { pendingSaves += 1; saving = true }
        let h = targetHost
        executor.run(DashCommand.task(op, arg), on: h, stdin: stdin) { [weak self] result in
            guard let self else { return }
            self.pending = max(0, self.pending - 1); self.busy = self.pending > 0
            if isSave { self.pendingSaves = max(0, self.pendingSaves - 1); self.saving = self.pendingSaves > 0 }
            let j = result.jsonObject() ?? ["error": noAnswer(host: h, result: result)]
            if let e = j["error"] as? String {
                if let report { report(e) } else { self.status = e }
                onError?()
            } else { done(j) }
        }
    }
    private func addRepos(_ payload: [String: Any], local: Bool = false) {
        let list = (payload["repos"] as? [[String: Any]]) ?? []
        var names = [String]()
        for item in list {
            let path = item["path"] as? String ?? ""
            let name = (item["name"] as? String).flatMap { $0.isEmpty ? nil : $0 }
                ?? path.split(separator: "/").last.map(String.init)
            guard let n = name, !n.isEmpty else { continue }
            if let forge = item["host"] as? String, repoForges[n] == nil { repoForges[n] = forge }
            if !path.isEmpty && repoPaths[n] == nil { repoPaths[n] = path }
            if let checkout = item["checkout"] as? String, !checkout.isEmpty {
                if local { if localRepoCheckouts[n] == nil { localRepoCheckouts[n] = checkout } }
                else if repoCheckouts[n] == nil { repoCheckouts[n] = checkout }
            }
            names.append(n)
        }
        for checkout in (payload["registered"] as? [String]) ?? [] where !checkout.isEmpty {
            let n = repoFolderName(checkout)
            guard !n.isEmpty else { continue }
            if local { if localRepoCheckouts[n] == nil { localRepoCheckouts[n] = checkout } }
            else if repoCheckouts[n] == nil { repoCheckouts[n] = checkout }
            names.append(n)
        }
        if !local, let ade = payload["ade"] as? String, !ade.isEmpty { adeBackend = ade }
        repos = Array(Set(repos + names + (repo.isEmpty ? [] : [repo]))).sorted()
        if repo.isEmpty, let r = repos.first { pick(r) }
    }
    private func removePayload(forgePath: String?, checkout: String?) -> String {
        var obj = [String: String]()
        if let fp = forgePath, !fp.isEmpty { obj["path"] = fp }
        if let co = checkout, !co.isEmpty { obj["checkout"] = co }
        guard !obj.isEmpty, let d = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys, .withoutEscapingSlashes]),
              let s = String(data: d, encoding: .utf8) else { return "{}" }
        return s
    }
    func removeRepo(_ r: String, done: @escaping (String) -> Void) {
        guard !r.isEmpty else { return }
        let forge = repoPaths[r]
        let primaryBody = removePayload(forgePath: forge, checkout: repoCheckouts[r])
        let localBody = removePayload(forgePath: forge, checkout: localRepoCheckouts[r])
        status = ""; projNote = ""
        call("repo-remove", r, primaryBody, onError: { [weak self] in
            guard let self else { return }
            self.projNote = self.status
        }) { [weak self] j in
            guard let self else { return }
            if !isLocalHost(host) && !uitest && !selftest {
                self.executor.run(DashCommand.task("repo-remove", r), on: "local", stdin: localBody)
            }
            let aliases = Set([r] + self.repoPaths.filter { $0.value == r }.map(\.key))
            self.repos.removeAll { aliases.contains($0) }
            for k in aliases {
                self.repoPaths.removeValue(forKey: k)
                self.repoCheckouts.removeValue(forKey: k)
                self.localRepoCheckouts.removeValue(forKey: k)
                self.repoHosts.removeValue(forKey: k)
            }
            if let fp = forge { self.repoHosts.removeValue(forKey: fp) }
            self.hostSync.remove(r, forge)
            if aliases.contains(self.repo) {
                self.repo = ""; self.clearRepo()
            }
            let note = j["note"] as? String ?? ""
            self.status = note.isEmpty ? "Removed \(r)." : note
            done(note)
        }
    }
    func load() {
        if loaded { return }
        loaded = true
        repoHosts = hostSync.current()
        call("repos", "-") { self.addRepos($0) }
        call("repo-hosts", "-") { j in
            let parsed = parseRepoHosts(j["hosts"])
            if !parsed.isEmpty {
                self.repoHosts = mergeRepoHostMaps(self.repoHosts, parsed)
                self.hostSync.merge(parsed)
            }
        }
        if !isLocalHost(host) && !uitest && !selftest {
            executor.run(DashCommand.task("repos", "-"), on: "local") { [weak self] result in
                guard result.succeeded, let j = result.jsonObject() else { return }
                self?.addRepos(j, local: true)
            }
            executor.run(DashCommand.task("repo-hosts", "-"), on: "local") { [weak self] result in
                guard result.succeeded, let self, let j = result.jsonObject() else { return }
                let parsed = parseRepoHosts(j["hosts"])
                guard !parsed.isEmpty else { return }
                // Keep server mode if already known; inherit local Mac-only repos and local needs_mac detection
                var combined = self.repoHosts
                for (k, v) in parsed {
                    if let ex = combined[k] {
                        let needs = ex.needsMac || v.needsMac
                        let reason = !ex.reason.isEmpty ? ex.reason : v.reason
                        let target = (ex.mode == "mac" || (ex.mode == "auto" && needs)) ? "mac" : "server"
                        combined[k] = RepoHostInfo(mode: ex.mode, target: target, needsMac: needs, reason: reason)
                    } else {
                        combined[k] = v
                    }
                }
                self.repoHosts = combined
                self.hostSync.merge(combined)
            }
        }
        loadInstructions()
        call("chat-allow-list", "-") { self.chatAllow = $0["rules"] as? [String] ?? [] }
        loadNotes()
    }
    func loadInstructions() {
        instructionsError = ""
        call("instructions-get", "-", report: { self.instructionsError = $0 }) {
            if !self.instructionsEdited { self.gotInstructions($0) }
            self.instructionsLoaded = true
        }
    }
    private func gotInstructions(_ j: [String: Any]) { instructions = j["text"] as? String ?? ""; savedInstructions = instructions }
    func loadNotes() {
        notesError = ""
        call("memory-list", "-", report: { self.notesError = $0 }) { self.gotNotes($0) }
    }
    /// Nothing of the last repo's stays on the page, where a save or a switch would write it to the next one.
    private func clearRepo() {
        stages = []; options = [:]; loadedOptions = [:]; rules = ""; checklist = ""; intro = ""; source = ""; loadedDoc = [:]; lifecycleRepo = ""
        autoKinds = []; autoOn = [:]; autoRepo = ""
        cfgKeys = []; cfgWarnings = []; cfgFiles = []; cfgDraft = [:]; cfgError = ""; cfgRepo = ""
        lifecycleLoading = ""; autoLoading = ""; cfgLoading = ""
        clearPrompt()
    }
    private func clearPrompt() {
        review = ""; reviewDefault = ""; reviewOwn = false; promptModel = ""; promptEffort = ""; promptFor = ""
        reviewInheritedFrom = ""; reviewInheritedText = ""
        promptInheritedAgentFrom = ""; promptInheritedModel = ""; promptInheritedEffort = ""
        promptLoading = ""
    }
    private func getLifecycle(_ r: String, _ seq: Int, clearOnChange: Bool = false) {
        lifecycleLoadSeq += 1
        let loadSeq = lifecycleLoadSeq
        lifecycleLoading = r; lifecycleHostSeq = seq
        call("lifecycle-get", r, report: { [weak self] e in
            guard let self, self.lifecycleLoadSeq == loadSeq else { return }
            self.lifecycleLoading = ""
            if self.repo == r { self.repoError = e }
        }) { [weak self] j in
            guard let self, self.lifecycleLoadSeq == loadSeq else { return }
            self.lifecycleLoading = ""
            guard self.repo == r, !self.lifecycleEdited else { return }
            self.got(j, for: r, clearOnChange: clearOnChange, applyHost: self.hostSeqByRepo[r] == seq)
        }
    }
    /// A change (asked for at seq) answered while r's page isn't loaded, as after you left and came back: that load may have read the host
    /// before the change, and the answer may be older than another change since. Load again instead; what's read now has them all.
    private func reloadLifecycle(_ r: String, _ seq: Int) -> Bool {
        guard repo == r, !lifecycleLoaded else { return false }
        getLifecycle(r, max(seq, lifecycleHostSeq), clearOnChange: true); return true  // the later of the two, so a host picked since stays
    }
    private func getAuto(_ r: String) {
        autoLoadSeq += 1
        let loadSeq = autoLoadSeq
        autoLoading = r
        call("autorun-get", r, report: { [weak self] e in
            guard let self, self.autoLoadSeq == loadSeq else { return }
            self.autoLoading = ""
            if self.repo == r { self.repoError = e }
        }) { [weak self] j in
            guard let self, self.autoLoadSeq == loadSeq else { return }
            self.autoLoading = ""
            if self.repo == r { self.gotAuto(j) }
        }
    }
    private func getConfig(_ r: String) {
        cfgError = ""
        let cfgSeq = nextCfgSeq(for: r)
        cfgLoading = r
        call("repo-config-get", r, report: { [weak self] e in
            guard let self, self.repo == r, self.cfgSeqByRepo[r] == cfgSeq else { return }
            self.cfgLoading = ""
            self.cfgError = e
        }) { [weak self] j in
            guard let self, self.repo == r, self.cfgSeqByRepo[r] == cfgSeq else { return }
            self.cfgLoading = ""
            self.gotConfig(j)
        }
    }
    /// Ask again for only what didn't come: the parts that did may hold edits.
    func retryRepo() {
        guard !repo.isEmpty else { return }
        let needLifecycle = !lifecycleLoaded && lifecycleLoading != repo
        let needPrompt = !promptLoaded && promptLoading != "\(repo)/\(kind)"
        let needAuto = !autoLoaded && autoLoading != repo
        if needLifecycle || needPrompt || needAuto { repoError = "" }
        if needLifecycle { getLifecycle(repo, nextHostSeq(for: repo)) }
        if needPrompt { getPrompt() }
        if needAuto { getAuto(repo) }
        if !cfgLoaded && cfgLoading != repo { getConfig(repo) }
    }
    func pickKind(_ k: String) {
        guard k != kind, mayDrop(promptEdited ? ["prompt"] : [], of: repo) else { return }
        if lifecycleLoaded && autoLoaded { repoError = "" }  // it was the last prompt's
        kind = k; getPrompt()
    }
    /// pick, for a click: never over edits without asking, and never reload a repo that's already open.
    func open(_ r: String, kind k: String? = nil) {
        if repo == r {
            if let k { pickKind(k) }
            if repoUnloaded || !cfgLoaded { retryRepo() }
            return
        }
        guard mayDrop(repoEdits, of: repo) else { return }
        if let k { kind = k }
        pick(r)
    }
    func pick(_ r: String) {
        if repo != r { clearRepo() }
        repo = r; status = ""; repoError = ""; if !repos.contains(r) { repos = (repos + [r]).sorted() }
        let seq = nextHostSeq(for: r)
        if let cached = lookupRepoHost(r, in: repoHosts) ?? lookupRepoHost(r, in: hostSync.current()) {
            repoHostMode = cached.mode; repoHostTarget = cached.target
            repoNeedsMac = cached.needsMac; repoNeedsMacReason = cached.reason
        } else {
            repoHostMode = "server"; repoHostTarget = "server"; repoNeedsMac = false; repoNeedsMacReason = ""
        }
        getLifecycle(r, seq)
        getPrompt()
        getAuto(r)
        cfgKeys = []; cfgWarnings = []; cfgFiles = []; cfgDraft = [:]; cfgRepo = ""
        getConfig(r)
    }
    func gotConfig(_ j: [String: Any]) {
        cfgError = ""; cfgRepo = repo; cfgLoading = ""
        cfgKeys = ((j["keys"] as? [[String: Any]]) ?? []).map(RepoConfigKey.init).filter { !$0.key.isEmpty }
        cfgWarnings = (j["warnings"] as? [String] ?? []) + (j["set_warnings"] as? [String] ?? [])
        cfgFiles = j["files"] as? [String] ?? []
    }
    /// Override one key for you (value: JSON text, or a bare string; raw: the text as it is), or with nil reset it to the repo's. Mirrored to this Mac
    /// when greenlight runs on a server, as the lifecycle is, so agents on either host see the same override.
    func setConfig(_ key: String, _ text: String?, raw: Bool = false) {
        guard !repo.isEmpty else { return }
        let r = repo, seq = nextCfgSeq(for: r)
        cfgLoading = ""  // a load still on its way is dropped now: if this fails, reopening asks again
        let draftAtSubmit = cfgDraft[key]
        var body: [String: Any] = ["key": key]
        if let text {
            let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
            body["value"] = raw ? text : t.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0, options: [.fragmentsAllowed]) } ?? t
        } else { body["reset"] = true }
        guard let d = try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys]), let s = String(data: d, encoding: .utf8) else { return }
        status = ""
        call("repo-config-set", r, s) { [weak self] j in
            guard let self else { return }
            let okMsg: String
            if text != nil {
                okMsg = "Saved your \(key)."
            } else {
                let row = ((j["keys"] as? [[String: Any]]) ?? []).first(where: { ($0["key"] as? String) == key })
                switch row?["source"] as? String {
                case "you": okMsg = "Dropped this repo's \(key) override; a shared override still applies."
                case "repo": okMsg = "Reset \(key) to the repo's."
                default: okMsg = "Dropped your \(key) override."
                }
            }
            if self.repo == r && self.cfgSeqByRepo[r] == seq {
                if (text == nil ? self.cfgDraft[key] == draftAtSubmit : self.cfgDraft[key] == text) { self.cfgDraft[key] = nil }
                self.gotConfig(j)
                self.status = okMsg
            }
            if self.mirrorLocal {
                guard let identity = j["identity"] as? String, !identity.isEmpty else {
                    if self.repo == r && self.cfgSeqByRepo[r] == seq {
                        self.status = "\(okMsg) Local mirror skipped because the server could not identify the repository."
                    }
                    return
                }
                var mirror = body
                mirror["identity"] = identity
                guard let data = try? JSONSerialization.data(withJSONObject: mirror, options: [.sortedKeys]) else { return }
                self.executor.run(DashCommand.task("repo-config-mirror", r), on: "local", stdin: String(decoding: data, as: UTF8.self)) { [weak self] res in
                    guard let self, self.repo == r, self.cfgSeqByRepo[r] == seq else { return }
                    let err = !res.succeeded ? (res.stderrTail.isEmpty ? "exit \(res.exitCode)" : res.stderrTail) : (res.jsonObject()?["error"] as? String)
                    if let err, !err.isEmpty { self.status = "\(okMsg) Local mirror failed: \(err)" }
                }
            }
        }
    }
    func applyHostInfo(_ raw: [String: Any]?, for r: String, clearOnChange: Bool) {
        let localKnown = lookupRepoHost(r, in: hostSync.current())
        let optHost = (repo == r ? options["host"] : nil) ?? (raw?["options"] as? [String: String])?["host"]
        let m = (raw?["mode"] as? String ?? optHost ?? "server").lowercased()
        let mode = ["server", "mac", "auto"].contains(m) ? m : "server"
        let needs = (raw?["needs_mac"] as? Bool ?? false) || (localKnown?.needsMac ?? false)
        let reason = !(raw?["reason"] as? String ?? "").isEmpty ? (raw?["reason"] as? String ?? "") : (localKnown?.reason ?? "")
        let target = (mode == "mac" || (mode == "auto" && needs)) ? "mac" : "server"
        let info = RepoHostInfo(mode: mode, target: target, needsMac: needs, reason: reason)
        repoHosts = setRepoHostInMap(repoHosts, repo: r, info: info)
        if repo == r {
            repoHostMode = info.mode; repoHostTarget = info.target
            repoNeedsMac = info.needsMac; repoNeedsMacReason = info.reason
        }
        hostSync.update(r, info, clearOnChange)
    }
    func setHost(_ mode: String) {
        guard ["server", "mac", "auto"].contains(mode), !repo.isEmpty else { return }
        let r = repo, prevMode = repoHostMode, prevTarget = repoHostTarget, prevOpt = options["host"]
        let seq = nextHostSeq(for: r)
        repoHostMode = mode
        let needs = repoNeedsMac || (lookupRepoHost(r, in: hostSync.current())?.needsMac ?? false)
        repoHostTarget = (mode == "mac" || (mode == "auto" && needs)) ? "mac" : "server"
        if mode == "server" { options["host"] = nil } else { options["host"] = mode }
        call("host-set", r, mode, onError: { [weak self] in
            guard let self, self.repo == r, self.hostSeqByRepo[r] == seq else { return }
            self.repoHostMode = prevMode; self.repoHostTarget = prevTarget; self.options["host"] = prevOpt
        }) { [weak self] j in
            guard let self else { return }
            if !isLocalHost(host) && !uitest && !selftest {
                self.executor.run(DashCommand.task("host-set", r), on: "local", stdin: mode)
            }
            guard self.hostSeqByRepo[r] == seq else { return }
            if let opts = j["options"] as? [String: String], self.repo == r { self.options = opts; self.loadedOptions = opts; self.loadedDoc["options"] = nil }  // yours now
            if let src = j["source"] as? String, self.repo == r { self.source = src }
            self.applyHostInfo(j, for: r, clearOnChange: true)
        }
    }
    func gotAuto(_ j: [String: Any]) {
        autoKinds = (j["kinds"] as? [[String: Any]] ?? []).map { (kind: $0["kind"] as? String ?? "", when: $0["when"] as? String ?? "", gates: $0["gates"] as? [String] ?? []) }
        autoOn = j["on"] as? [String: Int] ?? [:]
        autoRepo = repo
    }
    func setAuto(_ k: String, _ gate: Int?) {  // saved at once; nil = off
        let r = repo, before = autoOn
        autoOn[k] = gate; status = ""
        if gate != nil { ud.set(true, forKey: "autorun") }  // the app keeps the Basement's page loaded and its workspaces fresh from now on
        autoLoadSeq += 1; autoLoading = ""
        let s = String(decoding: (try? JSONSerialization.data(withJSONObject: autoOn)) ?? Data(), as: UTF8.self)
        call("autorun-set", r, s, onError: { [weak self] in if self?.repo == r { self?.autoOn = before } }) { [weak self] j in  // not saved: not on
            guard let self, self.repo == r else { return }
            if self.autoLoaded { self.gotAuto(j) } else { self.getAuto(r) }  // see reloadLifecycle
        }
    }
    func getPrompt() {
        let r = repo, k = kind, key = "\(r)/\(k)"
        if !promptLoaded { clearPrompt() }
        promptLoadSeq += 1
        let loadSeq = promptLoadSeq
        promptLoading = key
        call("prompt-get", key, report: { [weak self] e in
            guard let self, self.promptLoadSeq == loadSeq else { return }
            self.promptLoading = ""
            if self.repo == r && self.kind == k { self.repoError = e }
        }) { [weak self] j in
            guard let self, self.promptLoadSeq == loadSeq else { return }
            self.promptLoading = ""
            if self.repo == r && !self.promptEdited { self.gotReview(j) }
        }
    }
    func gotReview(_ j: [String: Any]) {
        guard j["kind"] as? String == kind else { return }  // an answer for the tab you just left
        review = j["text"] as? String ?? ""; reviewDefault = j["default"] as? String ?? ""; reviewOwn = j["own"] as? Bool ?? false
        reviewVars = (j["vars"] as? [String] ?? []).map { "{\($0)}" } + ["{default}"]
        promptModel = j["model"] as? String ?? ""; promptEffort = j["effort"] as? String ?? ""
        reviewInheritedFrom = j["inherited_from"] as? String ?? ""
        reviewInheritedText = j["inherited_text"] as? String ?? ""
        promptInheritedAgentFrom = j["inherited_agent_from"] as? String ?? ""
        promptInheritedModel = j["inherited_model"] as? String ?? ""
        promptInheritedEffort = j["inherited_effort"] as? String ?? ""
        promptFor = "\(repo)/\(kind)"; savedPrompt = promptNow
    }
    func saveReview() {  // empty or Default: back to the default (dash.py deletes yours)
        guard promptLoaded else { status = "This prompt hasn't loaded yet."; return }
        promptLoadSeq += 1; promptLoading = ""
        let r = repo, k = kind, text = review, model = promptModel, sent = promptNow, asked = promptLoadSeq
        let hadOwn = savedPrompt.first == "own"
        let own = reviewOwn && !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        let pick = String(decoding: (try? JSONSerialization.data(withJSONObject: model.isEmpty ? [:] : ["model": model, "effort": promptEffort])) ?? Data(), as: UTF8.self)
        let savePrompt: () -> Void = { [weak self] in
            guard let self else { return }
            self.call("prompt-set", "\(r)/\(k)", own ? text : "", saving: true) { [weak self] j in
                guard let self, self.repo == r else { return }
                if self.kind == k {
                    let inheritedFrom = (j["inherited_from"] as? String) ?? ""
                    self.status = own ? "Saved the prompt."
                        : inheritedFrom.isEmpty ? "Using the default prompt."
                        : hadOwn ? "Cleared this repo’s prompt; still inheriting from \(inheritedFrom)."
                        : "Saved; still inheriting the prompt from \(inheritedFrom)."
                }
                if self.kind == k && !self.promptLoaded { self.getPrompt(); return }  // see reloadLifecycle
                let edited = self.kind == k && self.promptNow != sent && (self.promptLoadSeq == asked || self.promptEdited), typed = (self.review, self.reviewOwn, self.promptModel, self.promptEffort)
                self.gotReview(j)
                if edited { (self.review, self.reviewOwn, self.promptModel, self.promptEffort) = typed }  // typed while the save ran
            }
        }
        call("prompt-agent-set", "\(r)/\(k)", pick, saving: true, onError: { [weak self] in
            guard let self else { return }
            if model.isEmpty { savePrompt(); return }  // Default on an older host (no op): the prompt still saves
            if self.repo == r && self.kind == k { self.status = "Couldn't save the agent: \(self.status)." }
        }) { _ in savePrompt() }
    }
    func got(_ j: [String: Any], for targetRepo: String? = nil, clearOnChange: Bool = false, applyHost: Bool = true) {
        let r = targetRepo ?? repo
        let keptHostOpt = options["host"]
        if repo == r {
            builtins = j["builtins"] as? [String: String] ?? [:]
            stages = ((j["stages"] as? [[String: String]]) ?? []).map {
                Stage(key: $0["key"] ?? "", req: $0["req"] ?? "", done: $0["done"] ?? "", run: $0["run"] ?? "", owner: $0["owner"] ?? "", phase: $0["phase"] ?? "",
                      own: builtins[$0["key"] ?? ""] == nil)
            }
            let served = j["options"] as? [String: String] ?? [:]
            var newOpts = served
            if !applyHost { newOpts["host"] = keptHostOpt }
            options = newOpts
            loadedOptions = served
            rules = j["rules"] as? String ?? ""; checklist = j["checklist"] as? String ?? ""
            intro = j["intro"] as? String ?? ""; source = j["source"] as? String ?? ""
            let tracks = Set(j["tracks_base"] as? [String] ?? [])  // an older host sends none: a save writes every part, as it did
            var shown = lifecycleDoc()
            shown["options"] = served  // the host's, not a host pick in flight
            loadedDoc = shown.filter { tracks.contains($0.key) }
            lifecycleRepo = r; savedLifecycle = lifecycleNow
            loadedDoc["src"] = j["tracks_src"] as? String  // their base's kind: a save treats them as unsent only while it's the same kind
        }
        if applyHost { applyHostInfo(j["host_info"] as? [String: Any], for: r, clearOnChange: clearOnChange) }
    }
    func save() {
        guard lifecycleLoaded else { status = "This lifecycle hasn't loaded yet."; return }
        for s in stages where s.own {
            if builtins[s.key] != nil { status = "\(s.key) is a built-in stage’s key. Give yours another."; return }
            if s.done.hasPrefix("label="), s.done.dropFirst(6).trimmingCharacters(in: .whitespaces).isEmpty {
                status = "Enter a label name for stage \(s.key)."; return
            }
            if s.done.hasPrefix("check="), s.done.dropFirst(6).trimmingCharacters(in: .whitespaces).isEmpty {
                status = "Enter a CI check name for stage \(s.key)."; return
            }
        }
        for (k, v) in options where v.contains("`") || v.contains("\n") || v.contains("\r") {
            status = "Option \(k) can't contain backticks or newlines."; return
        }
        let r = repo
        var doc = lifecycleDoc()
        doc["loaded"] = loadedDoc
        let s = String(decoding: (try? JSONSerialization.data(withJSONObject: doc)) ?? Data(), as: UTF8.self)
        let seq = nextHostSeq(for: r), sent = lifecycleNow
        lifecycleLoadSeq += 1; lifecycleLoading = ""
        let asked = lifecycleLoadSeq
        call("lifecycle-set", r, s, saving: true) { [weak self] j in
            guard let self else { return }
            if !isLocalHost(host) && !uitest && !selftest {
                self.executor.run(DashCommand.task("lifecycle-set", r), on: "local", stdin: s)
            }
            if self.reloadLifecycle(r, seq) { self.status = "Saved."; return }
            // reloaded since (you left and came back): what differs from sent may be the host's older text, not yours
            let edited = self.repo == r && self.lifecycleNow != sent && (self.lifecycleLoadSeq == asked || self.lifecycleEdited), typed = (self.stages, self.options, self.rules, self.checklist, self.intro)
            self.got(j, for: r, clearOnChange: true, applyHost: self.hostSeqByRepo[r] == seq)
            if edited {  // typed while the save ran; the host saves by itself
                let host = self.options["host"]
                (self.stages, self.options, self.rules, self.checklist, self.intro) = typed; self.options["host"] = host
            }
            if self.repo == r { self.status = "Saved." }
        }
    }
    /// A stage of your own goes in before the last one, under the first free key: a stage taken out leaves a gap, and keys can't repeat.
    func addOwnStage() {
        let key = (stages.count + 1 ... 2 * stages.count + 1).lazy.map { "stage\($0)" }.first { k in !self.stages.contains { $0.key == k } } ?? "stage"
        stages.insert(Stage(key: key, req: "", done: "signoff", own: true), at: max(0, stages.count - 1))
    }
    /// The page's lifecycle as lifecycle-set takes it.
    func lifecycleDoc() -> [String: Any] {
        ["stages": stages.map { ["key": $0.key, "req": $0.req, "done": $0.done, "run": $0.run, "owner": $0.owner, "phase": $0.phase] },
         "options": options, "rules": rules, "checklist": checklist, "intro": intro]
    }
    /// Reads a boolean lifecycle option using `scripts/gl_core/lifecycle.py`'s `flag_on` semantics.
    func flagOption(_ key: String) -> Bool {
        lifecycleFlagOn(options[key])
    }
    /// Toggles a boolean lifecycle option without deleting an explicit `=false`/`=no`/`=off`/`=0` opt-out
    /// or losing the loaded spelling on a round-trip back to the loaded state.
    func setFlagOption(_ key: String, _ on: Bool) {
        if on {
            if lifecycleFlagOn(options[key]) { return }
            if let orig = loadedOptions[key], lifecycleFlagOn(orig) {
                options[key] = orig
            } else {
                options[key] = ""
            }
            return
        }
        if let cur = options[key], !lifecycleFlagOn(cur) { return }
        if let orig = loadedOptions[key], !lifecycleFlagOn(orig) {
            options[key] = orig
        } else {
            options[key] = nil
        }
    }
    /// Reads a lowercased, trimmed choice lifecycle option (e.g. `merge_method`).
    func choiceOption(_ key: String) -> String {
        (options[key] ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    }
    /// Sets a choice lifecycle option without dirtying `lifecycleEdited` on a no-op or round-trip back to the loaded value.
    func setChoiceOption(_ key: String, _ value: String) {
        let norm = value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard norm != choiceOption(key) else { return }
        let loadedNorm = (loadedOptions[key] ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if norm == loadedNorm {
            options[key] = loadedOptions[key]
            return
        }
        if norm.isEmpty { options[key] = nil } else { options[key] = norm }
    }
    private static func humanApprovalValue(in opts: [String: String]) -> String {
        if let v = opts["human_approval"]?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           v == "true" || v == "false" {
            return v
        }
        return lifecycleFlagOn(opts["no_human_approval"]) ? "false" : ""
    }
    /// Reads the `human_approval` picker value (`"true"`, `"false"`, or `""` for global default),
    /// matching `scripts/gl_core/lifecycle.py`'s `repo_human_approval`.
    func humanApprovalOption() -> String {
        Self.humanApprovalValue(in: options)
    }
    /// Sets `human_approval` (`"true"`, `"false"`, or `""` for default) and clears legacy `no_human_approval` on change,
    /// restoring the loaded approval keys when returning to the loaded selection.
    func setHumanApprovalOption(_ value: String) {
        let norm = value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard norm != humanApprovalOption() else { return }
        if norm == Self.humanApprovalValue(in: loadedOptions) {
            options["human_approval"] = loadedOptions["human_approval"]
            options["no_human_approval"] = loadedOptions["no_human_approval"]
            return
        }
        options["no_human_approval"] = nil
        if norm.isEmpty { options["human_approval"] = nil } else { options["human_approval"] = norm }
    }
    func reset() {
        let r = repo
        let seq = nextHostSeq(for: r)
        lifecycleLoadSeq += 1; lifecycleLoading = ""
        call("lifecycle-reset", r, saving: true) { [weak self] j in
            guard let self else { return }
            if !isLocalHost(host) && !uitest && !selftest {
                self.executor.run(DashCommand.task("lifecycle-reset", r), on: "local")
            }
            if self.reloadLifecycle(r, seq) { self.status = "Back to the \(j["source"] as? String ?? "default") lifecycle."; return }
            self.got(j, for: r, clearOnChange: true, applyHost: self.hostSeqByRepo[r] == seq)
            if self.repo == r { self.status = "Back to the \(self.source) lifecycle." }
        }
    }
    func removeChatAllow(_ rule: String) { call("chat-allow-rm", rule) { self.chatAllow = $0["rules"] as? [String] ?? [] } }
    func saveInstructions() {  // empty: dash.py deletes the file, so never before it loaded
        guard instructionsLoaded else { status = "Your instructions haven't loaded yet."; return }
        let sent = instructions
        call("instructions-set", "-", sent, saving: true) {
            let typed = self.instructions
            self.gotInstructions($0); self.status = "Saved."
            if typed != sent { self.instructions = typed }  // typed while the save ran
        }
    }
    func gotNotes(_ j: [String: Any]) {
        notes = ((j["notes"] as? [[String: String]]) ?? []).map { (name: $0["name"] ?? "", text: $0["text"] ?? "") }
        notesLoaded = true
        if !noteNew && !noteEdited && !notes.contains(where: { $0.name == note }) { note = ""; noteText = ""; savedNote = "" }
    }
    private func showNote(_ name: String, _ text: String, new: Bool) {
        guard mayDrop(noteEdited ? [note.isEmpty ? "new note" : "note \(note)"] : []) else { return }
        note = name; noteText = text; savedNote = text; noteNew = new; status = ""
    }
    func newNote() { showNote("", "---\nname: \ndescription: \nmetadata:\n  type: project\n---\n\n", new: true) }
    func openNote(_ n: (name: String, text: String)) {
        if !noteNew && note == n.name && noteEdited { return }  // already open: its text as saved would drop the edits
        showNote(n.name, n.text, new: false)
    }
    func saveNote() {
        if noteNew && !notesLoaded { status = "Your notes haven't loaded yet."; return }
        if noteTaken { status = "A note named \(note) already exists. Pick another name."; return }
        let n = note, text = noteText
        call("memory-set", n, text, saving: true) {
            if self.note == n { self.noteNew = false; self.savedNote = text }
            self.gotNotes($0); self.status = "Saved \(n)."
        }
    }
    func deleteNote() { let n = note; call("memory-delete", n, saving: true) { if self.note == n { self.savedNote = self.noteText }; self.gotNotes($0); self.status = "Deleted \(n)." } }
}

