import SwiftUI

/// A model setting's row (§10.20): what it's for on the left, and on the right a button with the model in use, which opens
/// the model picker (ModelPicker.swift). The failovers are listed under the button.
struct ModelSelector: View {
    @ObservedObject var settings: AppSettings
    @ObservedObject var telemetry: TelemetryStore
    let onLoadModels: () -> Void
    let request: ModelPickerRequest
    var hint: String?

    init(
        c: Core,
        title: String,
        hint: String? = nil,
        model: Binding<String>,
        effort: Binding<String>,
        allowedHarnesses: Set<String>? = nil,
        fallbacks: Binding<[ModelFallback]?>? = nil,
        tier: ModelTier = .capable
    ) {
        self._settings = ObservedObject(wrappedValue: c.settings)
        self._telemetry = ObservedObject(wrappedValue: c.telemetry)
        self.onLoadModels = { c.refreshModelsOnAppear() }
        self.request = ModelPickerRequest(title: title, model: model, effort: effort, fallbacks: fallbacks,
                                          allowedHarnesses: allowedHarnesses, tier: tier)
        self.hint = hint
    }

    var body: some View {
        let _ = settings.look
        let chain = request.chain()
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .top, spacing: DS.Space.s16) {
                label.frame(minWidth: 160, maxWidth: .infinity, alignment: .leading)
                control(chain).frame(width: max(256, fontSize * 19))
            }
            VStack(alignment: .leading, spacing: DS.Space.s8) { label; control(chain) }
        }
        .padding(.horizontal, DS.Space.s16)
        .padding(.vertical, DS.Space.s12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .onAppear(perform: onLoadModels)
        .onChange(of: request.title) { old, _ in ModelPickerState.shared.close(old) }  // the row edits another prompt now
        .onChange(of: chain) { _, new in ModelPickerState.shared.follow(request.title, new) }
        .onDisappear { ModelPickerState.shared.close(request.title) }
    }

    private var label: some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) {
            Text(request.title).font(ds(DS.TypeRole.strong)).foregroundColor(fg)
            if let hint {
                Text(hint).font(ds(DS.TypeRole.caption)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func control(_ chain: ModelChain) -> some View {
        let used = chain.entries[0], name = cleanModelName(used.model)
        let effort = used.effort.isEmpty ? "" : effortName(used.effort)
        let shape = RoundedRectangle(cornerRadius: DS.Radius.sm)
        return VStack(alignment: .leading, spacing: DS.Space.s4) {
            Button { delegate.openModelPicker(request) } label: {
                HStack(spacing: DS.Space.s8) {
                    Image(ds: modelMaker(used.model).icon, size: iconSize(DS.TypeRole.body.size)).foregroundColor(fg).accessibilityHidden(true)
                    Text(name).font(ds(DS.TypeRole.body)).foregroundColor(fg).lineLimit(1).truncationMode(.middle)
                    Spacer(minLength: DS.Space.s4)
                    if !effort.isEmpty { Text(effort).font(ds(DS.TypeRole.body)).foregroundColor(dim).fixedSize() }
                    Image(ds: "chevron-right", size: iconSize(DS.TypeRole.caption.size)).foregroundColor(dim).accessibilityHidden(true)
                }
                .padding(.horizontal, DS.Space.s8)
                .frame(minHeight: DS.Layout.controlHeightMd)
                .contentShape(shape)
                .background(shape.fill(surface))
                .overlay(shape.strokeBorder(edge))
            }
            .buttonStyle(.plain)
            .background(UITestTag(id: "model:\(request.title)"))
            .help(used.model)
            .accessibilityLabel("\(request.title): \(name)\(effort.isEmpty ? "" : ", \(effort)")")
            .accessibilityHint("Opens the model picker")
            Text(caption(chain)).font(ds(DS.TypeRole.caption)).foregroundColor(dim)
                .fixedSize(horizontal: false, vertical: true).padding(.leading, DS.Space.s8)
        }
    }

    private func caption(_ chain: ModelChain) -> String {
        if request.fallbacks == nil { return "One model, no failovers" }
        guard let failovers = chain.failovers else { return "Automatic failovers" }
        return failovers.isEmpty ? "No failovers" : "Then " + failovers.map { f in
            cleanModelName(f.model) + (telemetry.modelDiscovery.lists(f.model, in: telemetry.availableModels) ? "" : " (not offered now)")
        }.joined(separator: ", ")
    }
}

/// Lays its children out left to right at their own size, wrapping to a new line when the next one doesn't fit
/// (the picker's route chips: each as wide as its label).
struct FlowRow: Layout {
    var spacing: CGFloat

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let rows = arrange(subviews, width: proposal.width ?? .infinity)
        return CGSize(width: rows.map(\.width).max() ?? 0, height: rows.last.map { $0.y + $0.height } ?? 0)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        for row in arrange(subviews, width: bounds.width) {
            for (i, x) in zip(row.items, row.xs) {
                subviews[i].place(at: CGPoint(x: bounds.minX + x, y: bounds.minY + row.y), proposal: .unspecified)
            }
        }
    }

    private func arrange(_ subviews: Subviews, width: CGFloat) -> [(items: [Int], xs: [CGFloat], y: CGFloat, width: CGFloat, height: CGFloat)] {
        var rows = [(items: [Int], xs: [CGFloat], y: CGFloat, width: CGFloat, height: CGFloat)]()
        var cur = (items: [Int](), xs: [CGFloat](), y: CGFloat(0), width: CGFloat(0), height: CGFloat(0))
        for (i, view) in subviews.enumerated() {
            let size = view.sizeThatFits(.unspecified)
            let x = cur.items.isEmpty ? 0 : cur.width + spacing
            if !cur.items.isEmpty && x + size.width > width {
                rows.append(cur)
                cur = ([], [], cur.y + cur.height + spacing, 0, 0)
                cur.items = [i]; cur.xs = [0]; cur.width = size.width; cur.height = size.height
            } else {
                cur.items.append(i); cur.xs.append(x); cur.width = x + size.width; cur.height = max(cur.height, size.height)
            }
        }
        if !cur.items.isEmpty { rows.append(cur) }
        return rows
    }
}
