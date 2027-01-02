import AppKit
import SwiftUI

// MARK: - Shared Helpers for Inline Visuals (#1308)

private func copyToPasteboard(_ text: String) {
    NSPasteboard.general.clearContents()
    NSPasteboard.general.setString(text, forType: .string)
}

private func toneIconName(_ tone: String) -> String? {
    switch tone {
    case "needs": return "needs"
    case "bad": return "crashed"
    case "now": return "working"
    case "ok": return "done"
    default: return nil
    }
}

private final class VisualHoverState: ObservableObject {
    @Published var hovering = false
}

private struct VisualHoverChrome<Content: View>: View {
    let active: Bool
    let pressed: Bool
    let radius: CGFloat
    let restFill: Color?
    let hoverFill: Color
    let activeFill: Color
    let border: Color?
    @StateObject private var hoverState = VisualHoverState()
    let content: Content

    var body: some View {
        let fill: Color? = (pressed || active) ? activeFill : (hoverState.hovering ? hoverFill : restFill)
        content
            .background {
                if let fill { RoundedRectangle(cornerRadius: radius).fill(fill) }
            }
            .overlay {
                if let border { RoundedRectangle(cornerRadius: radius).strokeBorder(border, lineWidth: 1) }
            }
            .contentShape(Rectangle())
            .onHover { hoverState.hovering = $0 }
    }
}

private struct VisualHoverButtonStyle: ButtonStyle {
    let active: Bool
    let radius: CGFloat
    let restFill: Color?
    let hoverFill: Color
    let activeFill: Color
    let border: Color?

    func makeBody(configuration: Configuration) -> some View {
        VisualHoverChrome(
            active: active,
            pressed: configuration.isPressed,
            radius: radius,
            restFill: restFill,
            hoverFill: hoverFill,
            activeFill: activeFill,
            border: border,
            content: configuration.label
        )
    }
}

private extension Looked {
    var visualSurface: Color { mono ? card : Color(DS.Palette.bgSurface, dark: lk.dark) }
    var visualWell: Color { mono ? page : Color(DS.Palette.bgSunken, dark: lk.dark) }
    var visualSelected: Color { mono ? line.opacity(0.35) : Color(DS.Palette.elementActive, dark: lk.dark) }
    var visualHover: Color { mono ? line.opacity(0.2) : Color(DS.Palette.elementHover, dark: lk.dark) }
    var visualRadius: CGFloat { mono ? 0 : DS.Radius.md }

    func toneColor(_ tone: String) -> Color {
        switch tone {
        case "needs": return needsInk
        case "bad": return crashedInk
        case "now": return working
        case "ok": return done
        default: return dim
        }
    }

    func seriesColor(_ colorName: String?, index: Int) -> Color {
        switch colorName {
        case "red": return crashed
        case "amber": return needs
        case "blue": return state(DS.Palette.statusWorkingSolid)
        case "green", "gray": return dim
        default:
            // Matches stage.html (§10.10 / §10.18): accent, then neutral/accent steps — never status colours as decoration.
            switch index % 5 {
            case 0: return accent
            case 1: return mono ? dim : Color(DS.Palette.borderHover, dark: lk.dark)
            case 2: return dim
            case 3: return mono ? faint : Color(DS.Palette.accentRing, dark: lk.dark)
            default: return faint
            }
        }
    }

