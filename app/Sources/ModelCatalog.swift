import Foundation

enum ModelDiscovery {
    case idle, loading, loaded, failed

    func caption(source: String?) -> String? {
        if let source { return "Catalog · \(source)" }
        return self == .failed ? "Bundled · discovery unavailable" : nil
    }
}

let models = [("Opus 5.5", "claude-opus-5-5"), ("Sonnet 5.5", "claude-sonnet-5-5"), ("Haiku 5.5", "claude-haiku-5-5"),
              ("Fable 5.1", "claude-fable-5-1"),
              ("Gemini 4 Neon · Low", "gemini-4-neon-low"), ("Gemini 4 Neon · Medium", "gemini-4-neon-medium"),
              ("Gemini 4 Neon · High", "gemini-4-neon-high"), ("Gemini 4 Neon · Extra high", "gemini-4-neon-xhigh"),
              ("Gemini 4 Argon · Medium", "gemini-4-argon-medium"), ("Gemini 4 Hydrogen · Medium", "gemini-4-hydrogen-medium"),
              ("Gemini 3.8 Flash · Medium", "gemini-3.8-flash-medium"),
              ("Claude default", "claude"), ("Codex", "codex"), ("Antigravity", "agy"), ("OpenCode", "opencode"), ("Pi", "pi"), ("Gemini CLI", "gemini")]
let knownHarnesses: Set<String> = ["claude", "codex", "agy", "opencode", "pi", "gemini"]
let effortSuffixes = ["-low", "-medium", "-high", "-xhigh", "-max"]
/// Which harness runs `model` (mirrors `harness.harness_of`): claude-*, gpt-*/codex-*/o<N>, gemini-*/gpt-oss-*, <harness>:<model>, or a harness name.
func harnessOf(_ model: String) -> String {
    if knownHarnesses.contains(model) { return model }
    if let i = model.firstIndex(of: ":") {
        let head = String(model[..<i])
        if knownHarnesses.contains(head) { return head }
    }
    if model.hasPrefix("claude-") { return "claude" }
    if model.hasPrefix("gemini-") || model.hasPrefix("gpt-oss-") { return "agy" }
    if model.hasPrefix("gpt-") || model.hasPrefix("codex-") { return "codex" }
    if model.hasPrefix("o"), model.dropFirst().first?.isNumber == true { return "codex" }
    return model
}
/// (harness, model id or nil for that harness's default), matching `harness.route`.
func routeModel(_ model: String) -> (harness: String, id: String?) {
    let h = harnessOf(model)
    if !knownHarnesses.contains(h) { return ("claude", model.isEmpty ? nil : model) }
    if model == h { return (h, nil) }
    if model.hasPrefix(h + ":") {
        let rest = String(model.dropFirst(h.count + 1))
        return (h, rest.isEmpty ? nil : rest)
    }
    return (h, model == "gemini-4-neon" ? "gemini-4-neon-medium" : model)
}
/// Whether a separate Effort picker applies to `model` (Claude, Codex, and agy models whose ID doesn't bake effort in).
func modelSupportsEffort(_ model: String) -> Bool {
    let h = harnessOf(model)
    if h == "claude" || h == "codex" { return true }
    if h == "agy" { return !effortSuffixes.contains { model.hasSuffix($0) } }
    return false
}
func localHarnessBin(_ name: String) -> String {
    if let override = ud.string(forKey: "\(name)Bin"), !override.isEmpty { return override }
    let candidates = ["\(NSHomeDirectory())/.local/bin/\(name)", "\(NSHomeDirectory())/.\(name)/bin/\(name)",
                      "/opt/homebrew/bin/\(name)", "/usr/local/bin/\(name)"]
    return candidates.first { FileManager.default.isExecutableFile(atPath: $0) } ?? "\(NSHomeDirectory())/.local/bin/\(name)"
}
// The tool-free controls harness.TEXT_CONTROLS gives each writer: the desktop helpers send untrusted text (terminal output)
// too. tests/test_harness.py checks these lists against the Python ones.
let codexToolFeatures = ["shell_tool", "unified_exec", "code_mode_host", "apps", "plugins", "remote_plugin", "browser_use",
                         "browser_use_external", "in_app_browser", "computer_use", "image_generation", "view_image", "hooks",
                         "goals", "defer_goal_tools", "multi_agent", "multi_agent_v2", "sleep_tool", "tool_suggest", "shell_snapshot",
                         "skill_mcp_dependency_install", "workspace_dependencies", "in_app_local_automation"]
let agyTools = ["ask_custom_permission", "ask_permission", "ask_question", "browser_click_element", "browser_drag_pixel_to_pixel",
                "browser_get_dom", "browser_get_network_request", "browser_input", "browser_list_network_requests",
                "browser_mouse_down", "browser_mouse_up", "browser_move_mouse", "browser_press_key", "browser_refresh_page",
                "browser_resize_window", "browser_scroll", "browser_scroll_dom", "browser_select_option", "browser_subagent",
                "call_mcp_tool", "capture_browser_console_logs", "capture_browser_screenshot", "click_browser_pixel",
                "command", "command_status", "define_subagent", "delete_knowledge", "edit_file", "execute_browser_javascript",
                "find_by_name", "generate_image", "grep_search", "invoke_subagent", "list_browser_pages", "list_dir",
                "list_permissions", "list_plugin_accounts", "list_resources", "manage_inbox", "manage_subagents", "manage_task",
                "multi_replace_file_content", "notebook_edit", "notebook_execution", "open_browser_url", "read_browser_page",
                "read_file", "read_resource", "read_url_content", "replace_file_content", "run_command", "run_workflow",
                "schedule", "search_marketplace", "search_web", "sed_file", "send_command_input", "send_message", "view_file",
                "wait", "wait_5_seconds", "write_file", "write_to_file"]
