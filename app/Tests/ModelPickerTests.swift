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
    let ui = ModelPickerState.shared
    func edit(_ change: (inout ModelChain) -> Void) { ui.open(request); ui.edit(change); ui.close() }
    edit { _ in }
    check("picker: opening and closing, or an edit that changes nothing, writes nothing, and automatic stays automatic", writes == 0 && saved == nil && request.chain().automatic)
    edit { $0.use(ModelChain.entry("claude-sonnet-5-5", "high")) }
    check("picker: another model leaves the failovers automatic", model == "claude-sonnet-5-5" && saved == nil)
    ui.open(request); ui.edit { $0.use(ModelChain.entry("claude-haiku-5-5", "high")) }
    let shown = ui.chain
    model = "claude-opus-5-5"; ui.follow("another setting", request.chain())
    let kept = ui.chain == shown
    ui.follow("t", request.chain())
    check("picker: the window shows what an edit saved, and a change from elsewhere to its own setting only",
          shown?.entries.map(\.model) == ["claude-haiku-5-5"] && kept && ui.chain?.entries[0].model == "claude-opus-5-5")
    ui.close()
    // A segmented control's click is inside a view update, where a binding still gives what it had when the window opened
    var held = (model: "claude-opus-5-5", effort: "medium", failovers: [ModelFallback]?.some([]))
    let opened = held
    let frozen = ModelPickerRequest(title: "t", model: Binding(get: { opened.model }, set: { held.model = $0 }), effort: Binding(get: { opened.effort }, set: { held.effort = $0 }),
                                    fallbacks: Binding(get: { opened.failovers }, set: { held.failovers = $0 }))
    let sonnetHigh = ModelChain.entry("claude-sonnet-5-5", "high"), opusHigh = ModelChain.entry("claude-opus-5-5", "high")
    func holds(_ want: [ModelFallback]) -> Bool {
        ui.chain?.entries == want && held.model == want[0].model && held.effort == want[0].effort && held.failovers == Array(want.dropFirst())
    }
    ui.open(frozen)
    ui.edit { $0.add(ModelChain.entry("claude-sonnet-5-5", "medium")) }
    ui.edit { $0.replace(1, with: sonnetHigh) }
    check("picker: a failover's effort is kept right after the failover was added", holds([ModelChain.entry("claude-opus-5-5", "medium"), sonnetHigh]))
    ui.edit { $0.use(sonnetHigh) }
    ui.edit { $0.replace(1, with: opusHigh) }
    check("picker: a failover's effort is kept after a reorder, and so is the order", holds([sonnetHigh, opusHigh]))
    ui.edit { $0.replace(0, with: ModelChain.entry("claude-sonnet-5-5", "medium")) }
    ui.edit { $0.move(0, by: 1) }
    ui.edit { $0.replace(0, with: ModelChain.entry("claude-opus-5-5", "medium")) }
    ui.edit { $0.remove(at: 1) }
    check("picker: every part of a setting can go back to what it was when the window opened", holds([ModelChain.entry("claude-opus-5-5", "medium")]))
    ui.close()
    edit { $0.use(ModelChain.entry("claude-opus-5-5", "high")); $0.add(ModelChain.entry("claude-sonnet-5-5", "medium")); $0.add(ModelChain.entry("claude-haiku-5-5", "low")) }
    let args = fallbackCLIArgs(request.chain().failovers ?? [], explicit: true)
    check("picker: several failovers from one provider are kept, in order",
          saved?.map(\.model) == ["claude-sonnet-5-5", "claude-haiku-5-5"] && args == " --fallback 'claude-sonnet-5-5@medium' --fallback 'claude-haiku-5-5@low'")
    edit { $0.use(ModelChain.entry("claude-haiku-5-5", "low")) }
    check("picker: using a failover moves it to the front", model == "claude-haiku-5-5" && effort == "low" && saved?.map(\.model) == ["claude-opus-5-5", "claude-sonnet-5-5"])
    var favorite = ModelChain(model: "claude-opus-5-5", effort: "medium", failovers: [ModelChain.entry("claude-haiku-5-5", "low")])
    favorite.use(ModelChain.entry("claude-opus-5-5", "high"))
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
    swapped.use(ModelChain.entry("agy:claude-opus-5-5-high", "high"))
    check("picker: a favorite moves up the entry on its own route, and keeps the one on the other",
          swapped.entries.map(\.model) == ["agy:claude-opus-5-5-high", "claude-opus-5-5"])
    let both = ModelChain(model: "gpt-6.2-sol", effort: "high", failovers: [ModelChain.entry("claude-opus-5-5", "high"), ModelChain.entry("agy:claude-opus-5-5-high", "high")])
    check("picker: a favorite's number is its own route's failover, else the model's on another route",
          both.index(for: ModelChain.entry("agy:claude-opus-5-5-low", "low")) == 2 && both.index(for: ModelChain.entry("claude-opus-5-5", "low")) == 1
          && both.index(for: ModelChain.entry("opencode:opencode/claude-opus-5-5", "low")) == 1 && both.index(for: ModelChain.entry("claude-haiku-5-5", "low")) == nil)
    let agy = ModelChain(model: "gpt-6.2-sol", effort: "max", failovers: [ModelChain.entry("agy:claude-opus-5-5-low", "low")])
    let older = rows.first { $0.name == "Claude Opus 4.8" }, star = ModelFavorite(model: "claude-opus-5-5", effort: "medium")
    let all = { (_: String) in true }
    check("picker: a row takes the chain's own route and effort, a favorite its own, any other the best route at the setting's effort",
          opus.map { agy.pick($0, nil, offered: all) } == ModelChain.entry("agy:claude-opus-5-5-low", "low")
          && opus.map { agy.pick($0, star, offered: all) } == ModelChain.entry("claude-opus-5-5", "medium")
          && older.map { agy.pick($0, nil, offered: all) } == ModelChain.entry("claude-opus-4-8", "max"))
    let foreign = buildModelRows(from: [("x", "opencode:opencode/claude-opus-5-5")], using: ["claude-opus-5-5"]).first { $0.name == "Claude Opus 5.5" }
    check("picker: a route no tool offers comes after one on offer, whoever makes it", foreign?.routes.map(\.harness) == ["opencode", "claude"])
    // Sonnet is saved on a route that's gone; Claude Code still has it
    let lost = "opencode:gone/claude-sonnet-5-5", on: (String) -> Bool = { ModelDiscovery.loaded.lists($0, in: raw + [("Sonnet 5.5", "claude-sonnet-5-5")]) }
    let sonnet = buildModelRows(from: raw + [("Sonnet 5.5", "claude-sonnet-5-5")], using: [lost]).first { $0.name == "Claude Sonnet 5.5" }
    var heal = ModelChain(model: "claude-opus-5-5", effort: "medium", failovers: [ModelChain.entry(lost, "")])
    let taken = sonnet.map { heal.pick($0, nil, offered: on) }
    if let taken { heal.use(taken) }
    let inUse = ModelChain(model: lost, effort: "low", failovers: [])
    check("picker: a row takes a route on offer in place of a saved one that's gone, as a failover or as the model",
          taken == ModelChain.entry("claude-sonnet-5-5", "medium") && heal.entries.map(\.model) == ["claude-sonnet-5-5", "claude-opus-5-5"]
          && sonnet.map { inUse.pick($0, nil, offered: on) } == ModelChain.entry("claude-sonnet-5-5", "low")
          && sonnet.map { inUse.pick($0, nil) { _ in false } } == inUse.entries[0])
    let again = ModelChain(model: "claude-opus-5-5", effort: "medium", failovers: [ModelChain.entry(lost, ""), ModelChain.entry("claude-sonnet-5-5", "low")])
    check("picker: with a model saved on two routes, a row takes the one on offer", sonnet.map { again.pick($0, nil, offered: on) } == ModelChain.entry("claude-sonnet-5-5", "low"))
    check("picker: the note on a model that can't run says which tool has it, if one does",
          modelGoneNote(instead: nil) == "No tool offers this model now."
          && modelGoneNote(instead: sonnet?.onOffer(effort: "low", on)?.model) == "Not offered as saved now. Claude Code has this model.")
    // Antigravity lists the model with no effort in its id: the saved high is gone, and OpenCode has it
    let plain = [("x", "agy:claude-opus-5-5"), ("y", "opencode:opencode/claude-opus-5-5")], was = ModelChain(model: "agy:claude-opus-5-5-high", effort: "high", failovers: [])
    check("picker: a row passes over a listed route with no id on offer",
          buildModelRows(from: plain, using: [was.entries[0].model]).first.map { was.pick($0, nil) { ModelDiscovery.loaded.lists($0, in: plain) }.model } == "opencode:opencode/claude-opus-5-5")
    // Antigravity lists low now; a favorite still has high
    let low = [("Claude Opus 5.5 (Low) · agy", "agy:claude-opus-5-5-low")], high = "agy:claude-opus-5-5-high"
    let half = buildModelRows(from: low, using: [high]).first { $0.name == "Claude Opus 5.5" }, listed = ModelDiscovery.loaded
    check("picker: an effort no tool offers now isn't chosen again, but its favorite keeps it and it can be changed",
          half.map { ModelChain(model: "codex", effort: "high", failovers: nil).pick($0, nil) { listed.lists($0, in: low) }.model } == "agy:claude-opus-5-5-low"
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
