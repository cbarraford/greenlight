import AppKit
import Carbon
import SwiftUI

// MARK: - Palette State & Ranking Model

final class PaletteModel: ObservableObject {
    @Published var query: String = "" {
        didSet { handleQueryChange() }
    }
    @Published var scope: PaletteScope = .all {
        didSet {
            if !suppressRecompute {
                selectedIndex = 0
                prepareTranscriptForTransition()
                recompute()
                triggerTranscriptSearch()
            }
        }
    }
    @Published var actionsMode: Bool = false {
        didSet {
            if !suppressRecompute {
                selectedIndex = 0
                prepareTranscriptForTransition()
                if actionsMode { transcriptSearching = false }
                recompute()
                triggerTranscriptSearch()
            }
        }
    }
    @Published var selectedIndex: Int = 0
    @Published var ranked: [PaletteRankedItem] = []
    @Published var showPreview: Bool = true
    @Published var focusTick: Int = 0
    @Published var transcriptSearching: Bool = false
    @Published var transcriptPending: Int = 0
    @Published var transcriptFailed: [String] = []  // hosts whose transcripts couldn't be searched, as shown

    var allItems: [PaletteItem] = [] {
        didSet { if !suppressRecompute { recompute() } }
    }
    var transcriptItems: [PaletteItem] = [] {
        didSet {
            guard !suppressRecompute else { return }
            let chosen = selectedIndex > 0 ? selectedItem?.item.id : nil  // moved off the top: late hits must not swap what Enter opens
            recompute()
            if let chosen, let i = ranked.firstIndex(where: { $0.item.id == chosen }) { selectedIndex = i }
        }
    }

    var onExecute: ((PaletteActionTarget) -> Void)?
    var onClose: (() -> Void)?
    var onTranscriptSearch: ((_ query: String, _ scope: PaletteScope) -> Void)?

    private var suppressQuerySideEffect = false
    private var suppressRecompute = false
    /// Instrumentation counter for tests to verify `reset()` performs a single recompute pass.
    private(set) var recomputeCount = 0

    func reset(items: [PaletteItem], actionsMode: Bool = false, showPreview: Bool = true) {
        suppressRecompute = true
        suppressQuerySideEffect = true
        self.allItems = items
        self.transcriptItems = []
        self.transcriptSearching = false
        self.transcriptPending = 0
        self.transcriptFailed = []
        self.showPreview = showPreview
        self.query = ""
        self.scope = .all
        self.actionsMode = actionsMode
        self.selectedIndex = 0
        suppressQuerySideEffect = false
        suppressRecompute = false
        recompute()
        self.focusTick &+= 1
    }

    var selectedItem: PaletteRankedItem? {
        guard ranked.indices.contains(selectedIndex) else { return nil }
        return ranked[selectedIndex]
    }

    var topHit: PaletteRankedItem? {
        ranked.first?.isTopHit == true ? ranked.first : nil
    }