    func visualCard<Content: View>(@ViewBuilder _ content: () -> Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: visualRadius)
        return VStack(alignment: .leading, spacing: 0) { content() }
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(shape.fill(visualSurface))
            .overlay {
                if mono { Rectangle().stroke(line, style: StrokeStyle(lineWidth: 1, dash: [4, 3])) }
                else { shape.strokeBorder(line, lineWidth: 1) }
            }
            .clipShape(shape)
    }

    func visualIconButton(_ icon: String, help: String, label: String, active: Bool = false, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(ds: icon, size: iconSize(DS.TypeRole.caption.size))
                .foregroundColor(active ? accent : dim)
                .frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm)
        }
        .buttonStyle(VisualHoverButtonStyle(
            active: active,
            radius: mono ? 0 : DS.Radius.xs,
            restFill: nil,
            hoverFill: visualHover,
            activeFill: visualSelected,
            border: nil
        ))
        .help(help)
        .accessibilityLabel(label)
    }

    func visualPillButton(_ title: String, active: Bool = false, icon: String? = nil, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: DS.Space.s4) {
                if let icon { Image(ds: icon, size: iconSize(DS.TypeRole.caption.size)) }
                Text(title)
                    .font(ui(DS.TypeRole.labelSm))
                    .lineLimit(1)
            }
            .fixedSize(horizontal: true, vertical: false)
            .foregroundColor(active ? fg : dim)
            .padding(.horizontal, DS.Space.s8)
            .frame(height: DS.Layout.controlHeightSm)
        }
        .buttonStyle(VisualHoverButtonStyle(
            active: active,
            radius: mono ? 0 : DS.Radius.xs,
            restFill: card,
            hoverFill: visualHover,
            activeFill: visualSelected,
            border: active ? edge : line
        ))
    }

    @ViewBuilder
    func visualHeader(
        _ meta: ReplyVisualMeta,
        fallbackTitle: String? = nil,
        @ViewBuilder trailing: () -> some View
    ) -> some View {
        visualHeader(meta, fallbackTitle: fallbackTitle, hasActions: false, trailing: trailing) { EmptyView() }
    }

    @ViewBuilder
    func visualHeader(
        _ meta: ReplyVisualMeta,
        fallbackTitle: String? = nil,
        hasActions: Bool = true,
        @ViewBuilder trailing: () -> some View,
        @ViewBuilder actions: () -> some View
    ) -> some View {
        let title = (meta.title?.isEmpty == false ? meta.title : fallbackTitle)
        let sourceHost = [meta.source, meta.host].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
        let observed = meta.formattedObservedAt()
        let showPartial = meta.partial || (meta.partialNote?.isEmpty == false)
        VStack(alignment: .leading, spacing: DS.Space.s4) {
            HStack(alignment: .top, spacing: DS.Space.s8) {
                VStack(alignment: .leading, spacing: DS.Space.s2) {
                    if let sub = meta.subtitle, !sub.isEmpty {
                        Text(sub).font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                    }
                    if let title, !title.isEmpty {
                        Text(title)
                            .font(ui(DS.TypeRole.strong))
                            .foregroundColor(fg)
                            .lineLimit(2)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .layoutPriority(1)
                Spacer(minLength: DS.Space.s4)
                HStack(spacing: DS.Space.s4) { trailing() }
                    .fixedSize(horizontal: true, vertical: false)
            }
            if showPartial {
                HStack(alignment: .firstTextBaseline, spacing: DS.Space.s2) {
                    Image(ds: "info", size: iconSize(DS.TypeRole.caption.size))
                    Text(meta.partialNote ?? "Partial data")
                        .font(ui(DS.TypeRole.caption))
                        .fixedSize(horizontal: false, vertical: true)
                }
                .foregroundColor(needsInk)
                .padding(.horizontal, DS.Space.s4)
                .padding(.vertical, DS.Space.s2)
                .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(state(DS.Palette.statusNeedsBg)))
            }
            if !sourceHost.isEmpty || observed != nil {
                if let observed, !sourceHost.isEmpty, sourceHost.count <= 32 {
                    Text("\(sourceHost) · \(observed)")
                        .font(ui(DS.TypeRole.caption).monospacedDigit())
                        .foregroundColor(dim)
                        .fixedSize(horizontal: false, vertical: true)
                } else {
                    if !sourceHost.isEmpty {
                        Text(sourceHost)
                            .font(ui(DS.TypeRole.caption))
                            .foregroundColor(dim)
                            .lineLimit(2)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    if let observed {
                        Text(observed)
                            .font(ui(DS.TypeRole.caption).monospacedDigit())
                            .foregroundColor(dim)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            if hasActions {
                HStack(spacing: DS.Space.s4) { actions() }
            }
        }
        .padding(.horizontal, DS.Space.s12)
        .padding(.vertical, DS.Space.s8)
        .background(card.opacity(mono ? 0.5 : 0.45))
    }
}

// MARK: - Ordered Reply Blocks View (Zero WebViews per message)

struct ReplyBlocksView: View, Looked {
    let blocks: [ReplyBlock]
    let c: Core
    let host: String?
    let observedAt: Date?
    let failed: Bool
    var streaming: Bool = false
    var messageId: String = ""
    var copiedProseID: String? = nil

    var prose: Font { chatFace(size: DS.TypeRole.bodyCopy.size) }
    var leading: CGFloat { DS.TypeRole.bodyCopy.line - DS.TypeRole.bodyCopy.size - 3 }

    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            ForEach(Array(blocks.enumerated()), id: \.element.id) { idx, block in
                let isLast = idx == blocks.count - 1
                let srcId = messageId.isEmpty ? block.id : "\(messageId)-\(block.id)"
                switch block {
                case .prose(_, let text):
                    if streaming && isLast {
                        let cur = Text(mono ? " █" : " ▍").foregroundColor(mono ? fg : link)
                        Text("\(Text(mdStreaming(text)))\(cur)")
                            .font(prose).lineSpacing(leading).textSelection(.enabled)
                            .foregroundColor(failed ? crashedInk : fg)
                    } else {
                        InlineProseBlockView(text: text, c: c, host: host, observedAt: observedAt, failed: failed, sourceId: srcId, copiedProseID: copiedProseID)
                    }
                case .code(_, let code):
                    InlineCodeBlockView(block: code, parentBlock: block, c: c)
                case .table(_, let table):
                    InlineTableView(block: table, parentBlock: block, c: c, fallbackHost: host, sourceId: srcId)
                case .chart(_, let chart):
                    InlineChartView(block: chart, parentBlock: block, c: c, fallbackHost: host, sourceId: srcId)
                case .timeline(_, let timeline):
                    InlineTimelineView(block: timeline, parentBlock: block, c: c, fallbackHost: host, sourceId: srcId)
                case .card(_, let card):
                    InlineCardView(block: card, parentBlock: block, c: c, fallbackHost: host, sourceId: srcId)
                case .fallback(_, let fb):
                    InlineFallbackView(block: fb, parentBlock: block, c: c)
                case .streamingPlaceholder(_, let label):
                    HStack(spacing: DS.Space.s8) {
                        Image(ds: "working", size: iconSize(DS.TypeRole.caption.size)).foregroundColor(working).modifier(Spin(active: true))
                        Text(label).font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                    }
                    .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: visualRadius).fill(card))
                    .overlay(RoundedRectangle(cornerRadius: visualRadius).strokeBorder(line, lineWidth: 1))
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

// MARK: - Inline Prose Block (Selectable text + reachable excerpt & copy actions)

struct InlineProseBlockView: View, Looked {
    let text: String
    let c: Core
    let host: String?
    let observedAt: Date?
    let failed: Bool
    let sourceId: String
    var copiedProseID: String? = nil

    var prose: Font { chatFace(size: DS.TypeRole.bodyCopy.size) }
    var leading: CGFloat { DS.TypeRole.bodyCopy.line - DS.TypeRole.bodyCopy.size - 3 }

    private static func normalizedPlainText(_ raw: String) -> String {
        let blockPlain = MDText.parseBlocks(raw)
            .map { String(md($0.text).characters) }
            .joined(separator: " ")
        return blockPlain.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }

    /// True when `needle` is contained in `fullText` (raw, whitespace-normalized, or MDText-rendered plain text).
    static func textContains(_ needle: String, in fullText: String) -> Bool {
        let trimmed = needle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return false }
        if fullText.contains(trimmed) { return true }
        let normNeedle = trimmed.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        guard !normNeedle.isEmpty else { return false }
        let normFull = fullText.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        if normFull.contains(normNeedle) { return true }
        return normalizedPlainText(fullText).contains(normNeedle)
    }

    /// Returns the trimmed selected text when non-empty and contained in `fullText` (raw, whitespace-normalized,
    /// or markdown-rendered plain text); otherwise falls back to `fullText`.
    static func resolveExcerptText(fullText: String, selected: String?) -> String {
        guard let raw = selected else { return fullText }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return fullText }
        return textContains(trimmed, in: fullText) ? trimmed : fullText
    }

    /// True when a text element's full container text matches `fullText` or one of its rendered `MDText` blocks
    /// (prevents a short selection like "Done." in reply A from hijacking a longer reply B that merely contains it).
    static func containerMatches(_ container: String, in fullText: String) -> Bool {
        let normContainer = container.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        guard !normContainer.isEmpty else { return false }
        let normFull = fullText.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        if normContainer == normFull || normContainer == normalizedPlainText(fullText) { return true }
        for b in MDText.parseBlocks(fullText) {
            let normRaw = b.text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
            let normPlain = String(md(b.text).characters).split(whereSeparator: \.isWhitespace).joined(separator: " ")
            if normContainer == normRaw || normContainer == normPlain { return true }
            for line in b.text.split(separator: "\n") {
                let rawL = line.split(whereSeparator: \.isWhitespace).joined(separator: " ")
                let plainL = String(md(String(line)).characters).split(whereSeparator: \.isWhitespace).joined(separator: " ")
                if normContainer == rawL || normContainer == plainL { return true }
            }
        }
        return false
    }

    /// Reads selected text only from a non-editable text element whose full container text belongs to `fullText`,
    /// so selections in the composer, table filter, or a different reply never hijack this block's excerpt or copy.
    @MainActor
    static func currentSelectedText(in window: NSWindow? = NSApp.keyWindow, matching fullText: String) -> String? {
        guard let responder = window?.firstResponder else { return nil }
        if let tv = responder as? NSTextView {
            guard !tv.isEditable else { return nil }  // never steal selections from the composer or inline filter fields
            let s = tv.string as NSString
            guard containerMatches(tv.string, in: fullText) else { return nil }
            let parts = tv.selectedRanges.compactMap { v -> String? in
                let r = v.rangeValue
                guard r.length > 0, r.location != NSNotFound, NSMaxRange(r) <= s.length else { return nil }
                return s.substring(with: r)
            }
            let joined = parts.joined(separator: "\n")
            return joined.isEmpty ? nil : joined
        }
        var queue: [AnyObject] = [responder]
        var head = 0
        var seen = Set<ObjectIdentifier>()
        let maxNodes = 512
        while head < queue.count && seen.count < maxNodes {
            let obj = queue[head]
            head += 1
            guard seen.insert(ObjectIdentifier(obj)).inserted else { continue }
            if let tv = obj as? NSTextView, tv.isEditable { continue }
            if obj is NSTextField { continue }
            if let sel = obj.accessibilitySelectedText?(), !sel.isEmpty {
                let container: String? = {
                    if let tv = obj as? NSTextView { return tv.string }
                    if let p = obj as? NSAccessibilityProtocol { return p.accessibilityValue() as? String }
                    return nil
                }()
                if let container, !container.isEmpty, containerMatches(container, in: fullText) {
                    return sel
                }
            }
            if let kids = obj.accessibilityChildren?() as? [AnyObject] {
                queue.append(contentsOf: kids)
            }
            if let v = obj as? NSView {
                queue.append(contentsOf: v.subviews)
            }
        }
        return nil
    }

    private func chosenExcerpt() -> String {
        Self.resolveExcerptText(fullText: text, selected: Self.currentSelectedText(matching: text))
    }

    @ViewBuilder
    private var askExcerptButton: some View {
        Button {
            let chosen = chosenExcerpt()
            c.attachVisualContext(VisualContext.forExcerpt(chosen, host: host, observedAt: observedAt, sourceId: sourceId))
        } label: {
            Text("Ask about this excerpt")
                .font(ui(DS.TypeRole.labelSm))
                .lineLimit(1)
                .fixedSize(horizontal: true, vertical: false)
                .foregroundColor(dim)
                .padding(.horizontal, DS.Space.s8)
                .frame(height: DS.Layout.controlHeightSm)
        }
        .buttonStyle(VisualHoverButtonStyle(
            active: false,
            radius: mono ? 0 : DS.Radius.sm,
            restFill: nil,
            hoverFill: visualHover,
            activeFill: visualSelected,
            border: nil
        ))
        .background { if uitest { UITestTag(id: "prose-ask-excerpt") } }
        .accessibilityLabel("Ask about this excerpt")
    }

    @ViewBuilder
    private var copyExcerptButton: some View {
        let isCopied = copiedProseID == sourceId
        Button {
            copyToPasteboard(chosenExcerpt())
            c.copiedProseGen &+= 1
            let gen = c.copiedProseGen
            let sid = sourceId
            c.copiedProseID = sid
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
                if c.copiedProseGen == gen && c.copiedProseID == sid { c.copiedProseID = nil }
            }
        } label: {
            Text(isCopied ? "Copied" : "Copy text")
                .font(ui(DS.TypeRole.labelSm))
                .lineLimit(1)
                .fixedSize(horizontal: true, vertical: false)
                .foregroundColor(isCopied ? fg : dim)
                .padding(.horizontal, DS.Space.s8)
                .frame(height: DS.Layout.controlHeightSm)
        }
        .buttonStyle(VisualHoverButtonStyle(
            active: isCopied,
            radius: mono ? 0 : DS.Radius.sm,
            restFill: nil,
            hoverFill: visualHover,
            activeFill: visualSelected,
            border: nil
        ))
        .background { if uitest { UITestTag(id: "prose-copy-text") } }
        .accessibilityLabel(isCopied ? "Copied text" : "Copy text")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            MDText(text: text)
                .font(prose).lineSpacing(leading).textSelection(.enabled)
                .foregroundColor(failed ? crashedInk : fg)
            FlowRowLayout(hSpacing: DS.Space.s4, vSpacing: DS.Space.s2) {
                askExcerptButton
                copyExcerptButton
            }
        }
    }
}

/// Eager single-pass wrapping row for compact action strips (avoids ViewThatFits double-instantiation).
private struct FlowRowLayout: Layout {
    let hSpacing: CGFloat
    let vSpacing: CGFloat

    private func computeRows(maxWidth: CGFloat, subviews: Subviews) -> (width: CGFloat, height: CGFloat, positions: [CGPoint]) {
        let limit = (maxWidth.isFinite && maxWidth > 0) ? maxWidth : .infinity
        var x: CGFloat = 0, y: CGFloat = 0, rowH: CGFloat = 0, usedW: CGFloat = 0
        var positions: [CGPoint] = []
        positions.reserveCapacity(subviews.count)
        for sub in subviews {
            let sz = sub.sizeThatFits(.unspecified)
            if x > 0 && x + sz.width > limit {
                x = 0
                y += rowH + vSpacing
                rowH = 0
            }
            positions.append(CGPoint(x: x, y: y))
            x += sz.width + hSpacing
            usedW = max(usedW, x - hSpacing)
            rowH = max(rowH, sz.height)
        }
        return (min(usedW, limit), y + rowH, positions)
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        guard !subviews.isEmpty else { return .zero }
        let r = computeRows(maxWidth: proposal.width ?? .infinity, subviews: subviews)
        return CGSize(width: r.width, height: r.height)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        guard !subviews.isEmpty else { return }
        let r = computeRows(maxWidth: bounds.width, subviews: subviews)
        for (sub, pt) in zip(subviews, r.positions) {
            sub.place(at: CGPoint(x: bounds.minX + pt.x, y: bounds.minY + pt.y), anchor: .topLeading, proposal: .unspecified)
        }
    }
}

// MARK: - Inline Fenced Code Block

final class InlineCodeUI: ObservableObject {
    @Published var wrapped = false
    @Published var copied = false
}

struct InlineCodeBlockView: View, Looked {
    let block: CodeBlock
    let parentBlock: ReplyBlock
    let c: Core
    @StateObject private var uiState = InlineCodeUI()

    var body: some View {
        visualCard {
            HStack(spacing: DS.Space.s8) {
                Image(ds: "file-text", size: iconSize(DS.TypeRole.caption.size)).foregroundColor(dim)
                Text(block.language.isEmpty ? "Code" : block.language)
                    .font(ui(DS.TypeRole.labelSm)).foregroundColor(dim)
                Spacer(minLength: DS.Space.s4)
                visualPillButton(uiState.wrapped ? "Wrapped" : "Wrap", active: uiState.wrapped) {
                    uiState.wrapped.toggle()
                }
                .accessibilityLabel(uiState.wrapped ? "Disable line wrapping" : "Wrap long lines")
                visualIconButton(uiState.copied ? "check" : "copy", help: uiState.copied ? "Copied" : "Copy code", label: uiState.copied ? "Copied code" : "Copy code") {
                    copyToPasteboard(block.code)
                    uiState.copied = true
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { uiState.copied = false }
                }
                visualIconButton("expand", help: "Expand in Canvas", label: "Expand code in Canvas") {
                    c.canvas.inspect(parentBlock, popout: false)
                }
            }
            .padding(.horizontal, DS.Space.s12)
            .padding(.vertical, DS.Space.s4)
            .background(card.opacity(mono ? 0.5 : 0.45))

            Rectangle().fill(line).frame(height: 1)

            let needsHScroll = !uiState.wrapped && block.code.split(separator: "\n", omittingEmptySubsequences: false).contains { $0.count > 24 }
            Group {
                if !needsHScroll {
                    Text(block.code)
                        .font(ds(DS.TypeRole.code, mono: true))
                        .foregroundColor(fg)
                        .fixedSize(horizontal: false, vertical: true)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(DS.Space.s12)
                        .textSelection(.enabled)
                } else {
                    ScrollView(.horizontal, showsIndicators: true) {
                        Text(block.code)
                            .font(ds(DS.TypeRole.code, mono: true))
                            .foregroundColor(fg)
                            .fixedSize(horizontal: true, vertical: true)
                            .padding(DS.Space.s12)
                            .textSelection(.enabled)
                    }
                }
            }
            .background(visualWell)
        }
    }
}

// MARK: - Inline Interactive Table

final class InlineTableUI: ObservableObject {
    let focusId = UUID().uuidString
    @Published var filter: TableFilter = .all
    @Published var search = ""
    @Published var sortColumn: Int? = nil
    @Published var ascending = true
    @Published var selectedRow: Int? = nil
    @Published var copiedKind: String? = nil
}

private struct InlineTableFilterField: View, Looked {
    @Binding var search: String
    let focusKey: String
    let c: Core
    @FocusState private var filterFocused: Bool

    var body: some View {
        HStack(spacing: DS.Space.s4) {
            Image(ds: "search", size: iconSize(DS.TypeRole.caption.size)).foregroundColor(dim)
            TextField("Filter rows…", text: $search)
                .textFieldStyle(.plain)
                .font(ui(DS.TypeRole.caption))
                .foregroundColor(fg)
                .focused($filterFocused)
                .accessibilityIdentifier("inline-table-filter")
                .onChange(of: filterFocused) { _, focused in
                    if focused {
                        c.focusedInlineInputs.insert(focusKey)
                    } else {
                        c.focusedInlineInputs.remove(focusKey)
                    }
                }
                .onDisappear {
                    c.focusedInlineInputs.remove(focusKey)
                }
            if !search.isEmpty {
                Button { search = "" } label: {
                    Image(ds: "close", size: iconSize(9)).foregroundColor(dim)
                }.buttonStyle(.plain).accessibilityLabel("Clear table filter")
            }
        }
        .padding(.horizontal, DS.Space.s8)
        .frame(height: DS.Layout.controlHeightSm)
        .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(visualWell))
        .overlay(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).strokeBorder(line, lineWidth: 1))
    }
}