func toollessControls(_ harness: String) -> [String] {
    switch harness {
    case "codex":
        return ["--ephemeral", "--ignore-user-config", "--ignore-rules", "--json", "-s", "read-only",
                "-c", #"approval_policy="never""#, "-c", #"web_search="disabled""#, "-c", #"default_permissions="none""#,
                "-c", #"permissions.none.filesystem={":minimal"="none"}"#] + codexToolFeatures.flatMap { ["--disable", $0] }
    case "agy":
        let policy: [String: Any] = ["toolPermission": "request-review", "allowNonWorkspaceAccess": false,
                                     "permissions": ["allow": [String](), "deny": agyTools.map { "\($0)(*)" }]]
        let json = (try? JSONSerialization.data(withJSONObject: policy, options: [.sortedKeys])).flatMap { String(data: $0, encoding: .utf8) } ?? "{}"
        return ["--disable-slash-commands", "--settings", json]
    default:
        return ["--safe-mode", "--strict-mcp-config", "--disable-slash-commands", "--tools", "", "--no-session-persistence",
                "--settings", #"{"permissions":{"deny":["Read","Bash","Write","Edit"]}}"#]
    }
}
/// One toolless CLI invocation for Claude, Codex, or agy (used for tab naming, window restyling and voice status), with
/// the tool-free controls System One uses. `shell` is the same argv for a dev copy's host.
func llmInvocation(_ prompt: String, model: String, effort: String = "low") -> (harness: String, bin: String, args: [String], stdin: String, shell: String) {
    let routed = routeModel(model)
    let h = ["claude", "codex", "agy"].contains(routed.harness) ? routed.harness : "claude"
    let bin = localHarnessBin(h)
    var args: [String], stdin = prompt
    if h == "codex" {
        let eff = (effort == "xhigh" || effort == "max") ? "high" : effort
        args = ["exec", "--skip-git-repo-check"] + toollessControls(h) + (routed.id.map { ["-m", $0] } ?? [])
            + ["-c", "model_reasoning_effort=\(eff)", "-"]
    } else if h == "agy" {
        let baked = routed.id.map { m in effortSuffixes.contains { m.hasSuffix($0) } } ?? false
        args = toollessControls(h) + ["--input-format", "stream-json", "--output-format", "stream-json"]
            + (routed.id.map { ["--model", $0] } ?? []) + (baked ? [] : ["--effort", effort])
        let payload: [String: Any] = ["event": "user", "message": ["role": "user", "content": prompt]]
        stdin = ((try? JSONSerialization.data(withJSONObject: payload)).flatMap { String(data: $0, encoding: .utf8) } ?? "") + "\n"
    } else {
        args = ["-p"] + toollessControls(h) + ["--model", routed.id ?? "claude-haiku-5-5", "--effort", effort]
    }
    // the host's run gets a private, empty directory too, removed when it ends
    let run = "\(h) " + args.map(shellQuote).joined(separator: " ")
    return (h, bin, args, stdin, #"d=$(mktemp -d) || exit 1; cd "$d" || exit 1; "# + run + #"; rc=$?; cd / && rm -rf "$d"; exit "$rc""#)
}
private func toollessEvents(_ output: String) -> [[String: Any]?] {
    // newlines only: a U+2028 inside a JSON string is no line break (harness._events)
    output.components(separatedBy: "\n").filter { !$0.trimmingCharacters(in: .whitespaces).isEmpty }.map { line in
        (line.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) }) as? [String: Any]
    }
}
/// Whether a tool-free codex or agy run's events show a tool step (harness.took_tool_step). codex `--json` prints events
/// only, so a line that isn't one counts; agy may print plain lines around its stream.
func toollessTookTool(_ harness: String, _ output: String) -> Bool {
    toollessEvents(output).contains { e in
        switch harness {
        case "codex":
            guard let e, let kind = e["type"] as? String else { return true }  // an event without a type can't be read
            guard kind.hasPrefix("item.") || e["item"] != nil else { return false }  // any item must be text
            return !["agent_message", "reasoning", "error"].contains((e["item"] as? [String: Any])?["type"] as? String ?? "")
        case "agy": return (e?["step_update"] as? [String: Any])?["step_type"] as? String == "tool"
        default: return false
        }
    }
}
/// Whether a tool-free run that exited 0 took a tool step: only when its output holds a JSON event at all (harness.ask);
/// plain lines alone are the CLI's own, such as a quota or sign-in error, and go to the fallback checks.
func toollessExitTookTool(_ harness: String, _ output: String) -> Bool {
    toollessEvents(output).contains { $0 != nil } && toollessTookTool(harness, output)
}
/// A dev copy's command for the host's CLI. SSH hands back stdout only, so the CLI's stderr follows it after a line
/// holding `mark`: the quota and sign-in checks read it as they read a local run's, and it never joins a reply.
/// `2>|` and `|| rc=$?`: mktemp made the file, and a login profile may set noclobber or errexit.
/// Signal traps turn HUP/INT/PIPE/TERM into exits so the EXIT trap removes `$e` in dash, bash and zsh.
/// No mark line, no stderr: without it `$e` would read as the reply.
func hostCLICommand(_ shell: String, mark: String) -> String {
    #"e=$(mktemp) || exit 1; trap 'rm -f "$e"' EXIT; trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 141' PIPE; trap 'exit 143' TERM; rc=0; ("#
        + shell + #") 2>|"$e" || rc=$?; if printf '\n%s\n' "# + shellQuote(mark) + #"; then cat "$e" || :; fi; exit "$rc""#
}
/// hostCLICommand's output split back into the CLI's stdout and stderr (all stdout when the mark never came).
func hostCLISplit(_ output: String, mark: String) -> (out: String, err: String) {
    let lines = output.components(separatedBy: "\n")
    guard let i = lines.firstIndex(of: mark) else { return (output, "") }
    return (lines[..<i].joined(separator: "\n"), lines[(i + 1)...].joined(separator: "\n"))
}
/// One toolless run (llmInvocation's `shell` and `stdin`) on `h`'s CLI over SSH: done(exit code, stdout, stderr).
func askHostCLI(_ shell: String, stdin: String, on h: String, done: @escaping (Int32, String, String) -> Void) {
    let mark = "greenlight-stderr-" + UUID().uuidString  // per run: no reply or prompt can hold it
    var out = ""
    let dispatch = #"case "${SHELL##*/}" in fish|csh|tcsh|nu|xonsh|"") exec /bin/sh -lc "$1" ;; *) exec "$SHELL" -lc "$1" ;; esac"#
    ssh("exec /bin/sh -c " + shellQuote(dispatch) + " _ " + shellQuote(hostCLICommand(shell, mark: mark)), on: h, stdin: stdin,
        onLine: { out += $0 + "\n" }, onExit: { code in let split = hostCLISplit(out, mark: mark); done(code, split.out, split.err) })
}
/// A toolless run's reply ("" when it failed or took a tool step anyway), as harness.answer reads a timed run: codex
/// prints `--json` events, agy stream-json, claude the reply.
func toollessReply(_ harness: String, _ output: String) -> String {
    if toollessTookTool(harness, output) { return "" }
    switch harness {
    case "codex":
        var text = "", completed = false
        for case let e? in toollessEvents(output) {
            let kind = e["type"] as? String ?? "", item = e["item"] as? [String: Any]
            if kind == "item.completed", item?["type"] as? String == "agent_message", let t = item?["text"] as? String { text = t }
            if kind == "turn.completed" { completed = true } else if kind == "turn.failed" { return "" }
        }
        return completed ? text : ""
    case "agy": return parseAgyStreamResult(output)
    default: return output
    }
}
/// A failed toolless run's text for the quota and sign-in checks (harness.failure_text): codex's `--json` events give only
/// their error messages, each on its own line, never the model's prose; other CLIs give stderr and stdout.
func toollessFailureText(_ harness: String, out: String, err: String) -> String {
    guard harness == "codex" else { return err + "\n" + out }
    let notes = out.components(separatedBy: "\n").compactMap { line -> String? in
        guard let e = (line.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) }) as? [String: Any] else {
            // a CLI's own line; one that starts like JSON is an event cut short, whose text may be the model's
            let t = line.trimmingCharacters(in: .whitespaces)
            return t.hasPrefix("{") || t.hasPrefix("[") ? nil : line
        }
        if e["type"] as? String == "error" { return e["message"] as? String }
        return (e["error"] as? [String: Any])?["message"] as? String
    }
    return ([err] + notes).joined(separator: "\n")
}
/// Extract the final text response from `agy --output-format stream-json` output ("" on failure).
func parseAgyStreamResult(_ output: String) -> String {
    for line in output.split(separator: "\n", omittingEmptySubsequences: true).reversed() {
        guard let data = line.data(using: .utf8),
              let ev = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              ev["event"] as? String == "result",
              let res = ev["result"] as? [String: Any] else { continue }
        return res["status"] as? String == "SUCCESS" ? (res["response"] as? String ?? "") : ""
    }
    return ""
}
/// A Gemini model that came back with Claude Code's "issue with the selected model": the host's chat.py predates agy and
/// handed the id to `claude`, so the model is fine and the host's greenlight is older than this app. Says so, else nil.
func staleBackendNote(model: String, error: String, host: String, code: String) -> String? {
    guard harnessOf(model) == "agy", error.contains("issue with the selected model") else { return nil }
    let on = host.isEmpty || host == "local" ? "this Mac" : host
    return "Greenlight on \(on) is older than this app: its \(code) doesn't run Gemini models through agy, so it sent \(model) to Claude Code. "
        + "Update that checkout to main (git pull there, or scripts/sync.sh from this Mac), or pick a Claude model."
}
func savedModel(_ key: String, fallback: String) -> String {
    let stored = ud.string(forKey: key) ?? fallback
    return stored == "gemini-4-neon" ? "gemini-4-neon-medium" : stored
}
let efforts = ["low", "medium", "high", "xhigh", "max"]
func effortName(_ e: String) -> String { e == "xhigh" ? "Extra high" : e.capitalized }  // display only; the stored value stays
let effortNotes: [String: String] = [
    "low": "Fastest replies, least reasoning.",
    "medium": "Balances reasoning against response time.",
    "high": "More reasoning; replies take longer.",
    "xhigh": "Extended reasoning for hard problems; noticeably slower.",
    "max": "The most reasoning; the slowest replies.",
]
let writerHarnesses: Set<String> = ["claude", "codex", "agy"]