    var trimmedQuery: String {
        query.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var canRunDWIM: Bool {
        ranked.isEmpty && !trimmedQuery.isEmpty && !actionsMode && scope != .transcript
    }

    func moveSelection(_ delta: Int) {
        guard !ranked.isEmpty else { selectedIndex = 0; return }
        selectedIndex = (selectedIndex + delta + ranked.count) % ranked.count
    }

    func cycleScope(reverse: Bool = false) {
        guard !actionsMode else { return }
        scope = scope.next(reverse: reverse)
    }

    func exitActionsModeIfEmpty() -> Bool {
        guard actionsMode, query.isEmpty else { return false }
        actionsMode = false
        return true
    }

    /// Esc clears a non-empty query first; on empty query it closes the palette.
    func handleEscape() {
        if !query.isEmpty {
            query = ""
        } else {
            onClose?()
        }
    }

    func executeSelected(cmd: Bool = false, opt: Bool = false) {
        if let sel = selectedItem {
            let target: PaletteActionTarget
            if sel.item.kind == .action || sel.item.kind == .setting || sel.item.kind == .project {
                target = sel.item.target
            } else if cmd {
                target = sel.item.cmdEnterTarget
            } else if opt {
                target = sel.item.optEnterTarget
            } else {
                target = sel.item.target
            }
            execute(target)
        } else if canRunDWIM {
            execute(.dwim(text: trimmedQuery))
        }
    }

    func execute(_ target: PaletteActionTarget) {
        onClose?()
        onExecute?(target)
    }

    /// Handles navigation and command shortcuts while PalettePanel is key; returns true if consumed.
    /// Intentionally never captures ⌘K (clear screen & scrollback).
    func handleKey(_ e: NSEvent) -> Bool {
        if (e.window?.firstResponder as? NSTextView)?.hasMarkedText() == true { return false }  // an input method is composing: ↵, ↑↓ and Esc are its
        let mods = e.modifierFlags.intersection([.command, .control, .option, .shift])
        let code = Int(e.keyCode)
        let ch = e.charactersIgnoringModifiers?.lowercased() ?? ""

        if (code == kVK_DownArrow && mods.isEmpty) || (mods == .control && ch == "n") {
            moveSelection(1)
            return true
        }
        if (code == kVK_UpArrow && mods.isEmpty) || (mods == .control && ch == "p") {
            moveSelection(-1)
            return true
        }
        if code == kVK_Return || code == kVK_ANSI_KeypadEnter {
            executeSelected(cmd: mods.contains(.command), opt: mods.contains(.option))
            return true
        }
        if code == kVK_Tab && !actionsMode && (mods.isEmpty || mods == .shift) {
            cycleScope(reverse: mods == .shift)
            return true
        }
        if code == kVK_Escape {
            handleEscape()
            return true
        }
        if code == kVK_Delete && mods.isEmpty && exitActionsModeIfEmpty() {
            return true
        }
        if mods == .command && ch == "j" {
            onClose?()
            return true
        }
        if mods == [.command, .shift] && ch == "p" {
            if actionsMode && query.isEmpty {
                onClose?()
            } else {
                actionsMode = true
            }
            return true
        }
        if mods == .command && (ch == "f" || ch == "o"), let top = topHit {
            let want = ch == "f" ? "⌘F" : "⌘O"
            if let mv = top.item.moves().first(where: { $0.shortcut == want }) {
                execute(mv.target)
                return true
            }
        }
        return false
    }

    /// Clears stale transcript hits before `recompute()` so a previous query's hits never linger or promote as Top Hit.
    private func prepareTranscriptForTransition() {
        if !transcriptItems.isEmpty {
            suppressRecompute = true
            transcriptItems = []
            suppressRecompute = false
        }
        transcriptPending = 0
        transcriptFailed = []
    }

    /// Hosts the last transcript search didn't reach, as one line ("" when it reached them all).
    var transcriptFailure: String {
        transcriptFailed.isEmpty ? "" : "Couldn't search transcripts on \(transcriptFailed.joined(separator: " or "))."
    }

    private func triggerTranscriptSearch() {
        guard !actionsMode else {
            onTranscriptSearch?("", .action)
            return
        }
        let q = trimmedQuery
        if scope == .transcript {
            onTranscriptSearch?(q, .transcript)
        } else if scope == .all && q.count >= 2 {
            onTranscriptSearch?(q, .all)
        } else {
            transcriptSearching = false
            transcriptPending = 0
            onTranscriptSearch?("", scope)
        }
    }

    private func handleQueryChange() {
        if suppressQuerySideEffect { return }
        if !actionsMode, query.hasPrefix(">") {
            suppressQuerySideEffect = true
            query = String(query.dropFirst())
            suppressQuerySideEffect = false
            actionsMode = true
            return
        }
        selectedIndex = 0
        prepareTranscriptForTransition()
        recompute()
        triggerTranscriptSearch()
    }

    func recompute() {
        recomputeCount += 1
        let raw = query
        let lowered = raw.lowercased()
        let compact = lowered.filter { !$0.isWhitespace }
        let words = lowered.split(whereSeparator: \.isWhitespace).map(String.init)

        // Pure Transcripts scope renders async FTS5 hits (or recent sessions when query is empty).
        if !actionsMode && scope == .transcript {
            let entries = transcriptItems.enumerated().map { idx, item in
                PaletteRankedItem(
                    item: item,
                    score: item.recency,
                    hitIndices: [],
                    viaField: item.subtitle.isEmpty ? nil : item.subtitle,
                    isTopHit: idx == 0 && !compact.isEmpty
                )
            }
            ranked = Array(entries.prefix(60))
            selectedIndex = ranked.isEmpty ? 0 : min(selectedIndex, ranked.count - 1)
            return
        }

        let candidates: [PaletteItem]
        if actionsMode {
            candidates = allItems.filter { $0.kind == .action || $0.kind == .setting }
        } else if scope == .all {
            if compact.isEmpty {
                candidates = allItems.filter { $0.kind != .action && $0.kind != .setting }
            } else {
                candidates = allItems
            }
        } else {
            candidates = allItems.filter { scope.matches($0.kind) }
        }

        var scored: [PaletteRankedItem] = []
        scored.reserveCapacity(candidates.count)

        for item in candidates {
            if compact.isEmpty {
                scored.append(PaletteRankedItem(item: item, score: item.recency, hitIndices: [], viaField: nil, isTopHit: false))
                continue
            }

            let titleMatch = paletteFuzzy(compact, item.titleLower, preLowered: true)
            let subMatch = titleMatch == nil ? paletteFuzzy(compact, item.titleAndSubLower, preLowered: true) : nil
            let fuzzyScore: Double? = titleMatch.map { $0.score + 5.0 } ?? subMatch?.score

            var fieldScore: Double? = nil
            var via: String? = nil
            if !words.isEmpty && !item.searchBlobLower.isEmpty {
                let joined = item.searchBlobLower
                if words.allSatisfy({ joined.contains($0) }),
                   let firstIdx = item.searchFields.firstIndex(where: { $0.lower.contains(words[0]) }) {
                    let wordScore = words.reduce(0.0) { $0 + Double(4 * $1.count - 3) } - Double(firstIdx) / 100.0
                    let f = item.searchFields[firstIdx]
                    let lower = f.lower
                    let matchOffset = lower.range(of: words[0]).map { lower.distance(from: lower.startIndex, to: $0.lowerBound) } ?? 0
                    fieldScore = wordScore
                    via = "\(f.label): \(paletteSnippet(f.value, matchStart: matchOffset, matchLen: words[0].count))"
                }
            }

            if fuzzyScore == nil && fieldScore == nil { continue }
            if let fs = fuzzyScore, titleMatch != nil || fieldScore == nil {
                scored.append(PaletteRankedItem(item: item, score: fs, hitIndices: titleMatch?.hits ?? [], viaField: nil, isTopHit: false))
            } else if let hs = fieldScore {
                let bestScore = fuzzyScore.map { max($0, hs) } ?? hs
                scored.append(PaletteRankedItem(item: item, score: bestScore, hitIndices: [], viaField: via, isTopHit: false))
            }
        }

        var ordered: [PaletteRankedItem]
        if !compact.isEmpty {
            scored.sort { a, b in
                if a.score != b.score { return a.score > b.score }
                return a.item.title.localizedCaseInsensitiveCompare(b.item.title) == .orderedAscending
            }
            let trRanked: [PaletteRankedItem] = (!actionsMode && scope == .all)
                ? transcriptItems.map { item in
                    PaletteRankedItem(item: item, score: item.recency, hitIndices: [], viaField: item.subtitle.isEmpty ? nil : item.subtitle, isTopHit: false)
                }
                : []
            if let first = scored.first {
                let rest = Array(scored.dropFirst())
                let top = PaletteRankedItem(item: first.item, score: first.score, hitIndices: first.hitIndices, viaField: first.viaField, isTopHit: true)
                ordered = [top] + groupSorted(rest + trRanked)
            } else if let firstTr = trRanked.first {
                let top = PaletteRankedItem(item: firstTr.item, score: firstTr.score, hitIndices: [], viaField: firstTr.viaField, isTopHit: true)
                ordered = [top] + Array(trRanked.dropFirst())
            } else {
                ordered = []
            }
        } else {
            // Unfiltered order: group by PaletteBuilder.groupOrder, cap recent terminals to 5 in All scope.
            var grouped = groupSorted(scored)
            if !actionsMode && scope == .all {
                var tabCount = 0
                grouped = grouped.filter {
                    if $0.item.kind != .tab { return true }
                    tabCount += 1
                    return tabCount <= 5
                }
            }
            ordered = grouped
        }

        ranked = Array(ordered.prefix(60))
        selectedIndex = ranked.isEmpty ? 0 : min(selectedIndex, ranked.count - 1)
    }

    private func groupSorted(_ list: [PaletteRankedItem]) -> [PaletteRankedItem] {
        var buckets = [String: [PaletteRankedItem]]()
        buckets.reserveCapacity(PaletteBuilder.groupOrder.count + 2)
        for entry in list {
            buckets[entry.item.group, default: []].append(entry)
        }
        var result: [PaletteRankedItem] = []
        result.reserveCapacity(list.count)
        for g in PaletteBuilder.groupOrder {
            guard var bucket = buckets.removeValue(forKey: g) else { continue }
            if g == "tab" && query.isEmpty {
                bucket.sort { $0.item.recency > $1.item.recency }
            }
            result.append(contentsOf: bucket)
        }
        if !buckets.isEmpty {
            let known = Set(PaletteBuilder.groupOrder)
            for entry in list where !known.contains(entry.item.group) {
                result.append(entry)
            }
        }
        return result
    }
}

// MARK: - Panel Frame Geometry (DESIGN.md §10.15)

/// Computes the Spotlight-style floating frame: 880pt wide with preview (dropping to 640pt below 720pt), at 20% from the top of the host window.
func paletteFrame(host: NSRect?, screen: NSRect, height: CGFloat = 500) -> (frame: NSRect, withPreview: Bool) {
    let anchor = host.flatMap { $0.width > 100 && $0.height > 100 ? $0 : nil } ?? screen
    let withPreview = anchor.width >= 720 && screen.width >= 920
    let targetW: CGFloat = withPreview ? 880 : min(640, max(440, anchor.width - DS.Space.s32))
    let w = min(targetW, max(440, screen.width - DS.Space.s32))
    let h = min(height, max(320, screen.height - DS.Space.s64))
    let rawX = anchor.midX - w / 2
    let x = max(screen.minX + DS.Space.s16, min(rawX, screen.maxX - w - DS.Space.s16))
    let rawTop = anchor.maxY - anchor.height * 0.20
    let rawY = rawTop - h
    let y = max(screen.minY + DS.Space.s16, min(rawY, screen.maxY - h - DS.Space.s16))
    return (NSRect(x: x.rounded(), y: y.rounded(), width: w.rounded(), height: h.rounded()), withPreview)
}

// MARK: - Floating Borderless Key Panel

final class PalettePanel: NSPanel {
    var onDismiss: (() -> Void)?

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    init() {
        super.init(
            contentRect: NSRect(x: 0, y: 0, width: 880, height: 500),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        isFloatingPanel = true
        level = .floating
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        animationBehavior = .none
        hidesOnDeactivate = true
        collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        isMovableByWindowBackground = false
    }

    override func resignKey() {
        super.resignKey()
        // --uitest runs in the background: another app on that Mac taking the keys must not close the palette mid-test
        if isVisible, !uitest || NSApp.isActive { onDismiss?() }
    }

    override func cancelOperation(_ sender: Any?) {
        onDismiss?()
    }
}

// MARK: - SwiftUI View (DESIGN.md §10.15)

struct CommandPaletteView: View {
    @ObservedObject var model: PaletteModel
    @ObservedObject var look: ChromeLook
    @FocusState private var searchFocused: Bool

