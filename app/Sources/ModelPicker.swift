import SwiftUI

/// The setting the picker edits: its bindings, and which models it takes. No `fallbacks`: it uses one model.
struct ModelPickerRequest {
    let title: String
    let model: Binding<String>
    let effort: Binding<String>
    var fallbacks: Binding<[ModelFallback]?>?
    var allowedHarnesses: Set<String>?
    var tier: ModelTier = .capable

    func allows(_ model: String) -> Bool { allowedHarnesses?.contains(harnessOf(model)) ?? true }

    /// What the setting holds, for a window that opens on it. Not for the picker's body or an edit: while a view updates (a segmented
    /// control's click is part of one), a `Binding` gives the value it was made with.
    func chain() -> ModelChain {
        let used = model.wrappedValue, saved: [ModelFallback]? = fallbacks == nil ? [] : fallbacks?.wrappedValue
        return ModelChain(model: used, effort: effort.wrappedValue, failovers: saved.map {
            resolvedModelFallbacks(saved: $0, primaryModel: used, rawOptions: [], tier: tier, allowedHarnesses: allowedHarnesses)
        })
    }

    /// The failovers greenlight picks for `model`.
    func automaticFailovers(for model: String, in raw: [(String, String)]) -> [ModelFallback] {
        resolvedModelFallbacks(saved: nil, primaryModel: model, rawOptions: raw, tier: tier, allowedHarnesses: allowedHarnesses)
    }

    /// Writes what changed since `was`, and reads nothing back (see `chain`). The failovers go last, also after a new model: that can
    /// add the old one to them (`updatingFallbacksAfterPrimaryChange`).
    func save(_ chain: ModelChain, over was: ModelChain) {
        let used = chain.entries[0], moved = used.model != was.entries[0].model
        if moved { model.wrappedValue = used.model }
        if chain.effort != was.effort { effort.wrappedValue = chain.effort }
        if let fallbacks, moved || chain.failovers != was.failovers { fallbacks.wrappedValue = chain.failovers }
    }
}

/// What the picker's window shows (no `@State`: see Config.swift).
final class ModelPickerState: ObservableObject {
    static let shared = ModelPickerState()
    enum Filter: Hashable { case all, favorites, maker(ModelManufacturer) }

    @Published private(set) var request: ModelPickerRequest?
    @Published private(set) var chain: ModelChain?  // what `request` holds, read outside a view update: all the window draws
    @Published var filter = Filter.all
    @Published var query = ""
    @Published var expanded = Set<ModelManufacturer>()  // "Show more models" is on
    @Published var editing: String?  // the chain entry (its id) whose effort and route are open
    @Published var hovered: String?
    var onClose: () -> Void = {}

    func open(_ r: ModelPickerRequest) {
        request = r; chain = r.chain(); filter = .all; query = ""; expanded = []; hovered = nil
        editing = chain?.entries[0].id
    }
    /// Edits the chain the window draws, and saves it.
    func edit(_ change: (inout ModelChain) -> Void) {
        guard let request, let was = chain else { return }
        var next = was
        change(&next)
        let used = next.entries[0]  // its effort is the setting's now
        next = ModelChain(model: used.model, effort: used.effort.isEmpty ? was.effort : used.effort, failovers: next.failovers)
        chain = next
        request.save(next, over: was)
    }
    /// The setting called `title` holds `new` now: its row in Settings says so, also when something else changed it.
    func follow(_ title: String, _ new: ModelChain) {
        if request?.title == title, chain != new { chain = new }
    }
    /// Closes the window, if it's on the setting called `title` (nil: whichever).
    func close(_ title: String? = nil) {
        guard let request, title == nil || request.title == title else { return }
        closed()
        onClose()
    }
    /// The window has closed, also by its own close button.
    func closed() { request = nil; chain = nil }
}

/// The model picker (§10.20): who makes it | the models | the setting's own chain, in order.
struct ModelPicker: View {
    @ObservedObject var c: Core
    @ObservedObject var settings: AppSettings
    @ObservedObject var telemetry: TelemetryStore
    @ObservedObject var ui = ModelPickerState.shared
    @FocusState private var searching: Bool

