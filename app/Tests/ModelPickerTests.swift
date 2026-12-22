import SwiftUI

/// The model picker's pure half: clean names, rows, and the ordered chain a setting saves.
func checkModelPicker(_ raw: [(String, String)], check: (String, Bool) -> Void) {
    let names = [
        "claude-opus-5-5": "Claude Opus 5.5", "claude-opus-4-5-20251101": "Claude Opus 4.5", "agy:claude-opus-5-5-high": "Claude Opus 5.5",
        "opencode:opencode/claude-opus-5-5": "Claude Opus 5.5", "opencode:gitlab/duo-chat-opus-4-8": "Claude Opus 4.8",
        "gpt-6.3-astra": "GPT 6.3 Astra", "gpt-6-luna": "GPT 6 Luna", "gpt-oss-120b-medium": "GPT OSS 120B",
        "gemini-4-neon-high": "Gemini 4 Neon", "gemini-4-neon": "Gemini 4 Neon", "gemini-3.8-flash-medium": "Gemini 3.8 Flash",
        "opencode:cloudflare-ai-gateway/deepseek/deepseek-v4-pro": "DeepSeek V4 Pro", "opencode:opencode/qwen3.8-max": "Qwen 3.8 Max",
        "opencode:cloudflare-ai-gateway/minimax/m4": "MiniMax M4", "opencode:opencode-go/glm-5.1": "GLM 5.1", "codex": "Codex default",
    ]
    for (id, want) in names.sorted(by: { $0.key < $1.key }) { check("picker name: \(id) is \(want) (got \(cleanModelName(id)))", cleanModelName(id) == want) }

    let list = raw + [("Opus 4.8", "claude-opus-4-8"), ("Claude Opus 5.5 (High) · agy", "agy:claude-opus-5-5-high"), ("Claude Opus 5.5 (Low) · agy", "agy:claude-opus-5-5-low"),
                      ("opencode/claude-opus-5-5", "opencode:opencode/claude-opus-5-5"), ("x", "opencode:openai/text-embedding-3-large")]
    let rows = buildModelRows(from: list, using: ["claude-opus-5-5"])
    let opus = rows.first { $0.name == "Claude Opus 5.5" }
    let opuses = rows.map(\.name).filter { $0.hasPrefix("Claude Opus") }
    check("picker rows: the newest of a family comes first", opuses.first == "Claude Opus 5.5" && opuses.contains("Claude Opus 4.8"))
    check("picker rows: one per model, its routes in order, older and foreign-only ones behind Show more, unless they're used",
          rows.filter { $0.name == "Claude Opus 5.5" }.count == 1 && opus?.routes.map(\.harness) == ["claude", "agy", "opencode"]
          && opus?.routes[1].supportedEfforts == ["low", "high"] && opus?.featured == true
          && rows.first { $0.id == "claude-opus-4.8" }?.featured == false && rows.first { $0.id.hasPrefix("text-embedding") }?.featured == false
          && buildModelRows(from: list, using: ["claude-opus-4-8"]).first { $0.id == "claude-opus-4.8" }?.featured == true
          && buildModelRows(from: list, using: ["claude-gone-9-1"]).contains { $0.name == "Claude Gone 9.1" })
    check("picker search: every word, in the maker, the name or a route",
          opus?.matches("anthropic opus") == true && opus?.matches("antigravity 5.5") == true && opus?.matches("opus sonnet") == false && opus?.matches("  ") == true)

    // Two failovers from one provider: what the old one-per-provider limit dropped
    var model = "claude-opus-5-5", effort = "high", saved: [ModelFallback]?, writes = 0
    let request = ModelPickerRequest(title: "t", model: Binding(get: { model }, set: { old in writes += 1; let was = model; model = old
                                         saved = updatingFallbacksAfterPrimaryChange(oldPrimary: was, oldEffort: effort, newPrimary: old, saved: saved) }),
                                     effort: Binding(get: { effort }, set: { effort = $0; writes += 1 }),
                                     fallbacks: Binding(get: { saved }, set: { saved = $0; writes += 1 }))
    func edit(_ change: (inout ModelChain) -> Void) { var c = request.chain(in: raw); change(&c); request.save(c) }
    ModelPickerState.shared.open(request); ModelPickerState.shared.close()
    edit { _ in }
    check("picker: opening and closing, or an edit that changes nothing, writes nothing, and automatic stays automatic", writes == 0 && saved == nil && request.chain(in: raw).automatic)
    edit { $0.use(ModelChain.entry("claude-sonnet-5-5", "high")) }
    check("picker: another model leaves the failovers automatic", model == "claude-sonnet-5-5" && saved == nil)
    edit { $0.use(ModelChain.entry("claude-opus-5-5", "high")); $0.add(ModelChain.entry("claude-sonnet-5-5", "medium")); $0.add(ModelChain.entry("claude-haiku-5-5", "low")) }
    let args = fallbackCLIArgs(request.failovers(in: raw), explicit: true)
    check("picker: several failovers from one provider are kept, in order",
          saved?.map(\.model) == ["claude-sonnet-5-5", "claude-haiku-5-5"] && args == " --fallback 'claude-sonnet-5-5@medium' --fallback 'claude-haiku-5-5@low'")
    edit { $0.use(ModelChain.entry("claude-haiku-5-5", "low")) }
    check("picker: using a failover moves it to the front", model == "claude-haiku-5-5" && effort == "low" && saved?.map(\.model) == ["claude-opus-5-5", "claude-sonnet-5-5"])
    var favorite = ModelChain(model: "claude-opus-5-5", effort: "medium", failovers: [ModelChain.entry("claude-haiku-5-5", "low")])
    favorite.use(ModelChain.entry("claude-opus-5-5", "high"), exact: true)
    check("picker: a favorite brings its own effort, also for a model already in the chain", favorite.entries.map(\.effort) == ["high", "low"])
    check("picker: a model is missing only once the list has loaded",
          !ModelDiscovery.loaded.lists("opencode:gone/x", in: raw) && ModelDiscovery.failed.lists("opencode:gone/x", in: raw) && ModelDiscovery.loaded.lists("claude-opus-5-5", in: raw))
    edit { $0.remove(at: 0); $0.move(0, by: 1); $0.move(0, by: -1) }
    check("picker: removing the model promotes the next; moving swaps; the ends hold", model == "claude-sonnet-5-5" && saved?.map(\.model) == ["claude-opus-5-5"])
    edit { $0.use(ModelChain.entry("gpt-6.2-sol", "high")) }
    check("picker: a model from another provider replaces the current one and leaves the failovers as shown", model == "gpt-6.2-sol" && saved?.map(\.model) == ["claude-opus-5-5"])
    edit { $0.add(ModelChain.entry("agy:claude-opus-5-5-high", "high")); $0.replace(1, with: ModelChain.entry("gpt-6.2-sol", "low")) }
    check("picker: a model is in the chain once", saved?.map(\.model) == ["claude-opus-5-5"])
    edit { $0.replace(1, with: ModelChain.entry("agy:claude-opus-5-5-low", "low")) }
    check("picker: a failover's effort and route change in place", saved == [ModelChain.entry("agy:claude-opus-5-5-low", "low")] && model == "gpt-6.2-sol")
    edit { $0.replace(0, with: ModelChain.entry("gpt-6.2-sol", "low")) }
    check("picker: the model's effort changes in place", model == "gpt-6.2-sol" && effort == "low" && saved?.map(\.model) == ["agy:claude-opus-5-5-low"])
    edit { $0.remove(at: 1); $0.remove(at: 0) }
    check("picker: no failovers is saved as none, and the last model stays", saved == [] && model == "gpt-6.2-sol")
    edit { $0.useAutomatic() }
    check("picker: automatic clears the saved list", saved == nil)

    // What a row takes, and a chain from before the picker: one model on two routes
    let two = ModelChain(model: "claude-opus-5-5", effort: "high", failovers: [ModelChain.entry("agy:claude-opus-5-5-high", "high")])
    var swapped = two
    swapped.use(ModelChain.entry("agy:claude-opus-5-5-high", "high"), exact: true)
    check("picker: a favorite moves up the entry on its own route, and keeps the one on the other",
          swapped.entries.map(\.model) == ["agy:claude-opus-5-5-high", "claude-opus-5-5"])
    let both = ModelChain(model: "gpt-6.2-sol", effort: "high", failovers: [ModelChain.entry("claude-opus-5-5", "high"), ModelChain.entry("agy:claude-opus-5-5-high", "high")])
    check("picker: a favorite's number is its own route's failover, else the model's on another route",
          both.index(for: ModelChain.entry("agy:claude-opus-5-5-low", "low")) == 2 && both.index(for: ModelChain.entry("claude-opus-5-5", "low")) == 1
          && both.index(for: ModelChain.entry("opencode:opencode/claude-opus-5-5", "low")) == 1 && both.index(for: ModelChain.entry("claude-haiku-5-5", "low")) == nil)
    let agy = ModelChain(model: "gpt-6.2-sol", effort: "max", failovers: [ModelChain.entry("agy:claude-opus-5-5-low", "low")])
    let older = rows.first { $0.name == "Claude Opus 4.8" }, star = ModelFavorite(model: "claude-opus-5-5", effort: "medium")
    check("picker: a row takes the chain's own route and effort, a favorite its own, any other the best route at the setting's effort",
          opus.map { agy.pick($0, nil, effort: "max") } == ModelChain.entry("agy:claude-opus-5-5-low", "low")
          && opus.map { agy.pick($0, star, effort: "max") } == ModelChain.entry("claude-opus-5-5", "medium")
          && older.map { agy.pick($0, nil, effort: "max") } == ModelChain.entry("claude-opus-4-8", "max"))
    let foreign = buildModelRows(from: [("x", "opencode:opencode/claude-opus-5-5")], using: ["claude-opus-5-5"]).first { $0.name == "Claude Opus 5.5" }
    check("picker: a route no tool offers comes after one on offer, whoever makes it", foreign?.routes.map(\.harness) == ["opencode", "claude"])
    // Antigravity lists low now; a favorite still has high
    let low = [("Claude Opus 5.5 (Low) · agy", "agy:claude-opus-5-5-low")], high = "agy:claude-opus-5-5-high"
    let half = buildModelRows(from: low, using: [high]).first { $0.name == "Claude Opus 5.5" }, listed = ModelDiscovery.loaded
    check("picker: an effort no tool offers now isn't chosen again, but its favorite keeps it and it can be changed",
          half.map { ModelChain(model: "codex", effort: "", failovers: nil).pick($0, nil, effort: "high").model } == "agy:claude-opus-5-5-low"
          && half?.route(for: high)?.hasOtherEffort(than: "high") == true && half?.route(for: high)?.hasOtherEffort(than: "low") == false
          && buildModelRows(from: [], using: [high]).first?.routes.first?.supportedEfforts == ["high"])
    check("picker: a model is offered at the effort its id names; an id that names none, at any",
          !listed.lists(high, in: low) && listed.lists("agy:claude-opus-5-5-low", in: low) && listed.lists("agy:claude-opus-5-5", in: low)
          && listed.lists("agy:gemini-4-neon-high", in: raw) && !listed.lists("gemini-4-neon-low", in: raw) && listed.lists("gemini-4-neon", in: raw))
    let gone = ModelChain.entry("claude-opus-5-5", "high")
    check("picker: a row's end is its route, a favorite's effort first, or that no tool offers it",
          modelRowDetail(gone, favorite: false, offered: true) == "Claude Code" && modelRowDetail(gone, favorite: true, offered: true) == "High, Claude Code"
          && modelRowDetail(gone, favorite: false, offered: false) == "Not offered now" && modelRowDetail(gone, favorite: true, offered: false) == "High, not offered now")
}