    private var raisedBg: Color { Color(DS.Palette.bgRaised, dark: isDark) }
    private var sunkenBg: Color { Color(DS.Palette.bgSunken, dark: isDark) }
    private var activeBg: Color { Color(DS.Palette.elementActive, dark: isDark) }
    private var restBg: Color { Color(DS.Palette.elementRest, dark: isDark) }
    private var hoverBg: Color { Color(DS.Palette.elementHover, dark: isDark) }

    var body: some View {
        let _ = look.look
        let shape = RoundedRectangle(cornerRadius: DS.Radius.lg)
        VStack(spacing: 0) {
            inputBar
            Rectangle().fill(line).frame(height: 1)
            if !model.actionsMode {
                scopeBar
                Rectangle().fill(line).frame(height: 1)
            }
            HStack(spacing: 0) {
                resultsPane
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                if model.showPreview {
                    Rectangle().fill(line).frame(width: 1)
                    previewPane
                        .frame(width: 280)
                        .frame(maxHeight: .infinity)
                }
            }
            Rectangle().fill(line).frame(height: 1)
            footerBar
        }
        .background(shape.fill(raisedBg))
        .overlay(shape.strokeBorder(line, lineWidth: 1))
        .clipShape(shape)
        .onAppear { searchFocused = true }
        .onChange(of: model.focusTick) { searchFocused = true }
    }