struct InlineTableView: View, Looked {
    let block: TableBlock
    let parentBlock: ReplyBlock
    let c: Core
    let fallbackHost: String?
    var sourceId: String = ""
    @StateObject private var uiState = InlineTableUI()

    private var filterFocusKey: String { "table-\(uiState.focusId)" }

    private var visibleRows: [Int] {
        block.visibleRowIndices(filter: uiState.filter, search: uiState.search, sortColumn: uiState.sortColumn, ascending: uiState.ascending)
    }

    private func sharedColumnWidths(for rowIndices: [Int]) -> [CGFloat] {
        let colCount = max(block.columns.count, block.rows.map(\.count).max() ?? 0)
        let scale = max(0.85, fontSize / 13.0)
        return (0..<colCount).map { colIdx in
            let headLen = colIdx < block.columns.count ? unmark(block.columns[colIdx]).count : 0
            var maxLen = headLen + 3
            for rIdx in rowIndices where rIdx < block.rows.count {
                if colIdx < block.rows[rIdx].count {
                    maxLen = max(maxLen, unmark(block.rows[rIdx][colIdx]).count)
                }
            }
            let minW: CGFloat = (colIdx == 0 ? 112 : 76) * scale
            let maxW: CGFloat = (colIdx == 0 ? 220 : 180) * scale
            return min(maxW, max(minW, CGFloat(maxLen) * 7.2 * scale + 20))
        }
    }

    var body: some View {
        let rows = visibleRows
        return visualCard {
            visualHeader(block.meta, fallbackTitle: block.meta.title == nil ? "\(block.rows.count) rows" : nil) {
                visualIconButton("expand", help: "Expand in Canvas", label: "Expand table in Canvas") {
                    c.canvas.inspect(parentBlock, popout: false)
                }
                visualIconButton("window", help: "Pop out into floating window", label: "Pop out table") {
                    c.canvas.inspect(parentBlock, popout: true)
                }
            } actions: {
                visualPillButton(uiState.copiedKind == "md" ? "Copied MD" : "MD", active: uiState.copiedKind == "md") {
                    copyExport("md", block.markdownExport(rowIndices: rows))
                }
                .help("Copy visible rows as Markdown")
                .accessibilityLabel("Copy visible rows as Markdown")
                visualPillButton(uiState.copiedKind == "csv" ? "Copied CSV" : "CSV", active: uiState.copiedKind == "csv") {
                    copyExport("csv", block.csvExport(rowIndices: rows))
                }
                .help("Copy visible rows as CSV")
                .accessibilityLabel("Copy visible rows as CSV")
            }

            if block.supportsNeedsFilter || block.rows.count > 5 {
                Rectangle().fill(line).frame(height: 1)
                HStack(spacing: DS.Space.s8) {
                    if block.supportsNeedsFilter {
                        ForEach(TableFilter.allCases, id: \.self) { f in
                            visualPillButton(f.label, active: uiState.filter == f) {
                                uiState.filter = f
                            }
                            .accessibilityLabel("Filter table: \(f.label)")
                        }
                    }
                    if block.rows.count > 5 {
                        InlineTableFilterField(search: $uiState.search, focusKey: filterFocusKey, c: c)
                    }
                    Spacer(minLength: 0)
                    if rows.count != block.rows.count {
                        Text("\(rows.count) of \(block.rows.count)").font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim)
                    }
                }
                .padding(.horizontal, DS.Space.s12)
                .padding(.vertical, DS.Space.s4)
            }

            Rectangle().fill(line).frame(height: 1)

            let colWidths = sharedColumnWidths(for: rows)
            let totalColW = colWidths.reduce(0, +) + CGFloat(max(0, colWidths.count - 1)) * DS.Space.s8 + DS.Space.s24
            let tableGrid = VStack(alignment: .leading, spacing: 0) {
                // Header row
                HStack(spacing: DS.Space.s8) {
                    ForEach(Array(block.columns.enumerated()), id: \.offset) { colIdx, col in
                        let isSorted = uiState.sortColumn == colIdx
                        let w = colIdx < colWidths.count ? colWidths[colIdx] : columnMinWidth(colIdx)
                        Button { toggleSort(colIdx) } label: {
                            HStack(spacing: DS.Space.s4) {
                                Text(unmark(col)).font(ui(DS.TypeRole.labelSm)).foregroundColor(isSorted ? fg : dim).lineLimit(1)
                                Image(ds: isSorted ? (uiState.ascending ? "chevron-up" : "chevron-down") : "chevron-up-down", size: iconSize(9))
                                    .foregroundColor(isSorted ? accent : faint)
                            }
                            .frame(width: w, alignment: .leading)
                            .frame(minHeight: DS.Layout.hitTargetMin)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel("Sort by \(unmark(col))")
                    }
                }
                .padding(.horizontal, DS.Space.s12)
                .background(card.opacity(0.3))

                if rows.isEmpty {
                    Text("No rows match the current filter.")
                        .font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                        .padding(DS.Space.s12)
                } else {
                    ForEach(rows, id: \.self) { rowIdx in
                        tableRow(rowIdx, colWidths: colWidths)
                    }
                }
            }
            if totalColW <= 260 {
                tableGrid.frame(maxWidth: .infinity, alignment: .leading)
            } else {
                ScrollView(.horizontal, showsIndicators: true) {
                    tableGrid.frame(minWidth: 260, alignment: .leading)
                }
            }

            if let sel = uiState.selectedRow, block.rows.indices.contains(sel) {
                Rectangle().fill(line).frame(height: 1)
                rowInspector(sel)
            }

            if let note = block.meta.note, !note.isEmpty {
                Rectangle().fill(line).frame(height: 1)
                Text(note).font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                    .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
            }
        }
    }