/// Model manufacturer / provider buckets for the reusable Settings model selector.
enum ModelManufacturer: String, CaseIterable, Equatable, Hashable, Sendable {
    case anthropic, openai, google, other

    var name: String {
        switch self {
        case .anthropic: return "Anthropic"
        case .openai: return "OpenAI"
        case .google: return "Google"
        case .other: return "Other"
        }
    }

    var icon: String {
        switch self {
        case .anthropic: return "claude"
        case .openai: return "openai"
        case .google: return "agy"
        case .other: return "terminal"
        }
    }

    /// Infers the manufacturer from a model ID (including `<harness>:<model>` pins like `agy:claude-opus-5-5-high`).
    static func of(_ modelId: String) -> ModelManufacturer {
        let h = harnessOf(modelId)
        let raw = routeModel(modelId).id ?? ""
        let low = raw.lowercased()
        if low.hasPrefix("claude-") || modelId == "claude" { return .anthropic }
        if low.hasPrefix("gpt-oss-") || low.hasPrefix("gpt-") || low.hasPrefix("codex-") || modelId == "codex" { return .openai }
        if low.hasPrefix("o"), low.dropFirst().first?.isNumber == true { return .openai }
        if low.hasPrefix("gemini-") || modelId == "agy" || modelId == "gemini" { return .google }
        switch h {
        case "claude": return .anthropic
        case "codex": return .openai
        case "agy", "gemini": return .google
        default: return .other
        }
    }
}