    // MARK: Input bar (44pt height, title-sm)

    private var inputBar: some View {
        HStack(spacing: DS.Space.s8) {
            if model.actionsMode {
                Text(">")
                    .font(ds(DS.TypeRole.label, mono: true))
                    .foregroundColor(Color(accentSet.fg, dark: isDark))
                    .frame(width: DS.Space.s16, alignment: .center)
                    .padding(.vertical, DS.Space.s2)
                    .background(RoundedRectangle(cornerRadius: DS.Radius.xs).fill(Color(accentSet.subtle, dark: isDark)))
            } else {
                Image(ds: "search", size: iconSize(DS.TypeRole.body.size))
                    .foregroundColor(faint)
                    .frame(width: DS.Space.s16, alignment: .center)
                    .accessibilityHidden(true)
            }
            TextField(
                model.actionsMode
                    ? "Run an action across Greenlight"
                    : (model.scope == .transcript ? "Search agent transcripts…" : "Jump to a workspace, terminal, transcript, host or action…"),
                text: $model.query
            )
            .textFieldStyle(.plain)
            .font(ds(DS.TypeRole.titleSm))
            .foregroundColor(fg)
            .focused($searchFocused)
            .accessibilityLabel("Command palette search")

            if model.actionsMode {
                Text("⌫ back to Jump")
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(dim)
            } else if model.transcriptSearching && (model.scope == .transcript || model.ranked.isEmpty) {
                Text("Searching…")
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(dim)
            } else if !model.trimmedQuery.isEmpty {
                let idxSuffix = model.transcriptPending > 0 && model.scope == .transcript ? " · indexing" : ""
                Text("\(model.ranked.count) match\(model.ranked.count == 1 ? "" : "es")\(idxSuffix)")
                    .font(ds(DS.TypeRole.caption).monospacedDigit())
                    .foregroundColor(dim)
            } else if model.scope == .transcript && model.transcriptPending > 0 {
                Text("Indexing…")
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(dim)
            }
            if !model.query.isEmpty {
                Button { model.query = "" } label: {
                    Image(ds: "clear", size: iconSize(DS.TypeRole.label.size))
                        .foregroundColor(faint)
                        .frame(width: DS.Layout.controlHeightSm, height: DS.Layout.controlHeightSm)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Clear search")
            }
        }
        .padding(.horizontal, DS.Space.s12)
        .frame(height: DS.Layout.barHeight)
    }

    // MARK: Scope tabs

    private var scopeBar: some View {
        HStack(spacing: DS.Space.s4) {
            ForEach(PaletteScope.allCases) { sc in
                let selected = model.scope == sc
                Button {
                    model.scope = sc
                } label: {
                    Text(sc.label)
                        .font(ds(DS.TypeRole.label))
                        .foregroundColor(selected ? fg : dim)
                        .padding(.horizontal, DS.Space.s8)
                        .frame(height: DS.Layout.controlHeightSm)
                        .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(selected ? activeBg : Color.clear))
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("\(sc.label) scope\(selected ? ", selected" : "")")
                .accessibilityAddTraits(selected ? .isSelected : [])
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, DS.Space.s12)
        .padding(.vertical, DS.Space.s4)
    }

    // MARK: Results list

    private var resultsPane: some View {
        let _ = look.look
        return ScrollViewReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: DS.Space.s2) {
                    if model.ranked.isEmpty {
                        emptyState
                    } else {
                        let counts = groupCounts()
                        ForEach(Array(model.ranked.enumerated()), id: \.element.id) { idx, entry in
                            VStack(alignment: .leading, spacing: 0) {
                                if let header = sectionHeader(at: idx, counts: counts) {
                                    HStack(spacing: DS.Space.s8) {
                                        Text(header.title)
                                            .font(ds(DS.TypeRole.label))
                                            .foregroundColor(dim)
                                        Spacer(minLength: 0)
                                        if let c = header.count {
                                            Text("\(c)")
                                                .font(ds(DS.TypeRole.caption).monospacedDigit())
                                                .foregroundColor(faint)
                                        }
                                    }
                                    .padding(.horizontal, DS.Space.s12)
                                    .padding(.top, idx == 0 ? DS.Space.s4 : DS.Space.s8)
                                    .padding(.bottom, DS.Space.s2)
                                }
                                if entry.isTopHit {
                                    topHitRow(entry, index: idx)
                                        .id("top:\(entry.id)")
                                } else {
                                    resultRow(entry, index: idx)
                                        .id("row:\(entry.id)")
                                }
                            }
                            .id(entry.id)
                        }
                    }
                    if !model.transcriptFailure.isEmpty, !(model.scope == .transcript && model.ranked.isEmpty) {  // emptyState says it there
                        Text(model.transcriptFailure)
                            .font(ds(DS.TypeRole.caption))
                            .foregroundColor(dim)
                            .padding(.horizontal, DS.Space.s12)
                            .padding(.top, DS.Space.s8)
                    }
                }
                .padding(.vertical, DS.Space.s8)
                .padding(.horizontal, DS.Space.s4)
            }
            .onChange(of: model.selectedIndex) {
                if let sel = model.selectedItem {
                    proxy.scrollTo(sel.id, anchor: .center)
                }
            }
            .onChange(of: model.selectedItem?.id) {  // the keys stay in the search field, so VoiceOver has to be told what ↑↓ picked
                guard NSWorkspace.shared.isVoiceOverEnabled, let sel = model.selectedItem else { return }
                NSAccessibility.post(element: NSApp as Any, notification: .announcementRequested, userInfo: [
                    .announcement: sel.item.spoken, .priority: NSAccessibilityPriorityLevel.high.rawValue])
            }
        }
    }