    private func columnMinWidth(_ idx: Int) -> CGFloat {
        idx == 0 ? 112 : 76
    }

    private func toggleSort(_ col: Int) {
        if uiState.sortColumn == col {
            uiState.ascending.toggle()
        } else {
            uiState.sortColumn = col
            uiState.ascending = true
        }
    }

    private func copyExport(_ kind: String, _ text: String) {
        copyToPasteboard(text)
        uiState.copiedKind = kind
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
            if uiState.copiedKind == kind { uiState.copiedKind = nil }
        }
    }

    private func tableRow(_ rowIdx: Int, colWidths: [CGFloat]) -> some View {
        let cells = block.rows[rowIdx]
        let tone = block.tone(at: rowIdx)
        let selected = uiState.selectedRow == rowIdx
        return VStack(spacing: 0) {
            Rectangle().fill(line).frame(height: 1)
            Button {
                uiState.selectedRow = selected ? nil : rowIdx
            } label: {
                HStack(alignment: .top, spacing: DS.Space.s8) {
                    ForEach(0..<max(block.columns.count, cells.count), id: \.self) { colIdx in
                        let val = colIdx < cells.count ? cells[colIdx] : ""
                        let w = colIdx < colWidths.count ? colWidths[colIdx] : columnMinWidth(colIdx)
                        HStack(spacing: DS.Space.s4) {
                            if colIdx == 0, let icon = toneIconName(tone) {
                                Image(ds: icon, size: iconSize(DS.TypeRole.caption.size))
                                    .foregroundColor(toneColor(tone))
                            }
                            Text(md(val))
                                .font(ui(colIdx == 0 ? DS.TypeRole.strong : DS.TypeRole.body).monospacedDigit())
                                .foregroundColor(colIdx == 0 ? fg : sub)
                                .lineLimit(2)
                        }
                        .frame(width: w, alignment: .leading)
                        .help(unmark(val))
                    }
                }
                .padding(.horizontal, DS.Space.s12)
                .padding(.vertical, DS.Space.s8)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(selected ? visualSelected : .clear)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(cells.map(unmark).joined(separator: ", "))
            .accessibilityAddTraits(selected ? [.isSelected] : [])
        }
    }

    private func rowInspector(_ rowIdx: Int) -> some View {
        let detail = block.detail(at: rowIdx)
        let ws = block.workspace(at: rowIdx)
        let rowHost = block.host(at: rowIdx, fallback: fallbackHost)
        let liveMatch: [String: Any]? = ws.flatMap { name in
            let matches = c.pucks.filter { p in
                guard let n = p["name"] as? String else { return false }
                let short = String(n.split(separator: "/").last ?? Substring(n))
                guard n == name || short == name else { return false }
                if let rowHost, !rowHost.isEmpty { return puckMatchesHost(p, pingHost: rowHost) }
                return true
            }
            if let rowHost, !rowHost.isEmpty { return matches.first }
            return matches.count == 1 ? matches.first : nil  // avoid opening an ambiguous workspace across hosts
        }
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                if let ws {
                    Text(ws).font(ui(DS.TypeRole.strong)).foregroundColor(fg)
                }
                if let rowHost, !rowHost.isEmpty {
                    Text(rowHost).font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                        .padding(.horizontal, DS.Space.s4).padding(.vertical, DS.Space.s2)
                        .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(card))
                }
                Spacer(minLength: 0)
                if let liveName = liveMatch?["name"] as? String {
                    visualPillButton("Open workspace", icon: "external") {
                        c.stageAct(.open, liveName, host: rowHost)
                    }
                }
                if let ctx = block.followUpContext(rowIndex: rowIdx, fallbackHost: fallbackHost, sourceId: sourceId) {
                    visualPillButton("Ask about this", icon: "chat") {
                        c.attachVisualContext(ctx)
                    }
                    .help("Attach this row to your next message without sending")
                }
            }
            if !detail.isEmpty {
                Text(unmark(detail)).font(ui(DS.TypeRole.bodyCopy)).foregroundColor(sub)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
            let cellPairs = block.inspectorPairs(at: rowIdx, fallbackHost: fallbackHost)
            if !cellPairs.isEmpty {
                VStack(alignment: .leading, spacing: DS.Space.s2) {
                    ForEach(Array(cellPairs.enumerated()), id: \.offset) { _, pair in
                        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s4) {
                            Text("\(pair.0):").font(ui(DS.TypeRole.labelSm)).foregroundColor(dim)
                            Text(pair.1).font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(sub)
                                .fixedSize(horizontal: false, vertical: true)
                                .textSelection(.enabled)
                        }
                    }
                }
            }
        }
        .padding(DS.Space.s12)
        .background(visualWell)
    }
}

// MARK: - Inline Interactive Chart (Bar / Line / Pie + Chart ↔ Table switch)

final class InlineChartUI: ObservableObject {
    @Published var asTable = false
    @Published var selectedIndex: Int? = nil
    @Published var copiedKind: String? = nil
}

struct InlineChartView: View, Looked {
    let block: ChartBlock
    let parentBlock: ReplyBlock
    let c: Core
    let fallbackHost: String?
    var sourceId: String = ""
    @StateObject private var uiState = InlineChartUI()