/// Splits an `agy` model ID whose effort is baked into the slug (e.g. `gemini-4-neon-high`, `agy:claude-opus-5-5-low`)
/// into its base model ID, cleaned display name, and effort level. Non-baked IDs return `(id, name, nil)`.
func splitBakedEffort(id: String, name: String) -> (baseID: String, baseName: String, bakedEffort: String?) {
    guard harnessOf(id) == "agy" else { return (id, name, nil) }
    for eff in efforts {
        let suffix = "-\(eff)"
        if id.hasSuffix(suffix) {
            let baseID = String(id.dropLast(suffix.count))
            let cleaned = stripEffortLabel(from: name)
            return (baseID, cleaned.isEmpty ? baseID : cleaned, eff)
        }
    }
    return (id, name, nil)
}

/// Strips trailing or parenthesised effort labels (` (High)`, ` (XHigh)`, ` · Extra high`, etc.) from a model display name.
private func stripEffortLabel(from name: String) -> String {
    var out = name
    let patterns = [
        #"\s*\((?:Low|Medium|High|XHigh|Extra high|Max)\)"#,
        #"\s*·\s*(?:Low|Medium|High|XHigh|Extra high|Max)\b"#,
    ]
    for p in patterns {
        out = out.replacingOccurrences(of: p, with: "", options: [.regularExpression, .caseInsensitive])
    }
    return out.trimmingCharacters(in: .whitespaces)
}

/// DS icon name for a model button based on its family/tier (every name is in `brand/icons`).
func modelIcon(for baseID: String, harness: String) -> String {
    if knownHarnesses.contains(baseID) { return "terminal" }
    let low = (routeModel(baseID).id ?? baseID).lowercased()
    let tokens = Set(low.split { !$0.isLetter && !$0.isNumber }.map(String.init))
    if tokens.contains("orchestrator") { return "grid" }
    if low.contains("gpt-oss") { return "branch" }
    if tokens.contains("haiku") || tokens.contains("flash") || tokens.contains("mini") || tokens.contains("luna") { return "bolt" }
    if tokens.contains("opus") || tokens.contains("neon") || tokens.contains("sol") || tokens.contains("ultra") { return "sparkles" }
    if tokens.contains("fable") || tokens.contains("daybreak") { return "wand" }
    if tokens.contains("sonnet") || tokens.contains("carbon") || tokens.contains("argon") || tokens.contains("hydrogen")
        || tokens.contains("astra") || tokens.contains("terra") { return "spark" }
    switch harness {
    case "claude": return "claude"
    case "codex": return "openai"
    case "agy": return "agy"
    default: return "terminal"
    }
}

/// Anthropic list prices (input $ per 1M tokens), used only to order the Claude models in `ModelSelector`.
let claudeInputPrice: [String: Double] = [
    "fable-5-1": 10, "fable-5": 10, "fable-5-2": 8, "opus-5": 5, "opus-4-8": 5, "opus-4-7": 5, "opus-4-6": 5,
    "opus-5-5": 4, "sonnet-4-6": 3, "sonnet-5-5": 2, "sonnet-5": 2, "haiku-4-5": 1, "haiku-5-5": 0.1,
]

/// Where a model sorts inside its provider in `ModelSelector`: lower first, so the most capable (most expensive) leads.
/// Claude models go by list price; other providers publish none here, so their codenames give a tier; a harness's
/// own default (`codex`, `agy`, `opencode`…) goes last. Equal ranks keep `harness.py models`' order (newest first).
func modelCostRank(_ id: String) -> Double {
    if knownHarnesses.contains(id) { return 1_000 }
    let low = (routeModel(id).id ?? id).lowercased()
    if low.hasPrefix("claude-"), let price = claudeInputPrice[String(low.dropFirst(7))] { return -price }
    if low.contains("gpt-oss") { return 40 }
    let tokens = Set(low.split { !$0.isLetter && !$0.isNumber }.map(String.init))
    let tiers: [(Double, Set<String>)] = [
        (10, ["fable", "opus", "sol", "neon", "daybreak", "ultra", "orchestrator", "pro"]),
        (30, ["haiku", "luna", "flash", "mini", "nano", "lite"]),
        (20, ["sonnet", "astra", "terra", "carbon", "argon", "hydrogen"]),
    ]
    return tiers.first { !$0.1.isDisjoint(with: tokens) }?.0 ?? 25
}