    private func groupCounts() -> [String: Int] {
        var counts: [String: Int] = [:]
        for entry in model.ranked where !entry.isTopHit {
            counts[entry.item.group, default: 0] += 1
        }
        return counts
    }

    private func sectionHeader(at idx: Int, counts: [String: Int]) -> (title: String, count: Int?)? {
        let entry = model.ranked[idx]
        if entry.isTopHit { return ("Top hit", nil) }
        let prevGroup: String? = idx > 0 && !model.ranked[idx - 1].isTopHit ? model.ranked[idx - 1].item.group : nil
        if prevGroup == entry.item.group { return nil }
        return (PaletteBuilder.groupTitle(entry.item.group), counts[entry.item.group])
    }

    private func topHitRow(_ entry: PaletteRankedItem, index: Int) -> some View {
        let selected = index == model.selectedIndex
        let shape = RoundedRectangle(cornerRadius: DS.Radius.md)
        return VStack(alignment: .leading, spacing: DS.Space.s8) {
            HStack(spacing: DS.Space.s8) {
                rowIcon(entry.item)
                Text(highlightedTitle(entry.item.title, hits: entry.hitIndices))
                    .font(ds(DS.TypeRole.body))
                    .foregroundColor(fg)
                    .lineLimit(1)
                    .truncationMode(.tail)
                let subText = entry.viaField ?? [entry.item.kind.kindLabel.lowercased(), entry.item.subtitle].filter { !$0.isEmpty }.joined(separator: " · ")
                if !subText.isEmpty {
                    subtitleText(subText, isTranscript: entry.item.kind == .transcript)
                }
                Spacer(minLength: DS.Space.s4)
                if let label = entry.item.statusLabel, let tone = entry.item.statusTone {
                    statusPill(label: label, tone: tone)
                }
                if entry.item.kind == .transcript && !entry.item.sideNote.isEmpty {
                    Text(entry.item.sideNote)
                        .font(ds(DS.TypeRole.caption))
                        .foregroundColor(faint)
                        .lineLimit(1)
                }
            }
            HStack(spacing: DS.Space.s8) {
                ForEach(entry.item.moves()) { mv in
                    Button {
                        model.execute(mv.target)
                    } label: {
                        HStack(spacing: DS.Space.s4) {
                            Text(mv.label)
                                .font(ds(DS.TypeRole.label))
                            if !mv.shortcut.isEmpty {
                                Text(mv.shortcut)
                                    .font(ds(DS.TypeRole.caption))
                                    .opacity(0.85)
                            }
                        }
                        .foregroundColor(mv.isPrimary ? Color(accentSet.onSolid, dark: isDark) : fg)
                        .padding(.horizontal, DS.Space.s8)
                        .frame(height: DS.Layout.controlHeightSm)
                        .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(mv.isPrimary ? Color(accentSet.solid, dark: isDark) : restBg))
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.leading, DS.Space.s24)
        }
        .padding(.horizontal, DS.Space.s8)
        .padding(.vertical, DS.Space.s8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(shape.fill(selected ? activeBg : restBg))
        .contentShape(shape)
        .onTapGesture { model.execute(entry.item.target) }
        .onHover { over in if over { model.selectedIndex = index } }
    }

    private func resultRow(_ entry: PaletteRankedItem, index: Int) -> some View {
        let selected = index == model.selectedIndex
        let shape = RoundedRectangle(cornerRadius: DS.Radius.sm)
        // Per DESIGN.md §10.15: status shows once per row — under "Needs you" there is no redundant status pill.
        let showPill = entry.item.statusLabel != nil && entry.item.statusTone != nil && entry.item.group != "needs"
        return HStack(spacing: DS.Space.s8) {
            rowIcon(entry.item)
            Text(highlightedTitle(entry.item.title, hits: entry.hitIndices))
                .font(ds(DS.TypeRole.body))
                .foregroundColor(fg)
                .lineLimit(1)
                .truncationMode(.tail)
            let subText = entry.viaField ?? entry.item.subtitle
            if !subText.isEmpty {
                subtitleText(subText, isTranscript: entry.item.kind == .transcript)
            }
            Spacer(minLength: DS.Space.s4)
            if showPill, let label = entry.item.statusLabel, let tone = entry.item.statusTone {
                statusPill(label: label, tone: tone)
            }
            if !entry.item.sideNote.isEmpty {
                Text(entry.item.sideNote)
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(faint)
                    .lineLimit(1)
            }
            if !entry.item.shortcut.isEmpty {
                kbdChip(entry.item.shortcut)
            }
        }
        .padding(.horizontal, DS.Space.s8)
        .frame(height: DS.Layout.controlHeightLg)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(shape.fill(selected ? activeBg : Color.clear))
        .contentShape(shape)
        .onTapGesture { model.execute(entry.item.target) }
        .onHover { over in if over { model.selectedIndex = index } }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(entry.item.spoken)
        .accessibilityAddTraits(selected ? [.isButton, .isSelected] : .isButton)
        .accessibilityAction { model.execute(entry.item.target) }
    }

    private func rowIcon(_ item: PaletteItem) -> some View {
        let tint: Color = item.statusTone?.iconColor ?? dim
        return Image(ds: item.icon, size: iconSize(DS.TypeRole.body.size))
            .foregroundColor(tint)
            .frame(width: DS.Space.s16, alignment: .center)
            .accessibilityHidden(true)
    }

    private func statusPill(label: String, tone: PaletteStatusTone) -> some View {
        HStack(spacing: DS.Space.s4) {
            Image(ds: tone.iconName, size: iconSize(DS.TypeRole.caption.size, scaled: false))
                .accessibilityHidden(true)
            Text(label)
                .font(ds(DS.TypeRole.labelSm))
        }
        .foregroundColor(Color(tone.fgToken, dark: isDark))
        .padding(.horizontal, DS.Space.s8)
        .frame(height: 20)
        .background(RoundedRectangle(cornerRadius: DS.Radius.full).fill(Color(tone.bgToken, dark: isDark)))
    }

    private func kbdChip(_ text: String) -> some View {
        Text(text)
            .font(ds(DS.TypeRole.caption))
            .foregroundColor(dim)
            .padding(.horizontal, DS.Space.s4)
            .padding(.vertical, DS.Space.s2)
            .background(RoundedRectangle(cornerRadius: DS.Radius.xs).strokeBorder(edge, lineWidth: 1))
    }

    private func highlightedTitle(_ title: String, hits: [Int]) -> AttributedString {
        guard !hits.isEmpty else { return AttributedString(title) }
        let at = Set(hits)
        var out = AttributedString()
        for (i, ch) in title.enumerated() {
            var part = AttributedString(String(ch))
            if at.contains(i) { part.font = ds(DS.TypeRole.strong) }
            out += part
        }
        return out
    }

    private func subtitleText(_ text: String, isTranscript: Bool) -> some View {
        let content = (isTranscript && !model.trimmedQuery.isEmpty)
            ? Text(highlightedSnippet(text, query: model.trimmedQuery, boldRole: DS.TypeRole.label))
            : Text(text)
        return content
            .font(ds(DS.TypeRole.label))
            .foregroundColor(dim)
            .lineLimit(1)
            .truncationMode(.tail)
    }

    private func highlightedSnippet(_ text: String, query: String, boldRole: DSType) -> AttributedString {
        var out = AttributedString(text)
        let terms = query.lowercased()
            .components(separatedBy: CharacterSet.alphanumerics.inverted)
            .filter { $0.count >= 2 }
        guard !terms.isEmpty else { return out }
        for term in terms {
            var searchRange = out.startIndex..<out.endIndex
            while let r = out[searchRange].range(of: term, options: [.caseInsensitive, .diacriticInsensitive]) {
                out[r].font = ds(boldRole).weight(.semibold)
                out[r].foregroundColor = fg
                searchRange = r.upperBound..<out.endIndex
            }
        }
        return out
    }

    private var emptyState: some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            if model.scope == .transcript && model.transcriptSearching {
                Text(model.trimmedQuery.isEmpty ? "Loading recent transcripts…" : "Searching transcripts for \"\(model.trimmedQuery)\"…")
                    .font(ds(DS.TypeRole.strong))
                    .foregroundColor(fg)
                Text("Scanning agent sessions across Claude, Codex, Antigravity, OpenCode, Gemini and Pi.")
                    .font(ds(DS.TypeRole.label))
                    .foregroundColor(dim)
            } else if model.scope == .transcript && !model.transcriptFailure.isEmpty {
                Text(model.transcriptFailure)
                    .font(ds(DS.TypeRole.strong))
                    .foregroundColor(fg)
                Text("Check that it's reachable and its Greenlight is up to date, then search again.")
                    .font(ds(DS.TypeRole.label))
                    .foregroundColor(dim)
            } else if model.scope == .transcript {
                Text(model.trimmedQuery.isEmpty ? "No recent transcripts yet." : "No transcript matches for \"\(model.trimmedQuery)\"")
                    .font(ds(DS.TypeRole.strong))
                    .foregroundColor(fg)
                Text(model.trimmedQuery.isEmpty ? "Type a phrase to search across agent transcripts, or press ⇥ to change scope." : "Try fewer words, or press ⇥ to search across All.")
                    .font(ds(DS.TypeRole.label))
                    .foregroundColor(dim)
            } else {
                Text(model.trimmedQuery.isEmpty ? "Nothing here yet." : "No matches for \"\(model.trimmedQuery)\"")
                    .font(ds(DS.TypeRole.strong))
                    .foregroundColor(fg)
                if model.actionsMode {
                    Text("Press ⌫ to return to Jump.")
                        .font(ds(DS.TypeRole.label))
                        .foregroundColor(dim)
                } else if model.canRunDWIM {
                    Text("Press ↵ to run with Greenlight or ask \(look.name) (e.g. \"park the red ones\", \"hold #42\").")
                        .font(ds(DS.TypeRole.label))
                        .foregroundColor(dim)
                        .fixedSize(horizontal: false, vertical: true)
                    Button {
                        model.execute(.dwim(text: model.trimmedQuery))
                    } label: {
                        HStack(spacing: DS.Space.s4) {
                            Image(ds: "sparkles", size: iconSize(DS.TypeRole.label.size))
                                .accessibilityHidden(true)
                            Text("Run \"\(model.trimmedQuery)\"")
                                .font(ds(DS.TypeRole.label))
                                .lineLimit(1)
                                .truncationMode(.tail)
                            kbdChip("↵")
                        }
                        .foregroundColor(fg)
                        .padding(.horizontal, DS.Space.s12)
                        .frame(height: DS.Layout.controlHeightMd)
                        .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(hoverBg))
                    }
                    .buttonStyle(.plain)
                } else if model.scope != .all {
                    Text("Press ⇥ to widen the scope to All.")
                        .font(ds(DS.TypeRole.label))
                        .foregroundColor(dim)
                } else {
                    Text("Type > for actions.")
                        .font(ds(DS.TypeRole.label))
                        .foregroundColor(dim)
                }
            }
        }
        .padding(DS.Space.s16)
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    // MARK: Right preview pane (DESIGN.md §10.15)