    var body: some View {
        let stats = block.stats()
        return visualCard {
            visualHeader(block.meta, fallbackTitle: "Chart") {
                visualIconButton("expand", help: "Expand in Canvas", label: "Expand chart in Canvas") {
                    c.canvas.inspect(parentBlock, popout: false)
                }
                visualIconButton("window", help: "Pop out into floating window", label: "Pop out chart") {
                    c.canvas.inspect(parentBlock, popout: true)
                }
            } actions: {
                visualPillButton(uiState.asTable ? "Chart" : "Table", active: uiState.asTable, icon: "grid") {
                    uiState.asTable.toggle()
                }
                .help("Switch between chart and table while keeping selection")
                .accessibilityLabel(uiState.asTable ? "Show as chart" : "Show as table")
                visualPillButton(uiState.copiedKind == "md" ? "Copied MD" : "MD", active: uiState.copiedKind == "md") {
                    copyExport("md", block.markdownExport())
                }
                .help("Copy chart data as Markdown")
                .accessibilityLabel("Copy chart data as Markdown")
                visualPillButton(uiState.copiedKind == "csv" ? "Copied CSV" : "CSV", active: uiState.copiedKind == "csv") {
                    copyExport("csv", block.csvExport())
                }
                .help("Copy chart data as CSV")
                .accessibilityLabel("Copy chart data as CSV")
            }

            Rectangle().fill(line).frame(height: 1)

            if uiState.asTable {
                chartTableView
            } else if block.kind == "line" {
                lineChartBody
            } else if block.kind == "pie" {
                pieChartBody
            } else {
                barChartBody(stats: stats)
            }

            if let sel = uiState.selectedIndex, block.labels.indices.contains(sel) {
                Rectangle().fill(line).frame(height: 1)
                pointInspector(sel)
            }

            Rectangle().fill(line).frame(height: 1)
            Text(block.footerText())
                .font(ui(DS.TypeRole.caption).monospacedDigit())
                .foregroundColor(dim)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.horizontal, DS.Space.s12)
                .padding(.vertical, DS.Space.s8)
                .textSelection(.enabled)
        }
    }

    private func copyExport(_ kind: String, _ text: String) {
        copyToPasteboard(text)
        uiState.copiedKind = kind
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
            if uiState.copiedKind == kind { uiState.copiedKind = nil }
        }
    }

    @ViewBuilder
    private var seriesLegend: some View {
        if block.series.count > 1 {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: DS.Space.s12) {
                    ForEach(Array(block.series.enumerated()), id: \.offset) { si, s in
                        HStack(spacing: DS.Space.s4) {
                            RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs)
                                .fill(seriesColor(s.color, index: si))
                                .frame(width: DS.Space.s8, height: DS.Space.s8)
                            Text(s.name.isEmpty ? "Series \(si + 1)" : s.name)
                                .font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                        }
                    }
                }
            }
        }
    }

    private func barChartBody(stats: ChartStats) -> some View {
        let layout = block.barLayout()
        let multi = layout.multi
        let isStacked = layout.isStacked
        let maxAbs = layout.maxAbs
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            seriesLegend
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                ForEach(Array(block.labels.enumerated()), id: \.offset) { idx, lbl in
                    let selected = uiState.selectedIndex == idx
                    let rowSummary = block.barRowSummary(at: idx, layout: layout)
                    Button {
                        uiState.selectedIndex = selected ? nil : idx
                    } label: {
                        if !multi {
                            let primaryVal = rowSummary.values.first ?? nil
                            let isPeak = stats.peakIndex == idx && primaryVal != nil
                            HStack(spacing: DS.Space.s8) {
                                Text(lbl)
                                    .font(ui(DS.TypeRole.body))
                                    .foregroundColor(selected ? fg : sub)
                                    .frame(width: 96, alignment: .leading)
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                                GeometryReader { geo in
                                    if let v = primaryVal {
                                        let frac = CGFloat(min(1, abs(v) / maxAbs))
                                        ZStack(alignment: .leading) {
                                            RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(card)
                                            RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs)
                                                .fill(isPeak ? accent : seriesColor(block.series.first?.color, index: 1))
                                                .frame(width: max(v == 0 ? 0 : 2, geo.size.width * frac))
                                        }
                                    } else {
                                        RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs)
                                            .stroke(line, style: StrokeStyle(lineWidth: 1, dash: [3, 3]))
                                    }
                                }
                                .frame(height: DS.Space.s8)
                                Text(rowSummary.valueText)
                                    .font(ui(primaryVal == nil ? DS.TypeRole.caption : DS.TypeRole.strong).monospacedDigit())
                                    .foregroundColor(primaryVal == nil ? dim : fg)
                                    .frame(minWidth: 56, alignment: .trailing)
                            }
                            .padding(.horizontal, DS.Space.s8)
                            .padding(.vertical, DS.Space.s4)
                            .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(selected ? visualSelected : .clear))
                            .contentShape(Rectangle())
                        } else if isStacked {
                            let rowVals = rowSummary.values
                            let hasMissing = rowSummary.hasMissing
                            HStack(spacing: DS.Space.s8) {
                                Text(lbl)
                                    .font(ui(DS.TypeRole.body))
                                    .foregroundColor(selected ? fg : sub)
                                    .frame(width: 96, alignment: .leading)
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                                GeometryReader { geo in
                                    if rowSummary.knownCount == 0 {
                                        RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs)
                                            .stroke(line, style: StrokeStyle(lineWidth: 1, dash: [3, 3]))
                                    } else {
                                        ZStack(alignment: .leading) {
                                            RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(card)
                                            HStack(spacing: 1) {
                                                ForEach(Array(block.series.enumerated()), id: \.offset) { si, s in
                                                    if let v = rowVals[si], v > 0 {
                                                        Rectangle()
                                                            .fill(seriesColor(s.color, index: si))
                                                            .frame(width: max(2, geo.size.width * CGFloat(min(1, v / maxAbs))))
                                                    }
                                                }
                                                if hasMissing {
                                                    RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs)
                                                        .stroke(line, style: StrokeStyle(lineWidth: 1, dash: [3, 3]))
                                                        .frame(width: 16)
                                                }
                                            }
                                            .clipShape(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs))
                                        }
                                    }
                                }
                                .frame(height: DS.Space.s8)
                                Text(rowSummary.valueText)
                                    .font(ui(rowSummary.knownCount == 0 ? DS.TypeRole.caption : DS.TypeRole.strong).monospacedDigit())
                                    .foregroundColor(rowSummary.knownCount == 0 ? dim : fg)
                                    .frame(minWidth: 56, alignment: .trailing)
                            }
                            .padding(.horizontal, DS.Space.s8)
                            .padding(.vertical, DS.Space.s4)
                            .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(selected ? visualSelected : .clear))
                            .contentShape(Rectangle())
                        } else {
                            // Grouped multi-series bars
                            VStack(alignment: .leading, spacing: DS.Space.s2) {
                                Text(lbl).font(ui(DS.TypeRole.labelSm)).foregroundColor(selected ? fg : sub).lineLimit(1)
                                ForEach(Array(block.series.enumerated()), id: \.offset) { si, s in
                                    let v = si < rowSummary.values.count ? rowSummary.values[si] : nil
                                    HStack(spacing: DS.Space.s8) {
                                        Text(s.name.isEmpty ? "Series \(si + 1)" : s.name)
                                            .font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                                            .frame(width: 84, alignment: .leading).lineLimit(1)
                                        GeometryReader { geo in
                                            if let v {
                                                let frac = CGFloat(min(1, abs(v) / maxAbs))
                                                ZStack(alignment: .leading) {
                                                    RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(card)
                                                    RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs)
                                                        .fill(seriesColor(s.color, index: si))
                                                        .frame(width: max(v == 0 ? 0 : 2, geo.size.width * frac))
                                                }
                                            } else {
                                                RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs)
                                                    .stroke(line, style: StrokeStyle(lineWidth: 1, dash: [3, 3]))
                                            }
                                        }
                                        .frame(height: 6)
                                        Text(si < rowSummary.formattedValues.count ? rowSummary.formattedValues[si] : "Unknown")
                                            .font(ui(DS.TypeRole.caption).monospacedDigit())
                                            .foregroundColor(v == nil ? dim : fg)
                                            .frame(minWidth: 56, alignment: .trailing)
                                    }
                                }
                            }
                            .padding(.horizontal, DS.Space.s8)
                            .padding(.vertical, DS.Space.s4)
                            .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(selected ? visualSelected : .clear))
                            .contentShape(Rectangle())
                        }
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(rowSummary.accessibilityLabel)
                    .accessibilityAddTraits(selected ? [.isSelected] : [])
                }
            }
        }
        .padding(DS.Space.s12)
    }

    private var lineChartBody: some View {
        let bounds = block.lineAxisBounds()
        let lo = bounds.lo, hi = bounds.hi
        let limTone = block.limitTone == "bad" ? crashed : needs
        let lineStroke = seriesColor(block.series.first?.color, index: 0)
        let gapStroke = line
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            seriesLegend
            if let ll = block.limitLabel, !ll.isEmpty, block.limit != nil {
                HStack(spacing: DS.Space.s4) {
                    Rectangle().fill(limTone).frame(width: 10, height: 1.5)
                    Text(ll).font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                }
            }
            GeometryReader { geo in
                SwiftUI.Canvas { ctx, size in
                    let padL: CGFloat = 6, padR: CGFloat = 6, padT: CGFloat = 10, padB: CGFloat = 10
                    let w = max(1, size.width - padL - padR), h = max(1, size.height - padT - padB)
                    let n = max(1, block.labels.count)
                    let xOf = { (i: Int) -> CGFloat in n == 1 ? padL + w / 2 : padL + CGFloat(i) / CGFloat(n - 1) * w }
                    let yOf = { (v: Double) -> CGFloat in padT + h - CGFloat((v - lo) / max(1e-9, hi - lo)) * h }

                    if let lim = block.limit {
                        var lp = Path()
                        let ly = yOf(lim)
                        lp.move(to: CGPoint(x: padL, y: ly))
                        lp.addLine(to: CGPoint(x: padL + w, y: ly))
                        ctx.stroke(lp, with: .color(dim), style: StrokeStyle(lineWidth: 1, dash: [3, 3]))
                    }

                    for (si, s) in block.series.enumerated() {
                        let stroke = si == 0 ? lineStroke : seriesColor(s.color, index: si)
                        // Dotted baseline across nil gaps (never connect across nil, never plot nil as 0)
                        var gapStart: Int? = nil
                        for j in 0...block.labels.count {
                            let isNil = j < block.labels.count && (j >= s.values.count || s.values[j] == nil)
                            if isNil && gapStart == nil { gapStart = j }
                            else if !isNil, let gs = gapStart {
                                var gp = Path()
                                let x1 = xOf(max(0, gs - 1)), x2 = xOf(min(block.labels.count - 1, j))
                                gp.move(to: CGPoint(x: x1, y: padT + h - 1))
                                gp.addLine(to: CGPoint(x: x2, y: padT + h - 1))
                                ctx.stroke(gp, with: .color(gapStroke), style: StrokeStyle(lineWidth: 1.5, dash: [2, 4]))
                                gapStart = nil
                            }
                        }
                        // Contiguous known segments
                        var seg = Path(), started = false
                        for j in block.labels.indices {
                            guard j < s.values.count, let v = s.values[j] else { started = false; continue }
                            let pt = CGPoint(x: xOf(j), y: yOf(v))
                            if !started { seg.move(to: pt); started = true } else { seg.addLine(to: pt) }
                        }
                        ctx.stroke(seg, with: .color(stroke), style: StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round))

                        if let lim = block.limit {
                            var over = Path(), overStarted = false
                            for j in block.labels.indices {
                                guard j < s.values.count, let v = s.values[j], v >= lim else { overStarted = false; continue }
                                let pt = CGPoint(x: xOf(j), y: yOf(v))
                                if !overStarted { over.move(to: pt); overStarted = true } else { over.addLine(to: pt) }
                            }
                            ctx.stroke(over, with: .color(limTone), style: StrokeStyle(lineWidth: 2.5, lineCap: .round, lineJoin: .round))
                        }

                        // Always draw dots for <= 48 points, isolated singletons (both neighbors nil), and the selected point.
                        for j in block.labels.indices {
                            guard j < s.values.count, let v = s.values[j] else { continue }
                            let prevNil = j == 0 || (j - 1 >= s.values.count || s.values[j - 1] == nil)
                            let nextNil = j == block.labels.count - 1 || (j + 1 >= s.values.count || s.values[j + 1] == nil)
                            let isIsolated = prevNil && nextNil
                            let sel = uiState.selectedIndex == j
                            guard block.labels.count <= 48 || isIsolated || sel else { continue }
                            let pt = CGPoint(x: xOf(j), y: yOf(v))
                            let r: CGFloat = sel ? 4.5 : 3
                            let col = (block.limit.map { v >= $0 } == true) ? limTone : stroke
                            ctx.fill(Path(ellipseIn: CGRect(x: pt.x - r, y: pt.y - r, width: r * 2, height: r * 2)), with: .color(col))
                        }
                    }
                }
                .contentShape(Rectangle())
                .gesture(DragGesture(minimumDistance: 0).onEnded { val in
                    let padL: CGFloat = 6, padR: CGFloat = 6
                    let w = max(1, geo.size.width - padL - padR)
                    let n = block.labels.count
                    guard n > 0 else { return }
                    let frac = max(0, min(1, (val.location.x - padL) / w))
                    let idx = n == 1 ? 0 : Int((frac * CGFloat(n - 1)).rounded())
                    uiState.selectedIndex = uiState.selectedIndex == idx ? nil : idx
                })
            }
            .frame(height: 112)
            .accessibilityLabel("\(block.meta.title ?? "Line chart"), \(block.stats().summaryText(labels: block.labels, unit: block.meta.unit, includeTotal: false, incomplete: block.meta.isIncomplete))")

            if !block.pins.isEmpty {
                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    ForEach(Array(block.pins.enumerated()), id: \.offset) { pi, pin in
                        Button {
                            uiState.selectedIndex = uiState.selectedIndex == pin.index ? nil : pin.index
                        } label: {
                            HStack(spacing: DS.Space.s8) {
                                Text("\(pi + 1)")
                                    .font(ui(DS.TypeRole.labelSm).monospacedDigit())
                                    .foregroundColor(page)
                                    .frame(width: 16, height: 16)
                                    .background(Circle().fill(fg))
                                Text(pin.label).font(ui(DS.TypeRole.caption)).foregroundColor(fg)
                                Spacer(minLength: 0)
                                if let at = pin.at { Text(at).font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim) }
                            }
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                }
            }

            // Lazy horizontal strip so keyboard and mouse users can inspect every point (up to 288)
            ScrollView(.horizontal, showsIndicators: false) {
                LazyHStack(spacing: DS.Space.s4) {
                    let s0 = block.series.first?.values ?? []
                    ForEach(Array(block.labels.indices), id: \.self) { idx in
                        let lbl = block.labels[idx]
                        let v = idx < s0.count ? s0[idx] : nil
                        let valStr = v.map { formatChartNumber($0, unit: block.meta.unit) } ?? "Unknown"
                        visualPillButton("\(lbl): \(valStr)", active: uiState.selectedIndex == idx) {
                            uiState.selectedIndex = uiState.selectedIndex == idx ? nil : idx
                        }
                    }
                }
            }
        }
        .padding(DS.Space.s12)
    }

    private var pieChartBody: some View {
        let vals = block.series.first?.values ?? []
        let total = max(1e-9, vals.compactMap { $0 }.filter { $0 > 0 }.reduce(0, +))
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            GeometryReader { geo in
                HStack(spacing: DS.Space.s2) {
                    ForEach(Array(block.labels.enumerated()), id: \.offset) { idx, _ in
                        if idx < vals.count, let v = vals[idx], v > 0 {
                            Rectangle()
                                .fill(seriesColor(nil, index: idx))
                                .frame(width: max(4, geo.size.width * CGFloat(v / total)))
                        }
                    }
                }
                .clipShape(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs))
            }
            .frame(height: DS.Space.s12)

            VStack(alignment: .leading, spacing: DS.Space.s4) {
                ForEach(Array(block.labels.enumerated()), id: \.offset) { idx, lbl in
                    let v = idx < vals.count ? vals[idx] : nil
                    let selected = uiState.selectedIndex == idx
                    Button { uiState.selectedIndex = selected ? nil : idx } label: {
                        HStack(spacing: DS.Space.s8) {
                            RoundedRectangle(cornerRadius: DS.Radius.xs)
                                .fill(v == nil ? .clear : seriesColor(nil, index: idx))
                                .overlay(RoundedRectangle(cornerRadius: DS.Radius.xs).stroke(v == nil ? line : .clear, style: StrokeStyle(lineWidth: 1, dash: [2, 2])))
                                .frame(width: DS.Space.s8, height: DS.Space.s8)
                            Text(lbl).font(ui(DS.TypeRole.body)).foregroundColor(fg)
                            Spacer(minLength: 0)
                            Text(v.map { formatChartNumber($0, unit: block.meta.unit) } ?? "Unknown")
                                .font(ui(v == nil ? DS.TypeRole.caption : DS.TypeRole.strong).monospacedDigit())
                                .foregroundColor(v == nil ? dim : fg)
                        }
                        .padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s4)
                        .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(selected ? visualSelected : .clear))
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
            }
        }
        .padding(DS.Space.s12)
    }

    private var chartTableView: some View {
        let tbl = block.asTableBlock()
        let colWidths: [CGFloat] = tbl.columns.indices.map { ci in
            var maxLen = tbl.columns[ci].count + 2
            for r in tbl.rows where ci < r.count { maxLen = max(maxLen, r[ci].count) }
            let minW: CGFloat = ci == 0 ? 96 : 80
            return min(200, max(minW, CGFloat(maxLen) * 7.2 + 16))
        }
        return ScrollView(.horizontal, showsIndicators: true) {
            VStack(alignment: .leading, spacing: 0) {
                HStack(spacing: DS.Space.s8) {
                    ForEach(Array(tbl.columns.enumerated()), id: \.offset) { ci, col in
                        Text(col).font(ui(DS.TypeRole.labelSm)).foregroundColor(dim)
                            .frame(width: colWidths[ci], alignment: .leading)
                    }
                }
                .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
                .background(card.opacity(0.3))
                ForEach(Array(tbl.rows.enumerated()), id: \.offset) { ri, row in
                    let selected = uiState.selectedIndex == ri
                    Rectangle().fill(line).frame(height: 1)
                    Button { uiState.selectedIndex = selected ? nil : ri } label: {
                        HStack(spacing: DS.Space.s8) {
                            ForEach(Array(row.enumerated()), id: \.offset) { ci, cell in
                                let w = ci < colWidths.count ? colWidths[ci] : 80
                                Text(cell)
                                    .font(ui(ci == 0 ? DS.TypeRole.strong : DS.TypeRole.body).monospacedDigit())
                                    .foregroundColor(cell == "Unknown" ? dim : (ci == 0 ? fg : sub))
                                    .frame(width: w, alignment: .leading)
                            }
                        }
                        .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(selected ? visualSelected : .clear)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
            }
            .frame(minWidth: 260, alignment: .leading)
        }
    }

    private func pointInspector(_ idx: Int) -> some View {
        let lbl = block.labels[idx]
        let ev = block.observedEvidence(at: idx)
        let inf = block.inferredCause(at: idx)
        let entries = block.pointInspectorValues(at: idx)
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                Text(lbl).font(ui(DS.TypeRole.strong)).foregroundColor(fg)
                ForEach(Array(entries.enumerated()), id: \.offset) { _, entry in
                    Text(entry.name.isEmpty ? entry.text : "\(entry.name): \(entry.text)")
                        .font(ui(DS.TypeRole.label).monospacedDigit())
                        .foregroundColor(entry.isUnknown ? dim : fg)
                }
                Spacer(minLength: 0)
                if let ctx = block.followUpContext(labelIndex: idx, fallbackHost: fallbackHost, sourceId: sourceId) {
                    visualPillButton("Ask about this", icon: "chat") {
                        c.attachVisualContext(ctx)
                    }
                    .help("Attach this data point to your next message without sending")
                }
            }
            if let ev {
                HStack(alignment: .top, spacing: DS.Space.s8) {
                    Text("Observed")
                        .font(ui(DS.TypeRole.labelSm))
                        .foregroundColor(fg)
                        .padding(.horizontal, DS.Space.s4).padding(.vertical, DS.Space.s2)
                        .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(card))
                    Text(ev).font(ui(DS.TypeRole.bodyCopy)).foregroundColor(sub).fixedSize(horizontal: false, vertical: true)
                }
            }
            if let inf {
                HStack(alignment: .top, spacing: DS.Space.s8) {
                    Text("Inferred")
                        .font(ui(DS.TypeRole.labelSm))
                        .foregroundColor(needsInk)
                        .padding(.horizontal, DS.Space.s4).padding(.vertical, DS.Space.s2)
                        .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(state(DS.Palette.statusNeedsBg)))
                    Text(inf).font(ui(DS.TypeRole.bodyCopy)).foregroundColor(sub).fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .padding(DS.Space.s12)
        .background(visualWell)
    }
}