/// A starred model and the effort it runs at, shared by every `ModelSelector` (Core.modelFavorites).
/// `effort` is "" for a model that takes none; a baked-effort id (`gemini-4-neon-high`) carries its own as well.
struct ModelFavorite: Codable, Equatable, Hashable, Sendable {
    let model: String
    let effort: String
}

/// The favorite starring `choice` at `desiredEffort` would save: the concrete id and the effort it resolves to.
func modelFavorite(for choice: ModelChoice, desiredEffort: String) -> ModelFavorite {
    let r = choice.resolve(desiredEffort: desiredEffort)
    return ModelFavorite(model: r.modelId, effort: choice.supportedEfforts.isEmpty ? "" : r.effort)
}

/// `favs` with `f` removed if it's there, else appended (favorites keep the order you starred them in).
func togglingFavorite(_ f: ModelFavorite, in favs: [ModelFavorite]) -> [ModelFavorite] {
    favs.contains(f) ? favs.filter { $0 != f } : favs + [f]
}

/// Favorites as saved under `key` in `ud`: a JSON array of {model, effort}; [] when unset or unreadable.
func savedModelFavorites(_ key: String = "modelFavorites") -> [ModelFavorite] {
    guard let data = ud.data(forKey: key), let favs = try? JSONDecoder().decode([ModelFavorite].self, from: data) else { return [] }
    return favs.filter { !$0.model.isEmpty }
}

/// A favorite's chip label: the model's name from `catalog` (else the id) and its effort ("Opus 5.5 · High").
func modelFavoriteLabel(_ f: ModelFavorite, in catalog: [ModelGroup]) -> String {
    let known = models.first { $0.1 == f.model }?.0 ?? f.model  // not offered now: the built-in name, its effort dropped
    let name = catalog.lazy.flatMap(\.choices).first { $0.matches(modelId: f.model) }?.name
        ?? splitBakedEffort(id: f.model, name: known).baseName
    return f.effort.isEmpty ? name : "\(name) · \(effortName(f.effort))"
}

/// Picks `desired` when supported; otherwise the closest lower level in `efforts`, else the lowest supported level.
func nearestEffort(_ desired: String, in supported: [String]) -> String {
    if supported.contains(desired) { return desired }
    let ordered = efforts.filter { supported.contains($0) }
    guard !ordered.isEmpty else { return desired }
    guard let wantIdx = efforts.firstIndex(of: desired) else {
        return ordered.contains("medium") ? "medium" : ordered[0]
    }
    if let below = ordered.last(where: { (efforts.firstIndex(of: $0) ?? 0) <= wantIdx }) {
        return below
    }
    return ordered[0]
}

/// One selectable model button inside `ModelSelector`, collapsing any baked-effort variants into a single choice.
struct ModelChoice: Identifiable, Equatable, Sendable {
    let id: String
    let name: String
    let manufacturer: ModelManufacturer
    let harness: String
    let icon: String
    let bakedVariants: [String: String]
    let supportedEfforts: [String]

    var hasBakedEffort: Bool { !bakedVariants.isEmpty }
    var supportsEffortSlider: Bool { supportedEfforts.count > 1 }
    var fixedEffort: String? { supportedEfforts.count == 1 ? supportedEfforts[0] : nil }

    func matches(modelId: String) -> Bool {
        if hasBakedEffort { return bakedVariants.values.contains(modelId) }
        return id == modelId
    }

    func bakedEffort(for modelId: String) -> String? {
        bakedVariants.first { $0.value == modelId }?.key
    }

    /// Concrete `(modelId, effort)` pair when choosing this model with `desiredEffort`.
    func resolve(desiredEffort: String) -> (modelId: String, effort: String) {
        guard !supportedEfforts.isEmpty else { return (id, desiredEffort) }
        let chosen = nearestEffort(desiredEffort, in: supportedEfforts)
        if hasBakedEffort { return (bakedVariants[chosen] ?? id, chosen) }
        return (id, chosen)
    }
}

/// One manufacturer tab and its ordered model choices.
struct ModelGroup: Identifiable, Equatable, Sendable {
    var id: ModelManufacturer { manufacturer }
    let manufacturer: ModelManufacturer
    let choices: [ModelChoice]

    func matching(_ query: String) -> [ModelChoice] {
        let q = query.trimmingCharacters(in: .whitespacesAndNewlines)
        return q.isEmpty ? choices : choices.filter {
            $0.name.localizedCaseInsensitiveContains(q) || $0.id.localizedCaseInsensitiveContains(q)
        }
    }
}