    private var previewPane: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: DS.Space.s12) {
                if let item = model.selectedItem?.item {
                    Text(item.previewKind)
                        .font(ds(DS.TypeRole.labelSm))
                        .foregroundColor(dim)

                    if !item.facts.isEmpty {
                        VStack(alignment: .leading, spacing: DS.Space.s4) {
                            ForEach(Array(item.facts.enumerated()), id: \.offset) { _, fact in
                                HStack(alignment: .top, spacing: DS.Space.s8) {
                                    Text(fact.label)
                                        .font(ds(DS.TypeRole.caption))
                                        .foregroundColor(faint)
                                        .frame(width: 68, alignment: .leading)
                                    Text(fact.value)
                                        .font(ds(DS.TypeRole.label))
                                        .foregroundColor(fact.tone.map { Color($0.fgToken, dark: isDark) } ?? fg)
                                        .lineLimit(2)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                            }
                        }
                    }

                    if !item.previewText.isEmpty {
                        VStack(alignment: .leading, spacing: DS.Space.s4) {
                            if !item.previewTitle.isEmpty {
                                Text(item.previewTitle)
                                    .font(ds(DS.TypeRole.labelSm))
                                    .foregroundColor(dim)
                            }
                            if item.previewIsCode {
                                Text(item.previewText)
                                    .font(ds(DS.TypeRole.code, mono: true))
                                    .foregroundColor(fg)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .padding(DS.Space.s8)
                                    .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(sunkenBg))
                                    .fixedSize(horizontal: false, vertical: true)
                            } else if item.kind == .transcript && !model.trimmedQuery.isEmpty {
                                Text(highlightedSnippet(item.previewText, query: model.trimmedQuery, boldRole: DS.TypeRole.bodyCopy))
                                    .font(ds(DS.TypeRole.bodyCopy))
                                    .foregroundColor(dim)
                                    .fixedSize(horizontal: false, vertical: true)
                            } else {
                                Text(item.previewText)
                                    .font(ds(DS.TypeRole.bodyCopy))
                                    .foregroundColor(dim)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        }
                    }
                } else {
                    Text("Select a result to preview its details.")
                        .font(ds(DS.TypeRole.caption))
                        .foregroundColor(faint)
                }
            }
            .padding(DS.Space.s12)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    // MARK: Footer hints

    private var footerBar: some View {
        HStack(spacing: DS.Space.s12) {
            if model.actionsMode {
                let side = model.selectedItem?.item.sideNote ?? ""
                hintPair("↵", side.isEmpty ? "Run" : side)
                Text("Every action lists its shortcut")
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(faint)
                Spacer(minLength: 0)
            } else if let sel = model.selectedItem?.item, sel.kind == .transcript {
                let primaryHint: String = {
                    switch sel.target {
                    case .resumeSession: return "Resume session"
                    case .openCenterPage: return "Open in Center"
                    case let .copyText(_, label): return "Copy \(label)"
                    default: return "Jump"
                    }
                }()
                hintPair("↵", primaryHint)
                if let res = sel.resumeTarget, res != sel.target {
                    hintPair("⌘↵", "Resume session")
                }
                if case .openWorkspace = sel.target {
                    hintPair("⌥↵", "Split right")
                }
                Spacer(minLength: 0)
                Text("Esc clears · Esc again closes")
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(faint)
            } else if !model.trimmedQuery.isEmpty {
                hintPair("↵", model.canRunDWIM ? "Run with Greenlight" : "Jump")
                if !model.canRunDWIM {
                    hintPair("⌥↵", "Split right")
                }
                Spacer(minLength: 0)
                Text("Esc clears · Esc again closes")
                    .font(ds(DS.TypeRole.caption))
                    .foregroundColor(faint)
            } else {
                hintPair("↵", "Jump")
                hintPair("⌘↵", "New set")
                hintPair("⌥↵", "Split right")
                hintPair("⇥", "Scope")
                Spacer(minLength: 0)
                HStack(spacing: DS.Space.s4) {
                    Text("Type")
                        .font(ds(DS.TypeRole.caption))
                        .foregroundColor(faint)
                    kbdChip(">")
                    Text("for actions")
                        .font(ds(DS.TypeRole.caption))
                        .foregroundColor(faint)
                }
            }
        }
        .padding(.horizontal, DS.Space.s12)
        .frame(height: DS.Layout.footerHeight)
    }

    private func hintPair(_ key: String, _ label: String) -> some View {
        HStack(spacing: DS.Space.s4) {
            kbdChip(key)
            Text(label)
                .font(ds(DS.TypeRole.caption))
                .foregroundColor(dim)
        }
    }
}