// MARK: - Inline Interactive Timeline (Proportional Phases + Bounding Events)

final class InlineTimelineUI: ObservableObject {
    @Published var selectedIndex: Int? = nil
    @Published var copied = false
}

struct InlineTimelineView: View, Looked {
    let block: TimelineBlock
    let parentBlock: ReplyBlock
    let c: Core
    let fallbackHost: String?
    var sourceId: String = ""
    @StateObject private var uiState = InlineTimelineUI()

    var body: some View {
        let longest = block.longestPhaseIndex
        return visualCard {
            visualHeader(block.meta, fallbackTitle: block.fallbackTitle) {
                visualIconButton(uiState.copied ? "check" : "copy", help: uiState.copied ? "Copied" : "Copy timeline as Markdown", label: "Copy timeline") {
                    copyToPasteboard(block.markdownExport())
                    uiState.copied = true
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { uiState.copied = false }
                }
                visualIconButton("expand", help: "Expand in Canvas", label: "Expand timeline in Canvas") {
                    c.canvas.inspect(parentBlock, popout: false)
                }
                visualIconButton("window", help: "Pop out into floating window", label: "Pop out timeline") {
                    c.canvas.inspect(parentBlock, popout: true)
                }
            }

            Rectangle().fill(line).frame(height: 1)

            VStack(alignment: .leading, spacing: DS.Space.s8) {
                if block.hasProportionalPhases {
                    GeometryReader { geo in
                        let layout = block.segmentLayout(
                            totalWidth: Double(geo.size.width),
                            preferredGap: Double(DS.Space.s2),
                            preferredMinWidth: 8
                        )
                        HStack(spacing: CGFloat(layout.gap)) {
                            ForEach(Array(block.items.enumerated()), id: \.offset) { idx, it in
                                if let d = it.durationMinutes, d.isFinite, d > 0 {
                                    let sel = uiState.selectedIndex == idx
                                    let col: Color = !it.tone.isEmpty ? toneColor(it.tone) : (idx == longest ? accent : dim)
                                    let segW = CGFloat(layout.widths[idx])
                                    Button {
                                        uiState.selectedIndex = sel ? nil : idx
                                    } label: {
                                        RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs)
                                            .fill(col.opacity(sel ? 1.0 : 0.78))
                                            .overlay(
                                                RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs)
                                                    .strokeBorder(sel ? fg : .clear, lineWidth: 1.5)
                                            )
                                            .frame(width: segW, height: DS.Space.s12)
                                            .frame(height: DS.Layout.hitTargetMin)
                                            .contentShape(Rectangle())
                                    }
                                    .buttonStyle(.plain)
                                    .help("\(it.label): \(it.durationLabel ?? formatDurationMinutes(d))")
                                    .accessibilityLabel("\(it.label), \(it.durationLabel ?? formatDurationMinutes(d))")
                                }
                            }
                        }
                        .frame(width: geo.size.width, alignment: .leading)
                    }
                    .frame(height: DS.Layout.hitTargetMin)
                }

                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    ForEach(Array(block.items.enumerated()), id: \.offset) { idx, it in
                        let sel = uiState.selectedIndex == idx
                        Button { uiState.selectedIndex = sel ? nil : idx } label: {
                            HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                                if let icon = toneIconName(it.tone) {
                                    Image(ds: icon, size: iconSize(DS.TypeRole.caption.size)).foregroundColor(toneColor(it.tone))
                                } else {
                                    Circle().fill(idx == longest ? accent : dim).frame(width: 6, height: 6)
                                }
                                VStack(alignment: .leading, spacing: DS.Space.s2) {
                                    Text(it.label).font(ui(DS.TypeRole.strong)).foregroundColor(fg)
                                    if !it.detail.isEmpty {
                                        Text(it.detail).font(ui(DS.TypeRole.caption)).foregroundColor(dim).lineLimit(2)
                                    }
                                }
                                Spacer(minLength: DS.Space.s8)
                                if let dur = it.durationLabel ?? it.durationMinutes.map(formatDurationMinutes) {
                                    Text(dur).font(ui(DS.TypeRole.label).monospacedDigit()).foregroundColor(idx == longest ? fg : dim)
                                }
                                if !it.at.isEmpty && it.at != it.durationLabel {
                                    Text(it.at).font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim)
                                }
                            }
                            .padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s4)
                            .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(sel ? visualSelected : .clear))
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityAddTraits(sel ? [.isSelected] : [])
                    }
                }
            }
            .padding(DS.Space.s12)

            if let sel = uiState.selectedIndex, block.items.indices.contains(sel) {
                let it = block.items[sel]
                Rectangle().fill(line).frame(height: 1)
                VStack(alignment: .leading, spacing: DS.Space.s8) {
                    HStack(spacing: DS.Space.s8) {
                        Text(it.label).font(ui(DS.TypeRole.strong)).foregroundColor(fg)
                        if let dur = it.durationLabel ?? it.durationMinutes.map(formatDurationMinutes) {
                            Text(dur).font(ui(DS.TypeRole.label).monospacedDigit()).foregroundColor(dim)
                        }
                        Spacer(minLength: 0)
                        if let ctx = block.followUpContext(itemIndex: sel, fallbackHost: fallbackHost, sourceId: sourceId) {
                            visualPillButton("Ask about this", icon: "chat") {
                                c.attachVisualContext(ctx)
                            }
                        }
                    }
                    if !it.events.isEmpty {
                        VStack(alignment: .leading, spacing: DS.Space.s4) {
                            Text("Bounding events").font(ui(DS.TypeRole.labelSm)).foregroundColor(dim)
                            ForEach(Array(it.events.enumerated()), id: \.offset) { _, ev in
                                HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                                    Text("•").foregroundColor(dim)
                                    Text(ev).font(ui(DS.TypeRole.caption)).foregroundColor(sub).textSelection(.enabled)
                                }
                            }
                        }
                    } else if !it.detail.isEmpty {
                        Text(it.detail).font(ui(DS.TypeRole.bodyCopy)).foregroundColor(sub).textSelection(.enabled)
                    }
                }
                .padding(DS.Space.s12)
                .background(visualWell)
            }
        }
    }
}