/// Groups raw `(name, id)` options into Manufacturer -> Model choices, collapsing baked-effort variants
/// and always keeping `current` selectable even when offline or custom.
func buildModelCatalog(from rawOptions: [(String, String)], current: String, where keep: (String) -> Bool = { _ in true }) -> [ModelGroup] {
    var list = rawOptions.filter { keep($0.1) }
    if !current.isEmpty && !list.contains(where: { $0.1 == current }) {
        let label = models.first { $0.1 == current }?.0 ?? current
        list.append((label, current))
    }
    var order = [String]()
    var grouped = [String: (name: String, mfg: ModelManufacturer, harness: String, variants: [String: String])]()
    for (name, id) in list {
        let h = harnessOf(id)
        let mfg = ModelManufacturer.of(id)
        let (baseID, rawBaseName, baked) = splitBakedEffort(id: id, name: name)
        let displayName = (id != "claude" && mfg == .anthropic && rawBaseName.hasPrefix("Claude ")) ? String(rawBaseName.dropFirst(7)) : rawBaseName
        if let baked {
            if grouped[baseID] == nil {
                order.append(baseID)
                grouped[baseID] = (displayName, mfg, h, [baked: id])
            } else {
                grouped[baseID]?.variants[baked] = id
            }
        } else if grouped[id] == nil {
            order.append(id)
            grouped[id] = (displayName, mfg, h, [:])
        }
    }
    var byMfg = [ModelManufacturer: [ModelChoice]]()
    for key in order {
        guard let entry = grouped[key] else { continue }
        let supported = entry.variants.isEmpty
            ? (modelSupportsEffort(key) ? efforts : [])
            : efforts.filter { entry.variants[$0] != nil }
        let choice = ModelChoice(id: key, name: entry.name, manufacturer: entry.mfg, harness: entry.harness,
                                 icon: modelIcon(for: key, harness: entry.harness),
                                 bakedVariants: entry.variants, supportedEfforts: supported)
        byMfg[entry.mfg, default: []].append(choice)
    }
    return ModelManufacturer.allCases.compactMap { mfg in
        guard let choices = byMfg[mfg], !choices.isEmpty else { return nil }
        let ranked = choices.enumerated().sorted { a, b in
            let (ra, rb) = (modelCostRank(a.element.id), modelCostRank(b.element.id))
            return ra != rb ? ra < rb : a.offset < b.offset
        }.map(\.element)
        return ModelGroup(manufacturer: mfg, choices: ranked)
    }
}

/// Finds the active `(group, choice)` matching `modelId`, falling back to the first available entry.
func activeModelSelection(in catalog: [ModelGroup], modelId: String) -> (group: ModelGroup, choice: ModelChoice)? {
    for g in catalog {
        if let ch = g.choices.first(where: { $0.matches(modelId: modelId) }) { return (g, ch) }
    }
    guard let firstGroup = catalog.first, let firstChoice = firstGroup.choices.first else { return nil }
    return (firstGroup, firstChoice)
}

/// Resolves the effort value shown on the slider for `choice` given the current `modelId` and `storedEffort`.
func currentModelEffort(for choice: ModelChoice, modelId: String, storedEffort: String) -> String {
    if let baked = choice.bakedEffort(for: modelId) { return baked }
    if choice.supportedEfforts.isEmpty { return storedEffort }
    return nearestEffort(storedEffort, in: choice.supportedEfforts)
}

/// Model capability tier used to pick sensible default fallback models for each configured provider.
enum ModelTier: Sendable {
    case capable
    case fast
}

/// One per-provider (per-harness) fallback model + effort entry, used when the primary hits a 5-hour or weekly cap.
struct ModelFallback: Codable, Equatable, Hashable, Sendable, Identifiable {
    var id: String { harness }
    let harness: String
    var model: String
    var effort: String
}

let harnessFallbackOrder = ["claude", "agy", "codex", "gemini", "opencode", "pi"]

/// Human-readable name for a harness/account provider.
func harnessDisplayName(_ harness: String) -> String {
    switch harness {
    case "claude": return "Claude Code"
    case "codex": return "Codex"
    case "agy": return "Antigravity"
    case "gemini": return "Gemini CLI"
    case "opencode": return "OpenCode"
    case "pi": return "Pi"
    default: return harness.capitalized
    }
}

/// DS icon name for a harness/account provider (every name exists in `brand/icons`).
func harnessIcon(_ harness: String) -> String {
    switch harness {
    case "claude": return "claude"
    case "codex": return "openai"
    case "agy", "gemini": return "agy"
    default: return "terminal"
    }
}

/// Configured harnesses present in `rawOptions` passing `keep`, in canonical fallback order.
func configuredHarnesses(in rawOptions: [(String, String)], where keep: (String) -> Bool = { _ in true }) -> [String] {
    var present = Set<String>()
    var extra = [String]()
    for (_, id) in rawOptions where keep(id) {
        let h = harnessOf(id)
        if knownHarnesses.contains(h) && present.insert(h).inserted && !harnessFallbackOrder.contains(h) {
            extra.append(h)
        }
    }
    return harnessFallbackOrder.filter { present.contains($0) } + extra
}

/// Collapsed, cost-ranked model choices offered by a single harness (for per-provider fallback pickers).
func harnessModelChoices(for harness: String, in rawOptions: [(String, String)], current: String = "") -> [ModelChoice] {
    let groups = buildModelCatalog(from: rawOptions, current: harnessOf(current) == harness ? current : "", where: { harnessOf($0) == harness })
    let flat = groups.flatMap(\.choices)
    return flat.enumerated().sorted { a, b in
        let (ra, rb) = (modelCostRank(a.element.id), modelCostRank(b.element.id))
        return ra != rb ? ra < rb : a.offset < b.offset
    }.map(\.element)
}

/// Picks a sensible default fallback model + effort for `harness` matching `tier` (capable for Chat, fast for Pages/Suggestions/Naming).
func defaultFallbackChoice(for harness: String, in rawOptions: [(String, String)], tier: ModelTier, excluding primary: String? = nil) -> ModelFallback? {
    let choices = harnessModelChoices(for: harness, in: rawOptions).filter { choice in
        guard let primary else { return true }
        return choice.id != harness && !choice.matches(modelId: primary)
    }
    guard !choices.isEmpty else { return nil }
    let concrete = choices.filter { !knownHarnesses.contains($0.id) }
    let pool = concrete.isEmpty ? choices : concrete
    let picked: ModelChoice
    let desiredEffort: String
    switch tier {
    case .capable:
        picked = pool[0]
        desiredEffort = "medium"
    case .fast:
        picked = pool.last ?? choices[0]
        desiredEffort = "low"
    }
    let resolved = picked.resolve(desiredEffort: desiredEffort)
    return ModelFallback(harness: harness, model: resolved.modelId, effort: picked.supportedEfforts.isEmpty ? "" : resolved.effort)
}