    init(c: Core) {
        self._c = ObservedObject(wrappedValue: c)
        self._settings = ObservedObject(wrappedValue: c.settings)
        self._telemetry = ObservedObject(wrappedValue: c.telemetry)
    }

    var body: some View {
        let _ = settings.look
        VStack(spacing: 0) {
            rule(.horizontal)
            if let r = ui.request, let chain = ui.chain {
                let rows = buildModelRows(from: telemetry.availableModels, using: chain.entries.map(\.model) + settings.modelFavorites.map(\.model), where: r.allows)
                HStack(spacing: 0) {
                    filters(rows).frame(width: max(160, fontSize * 12))
                    rule(.vertical)
                    VStack(spacing: 0) {
                        search
                        list(r, chain, rows)
                    }.frame(maxWidth: .infinity, maxHeight: .infinity).background(card)
                    rule(.vertical)
                    ScrollView { chainColumn(r, chain, rows).padding(DS.Space.s16) }.frame(width: max(304, fontSize * 22))
                }
                rule(.horizontal)
                footer(r)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity).background(bg).tint(accent)
        .background(Button("", action: escape).keyboardShortcut(.cancelAction).opacity(0).accessibilityHidden(true))  // with nothing focused
        .onExitCommand(perform: escape)  // from the search field
    }

    /// Escape clears the search first, then closes.
    private func escape() { if ui.query.isEmpty { ui.close() } else { ui.query = "" } }

    private func rule(_ axis: Axis) -> some View {
        Rectangle().fill(line).frame(width: axis == .vertical ? 1 : nil, height: axis == .horizontal ? 1 : nil)
    }

    private func offered(_ model: String) -> Bool { telemetry.modelDiscovery.lists(model, in: telemetry.availableModels) }

    // MARK: Filters

    private func filters(_ rows: [ModelRow]) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) {
            filterButton("All models", "grid", .all)
            filterButton("Favorites", "star", .favorites)
            ForEach(ModelManufacturer.allCases.filter { m in rows.contains { $0.maker == m } }, id: \.self) { filterButton($0.name, $0.icon, .maker($0)) }
            Spacer(minLength: 0)
        }.padding(DS.Space.s8)
    }

    private func filterButton(_ name: String, _ icon: String, _ f: ModelPickerState.Filter) -> some View {
        let on = ui.filter == f
        return Button { ui.filter = f } label: {
            HStack(spacing: DS.Space.s8) {
                Image(ds: icon, size: iconSize(DS.TypeRole.body.size), medium: on).foregroundColor(on ? fg : dim).accessibilityHidden(true)
                Text(name).font(ds(on ? DS.TypeRole.strong : DS.TypeRole.body)).foregroundColor(fg).lineLimit(1)
                Spacer(minLength: 0)
            }.padding(.horizontal, DS.Space.s8).frame(minHeight: DS.Layout.controlHeightMd)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(on ? Color(DS.Palette.elementActive, dark: isDark) : .clear))
                .contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityAddTraits(on ? .isSelected : [])
    }

    // MARK: The models

    private var search: some View {
        HStack(spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s4) {
                Button { searching = true } label: {
                    Image(ds: "search", size: iconSize(DS.TypeRole.body.size)).foregroundColor(dim)
                }.buttonStyle(.plain).keyboardShortcut("f").accessibilityLabel("Find a model")
                TextField("Search models", text: $ui.query, prompt: Text("Search models").foregroundColor(faint)).textFieldStyle(.plain).font(ds(DS.TypeRole.body)).focused($searching)
                if !ui.query.isEmpty { iconButton("close", "Clear search") { ui.query = ""; searching = true } }
            }.padding(.horizontal, DS.Space.s8).frame(minHeight: DS.Layout.controlHeightMd)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(fieldFill))
                .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(searching ? accent : edge, lineWidth: searching ? 2 : 1))
            iconButton("refresh", "Refresh available models", off: telemetry.modelDiscovery == .loading) { c.loadModels(force: true) }
        }.padding(DS.Space.s12)
    }

    @ViewBuilder private func list(_ r: ModelPickerRequest, _ chain: ModelChain, _ rows: [ModelRow]) -> some View {
        let found = rows.filter { $0.matches(ui.query) }
        let favorites = settings.modelFavorites.filter { r.allows($0.model) }
            .compactMap { f in found.first { $0.route(for: f.model) != nil }.map { (favorite: f, row: $0) } }
        let makers: [ModelManufacturer] = switch ui.filter {
            case .all: ModelManufacturer.allCases
            case .favorites: []
            case .maker(let m): [m]
        }
        let shown = makers.map { m in (maker: m, rows: found.filter { $0.maker == m }) }.filter { !$0.rows.isEmpty }
        let starred = ui.filter == .favorites || (ui.filter == .all && ui.query.isEmpty) ? favorites : []
        if shown.isEmpty && starred.isEmpty {
            empty
        } else {
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 0) {
                    if let caption = telemetry.modelDiscovery.caption {
                        Text(caption).font(ds(DS.TypeRole.caption)).foregroundColor(dim).padding(.horizontal, DS.Space.s8).background(UITestTag(id: "caption:failed"))
                    }
                    if !starred.isEmpty {
                        heading("Favorites")
                        ForEach(starred, id: \.favorite) { modelRow($0.row, favorite: $0.favorite, r, chain) }
                    }
                    ForEach(shown, id: \.maker) { group in
                        let all = ui.expanded.contains(group.maker) || !ui.query.isEmpty
                        heading(group.maker == .other ? "Other makers" : group.maker.name)
                        ForEach(group.rows.filter { all || $0.featured }) { modelRow($0, favorite: nil, r, chain) }
                        if ui.query.isEmpty, group.rows.contains(where: { !$0.featured }) {
                            link(all ? "Show fewer models" : "Show more models") { ui.expanded.formSymmetricDifference([group.maker]) }
                                .padding(.leading, DS.Space.s8 * 2 + iconSize(DS.TypeRole.body.size)).frame(minHeight: DS.Layout.controlHeightMd)
                        }
                    }
                }.padding(.horizontal, DS.Space.s8).padding(.bottom, DS.Space.s12)
            }.id(ui.filter)  // each filter starts at its top
        }
    }

    private func heading(_ t: String) -> some View {
        Text(t).font(ds(DS.TypeRole.label)).foregroundColor(dim).accessibilityAddTraits(.isHeader)
            .padding(.horizontal, DS.Space.s8).padding(.top, DS.Space.s16).padding(.bottom, DS.Space.s4)
    }

    private func modelRow(_ row: ModelRow, favorite: ModelFavorite?, _ r: ModelPickerRequest, _ chain: ModelChain) -> some View {
        let pick = chain.pick(row, favorite, offered: offered), at = chain.index(for: pick)
        let used = chain.entries[0] == pick  // not when a click would change the effort or route in use
        let id = (favorite.map { "\($0.model)@\($0.effort)" } ?? "") + row.id
        let live = offered(pick.model), detail = modelRowDetail(pick, favorite: favorite != nil, offered: live)
        let fill = used ? DS.Palette.elementActive : DS.Palette.elementHover
        return HStack(spacing: DS.Space.s4) {
            Button { ui.edit { $0.use(pick) }; ui.editing = pick.id } label: {
                HStack(spacing: DS.Space.s8) {
                    Image(ds: row.maker.icon, size: iconSize(DS.TypeRole.body.size)).foregroundColor(fg).accessibilityHidden(true)
                    Text(row.name).font(ds(DS.TypeRole.body)).foregroundColor(fg).lineLimit(1).truncationMode(.middle).layoutPriority(1)
                    Spacer(minLength: DS.Space.s8)
                    Text(detail).font(ds(DS.TypeRole.caption)).foregroundColor(dim).lineLimit(1).layoutPriority(live ? 0 : 2)  // a long name gives way to the note
                }.frame(minHeight: DS.Layout.controlHeightLg).contentShape(Rectangle())
            }
            .buttonStyle(.plain).background(UITestTag(id: "\(favorite == nil ? "use" : "favorite"):\(row.id)")).help(pick.model)
            .accessibilityLabel("Use \(row.name), \(detail)").accessibilityAddTraits(used ? .isSelected : [])
            star(row, favorite ?? ModelFavorite(model: pick.model, effort: pick.effort)).background(UITestTag(id: "\(favorite == nil ? "star" : "unstar"):\(row.id)"))
            place(row, at, used, pick, r)
        }
        .padding(.leading, DS.Space.s8).padding(.trailing, DS.Space.s4)
        .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(used || ui.hovered == id ? Color(fill, dark: isDark) : .clear))
        .onHover { on in if on { ui.hovered = id } else if ui.hovered == id { ui.hovered = nil } }
    }

    /// Stars exactly what the row takes: the same model at another effort, or on another route, is its own favorite.
    private func star(_ row: ModelRow, _ f: ModelFavorite) -> some View {
        let on = settings.modelFavorites.contains(f), what = f.effort.isEmpty ? row.name : "\(row.name) at \(effortName(f.effort))"
        return iconButton(on ? "star-fill" : "star", on ? "Remove \(what) from favorites" : "Add \(what) to favorites") {
            settings.modelFavorites = togglingFavorite(f, in: settings.modelFavorites)
        }
    }

    /// The row's end: a check on the model in use, a failover's number (a click takes it out), else a plus to add it.
    @ViewBuilder private func place(_ row: ModelRow, _ at: Int?, _ used: Bool, _ pick: ModelFallback, _ r: ModelPickerRequest) -> some View {
        if used {
            Image(ds: "check", size: iconSize(DS.TypeRole.label.size), medium: true).foregroundColor(Color(accentSet.fg, dark: isDark))
                .frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm).accessibilityHidden(true)
                .background(UITestTag(id: "used:\(row.id)"))
        } else if let at, at > 0 {
            Button { ui.edit { $0.remove(at: at) } } label: { number(at + 1).background(UITestTag(id: "number:\(at + 1):\(row.id)")).frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm) }
                .buttonStyle(.plain).help("Remove from failovers").accessibilityLabel("Remove \(row.name), failover \(at)")
                .background(UITestTag(id: "drop:\(row.id)"))
        } else if at == nil, r.fallbacks != nil {
            iconButton("plus", "Add \(row.name) as a failover") { ui.edit { $0.add(pick) } }
                .background(UITestTag(id: "add:\(row.id)"))
        } else {
            Color.clear.frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm)  // keeps the stars in line
        }
    }

    private var empty: some View {
        let none = ui.filter == .favorites && ui.query.isEmpty
        return VStack(spacing: DS.Space.s8) {
            Image(ds: none ? "star" : "search", size: DS.Space.s16 + DS.Space.s4).foregroundColor(faint).accessibilityHidden(true)
            Text(none ? "No favorites yet" : ui.query.isEmpty ? "No models here" : "No matches for “\(ui.query)”").font(ds(DS.TypeRole.titleSm)).foregroundColor(fg)
            Text(none ? "Star a model to keep it here with its effort." : ui.query.isEmpty ? "This setting has no models from this maker." : "Try a shorter name, or a maker like OpenAI.")
                .font(ds(DS.TypeRole.body)).foregroundColor(dim)
            Button("Show all models") { ui.query = ""; ui.filter = .all }.padding(.top, DS.Space.s4)
        }.multilineTextAlignment(.center).padding(DS.Space.s16).frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    // MARK: The chain

    private func chainColumn(_ r: ModelPickerRequest, _ chain: ModelChain, _ rows: [ModelRow]) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            title("Model")
            entry(0, chain, rows)
            if r.fallbacks == nil {
                body("This setting uses one model and has no failovers.")
            } else if chain.automatic {
                title("Automatic failovers").padding(.top, DS.Space.s8)
                ForEach(Array(r.automaticFailovers(for: chain.entries[0].model, in: telemetry.availableModels).enumerated()), id: \.element.id) { i, f in
                    HStack(spacing: DS.Space.s8) {
                        number(i + 2)
                        VStack(alignment: .leading, spacing: 0) {
                            body(cleanModelName(f.model))
                            Text(modelRouteName(f.model)).font(ds(DS.TypeRole.caption)).foregroundColor(dim)
                        }
                    }.padding(.horizontal, DS.Space.s8).accessibilityElement(children: .combine)
                }
                body("Greenlight picks one from each of your other providers. Add a model from the list to choose your own.")
            } else {
                title("Failovers").padding(.top, DS.Space.s8)
                ForEach(Array(chain.entries.enumerated().dropFirst()), id: \.element.id) { i, _ in entry(i, chain, rows) }
                body(chain.entries.count > 1 ? "Each one takes over when the model above it reaches its limit." : "No failovers. Add one with the plus beside a model.")
                link("Use automatic failovers") { ui.edit { $0.useAutomatic() } }
            }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    private func title(_ t: String) -> some View { Text(t).font(ds(DS.TypeRole.label)).foregroundColor(dim).accessibilityAddTraits(.isHeader) }
    private func body(_ t: String) -> some View { Text(t).font(ds(DS.TypeRole.body)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true) }

    @ViewBuilder private func entry(_ i: Int, _ chain: ModelChain, _ rows: [ModelRow]) -> some View {
        let e = chain.entries[i], name = cleanModelName(e.model), row = rows.first { $0.route(for: e.model) != nil }
        let choice = row?.route(for: e.model)
        let effort = choice.map { currentModelEffort(for: $0, modelId: e.model, storedEffort: e.effort) } ?? e.effort
        let open = ui.editing == e.id, shape = RoundedRectangle(cornerRadius: DS.Radius.md)
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s4) {
                Button { ui.editing = open ? nil : e.id } label: {
                    HStack(spacing: DS.Space.s8) {
                        number(i + 1)
                        VStack(alignment: .leading, spacing: 0) {
                            Text(name).font(ds(DS.TypeRole.strong)).foregroundColor(fg).fixedSize(horizontal: false, vertical: true)
                            Text([effort.isEmpty ? "" : effortName(effort), modelRouteName(e.model)].filter { !$0.isEmpty }.joined(separator: ", "))
                                .font(ds(DS.TypeRole.caption)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true)
                                .background(UITestTag(id: "effort:\(i + 1):\(effort)"))
                        }
                        Spacer(minLength: 0)
                    }.contentShape(Rectangle())
                }.buttonStyle(.plain).accessibilityHint(open ? "Hides its effort" : "Shows its effort")
                if chain.entries.count > 1 {
                    HStack(spacing: 0) {
                        iconButton("chevron-up", "Move \(name) up", off: i == 0) { ui.edit { $0.move(i, by: -1) } }
                        iconButton("chevron-down", "Move \(name) down", off: i == chain.entries.count - 1) { ui.edit { $0.move(i, by: 1) } }
                        iconButton("close", "Remove \(name)") { ui.edit { $0.remove(at: i) } }
                    }
                }
            }
            if !offered(e.model) {
                Label { Text(modelGoneNote(instead: row?.onOffer(effort: effort, offered)?.model)) } icon: { Image(ds: "alert", size: iconSize(DS.TypeRole.caption.size)) }
                    .font(ds(DS.TypeRole.caption)).foregroundColor(dim)
            }
            if open { details(i, effort, choice, row, chain) }
        }
        .padding(DS.Space.s8).background(UITestTag(id: "entry:\(i + 1):\(e.model)"))
        .background(shape.fill(open ? card : .clear)).overlay(shape.strokeBorder(open ? line : .clear))
    }

    @ViewBuilder private func details(_ i: Int, _ effort: String, _ choice: ModelChoice?, _ row: ModelRow?, _ chain: ModelChain) -> some View {
        if let choice, choice.hasOtherEffort(than: effort) {
            title("Effort")
            Picker("Effort", selection: Binding(get: { effort }, set: { set(i, choice, $0) })) {
                ForEach(efforts.filter { choice.supportedEfforts.contains($0) || $0 == effort }, id: \.self) { Text(effortName($0)).tag($0) }  // the one in use, also when no tool offers it now
            }.pickerStyle(.segmented).labelsHidden().controlSize(.small)
            if let note = effortNotes[effort] { Text(note).font(ds(DS.TypeRole.caption)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true) }
        } else {
            Text(choice?.fixedEffort.map { "Always runs at \(effortName($0).lowercased()) effort." } ?? "This model has no effort setting.")
                .font(ds(DS.TypeRole.caption)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true)
        }
        if let row, row.routes.count > 1 {
            title("Runs through")
            FlowRow(spacing: DS.Space.s4) {
                ForEach(row.routes) { route in
                    let on = route.id == choice?.id, shape = RoundedRectangle(cornerRadius: DS.Radius.sm)
                    Button { set(i, route, effort.isEmpty ? chain.effort : effort) } label: {
                        HStack(spacing: DS.Space.s4) {
                            if on { Image(ds: "check", size: iconSize(DS.TypeRole.label.size)).accessibilityHidden(true) }
                            Text(modelRouteName(route.id))
                        }.font(ds(DS.TypeRole.label)).foregroundColor(on ? Color(accentSet.fg, dark: isDark) : fg)
                            .padding(.horizontal, DS.Space.s8).frame(minHeight: DS.Layout.controlHeightSm).contentShape(shape)
                            .background(shape.fill(on ? Color(accentSet.subtle, dark: isDark) : surface))
                            .overlay(shape.strokeBorder(on ? Color(accentSet.ring, dark: isDark) : line))
                    }.buttonStyle(.plain).help(route.id).accessibilityAddTraits(on ? .isSelected : [])
                }
            }
        }
    }

    private func set(_ i: Int, _ route: ModelChoice, _ effort: String) {
        let to = route.resolve(desiredEffort: effort), entry = ModelChain.entry(to.modelId, to.effort)
        ui.edit { $0.replace(i, with: entry) }
        ui.editing = entry.id
    }

    // MARK: Pieces

    private func footer(_ r: ModelPickerRequest) -> some View {
        let only = r.allowedHarnesses.map { set in harnessFallbackOrder.filter(set.contains).map(harnessDisplayName).formatted(.list(type: .and).locale(Locale(identifier: "en_US"))) }
        let how = r.fallbacks == nil ? "Click a model to use it." : "Click a model to use it, or its plus to add it as a failover."
        return HStack(spacing: DS.Space.s16) {
            Text(how + (only.map { " Only \($0) work here." } ?? "")).font(ds(DS.TypeRole.body)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
            Button("Done") { ui.close() }.buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
        }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12)
    }

    private func number(_ n: Int) -> some View {
        Text("\(n)").font(ds(DS.TypeRole.labelSm).monospacedDigit()).foregroundColor(fg).padding(.horizontal, DS.Space.s4)
            .frame(minWidth: DS.Space.s16 + DS.Space.s4, minHeight: DS.Space.s16 + DS.Space.s4)
            .background(Capsule().fill(Color(DS.Palette.elementActive, dark: isDark)))
    }

    private func link(_ t: String, _ act: @escaping () -> Void) -> some View {
        Button(t, action: act).buttonStyle(.plain).font(ds(DS.TypeRole.body)).foregroundColor(Color(accentSet.fg, dark: isDark))
    }

    private func iconButton(_ icon: String, _ label: String, off: Bool = false, _ act: @escaping () -> Void) -> some View {
        Button(action: act) {
            Image(ds: icon, size: iconSize(DS.TypeRole.label.size)).foregroundColor(off ? faint : sub)
                .frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm).contentShape(Rectangle())
        }.buttonStyle(.plain).disabled(off).help(label).accessibilityLabel(label)
    }
}