// MARK: - Equal-Column Wrapping Grid (Eager, ScrollView-safe)

struct EqualColumnGridLayout: Layout {
    let minColumnWidth: CGFloat
    let hSpacing: CGFloat
    let vSpacing: CGFloat

    static func columnCount(availableWidth: CGFloat, itemCount: Int, minColumnWidth: CGFloat, hSpacing: CGFloat) -> Int {
        guard itemCount > 0 else { return 1 }
        guard availableWidth.isFinite else { return itemCount }
        guard availableWidth > 0 else { return 1 }
        let safeMin = max(1, minColumnWidth)
        let fit = max(1, Int(floor((availableWidth + hSpacing) / (safeMin + hSpacing))))
        return min(itemCount, fit)
    }

    static func columnWidth(availableWidth: CGFloat, columns: Int, hSpacing: CGFloat) -> CGFloat {
        let c = max(1, columns)
        let totalGap = CGFloat(c - 1) * hSpacing
        return max(1, (availableWidth - totalGap) / CGFloat(c))
    }

    private func rowHeights(subviews: Subviews, cols: Int, colW: CGFloat) -> [CGFloat] {
        var heights: [CGFloat] = []
        var idx = 0
        while idx < subviews.count {
            let end = min(idx + cols, subviews.count)
            var rowH: CGFloat = 0
            for j in idx..<end {
                let sz = subviews[j].sizeThatFits(ProposedViewSize(width: colW, height: nil))
                rowH = max(rowH, sz.height)
            }
            heights.append(rowH)
            idx = end
        }
        return heights
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        guard !subviews.isEmpty else { return .zero }
        let naturalW = CGFloat(subviews.count) * minColumnWidth + CGFloat(max(0, subviews.count - 1)) * hSpacing
        let availW: CGFloat = {
            guard let w = proposal.width, w.isFinite else { return naturalW }
            return max(0, w)
        }()
        let cols = Self.columnCount(availableWidth: availW, itemCount: subviews.count, minColumnWidth: minColumnWidth, hSpacing: hSpacing)
        let colW = Self.columnWidth(availableWidth: availW, columns: cols, hSpacing: hSpacing)
        let heights = rowHeights(subviews: subviews, cols: cols, colW: colW)
        let totalH = heights.reduce(0, +) + CGFloat(max(0, heights.count - 1)) * vSpacing
        return CGSize(width: availW, height: totalH)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        guard !subviews.isEmpty else { return }
        let cols = Self.columnCount(availableWidth: bounds.width, itemCount: subviews.count, minColumnWidth: minColumnWidth, hSpacing: hSpacing)
        let colW = Self.columnWidth(availableWidth: bounds.width, columns: cols, hSpacing: hSpacing)
        let heights = rowHeights(subviews: subviews, cols: cols, colW: colW)
        var y = bounds.minY
        var idx = 0
        for rowH in heights {
            let end = min(idx + cols, subviews.count)
            for col in 0..<(end - idx) {
                let x = bounds.minX + CGFloat(col) * (colW + hSpacing)
                subviews[idx + col].place(
                    at: CGPoint(x: x, y: y),
                    anchor: .topLeading,
                    proposal: ProposedViewSize(width: colW, height: rowH)
                )
            }
            y += rowH + vSpacing
            idx = end
        }
    }
}

// MARK: - Inline Card / Diagram View (Flow, Lifecycle, Diff, List, Steps, Stat, Compare, Quote)

final class InlineCardUI: ObservableObject {
    @Published var mode: Int = 0 // 0 = visual, 1 = outline, 2 = source
    @Published var selectedIndex: Int? = nil
}

struct InlineCardView: View, Looked {
    let block: CardBlock
    let parentBlock: ReplyBlock
    let c: Core
    let fallbackHost: String?
    var sourceId: String = ""
    @StateObject private var uiState = InlineCardUI()

    var body: some View {
        visualCard {
            visualHeader(block.meta, fallbackTitle: block.kind.prefix(1).uppercased() + block.kind.dropFirst(), hasActions: block.isDiagramLike) {
                visualIconButton("expand", help: "Expand in Canvas", label: "Expand card in Canvas") {
                    c.canvas.inspect(parentBlock, popout: false)
                }
                visualIconButton("window", help: "Pop out into floating window", label: "Pop out card") {
                    c.canvas.inspect(parentBlock, popout: true)
                }
            } actions: {
                if block.isDiagramLike {
                    visualPillButton(uiState.mode == 0 ? "Visual" : uiState.mode == 1 ? "Outline" : "Source", active: uiState.mode != 0) {
                        uiState.mode = (uiState.mode + 1) % 3
                    }
                    .help("Cycle between diagram, accessible outline, and source")
                }
            }

            Rectangle().fill(line).frame(height: 1)

            if uiState.mode == 1 {
                Text(block.outlineText())
                    .font(ui(DS.TypeRole.bodyCopy))
                    .foregroundColor(fg)
                    .padding(DS.Space.s12)
                    .textSelection(.enabled)
            } else if uiState.mode == 2 {
                Text(block.rawSource)
                    .font(ds(DS.TypeRole.code, mono: true))
                    .foregroundColor(sub)
                    .padding(DS.Space.s12)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(visualWell)
                    .textSelection(.enabled)
            } else {
                cardBody
            }

            if let sel = uiState.selectedIndex, block.items.indices.contains(sel) {
                Rectangle().fill(line).frame(height: 1)
                HStack(spacing: DS.Space.s8) {
                    Text(block.items[sel].label).font(ui(DS.TypeRole.strong)).foregroundColor(fg)
                    if !block.items[sel].detail.isEmpty {
                        Text(block.items[sel].detail).font(ui(DS.TypeRole.caption)).foregroundColor(dim).lineLimit(2)
                    }
                    Spacer(minLength: 0)
                    visualPillButton("Ask about this", icon: "chat") {
                        c.attachVisualContext(block.followUpContext(itemIndex: sel, fallbackHost: fallbackHost, sourceId: sourceId))
                    }
                }
                .padding(DS.Space.s12)
                .background(visualWell)
            }

            if let note = block.meta.note, !note.isEmpty {
                Rectangle().fill(line).frame(height: 1)
                Text(note).font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
            }
        }
    }