/// Reads saved per-provider fallbacks from `ud` (`nil` means unset: use automatic per-provider defaults).
func savedModelFallbacks(_ key: String) -> [ModelFallback]? {
    guard let data = ud.data(forKey: key), let list = try? JSONDecoder().decode([ModelFallback].self, from: data) else { return nil }
    return list.filter { !$0.harness.isEmpty && !$0.model.isEmpty }
}

/// Persists optional per-provider fallbacks to `ud` (`nil` clears back to automatic defaults).
func persistModelFallbacks(_ fallbacks: [ModelFallback]?, forKey key: String) {
    if let fallbacks, let data = try? JSONEncoder().encode(fallbacks) {
        ud.set(data, forKey: key)
    } else {
        ud.removeObject(forKey: key)
    }
}

/// Active ordered fallback chain. Automatic defaults use other providers, and a saved choice can also use another model on the primary provider.
func resolvedModelFallbacks(
    saved: [ModelFallback]?,
    primaryModel: String,
    rawOptions: [(String, String)],
    tier: ModelTier,
    allowedHarnesses: Set<String>? = nil
) -> [ModelFallback] {
    let primaryHarness = harnessOf(primaryModel)
    let keep: (String) -> Bool = { id in
        guard let allowed = allowedHarnesses else { return true }
        return allowed.contains(harnessOf(id))
    }
    let others = configuredHarnesses(in: rawOptions, where: keep).filter { $0 != primaryHarness }
    guard let saved else {
        // Discovery can list several third-party providers. Keep the CLI's default until the user picks one.
        return others.compactMap { h in
            if ["opencode", "pi", "gemini"].contains(h), rawOptions.contains(where: { $0.1 == h }) {
                return ModelFallback(harness: h, model: h, effort: "")
            }
            return defaultFallbackChoice(for: h, in: rawOptions, tier: tier)
        }
    }
    var seen = Set<String>()
    var out = [ModelFallback]()
    let primary = routeModel(primaryModel)
    for fb in saved where !fb.model.isEmpty {
        let candidate = routeModel(fb.model)
        if candidate.harness == primary.harness && candidate.id == primary.id { continue }
        if let allowed = allowedHarnesses, !allowed.contains(fb.harness) { continue }
        guard seen.insert(fb.harness).inserted else { continue }
        out.append(fb)
    }
    return out
}

/// When the user changes the primary model to a different provider, keep their previous primary saved as that provider's fallback
/// (unless they explicitly cleared all fallbacks).
func updatingFallbacksAfterPrimaryChange(
    oldPrimary: String,
    oldEffort: String,
    newPrimary: String,
    saved: [ModelFallback]?
) -> [ModelFallback]? {
    guard var list = saved, !list.isEmpty else { return saved }
    let oldH = harnessOf(oldPrimary), newH = harnessOf(newPrimary)
    guard oldH != newH, knownHarnesses.contains(oldH), !oldPrimary.isEmpty else { return list }
    if !list.contains(where: { $0.harness == oldH }) {
        list.insert(ModelFallback(harness: oldH, model: oldPrimary, effort: modelSupportsEffort(oldPrimary) ? oldEffort : ""), at: 0)
    }
    return list
}

/// Formats customized fallback entries into repeatable CLI `--fallback MODEL[@EFFORT]` flags.
/// When `explicit` is false (Settings left on Automatic), emits "" so the backend honors `config.json` and installed harnesses.
func fallbackCLIArgs(_ fallbacks: [ModelFallback], explicit: Bool = false) -> String {
    guard explicit else { return "" }
    if fallbacks.isEmpty { return " --no-fallback" }
    return fallbacks.map { fb in
        let spec = fb.effort.isEmpty ? fb.model : "\(fb.model)@\(fb.effort)"
        return " --fallback \(shellQuote(spec))"
    }.joined()
}

/// Harnesses whose shared 5h/Week/Day quota window in the latest usage snapshot is at 100% and hasn't reset yet.
/// Ignores model-specific pools (e.g. Claude's Opus pool, or Antigravity's Claude/GPT-only window) so other models on that harness stay usable.
func cappedHarnessesFromUsage(_ usage: [[String: Any]]?, now: TimeInterval = Date().timeIntervalSince1970) -> Set<String> {
    guard let usage else { return [] }
    let shared = Set(["5h", "week", "day", "limit"])
    let familyWords = Set(["claude", "gpt", "gemini", "opus", "sonnet", "fable", "haiku"])
    var capped = Set<String>()
    for entry in usage {
        guard let id = entry["id"] as? String, knownHarnesses.contains(id) else { continue }
        let subscriptions = entry["subscriptions"] as? [[String: Any]] ?? [entry]
        let allCapped = !subscriptions.isEmpty && subscriptions.allSatisfy { sub in
            guard let windows = (sub["pools"] ?? sub["windows"]) as? [[String: Any]], !windows.isEmpty else { return false }
            let note = (sub["note"] as? String ?? "").lowercased()
            let at = (sub["at"] as? NSNumber)?.doubleValue
            let fresh = at.map { (now - $0) < 900 } ?? false
            return windows.contains { w in
                guard let pct = (w["pct"] as? NSNumber)?.doubleValue, pct >= 99.5 else { return false }
                let low = (w["label"] as? String ?? "").trimmingCharacters(in: .whitespaces).lowercased()
                let tokens = Set(low.split { !$0.isLetter && !$0.isNumber }.map(String.init))
                let isShared = !tokens.isDisjoint(with: shared)
                // A pool's family is authoritative: one that counts Gemini (agy's own quota) caps the harness.
                let family = (w["family"] as? String)?.lowercased()
                let scopedToSubset = id == "agy" && (family.map { !$0.contains("gemini") } ?? (!tokens.isDisjoint(with: familyWords)
                    || ((note.contains("claude") || note.contains("gpt")) && !note.contains("gemini"))))
                let applies = id == "codex" || id == "opencode" || (isShared && !scopedToSubset)
                guard applies else { return false }
                if let resets = (w["resets"] as? NSNumber)?.doubleValue { return resets > now }
                return fresh
            }
        }
        if allCapped { capped.insert(id) }
    }
    return capped
}