    /// Minimum column width so lifecycle stage label and detail words wrap onto rows instead of splitting mid-word.
    static func lifecycleColumnMinWidth(items: [CardBlockItem], fontScale: CGFloat = 1.0, mono: Bool = false) -> CGFloat {
        let scale = max(0.85, fontScale)
        let labelFont: NSFont = mono
            ? NSFont.monospacedSystemFont(ofSize: DS.TypeRole.labelSm.size * scale, weight: .medium)
            : NSFont.systemFont(ofSize: DS.TypeRole.labelSm.size * scale, weight: .medium)
        let detailFont: NSFont = mono
            ? NSFont.monospacedSystemFont(ofSize: DS.TypeRole.caption.size * scale, weight: .regular)
            : NSFont.systemFont(ofSize: DS.TypeRole.caption.size * scale, weight: .regular)
        let labelAttrs: [NSAttributedString.Key: Any] = [.font: labelFont]
        let detailAttrs: [NSAttributedString.Key: Any] = [.font: detailFont]
        var maxWordW: CGFloat = 0
        for item in items {
            for word in item.label.split(whereSeparator: \.isWhitespace) {
                maxWordW = max(maxWordW, ceil((String(word) as NSString).size(withAttributes: labelAttrs).width))
            }
            for word in item.detail.split(whereSeparator: \.isWhitespace) {
                maxWordW = max(maxWordW, ceil((String(word) as NSString).size(withAttributes: detailAttrs).width))
            }
        }
        // Horizontal padding (DS.Space.s4 * 2) plus a breathing buffer so wide glyphs and detail words stay intact.
        let needed = maxWordW + DS.Space.s16
        return min(180 * scale, max(76 * scale, needed))
    }

    @ViewBuilder
    private var cardBody: some View {
        if block.kind == "flow" {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: DS.Space.s4) {
                    ForEach(Array(block.items.enumerated()), id: \.offset) { idx, it in
                        if idx > 0 { Image(ds: "forward", size: iconSize(DS.TypeRole.caption.size)).foregroundColor(faint) }
                        let sel = uiState.selectedIndex == idx
                        Button { uiState.selectedIndex = sel ? nil : idx } label: {
                            HStack(spacing: DS.Space.s4) {
                                if let icon = toneIconName(it.tone) {
                                    Image(ds: icon, size: iconSize(DS.TypeRole.caption.size)).foregroundColor(toneColor(it.tone))
                                }
                                Text(it.label).font(ui(DS.TypeRole.label)).foregroundColor(fg)
                            }
                            .padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s4)
                            .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.sm).fill(sel ? visualSelected : card))
                            .overlay(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.sm).strokeBorder(sel ? accent : line, lineWidth: 1))
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(DS.Space.s12)
            }
        } else if block.kind == "lifecycle" {
            let minColW = Self.lifecycleColumnMinWidth(items: block.items, fontScale: fontSize / 13.0, mono: mono)
            EqualColumnGridLayout(minColumnWidth: minColW, hSpacing: DS.Space.s4, vSpacing: DS.Space.s8) {
                ForEach(Array(block.items.enumerated()), id: \.offset) { idx, st in
                    let sel = uiState.selectedIndex == idx
                    let barColor: Color = st.state == "now" ? accent : st.state == "done" ? dim : line
                    Button { uiState.selectedIndex = sel ? nil : idx } label: {
                        VStack(alignment: .leading, spacing: DS.Space.s4) {
                            Rectangle().fill(barColor).frame(height: 2)
                            Text(st.label)
                                .font(ui(DS.TypeRole.labelSm))
                                .foregroundColor(st.state == "todo" ? dim : fg)
                                .fixedSize(horizontal: false, vertical: true)
                            if !st.detail.isEmpty {
                                Text(st.detail)
                                    .font(ui(DS.TypeRole.caption))
                                    .foregroundColor(dim)
                                    .lineLimit(2)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        }
                        .padding(DS.Space.s4)
                        .frame(maxWidth: .infinity, alignment: .topLeading)
                        .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(sel ? visualSelected : .clear))
                    }
                    .buttonStyle(.plain)
                    .background { if uitest { UITestTag(id: "lifecycle-stage-\(idx)") } }
                }
            }
            .padding(DS.Space.s12)
        } else if block.kind == "diff" {
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                ForEach(Array(block.diffFiles.enumerated()), id: \.offset) { _, f in
                    HStack(spacing: DS.Space.s8) {
                        Text(f.path).font(ds(DS.TypeRole.code, mono: true)).foregroundColor(fg).lineLimit(1).truncationMode(.middle)
                        Spacer(minLength: 0)
                        Text("+\(f.add)").font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(state(DS.Palette.diffAddFg))
                        Text("−\(f.del)").font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(state(DS.Palette.diffRemoveFg))
                    }
                }
                if !block.diffLines.isEmpty {
                    VStack(alignment: .leading, spacing: 0) {
                        ForEach(Array(block.diffLines.prefix(24).enumerated()), id: \.offset) { _, l in
                            let bgCol: Color = l.kind == "+" ? state(DS.Palette.diffAddBg) : l.kind == "-" ? state(DS.Palette.diffRemoveBg) : .clear
                            let fgCol: Color = l.kind == "+" ? state(DS.Palette.diffAddFg) : l.kind == "-" ? state(DS.Palette.diffRemoveFg) : dim
                            Text((l.kind == "@" ? "" : l.kind) + l.text)
                                .font(ds(DS.TypeRole.code, mono: true))
                                .foregroundColor(fgCol)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(.horizontal, DS.Space.s4)
                                .background(bgCol)
                        }
                    }
                    .padding(DS.Space.s8)
                    .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.sm).fill(visualWell))
                }
            }
            .padding(DS.Space.s12)
        } else {
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                if let stat = block.stat, !stat.isEmpty {
                    Text(stat).font(ui(DS.TypeRole.display).monospacedDigit()).foregroundColor(fg)
                }
                ForEach(Array(block.items.enumerated()), id: \.offset) { idx, it in
                    let sel = uiState.selectedIndex == idx
                    Button { uiState.selectedIndex = sel ? nil : idx } label: {
                        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                            if block.kind == "steps" {
                                Text("\(idx + 1)").font(ui(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim)
                            } else if let icon = toneIconName(it.tone) {
                                Image(ds: icon, size: iconSize(DS.TypeRole.caption.size)).foregroundColor(toneColor(it.tone))
                            }
                            VStack(alignment: .leading, spacing: DS.Space.s2) {
                                Text(it.label).font(ui(DS.TypeRole.strong)).foregroundColor(fg)
                                if !it.detail.isEmpty { Text(it.detail).font(ui(DS.TypeRole.caption)).foregroundColor(dim) }
                            }
                            Spacer(minLength: 0)
                        }
                        .padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s4)
                        .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.xs).fill(sel ? visualSelected : .clear))
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(DS.Space.s12)
        }
    }
}

// MARK: - Inline Fallback Block (Malformed / Interrupted / Sandboxed HTML)

final class InlineFallbackUI: ObservableObject {
    @Published var showSource = false
}

struct InlineFallbackView: View, Looked {
    let block: FallbackBlock
    let parentBlock: ReplyBlock
    let c: Core
    @StateObject private var uiState = InlineFallbackUI()

    var body: some View {
        visualCard {
            visualHeader(block.meta, fallbackTitle: block.title) {
                if block.isHTML {
                    visualIconButton("window", help: "Pop out in sandboxed window", label: "Pop out HTML") {
                        c.canvas.inspect(parentBlock, popout: true)
                    }
                }
            } actions: {
                visualPillButton(uiState.showSource ? "Hide source" : "Source", active: uiState.showSource) {
                    uiState.showSource.toggle()
                }
                if block.isHTML {
                    visualPillButton("Open in Canvas", active: true, icon: "expand") {
                        c.canvas.inspect(parentBlock, popout: false)
                    }
                }
            }
            Rectangle().fill(line).frame(height: 1)
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                Text(block.reason).font(ui(DS.TypeRole.caption)).foregroundColor(dim)
                ForEach(Array(block.lines.enumerated()), id: \.offset) { _, lineText in
                    Text(lineText).font(ui(DS.TypeRole.bodyCopy)).foregroundColor(fg).textSelection(.enabled)
                }
                if uiState.showSource {
                    Text(block.rawSource)
                        .font(ds(DS.TypeRole.code, mono: true))
                        .foregroundColor(sub)
                        .padding(DS.Space.s8)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(RoundedRectangle(cornerRadius: mono ? 0 : DS.Radius.sm).fill(visualWell))
                        .textSelection(.enabled)
                }
            }
            .padding(DS.Space.s12)
        }
    }
}