/// A model's family for Antigravity's per-family usage pools (harness_limits._model_family).
func usageModelFamily(_ model: String?) -> String {
    let low = (model ?? "").lowercased()
    for (needle, fam) in [("claude", "claude"), ("gpt", "gpt"), ("flash-lite", "lite"), ("flash", "flash"), ("pro", "pro")] where low.contains(needle) {
        return fam
    }
    return "gemini"
}

/// Whether a usage window caps `model` on `harness`: the same rules as harness_limits._window_applies, so the desktop
/// skips a model whose own pool is full (Antigravity's "Gemini" window, Claude's Opus pool) and keeps the others.
func usageWindowApplies(_ harness: String, label: String, note: String, model: String?) -> Bool {
    let low = label.trimmingCharacters(in: .whitespaces).lowercased(), m = (model ?? "").lowercased()
    let tokens = Set(low.split { !$0.isLetter && !$0.isNumber }.map(String.init))
    let shared = !tokens.isDisjoint(with: ["5h", "week", "day", "limit"])
    if low.isEmpty || harness == "codex" || harness == "opencode" { return true }
    let fam = usageModelFamily(model), geminiFamily = fam != "claude" && fam != "gpt"
    switch harness {
    case "claude", "pi":
        return shared || !["opus", "sonnet", "fable", "haiku"].contains(low) || (!m.isEmpty && m.contains(low))
    case "agy":
        if shared {
            let text = low + " " + note.lowercased()
            let mentioned = Set(["claude", "gpt", "gemini"].filter { text.contains($0) })
            return mentioned.isEmpty || (!m.isEmpty && (mentioned.contains(fam) || (geminiFamily && mentioned.contains("gemini"))))
        }
        return low == "models" || (!m.isEmpty && (low == fam || (low == "gemini" && geminiFamily)))
    case "gemini":
        return shared || low == "models" || (!m.isEmpty && (low == fam || low == "gemini" || m.contains(low)))
    default:
        return true
    }
}

/// Whether the usage snapshot shows a full window that caps `model` on `harness` and hasn't reset: the model's own pool
/// as well as the shared ones cappedHarnessesFromUsage reads.
/// `pools` (usage.view, agy only) holds its card windows and its Claude and GPT pools, each with its `family`;
/// other harnesses and older backends send only `windows`.
func usageCapsModel(_ usage: [[String: Any]]?, harness: String, model: String?, now: TimeInterval = Date().timeIntervalSince1970) -> Bool {
    guard let usage else { return false }
    for entry in usage where entry["id"] as? String == harness {
        let note = entry["note"] as? String ?? ""
        let fresh = ((entry["at"] as? NSNumber)?.doubleValue).map { (now - $0) < 900 } ?? false
        for w in entry["pools"] as? [[String: Any]] ?? entry["windows"] as? [[String: Any]] ?? [] {
            // a pool's `family` ("Claude + GPT") names the models its scope counts (usage.view leaves the scope text out)
            let scope = w["family"] as? String ?? note
            guard let pct = (w["pct"] as? NSNumber)?.doubleValue, pct >= 99.5,
                  usageWindowApplies(harness, label: w["label"] as? String ?? "", note: scope, model: model) else { continue }
            if let resets = (w["resets"] as? NSNumber)?.doubleValue { if resets > now { return true } } else if fresh { return true }
        }
    }
    return false
}

func isLimitErrorText(_ text: String) -> Bool {
    let pattern = #"(?:usage limit|limit reached|5-hour limit|weekly limit|out of (?:extra )?usage|exceeded your current quota|insufficient_quota|individual quota reached|exhausted your daily quota|quota will reset after|rate.?limit(?:_error|\s+(?:exceeded|reached|hit))|(?:http(?:/[\d.]+)?|status|error|code)[:\s]+429\b|\b429\s+too many requests|\btoo many requests\b|hit your (?:5-?hour|weekly|daily|usage|rate)?\s*limit|usage_limit_reached|quota_exceeded|overloaded_error|capacity exhausted|model_capacity_exhausted|credit balance is too low)"#
    return text.range(of: pattern, options: [.regularExpression, .caseInsensitive]) != nil
}

func isAuthErrorText(_ text: String) -> Bool {
    // Antigravity signed out: its exact stderr and result lines (harness_limits.AUTH_ERR_RE), never git's "Authentication failed"
    text.range(of: #"not logged in|login expired|invalid api key|authentication_error|Please run /login|Error: authentication required\. Run 'agy'|authentication failed or timed out"#,
               options: [.regularExpression, .caseInsensitive]) != nil
}
