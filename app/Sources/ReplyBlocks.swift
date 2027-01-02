import Foundation

// MARK: - Structured Inline Reply Blocks (#1308)

/// Shared metadata persisted with every inline visual block so relaunch, export, expanded Canvas view,
/// and follow-up context all come from the same structured data.
struct ReplyVisualMeta: Codable, Equatable, Sendable {
    var title: String?
    var subtitle: String?
    var unit: String?
    var source: String?
    var observedAt: Date?
    var host: String?
    var partial: Bool = false
    var partialNote: String?
    var note: String?
    var truncated: Bool? = nil
    var truncatedNote: String? = nil

    var hasHeaderMeta: Bool {
        !(title ?? "").isEmpty || !(subtitle ?? "").isEmpty || !(source ?? "").isEmpty || observedAt != nil || partial || truncated == true || !(partialNote ?? "").isEmpty || !(truncatedNote ?? "").isEmpty
    }

    var isIncomplete: Bool {
        partial
            || truncated == true
            || !(partialNote ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            || !(truncatedNote ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    func formattedObservedAt(relativeTo now: Date = Date()) -> String? {
        guard let observedAt else { return nil }
        let cal = Calendar.current
        let fmt = DateFormatter()
        fmt.locale = Locale(identifier: "en_US_POSIX")
        if cal.isDate(observedAt, inSameDayAs: now) {
            fmt.dateFormat = "HH:mm"
            return "Observed \(fmt.string(from: observedAt))"
        }
        fmt.dateFormat = "MMM d, HH:mm"
        return "Observed \(fmt.string(from: observedAt))"
    }
}

/// A fenced code block preserved inline inside a Chief reply.
struct CodeBlock: Codable, Equatable, Sendable {
    var language: String
    var code: String
    var complete: Bool = true
}

/// Filter options for an inline interactive table.
enum TableFilter: String, Codable, Equatable, Sendable, CaseIterable {
    case all
    case needsMe = "needs_me"

    var label: String {
        switch self {
        case .all: return "All"
        case .needsMe: return "Needs me"
        }
    }
}

/// An inline interactive table parsed from a Markdown pipe table or a `stage` table block.
struct TableBlock: Codable, Equatable, Sendable {
    var columns: [String]
    var rows: [[String]]
    var tones: [String] = []       // per-row: "needs" | "bad" | "now" | "ok" | ""
    var details: [String] = []     // optional per-row blocker / supporting detail
    var workspaces: [String?] = [] // optional per-row workspace identifier
    var hosts: [String?] = []      // optional per-row host identity (disambiguates same-named workspaces)
    var meta: ReplyVisualMeta = ReplyVisualMeta()

    func tone(at row: Int) -> String {
        guard row >= 0, row < tones.count else { return "" }
        return tones[row]
    }

    private static let detailColumnKeywords = ["blocker", "reason", "next", "detail", "why", "action", "notes"]

    func detailSource(at row: Int) -> (text: String, columnIndex: Int?) {
        if row >= 0, row < details.count, !details[row].isEmpty { return (details[row], nil) }
        guard row >= 0, row < rows.count else { return ("", nil) }
        // Fallback: if there is a blocker/reason/next/detail column, surface it cleanly.
        for (idx, col) in columns.enumerated() where Self.detailColumnKeywords.contains(where: { col.lowercased().contains($0) }) {
            if idx < rows[row].count, !rows[row][idx].isEmpty { return (rows[row][idx], idx) }
        }
        return ("", nil)
    }

    func detail(at row: Int) -> String { detailSource(at: row).text }

    /// Key-value cell pairs for the row inspector, omitting only the specific column already surfaced in the header or detail text.
    func inspectorPairs(at row: Int, fallbackHost: String? = nil) -> [(String, String)] {
        guard row >= 0, row < rows.count else { return [] }
        let ws = workspace(at: row)
        let rowHost = host(at: row, fallback: fallbackHost)
        let detailSrc = detailSource(at: row)
        let detailTrimmed = unmark(detailSrc.text).trimmingCharacters(in: .whitespacesAndNewlines)
        return rows[row].enumerated().compactMap { idx, raw in
            let val = unmark(raw).trimmingCharacters(in: .whitespacesAndNewlines)
            guard !val.isEmpty else { return nil }
            let col = idx < columns.count ? unmark(columns[idx]) : "Column \(idx + 1)"
            let low = col.lowercased()
            if let ws, val == ws && (low.contains("workspace") || low == "ws" || low == "name") { return nil }
            if let rowHost, val == rowHost && low == "host" { return nil }
            if let srcIdx = detailSrc.columnIndex {
                if idx == srcIdx { return nil }
            } else if !detailTrimmed.isEmpty && val == detailTrimmed && Self.detailColumnKeywords.contains(where: { low.contains($0) }) {
                return nil
            }
            return (col, val)
        }
    }

    func workspace(at row: Int) -> String? {
        if row >= 0, row < workspaces.count, let w = workspaces[row], !w.isEmpty { return w }
        guard row >= 0, row < rows.count else { return nil }
        for (idx, col) in columns.enumerated() {
            let low = col.lowercased()
            if low.contains("workspace") || low == "ws" || low == "name" {
                if idx < rows[row].count {
                    let v = unmark(rows[row][idx]).trimmingCharacters(in: .whitespacesAndNewlines)
                    if !v.isEmpty { return v }
                }
            }
        }
        return nil
    }

    func host(at row: Int, fallback: String? = nil) -> String? {
        if row >= 0, row < hosts.count, let h = hosts[row], !h.isEmpty { return h }
        guard row >= 0, row < rows.count else { return meta.host ?? fallback }
        for (idx, col) in columns.enumerated() where col.lowercased() == "host" {
            if idx < rows[row].count {
                let v = unmark(rows[row][idx]).trimmingCharacters(in: .whitespacesAndNewlines)
                if !v.isEmpty { return v }
            }
        }
        return meta.host ?? fallback
    }

    func rowNeedsUser(_ row: Int) -> Bool {
        if row >= 0, row < tones.count {
            let t = tones[row]
            return t == "needs" || t == "bad"
        }
        guard row >= 0, row < rows.count else { return false }
        let inferred = inferRowTone(cells: rows[row])
        return inferred == "needs" || inferred == "bad"
    }

    var supportsNeedsFilter: Bool {
        rows.indices.contains { rowNeedsUser($0) } && rows.indices.contains { !rowNeedsUser($0) }
    }

    func visibleRowIndices(filter: TableFilter, search: String = "", sortColumn: Int? = nil, ascending: Bool = true) -> [Int] {
        let q = search.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        var idxs = rows.indices.filter { i in
            if filter == .needsMe && !rowNeedsUser(i) { return false }
            if !q.isEmpty {
                let rowHit = rows[i].contains { unmark($0).lowercased().contains(q) }
                let detailHit = detail(at: i).lowercased().contains(q)
                if !rowHit && !detailHit { return false }
            }
            return true
        }
        if let col = sortColumn, col >= 0, col < columns.count {
            let keys: [Int: TableSortKey] = Dictionary(uniqueKeysWithValues: idxs.map { i in
                let raw = col < rows[i].count ? unmark(rows[i][col]).trimmingCharacters(in: .whitespacesAndNewlines) : ""
                return (i, TableSortKey(raw))
            })
            idxs.sort { a, b in
                guard let ka = keys[a], let kb = keys[b] else { return a < b }
                if ka.isEmpty != kb.isEmpty { return !ka.isEmpty }  // empty / Unknown always last, even when descending
                let cmp = ka.compare(to: kb)
                if cmp == .orderedSame { return a < b }
                return ascending ? (cmp == .orderedAscending) : (cmp == .orderedDescending)
            }
        }
        return idxs
    }

    func markdownExport(rowIndices: [Int]? = nil) -> String {
        let idxs = rowIndices ?? Array(rows.indices)
        let esc = { (s: String) in
            s.replacingOccurrences(of: "|", with: "\\|")
                .replacingOccurrences(of: "\r\n", with: " ")
                .replacingOccurrences(of: "\n", with: " ")
        }
        var lines = [String]()
        if let title = meta.title, !title.isEmpty { lines.append("## \(title)"); lines.append("") }
        let colCount = max(columns.count, rows.map(\.count).max() ?? 0)
        guard colCount > 0 else { return lines.joined(separator: "\n") }
        let header = (0..<colCount).map { $0 < columns.count ? esc(columns[$0]) : "" }
        lines.append("| " + header.joined(separator: " | ") + " |")
        lines.append("|" + (0..<colCount).map { _ in "---|" }.joined())
        for i in idxs where rows.indices.contains(i) {
            let cells = (0..<colCount).map { $0 < rows[i].count ? esc(rows[i][$0]) : "" }
            lines.append("| " + cells.joined(separator: " | ") + " |")
        }
        return lines.joined(separator: "\n")
    }

    func csvExport(rowIndices: [Int]? = nil) -> String {
        let idxs = rowIndices ?? Array(rows.indices)
        let colCount = max(columns.count, rows.map(\.count).max() ?? 0)
        guard colCount > 0 else { return "" }
        var out = [String]()
        if !columns.isEmpty {
            out.append((0..<colCount).map { csvEscape($0 < columns.count ? unmark(columns[$0]) : "") }.joined(separator: ","))
        }
        for i in idxs where rows.indices.contains(i) {
            out.append((0..<colCount).map { csvEscape($0 < rows[i].count ? unmark(rows[i][$0]) : "") }.joined(separator: ","))
        }
        return out.joined(separator: "\n")
    }

    func stageSpecDict() -> [String: Any] {
        var o: [String: Any] = [
            "kind": "table",
            "title": meta.title ?? "",
            "columns": columns,
            "rows": rows,
        ]
        if let sub = meta.subtitle, !sub.isEmpty { o["eyebrow"] = sub }
        if !tones.isEmpty { o["tones"] = tones }
        if let note = meta.note, !note.isEmpty { o["note"] = note }
        if let src = meta.source, !src.isEmpty { o["source"] = src }
        if let obs = meta.observedAt { o["observed_at"] = ISO8601DateFormatter().string(from: obs) }
        if meta.partial { o["partial"] = true }
        if let pnote = meta.partialNote, !pnote.isEmpty { o["partial_note"] = pnote }
        if let h = meta.host, !h.isEmpty { o["host"] = h }
        let rowHosts = rows.indices.map { host(at: $0) ?? "" }
        if rowHosts.contains(where: { !$0.isEmpty }) { o["hosts"] = rowHosts }
        return o
    }

    func followUpContext(rowIndex: Int, fallbackHost: String? = nil, sourceId: String? = nil) -> VisualContext? {
        guard rows.indices.contains(rowIndex) else { return nil }
        let row = rows[rowIndex]
        let pairs = (0..<max(columns.count, row.count)).compactMap { i -> String? in
            let v = i < row.count ? unmark(row[i]).trimmingCharacters(in: .whitespacesAndNewlines) : ""
            guard !v.isEmpty else { return nil }
            let k = i < columns.count ? unmark(columns[i]).trimmingCharacters(in: .whitespacesAndNewlines) : "Column \(i + 1)"
            return "\(k): \(v)"
        }
        let ws = workspace(at: rowIndex)
        let resolvedHost = host(at: rowIndex, fallback: fallbackHost)
        let firstVal = ws ?? row.first.map { unmark($0).trimmingCharacters(in: .whitespacesAndNewlines) } ?? "Row \(rowIndex + 1)"
        let det = detail(at: rowIndex)
        var lines = [String]()
        if let title = meta.title, !title.isEmpty { lines.append("From table: \(title)") }
        lines.append("Selected row: " + pairs.joined(separator: " | "))
        if !det.isEmpty && !pairs.contains(where: { $0.contains(det) }) { lines.append("Blocker/detail: \(det)") }
        let srcPrefix = sourceId.map { "\($0)-" } ?? ""
        return VisualContext(
            id: "\(srcPrefix)table-\(meta.title ?? "")-\(rowIndex)-\(firstVal)-\(resolvedHost ?? "")",
            label: resolvedHost.map { "\(firstVal) (\($0))" } ?? firstVal,
            kind: "row",
            summary: lines.joined(separator: "\n"),
            host: resolvedHost,
            workspace: ws,
            observedAt: meta.observedAt
        )
    }
}

/// One data series inside an inline chart. `values` uses `Double?` so missing/unknown observations (`nil`)
/// stay strictly distinct from measured zeros (`0.0`).
struct ChartSeries: Codable, Equatable, Sendable {
    var name: String
    var values: [Double?]
    var color: String?
}

/// A numbered event pin on a line chart (shared with #1302).
struct ChartPin: Codable, Equatable, Sendable {
    var index: Int
    var label: String
    var at: String?
    var detail: String?
}

/// Summary statistics computed strictly over known (non-nil) observations.
struct ChartStats: Equatable, Sendable {
    let knownCount: Int
    let totalCount: Int
    let sum: Double
    let mean: Double?
    let peakIndex: Int?
    let peakValue: Double?

    var unknownCount: Int { max(0, totalCount - knownCount) }

    func summaryText(labels: [String], unit: String?, includeTotal: Bool = true, incomplete: Bool = false) -> String {
        guard knownCount > 0 else {
            return "No measured observations (0 of \(totalCount)\(incomplete ? " displayed" : ""))"
        }
        let tot = formatChartNumber(sum, unit: unit)
        let avg = mean.map { formatChartNumber($0, unit: unit) } ?? "—"
        let totPart: String? = includeTotal
            ? (incomplete ? "Displayed subtotal \(tot)" : (unknownCount > 0 ? "Measured subtotal \(tot)" : "Total \(tot)"))
            : nil
        let avgPart: String = if incomplete {
            unknownCount > 0
                ? "Displayed mean \(avg) across \(knownCount) of \(totalCount) displayed observations"
                : "Displayed mean \(avg)"
        } else {
            unknownCount > 0 ? "Mean \(avg) across \(knownCount) of \(totalCount) observations" : "Mean \(avg)"
        }
        let peakLabel = peakIndex.flatMap { labels.indices.contains($0) ? labels[$0] : nil }
        let peakPart = peakLabel.map { incomplete ? "Displayed peak \($0)" : "Peak \($0)" }
        return [totPart, avgPart, peakPart].compactMap { $0 }.joined(separator: " · ")
    }
}

/// Derived layout parameters for a native bar chart (shared by rendering and tests).
struct ChartBarLayout: Equatable, Sendable {
    let multi: Bool
    let hasNegative: Bool
    let isStacked: Bool
    let maxAbs: Double
}

/// Derived row summary for a native bar chart row (shared by rendering, VoiceOver, and tests).
struct ChartBarRowSummary: Equatable, Sendable {
    let values: [Double?]
    let formattedValues: [String]
    let knownCount: Int
    let hasMissing: Bool
    let valueText: String
    let accessibilityLabel: String
}

/// An inline interactive chart (`bar`, `line`, or `pie`) parsed from a `stage` chart block.
struct ChartBlock: Codable, Equatable, Sendable {
    var kind: String // "bar" | "line" | "pie"
    var labels: [String]
    var series: [ChartSeries]
    var stacked: Bool = false
    var limit: Double? = nil
    var limitLabel: String? = nil
    var limitTone: String? = nil
    var minValue: Double? = nil
    var maxValue: Double? = nil
    var pins: [ChartPin] = []
    var evidence: [String?] = []       // per-label observed evidence
    var inferredCauses: [String?] = [] // per-label inferred cause (shown separately from observations)
    var meta: ReplyVisualMeta = ReplyVisualMeta()

    func barLayout() -> ChartBarLayout {
        let multi = series.count > 1
        let hasNegative = series.contains { $0.values.contains { ($0 ?? 0) < 0 } }
        let isStacked = multi && stacked && !hasNegative  // below zero there's nothing to stack on: fall back to grouped bars
        let maxAbs: Double = {
            if isStacked {
                let rowSums = labels.indices.map { j in
                    series.compactMap { j < $0.values.count ? $0.values[j] : nil }.reduce(0, +)
                }
                return max(1e-9, rowSums.max() ?? 1)
            }
            return max(1e-9, series.flatMap(\.values).compactMap { $0 }.map(abs).max() ?? 1)
        }()
        return ChartBarLayout(multi: multi, hasNegative: hasNegative, isStacked: isStacked, maxAbs: maxAbs)
    }

    func barRowSummary(at idx: Int, layout: ChartBarLayout? = nil) -> ChartBarRowSummary {
        let l = layout ?? barLayout()
        let lbl = idx >= 0 && idx < labels.count ? labels[idx] : ""
        let rowVals = series.map { idx >= 0 && idx < $0.values.count ? $0.values[idx] : nil }
        let formattedValues = rowVals.map { $0.map { formatChartNumber($0, unit: meta.unit) } ?? "Unknown" }
        let known = rowVals.compactMap { $0 }
        let hasMissing = known.count < rowVals.count
        let valueText: String
        let a11y: String
        if !l.multi {
            valueText = formattedValues.first ?? "Unknown"
            a11y = "\(lbl): \(valueText)"
        } else if l.isStacked {
            if known.isEmpty {
                valueText = "Unknown"
                a11y = "\(lbl): Unknown"
            } else {
                let sumStr = formatChartNumber(known.reduce(0, +), unit: meta.unit)
                valueText = hasMissing ? "\(sumStr) + ?" : sumStr
                a11y = hasMissing ? "\(lbl): \(sumStr) plus Unknown" : "\(lbl): \(sumStr)"
            }
        } else {
            let parts = series.enumerated().map { si, s in
                let name = s.name.isEmpty ? "Series \(si + 1)" : s.name
                let fmt = si < formattedValues.count ? formattedValues[si] : "Unknown"
                return "\(name) \(fmt)"
            }
            valueText = parts.joined(separator: ", ")
            a11y = "\(lbl): \(valueText)"
        }
        return ChartBarRowSummary(
            values: rowVals,
            formattedValues: formattedValues,
            knownCount: known.count,
            hasMissing: hasMissing,
            valueText: valueText,
            accessibilityLabel: a11y
        )
    }

    func stats(seriesIndex: Int = 0) -> ChartStats {
        let vals = series.indices.contains(seriesIndex) ? series[seriesIndex].values : []
        let total = max(labels.count, vals.count)
        var known = 0, sum = 0.0
        var peakIdx: Int? = nil, peakVal = -Double.infinity
        for i in 0..<total {
            guard i < vals.count, let v = vals[i], v.isFinite else { continue }
            known += 1
            sum += v
            if v > peakVal { peakVal = v; peakIdx = i }
        }
        return ChartStats(
            knownCount: known,
            totalCount: total,
            sum: sum,
            mean: known > 0 ? sum / Double(known) : nil,
            peakIndex: peakIdx,
            peakValue: peakIdx != nil ? peakVal : nil
        )
    }

    func observedEvidence(at index: Int) -> String? {
        guard index >= 0, index < evidence.count, let s = evidence[index]?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty else { return nil }
        return s
    }

    func inferredCause(at index: Int) -> String? {
        guard index >= 0, index < inferredCauses.count, let s = inferredCauses[index]?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty else { return nil }
        return s
    }

    func pointInspectorValues(at index: Int) -> [(name: String, text: String, isUnknown: Bool)] {
        series.map { s in
            let v = (index >= 0 && index < s.values.count) ? s.values[index] : nil
            if let v, v.isFinite {
                return (s.name, formatExactChartNumber(v, unit: meta.unit), false)
            }
            return (s.name, "Unknown (no measurement)", true)
        }
    }

    /// Converts the chart into an equivalent `TableBlock` with identical row indices so Chart ↔ Table switching preserves selection.
    func asTableBlock(rawNumbers: Bool = false) -> TableBlock {
        var cols = ["Label"]
        if series.count <= 1 {
            let vCol = series.first.flatMap { $0.name.isEmpty ? nil : $0.name } ?? "Value"
            cols.append(meta.unit.map { $0.isEmpty ? vCol : "\(vCol) (\($0))" } ?? vCol)
        } else {
            cols.append(contentsOf: series.enumerated().map { i, s in
                let base = s.name.isEmpty ? "Series \(i + 1)" : s.name
                if rawNumbers, let u = meta.unit?.trimmingCharacters(in: .whitespacesAndNewlines), !u.isEmpty {
                    return "\(base) (\(u))"
                }
                return base
            })
        }
        let hasEv = evidence.contains { !($0 ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
        let hasInf = inferredCauses.contains { !($0 ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
        if hasEv { cols.append("Observed") }
        if hasInf { cols.append("Inferred cause") }
        let rows: [[String]] = labels.indices.map { j in
            var r = [labels[j]]
            if series.isEmpty {
                r.append("Unknown")
            } else {
                for s in series {
                    let v = j < s.values.count ? s.values[j] : nil
                    if rawNumbers {
                        r.append(v.map(formatRawChartNumber) ?? "Unknown")
                    } else {
                        r.append(v.map { formatExactChartNumber($0, unit: meta.unit) } ?? "Unknown")
                    }
                }
            }
            if hasEv { r.append(observedEvidence(at: j) ?? "—") }
            if hasInf { r.append(inferredCause(at: j) ?? "—") }
            return r
        }
        return TableBlock(columns: cols, rows: rows, meta: meta)
    }

    func markdownExport() -> String {
        var lines = [asTableBlock(rawNumbers: true).markdownExport()]
        if series.count == 1 {
            lines.append("")
            lines.append("_" + stats().summaryText(labels: labels, unit: meta.unit, includeTotal: kind == "bar", incomplete: meta.isIncomplete) + "_")
        }
        return lines.joined(separator: "\n")
    }

    /// Footer text combining computed coverage/mean summary with any chart note so notes never hide measured stats (#1308).
    func footerText() -> String {
        let summary: String
        if series.count > 1 {
            summary = series.enumerated().map { si, s in
                let st = stats(seriesIndex: si)
                let name = s.name.isEmpty ? "Series \(si + 1)" : s.name
                return "\(name): \(st.summaryText(labels: labels, unit: meta.unit, includeTotal: kind == "bar", incomplete: meta.isIncomplete))"
            }.joined(separator: "  |  ")
        } else {
            summary = stats().summaryText(labels: labels, unit: meta.unit, includeTotal: kind == "bar", incomplete: meta.isIncomplete)
        }
        if let note = meta.note?.trimmingCharacters(in: .whitespacesAndNewlines), !note.isEmpty {
            return "\(summary)\n\(note)"
        }
        return summary
    }

    func csvExport() -> String { asTableBlock(rawNumbers: true).csvExport() }

    /// Validated Y-axis bounds for line charts: honors explicit min/max when they enclose all measured values and any limit,
    /// and widens automatically so out-of-range measurements are never clipped.
    func lineAxisBounds() -> (lo: Double, hi: Double) {
        var measured = series.flatMap(\.values).compactMap { $0 }.filter(\.isFinite)
        if let lim = limit, lim.isFinite { measured.append(lim) }
        let dataMin = measured.min()
        let dataMax = measured.max()
        let lo: Double = {
            if let explicitLo = minValue, explicitLo.isFinite {
                return dataMin.map { min(explicitLo, $0) } ?? explicitLo
            }
            return min(0, dataMin ?? 0)
        }()
        let baseHi = max(dataMax ?? (lo < 0 ? 0 : lo + 1), lo < 0 ? 0 : lo)
        let rawHi: Double = {
            if let explicitHi = maxValue, explicitHi.isFinite, explicitHi > lo {
                return dataMax.map { max(explicitHi, $0) } ?? explicitHi
            }
            return baseHi
        }()
        let hi = rawHi > lo ? rawHi : lo + 1
        return (lo, hi)
    }

    func stageChartDict() -> [String: Any] {
        var o: [String: Any] = [
            "chart": kind,
            "title": meta.title ?? "",
            "labels": labels,
            "series": series.map { s -> [String: Any] in
                var d: [String: Any] = [
                    "name": s.name,
                    "values": s.values.map { $0.map { $0 as Any } ?? NSNull() },
                ]
                if let c = s.color, !c.isEmpty { d["color"] = c }
                return d
            },
        ]
        if let sub = meta.subtitle, !sub.isEmpty { o["sub"] = sub }
        if let u = meta.unit, !u.isEmpty { o["unit"] = u }
        if stacked { o["stacked"] = true }
        if let lim = limit { o["limit"] = lim }
        if let ll = limitLabel, !ll.isEmpty { o["limitLabel"] = ll }
        if let lt = limitTone, !lt.isEmpty { o["limitTone"] = lt }
        if let lo = minValue { o["min"] = lo }
        if let hi = maxValue { o["max"] = hi }
        if !pins.isEmpty {
            o["pins"] = pins.map { p -> [String: Any] in
                var d: [String: Any] = ["index": p.index, "label": p.label]
                if let at = p.at, !at.isEmpty { d["at"] = at }
                if let detail = p.detail, !detail.isEmpty { d["detail"] = detail }
                return d
            }
        }
        if let src = meta.source, !src.isEmpty { o["source"] = src }
        if let obs = meta.observedAt { o["observed_at"] = ISO8601DateFormatter().string(from: obs) }
        if meta.partial { o["partial"] = true }
        if let pnote = meta.partialNote, !pnote.isEmpty { o["partial_note"] = pnote }
        if meta.truncated == true { o["truncated"] = true }
        if let tnote = meta.truncatedNote, !tnote.isEmpty { o["truncated_note"] = tnote }
        if let note = meta.note, !note.isEmpty { o["note"] = note }
        return o
    }

    func followUpContext(labelIndex: Int, fallbackHost: String? = nil, sourceId: String? = nil) -> VisualContext? {
        guard labels.indices.contains(labelIndex) else { return nil }
        let lbl = labels[labelIndex]
        let rawVals = series.map { s -> String in
            let v = labelIndex < s.values.count ? s.values[labelIndex] : nil
            let formatted = v.map { formatExactChartNumber($0, unit: meta.unit) } ?? "Unknown"
            return s.name.isEmpty ? formatted : "\(s.name): \(formatted)"
        }.joined(separator: ", ")
        var lines = [String]()
        if let title = meta.title, !title.isEmpty { lines.append("From chart: \(title)") }
        lines.append("Selected point: \(lbl) — \(rawVals)")
        if let ev = observedEvidence(at: labelIndex) { lines.append("Observed: \(ev)") }
        if let inf = inferredCause(at: labelIndex) { lines.append("Inferred cause: \(inf)") }
        let resolvedHost = meta.host ?? fallbackHost
        let srcPrefix = sourceId.map { "\($0)-" } ?? ""
        return VisualContext(
            id: "\(srcPrefix)chart-\(meta.title ?? "")-\(labelIndex)-\(lbl)-\(resolvedHost ?? "")",
            label: "\(lbl) · \(rawVals)",
            kind: "point",
            summary: lines.joined(separator: "\n"),
            host: resolvedHost,
            workspace: nil,
            observedAt: meta.observedAt
        )
    }
}

/// One phase or event entry in an inline timeline.
struct TimelineEntry: Codable, Equatable, Sendable {
    var at: String
    var label: String
    var detail: String = ""
    var tone: String = ""
    var durationMinutes: Double? = nil
    var durationLabel: String? = nil
    var events: [String] = [] // bounding events revealed on selection
}

/// Proportional segment widths and spacing for a timeline strip that fits inside `totalWidth` without clipping.
struct TimelineSegmentLayout: Equatable, Sendable {
    let gap: Double
    let widths: [Double]
}

/// An inline interactive timeline with optional proportional phase bar.
struct TimelineBlock: Codable, Equatable, Sendable {
    var items: [TimelineEntry]
    var totalDurationLabel: String? = nil
    var meta: ReplyVisualMeta = ReplyVisualMeta()

    var totalDurationMinutes: Double {
        items.compactMap(\.durationMinutes).filter { $0.isFinite && $0 > 0 }.reduce(0, +)
    }

    /// Count of items with a finite non-negative measured duration (0 counts as measured; nil is unknown).
    var measuredDurationCount: Int {
        items.compactMap(\.durationMinutes).filter { $0.isFinite && $0 >= 0 }.count
    }

    private var isPartialData: Bool {
        meta.partial || !(meta.partialNote?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true)
    }

    /// True when every item has a measured duration and the timeline is not marked partial/truncated.
    var hasCompleteDurations: Bool {
        !items.isEmpty && measuredDurationCount == items.count && !isPartialData
    }

    /// Fallback heading when no explicit title is set: reserves an unqualified duration for complete data,
    /// and qualifies measured subtotals and coverage when any phase duration is unknown or the timeline is partial.
    var fallbackTitle: String {
        if let explicit = totalDurationLabel?.trimmingCharacters(in: .whitespacesAndNewlines), !explicit.isEmpty {
            return "Timeline · \(explicit)"
        }
        let tot = totalDurationMinutes
        guard tot > 0 else { return "Timeline" }
        let dur = formatDurationMinutes(tot)
        if hasCompleteDurations {
            return "Timeline · \(dur)"
        }
        let measured = measuredDurationCount
        if measured < items.count {
            let scope = isPartialData ? "shown" : "phases"
            return "Timeline · \(dur) measured (\(measured) of \(items.count) \(scope))"
        }
        return "Timeline · \(dur) measured (partial)"
    }

    var hasProportionalPhases: Bool {
        items.compactMap(\.durationMinutes).filter { $0.isFinite && $0 > 0 }.count >= 2 && totalDurationMinutes > 0
    }

    var longestPhaseIndex: Int? {
        var best: Int? = nil, bestDur = 0.0
        for (i, it) in items.enumerated() {
            if let d = it.durationMinutes, d > bestDur { bestDur = d; best = i }
        }
        return best
    }

    /// Allocates proportional segment widths and gap that fit strictly inside `totalWidth`.
    /// Short segments receive a clickable floor up to `preferredMinWidth` (capped at half the available
    /// budget per segment so crowded, skewed timelines preserve proportionality), and remaining width
    /// is redistributed proportionally across longer segments so nothing clips.
    func segmentLayout(totalWidth: Double, preferredGap: Double = 2, preferredMinWidth: Double = 8) -> TimelineSegmentLayout {
        let posIndices = items.indices.filter {
            guard let d = items[$0].durationMinutes else { return false }
            return d.isFinite && d > 0
        }
        let n = posIndices.count
        var widths = Array(repeating: 0.0, count: items.count)
        guard n > 0, totalWidth.isFinite, totalWidth > 0 else {
            return TimelineSegmentLayout(gap: 0, widths: widths)
        }
        let safePrefGap = max(0, preferredGap)
        let gap: Double = n > 1 ? min(safePrefGap, max(0, (totalWidth - Double(n)) / Double(n - 1))) : 0
        let avail = max(0, totalWidth - Double(max(0, n - 1)) * gap)
        let minW = min(max(0, preferredMinWidth), (avail * 0.5) / Double(n))

        var remaining = posIndices
        var remainingWidth = avail
        while !remaining.isEmpty {
            let remDur = remaining.reduce(0.0) { $0 + (items[$1].durationMinutes ?? 0) }
            guard remDur > 0 else {
                let share = remainingWidth / Double(remaining.count)
                for idx in remaining { widths[idx] = share }
                break
            }
            var pinnedCount = 0
            var nextRemaining = [Int]()
            nextRemaining.reserveCapacity(remaining.count)
            for idx in remaining {
                let d = items[idx].durationMinutes ?? 0
                if remainingWidth * (d / remDur) < minW {
                    widths[idx] = minW
                    pinnedCount += 1
                } else {
                    nextRemaining.append(idx)
                }
            }
            if pinnedCount == 0 {
                for idx in remaining {
                    let d = items[idx].durationMinutes ?? 0
                    widths[idx] = remainingWidth * (d / remDur)
                }
                break
            }
            remainingWidth = max(0, remainingWidth - Double(pinnedCount) * minW)
            remaining = nextRemaining
        }

        return TimelineSegmentLayout(gap: gap, widths: widths)
    }

    func markdownExport() -> String {
        var lines = [String]()
        if let title = meta.title, !title.isEmpty { lines.append("## \(title)"); lines.append("") }
        for it in items {
            let dur = it.durationLabel ?? it.durationMinutes.map(formatDurationMinutes)
            let bits = [it.at.isEmpty ? nil : it.at, dur, it.detail.isEmpty ? nil : it.detail].compactMap { $0 }.joined(separator: " · ")
            lines.append("- **\(it.label)**" + (bits.isEmpty ? "" : " — \(bits)"))
            for ev in it.events { lines.append("  - \(ev)") }
        }
        return lines.joined(separator: "\n")
    }

    func stageSpecDict() -> [String: Any] {
        var o: [String: Any] = [
            "kind": "timeline",
            "title": meta.title ?? "",
            "items": items.map { it -> [String: Any] in
                var d: [String: Any] = ["at": it.at, "label": it.label, "detail": it.detail]
                if !it.tone.isEmpty { d["tone"] = it.tone }
                if let dur = it.durationMinutes { d["duration_min"] = dur }
                return d
            },
        ]
        if let sub = meta.subtitle, !sub.isEmpty { o["eyebrow"] = sub }
        if let note = meta.note, !note.isEmpty { o["note"] = note }
        if let src = meta.source, !src.isEmpty { o["source"] = src }
        if let obs = meta.observedAt { o["observed_at"] = ISO8601DateFormatter().string(from: obs) }
        if meta.partial { o["partial"] = true }
        if let pnote = meta.partialNote, !pnote.isEmpty { o["partial_note"] = pnote }
        return o
    }

    func followUpContext(itemIndex: Int, fallbackHost: String? = nil, sourceId: String? = nil) -> VisualContext? {
        guard items.indices.contains(itemIndex) else { return nil }
        let it = items[itemIndex]
        let dur = it.durationLabel ?? it.durationMinutes.map(formatDurationMinutes)
        var lines = [String]()
        if let title = meta.title, !title.isEmpty { lines.append("From timeline: \(title)") }
        lines.append("Selected phase: \(it.label)" + (dur.map { " (\($0))" } ?? "") + (it.at.isEmpty ? "" : " at \(it.at)"))
        if !it.detail.isEmpty { lines.append("Detail: \(it.detail)") }
        if !it.events.isEmpty { lines.append("Bounding events: " + it.events.joined(separator: " → ")) }
        let chip = [it.label, dur].compactMap { $0 }.joined(separator: " · ")
        let resolvedHost = meta.host ?? fallbackHost
        let srcPrefix = sourceId.map { "\($0)-" } ?? ""
        return VisualContext(
            id: "\(srcPrefix)timeline-\(meta.title ?? "")-\(itemIndex)-\(it.label)-\(resolvedHost ?? "")",
            label: chip,
            kind: "phase",
            summary: lines.joined(separator: "\n"),
            host: resolvedHost,
            workspace: nil,
            observedAt: meta.observedAt
        )
    }
}

/// One node/item in a flow, lifecycle, list, steps, stat, compare, or quote card.
struct CardBlockItem: Codable, Equatable, Sendable {
    var label: String
    var detail: String = ""
    var tone: String = ""
    var state: String = "" // for lifecycle: "done" | "now" | "todo"
}

struct DiffBlockFile: Codable, Equatable, Sendable {
    var path: String
    var add: Int
    var del: Int
}

struct DiffBlockLine: Codable, Equatable, Sendable {
    var kind: String // "+" | "-" | " " | "@"
    var text: String
}

/// An inline flow / lifecycle / diff / list / steps / stat / compare / quote card.
struct CardBlock: Codable, Equatable, Sendable {
    var kind: String // "flow" | "lifecycle" | "diff" | "list" | "steps" | "stat" | "compare" | "quote"
    var stat: String? = nil
    var items: [CardBlockItem] = []
    var diffFiles: [DiffBlockFile] = []
    var diffLines: [DiffBlockLine] = []
    var rawSource: String = ""
    var meta: ReplyVisualMeta = ReplyVisualMeta()

    var isDiagramLike: Bool { kind == "flow" || kind == "lifecycle" }

    func outlineText() -> String {
        var lines = [String]()
        if let title = meta.title, !title.isEmpty { lines.append(title) }
        for (i, it) in items.enumerated() {
            let st = it.state.isEmpty ? "" : " [\(it.state)]"
            let det = it.detail.isEmpty ? "" : " — \(it.detail)"
            lines.append("\(i + 1). \(it.label)\(st)\(det)")
        }
        return lines.joined(separator: "\n")
    }

    func stageSpecDict() -> [String: Any] {
        var o: [String: Any] = ["kind": kind, "title": meta.title ?? ""]
        if let sub = meta.subtitle, !sub.isEmpty { o["eyebrow"] = sub }
        if let stat, !stat.isEmpty { o["stat"] = stat }
        if kind == "lifecycle" {
            o["stages"] = items.map { ["label": $0.label, "state": $0.state.isEmpty ? "todo" : $0.state, "detail": $0.detail, "tone": $0.tone] }
        } else if kind == "diff" {
            o["files"] = diffFiles.map { ["path": $0.path, "add": $0.add, "del": $0.del] as [String: Any] }
            o["lines"] = diffLines.map { ["t": $0.kind, "s": $0.text] }
        } else {
            o["items"] = items.map { ["label": $0.label, "detail": $0.detail, "tone": $0.tone] }
        }
        if let src = meta.source, !src.isEmpty { o["source"] = src }
        if let obs = meta.observedAt { o["observed_at"] = ISO8601DateFormatter().string(from: obs) }
        if meta.partial { o["partial"] = true }
        if let pnote = meta.partialNote, !pnote.isEmpty { o["partial_note"] = pnote }
        if meta.truncated == true { o["truncated"] = true }
        if let tnote = meta.truncatedNote, !tnote.isEmpty { o["truncated_note"] = tnote }
        if let note = meta.note, !note.isEmpty { o["note"] = note }
        return o
    }

    func followUpContext(itemIndex: Int?, fallbackHost: String? = nil, sourceId: String? = nil) -> VisualContext {
        let picked = itemIndex.flatMap { items.indices.contains($0) ? items[$0] : nil }
        let label = picked?.label ?? meta.title ?? kind
        var lines = [String]()
        if let title = meta.title, !title.isEmpty { lines.append("From \(kind): \(title)") }
        if let picked {
            lines.append("Selected item: \(picked.label)" + (picked.detail.isEmpty ? "" : " — \(picked.detail)"))
        } else {
            lines.append(outlineText())
        }
        let resolvedHost = meta.host ?? fallbackHost
        let srcPrefix = sourceId.map { "\($0)-" } ?? ""
        return VisualContext(
            id: "\(srcPrefix)card-\(kind)-\(meta.title ?? "")-\(itemIndex ?? -1)-\(label)-\(resolvedHost ?? "")",
            label: label,
            kind: "item",
            summary: lines.joined(separator: "\n"),
            host: resolvedHost,
            workspace: nil,
            observedAt: meta.observedAt
        )
    }
}

/// Graceful fallback for malformed, interrupted, or HTML stage blocks (never spawns a WebView per message).
struct FallbackBlock: Codable, Equatable, Sendable {
    var title: String
    var lines: [String]
    var reason: String
    var rawSource: String
    var isHTML: Bool = false
    var meta: ReplyVisualMeta = ReplyVisualMeta()
}

/// One ordered block inside a Chief chat reply.
enum ReplyBlock: Codable, Equatable, Identifiable, Sendable {
    case prose(id: String, text: String)
    case code(id: String, block: CodeBlock)
    case table(id: String, block: TableBlock)
    case chart(id: String, block: ChartBlock)
    case timeline(id: String, block: TimelineBlock)
    case card(id: String, block: CardBlock)
    case fallback(id: String, block: FallbackBlock)
    case streamingPlaceholder(id: String, label: String)

    var id: String {
        switch self {
        case .prose(let id, _), .code(let id, _), .table(let id, _), .chart(let id, _),
             .timeline(let id, _), .card(let id, _), .fallback(let id, _), .streamingPlaceholder(let id, _):
            return id
        }
    }

    var isVisual: Bool {
        switch self {
        case .prose, .streamingPlaceholder: return false
        case .code, .table, .chart, .timeline, .card, .fallback: return true
        }
    }

    var isStructured: Bool {
        switch self {
        case .prose: return false
        case .code, .table, .chart, .timeline, .card, .fallback, .streamingPlaceholder: return true
        }
    }

    /// Converts this block into a `(f, arg)` payload for the shared `Canvas` / `CanvasPopout` (`app/stage.html`),
    /// reusing the exact same structured data and preserving the handler-free, sandboxed stage.
    func stageCallPayload() -> (f: String, arg: Any)? {
        switch self {
        case .prose, .streamingPlaceholder:
            return nil
        case .code(_, let c):
            let fence = fencedCodeMarkdown(code: c.code, language: c.language)
            return ("stage.text", ["lead": "", "md": fence])
        case .table(_, let t):
            return ("stage.spec", t.stageSpecDict())
        case .chart(_, let ch):
            return ("stage.chart", ch.stageChartDict())
        case .timeline(_, let tl):
            return ("stage.spec", tl.stageSpecDict())
        case .card(_, let card):
            return ("stage.spec", card.stageSpecDict())
        case .fallback(_, let fb):
            if fb.isHTML { return ("stage.html", fb.rawSource) }
            let spec: [String: Any] = [
                "title": fb.title,
                "kind": "list",
                "items": fb.lines.map { ["label": $0, "detail": ""] },
            ]
            return ("stage.spec", spec)
        }
    }
}

/// Wraps code in a backtick fence longer than any consecutive backtick run inside `code`
/// so nested fenced code blocks expand intact as a single preformatted block.
func fencedCodeMarkdown(code: String, language: String) -> String {
    var maxRun = 0
    var cur = 0
    for ch in code {
        if ch == "`" {
            cur += 1
            if cur > maxRun { maxRun = cur }
        } else {
            cur = 0
        }
    }
    let ticks = String(repeating: "`", count: max(3, maxRun + 1))
    let safeLang = language.filter { $0 != "`" && $0 != "\n" && $0 != "\r" }
    return "\(ticks)\(safeLang)\n\(code)\n\(ticks)"
}

/// An editable follow-up context chip attached to the composer when the user clicks "Ask about this"
/// on a selected table row, chart point, timeline phase, diagram item, or text excerpt.
/// Never sends or executes automatically, and preserves the user's draft.
struct VisualContext: Identifiable, Equatable, Codable, Sendable {
    let id: String
    let label: String
    let kind: String      // "row" | "point" | "phase" | "item" | "excerpt"
    let summary: String
    var host: String? = nil
    var workspace: String? = nil
    var observedAt: Date? = nil

    static func renderedPlainText(_ raw: String) -> String {
        MDText.parseBlocks(raw)
            .map { String(md($0.text).characters) }
            .joined(separator: " ")
            .split(whereSeparator: \.isWhitespace)
            .joined(separator: " ")
    }

    static func forExcerpt(_ text: String, host: String? = nil, observedAt: Date? = nil, sourceId: String? = nil, isMarkdown: Bool = true) -> VisualContext {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let plainCollapsed = trimmed.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        let labelBase: String
        if isMarkdown {
            let rendered = renderedPlainText(trimmed)
            labelBase = rendered.isEmpty ? plainCollapsed : rendered
        } else {
            labelBase = plainCollapsed
        }
        let short = labelBase.count > 42 ? String(labelBase.prefix(41)) + "…" : labelBase
        let hash = stableFNV64Hex(trimmed)
        let srcPrefix = sourceId.map { "\($0)-" } ?? ""
        return VisualContext(
            id: "\(srcPrefix)excerpt-\(hash)-\(host ?? "")",
            label: "“\(short)”",
            kind: "excerpt",
            summary: "Quoted excerpt from reply:\n\(trimmed)",
            host: host,
            workspace: nil,
            observedAt: observedAt
        )
    }

    func promptBlock() -> String {
        func sanitize(_ s: String) -> String {
            s.replacingOccurrences(of: "[End attached visual context]", with: "(End attached visual context)", options: [.caseInsensitive])
        }
        var metaBits = [String]()
        if let host, !host.isEmpty { metaBits.append("host: \(sanitize(host))") }
        if let workspace, !workspace.isEmpty { metaBits.append("workspace: \(sanitize(workspace))") }
        if let observedAt {
            let iso = ISO8601DateFormatter().string(from: observedAt)
            metaBits.append("observed_at: \(iso)")
        }
        var out = "[Selected \(kind)"
        if !metaBits.isEmpty { out += " (\(metaBits.joined(separator: ", ")))" }
        out += "]\n\(sanitize(summary))"
        return out
    }
}

// MARK: - Formatting, Parsing & Comparison Helpers

private func stableFNV64Hex(_ s: String) -> String {
    var h: UInt64 = 14_695_981_039_346_656_037
    for b in s.utf8 {
        h ^= UInt64(b)
        h &*= 1_099_511_628_211
    }
    return String(h, radix: 16)
}

func formatRawChartNumber(_ v: Double) -> String {
    guard v.isFinite else { return "Unknown" }
    let clean = v == 0 ? 0.0 : v  // normalize -0.0 without zeroing small non-zero values
    if clean.rounded() == clean && abs(clean) < 1e15 {
        return String(Int64(clean))
    }
    return String(clean)
}

func formatExactChartNumber(_ v: Double, unit: String? = nil) -> String {
    guard v.isFinite else { return "Unknown" }
    let num = formatRawChartNumber(v)
    guard let u = unit?.trimmingCharacters(in: .whitespacesAndNewlines), !u.isEmpty else { return num }
    return u == "%" ? "\(num)%" : "\(num) \(u)"
}

func formatChartNumber(_ v: Double, unit: String? = nil) -> String {
    guard v.isFinite else { return "Unknown" }
    let clean = v == 0 ? 0.0 : v  // never "-0", preserve small non-zero measurements like 0.04
    let num: String
    if clean.rounded() == clean && abs(clean) < 10_000 {
        num = String(Int64(clean))
    } else if abs(clean) >= 1_000_000 {
        num = String(format: "%.1fM", clean / 1_000_000)
    } else if abs(clean) >= 10_000 {
        num = String(format: "%.1fk", clean / 1_000)
    } else if abs(clean) > 0 && abs(clean) < 0.001 {
        num = String(format: "%.2g", clean)
    } else if abs(clean) > 0 && abs(clean) < 0.1 {
        let s = String(format: "%.3f", clean)
        var trimmed = s
        while trimmed.hasSuffix("0") { trimmed.removeLast() }
        if trimmed.hasSuffix(".") { trimmed.removeLast() }
        num = trimmed == "-0" ? "0" : trimmed
    } else {
        let s = String(format: "%.1f", clean)
        let trimmed = s.hasSuffix(".0") ? String(s.dropLast(2)) : s
        num = trimmed == "-0" ? "0" : trimmed
    }
    guard let u = unit?.trimmingCharacters(in: .whitespacesAndNewlines), !u.isEmpty else { return num }
    return u == "%" ? "\(num)%" : "\(num) \(u)"
}

func formatDurationMinutes(_ minutes: Double) -> String {
    guard minutes.isFinite else { return "—" }
    if minutes <= 0 { return "0s" }
    if minutes < 1 {
        let secs = Int((minutes * 60).rounded())
        return "\(max(0, secs))s"
    }
    if minutes > 1e8 { return ">100M m" }
    let rounded = Int64(minutes.rounded())
    if rounded < 60 { return "\(rounded)m" }
    let h = rounded / 60, m = rounded % 60
    return m == 0 ? "\(h)h" : "\(h)h \(m)m"
}

func csvEscape(_ raw: String) -> String {
    var s = raw
    // Neutralize spreadsheet formula prefixes while preserving plain negative/positive numbers.
    if let first = s.first {
        let isFormulaPrefix = (first == "=" || first == "@" || first == "\t" || first == "\r")
            || ((first == "+" || first == "-") && Double(s.trimmingCharacters(in: .whitespacesAndNewlines)) == nil)
        if isFormulaPrefix { s = "'" + s }
    }
    if s.contains(",") || s.contains("\"") || s.unicodeScalars.contains(where: { $0 == "\n" || $0 == "\r" }) {
        return "\"" + s.replacingOccurrences(of: "\"", with: "\"\"") + "\""
    }
    return s
}

/// Linear-time parser for human age/duration strings ("45s", "12m", "2h 15m", "3d", "47 min", "just now") to seconds.
func parseDurationSeconds(_ raw: String) -> Double? {
    let t = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if t.isEmpty || t.count > 64 || t == "—" || t == "-" || t == "unknown" || t == "n/a" { return nil }
    if t == "now" || t == "just now" { return 0 }
    let chars = Array(t)
    var i = 0, total = 0.0, matched = 0
    while i < chars.count {
        while i < chars.count && (chars[i].isWhitespace || chars[i] == ",") { i += 1 }
        if i >= chars.count { break }
        // Optional trailing "ago"
        if matched > 0, i + 3 <= chars.count, String(chars[i..<(i + 3)]) == "ago" {
            i += 3
            while i < chars.count && chars[i].isWhitespace { i += 1 }
            return i == chars.count ? total : nil
        }
        // Parse number: digits with optional single decimal point
        let numStart = i
        var seenDot = false
        while i < chars.count {
            let c = chars[i]
            if c.isASCII && c.isNumber { i += 1 }
            else if c == "." && !seenDot { seenDot = true; i += 1 }
            else { break }
        }
        guard i > numStart, let val = Double(String(chars[numStart..<i])), val.isFinite else { return nil }
        while i < chars.count && chars[i].isWhitespace { i += 1 }
        // Parse unit word
        let unitStart = i
        while i < chars.count && chars[i].isASCII && chars[i].isLetter { i += 1 }
        guard i > unitStart else { return nil }
        let u = String(chars[unitStart..<i])
        switch u {
        case "w", "wk", "wks", "week", "weeks": total += val * 604_800
        case "d", "day", "days": total += val * 86_400
        case "h", "hr", "hrs", "hour", "hours": total += val * 3_600
        case "m", "min", "mins", "minute", "minutes": total += val * 60
        case "s", "sec", "secs", "second", "seconds": total += val
        default: return nil
        }
        matched += 1
    }
    return matched > 0 ? total : nil
}

private struct TableSortKey {
    let raw: String
    let isEmpty: Bool
    let dur: Double?
    let num: Double?

    init(_ raw: String) {
        self.raw = raw
        self.isEmpty = raw.isEmpty || raw == "—" || raw.lowercased() == "unknown"
        if isEmpty {
            self.dur = nil; self.num = nil
        } else {
            self.dur = parseDurationSeconds(raw)
            let cleaned = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                .replacingOccurrences(of: ",", with: "")
                .replacingOccurrences(of: "%", with: "")
                .replacingOccurrences(of: "$", with: "")
            self.num = Double(cleaned)
        }
    }

    func compare(to other: TableSortKey) -> ComparisonResult {
        if isEmpty && other.isEmpty { return .orderedSame }
        if isEmpty { return .orderedDescending }
        if other.isEmpty { return .orderedAscending }
        if let da = dur, let db = other.dur {
            return da == db ? .orderedSame : (da < db ? .orderedAscending : .orderedDescending)
        }
        if let na = num, let nb = other.num {
            return na == nb ? .orderedSame : (na < nb ? .orderedAscending : .orderedDescending)
        }
        return raw.localizedStandardCompare(other.raw)
    }
}

func compareTableValues(_ a: String, _ b: String) -> ComparisonResult {
    TableSortKey(a).compare(to: TableSortKey(b))
}

/// Splits a Markdown pipe table row into trimmed cells, preserving escaped `\|` and pipes inside backticks.
func splitPipeRow(_ row: String) -> [String] {
    var s = row.trimmingCharacters(in: .whitespacesAndNewlines)
    if s.hasPrefix("|") { s.removeFirst() }
    if s.hasSuffix("|") && !s.hasSuffix("\\|") { s.removeLast() }
    var cells = [String](), cur = "", inCode = false
    var i = s.startIndex
    while i < s.endIndex {
        let ch = s[i]
        let next = s.index(after: i)
        if ch == "\\", !inCode, next < s.endIndex, s[next] == "|" {
            cur.append("|")
            i = s.index(after: next)
            continue
        }
        if ch == "`" { inCode.toggle() }
        if ch == "|" && !inCode {
            cells.append(cur.trimmingCharacters(in: .whitespaces))
            cur = ""
            i = next
            continue
        }
        cur.append(ch)
        i = next
    }
    cells.append(cur.trimmingCharacters(in: .whitespaces))
    return cells
}

private let pipeRuleRe = try! NSRegularExpression(pattern: #"^\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?$|^\|?\s*:?-+:?\s*\|$"#)

private func isPipeRule(_ line: String) -> Bool {
    let t = line.trimmingCharacters(in: .whitespacesAndNewlines)
    guard t.contains("-") else { return false }
    return pipeRuleRe.firstMatch(in: t, range: NSRange(location: 0, length: (t as NSString).length)) != nil
}

private func isPipeRow(_ line: String) -> Bool {
    let t = line.trimmingCharacters(in: .whitespacesAndNewlines)
    return t.hasPrefix("|") && t.dropFirst().contains("|")
}

private let badStatusRe = try! NSRegularExpression(pattern: #"(?<!\bno\s)(?<!\b0\s)(?<!\bzero\s)(?<!\bnot\s)(?<![A-Za-z0-9_-])(crashed|ci\s+failed|failed|conflict(?:s|ed|ing)?)(?![A-Za-z0-9_-])"#, options: [.caseInsensitive])
private let needsStatusRe = try! NSRegularExpression(pattern: #"(?<!\bno\s)(?<!\b0\s)(?<!\bzero\s)(?<!\bnot\s)(?<![A-Za-z0-9_-])(needs\s+you|needs\s+me|your\s+move|waiting\s+on\s+you|decisions?|blocked)(?![A-Za-z0-9_-])"#, options: [.caseInsensitive])
private let nowStatusRe = try! NSRegularExpression(pattern: #"(?<!\bnot\s)(?<![A-Za-z0-9_-])(working|running|in\s+progress)(?![A-Za-z0-9_-])"#, options: [.caseInsensitive])
private let okStatusRe = try! NSRegularExpression(pattern: #"(?<!\bnot\s)(?<![A-Za-z0-9_-])(merged|passed|approved|done|ready)(?![A-Za-z0-9_-])"#, options: [.caseInsensitive])

private func matchesStatus(_ re: NSRegularExpression, in text: String) -> Bool {
    re.firstMatch(in: text, range: NSRange(location: 0, length: (text as NSString).length)) != nil
}

private func inferRowTone(cells: [String]) -> String {
    let norm = cells.map { unmark($0).lowercased() }
    if norm.contains(where: { matchesStatus(badStatusRe, in: $0) }) { return "bad" }
    if norm.contains(where: { matchesStatus(needsStatusRe, in: $0) }) { return "needs" }
    if norm.contains(where: { matchesStatus(nowStatusRe, in: $0) }) { return "now" }
    if norm.contains(where: { matchesStatus(okStatusRe, in: $0) }) { return "ok" }
    return ""
}

// MARK: - Reply Block Parser (Preserves Order of Prose, Tables, Charts, Timelines & Code)

private let stageOpenFenceRe = try! NSRegularExpression(pattern: #"^[ \t]*(`{3,})[ \t]*stage(?![A-Za-z0-9])(.*)$"#, options: [.caseInsensitive])
private let anyOpenFenceRe = try! NSRegularExpression(pattern: #"^[ \t]*(`{3,}|~{3,})([^`~]*)$"#)

/// Strips hidden Greenlight markers outside code and `stage` fences so inline parsing preserves literals and block order.
func stripMarkersPreservingStage(_ raw: String) -> String {
    let text = extractControlMarkersOutsideFences(unmood(stripTaskMarkers(raw))).text
    var out = [String](), inFence: (ch: Character, len: Int, isStage: Bool)? = nil
    let lines = text.components(separatedBy: "\n")
    for (i, line) in lines.enumerated() {
        let t = line.trimmingCharacters(in: .whitespaces)
        if let f = inFence {
            out.append(line)
            let closeTok = String(repeating: f.ch, count: f.len)
            if (t.count >= f.len && t.allSatisfy({ $0 == f.ch })) || (f.isStage && t.hasSuffix(closeTok)) { inFence = nil }
            continue
        }
        let nsLine = line as NSString
        if let m = stageOpenFenceRe.firstMatch(in: line, range: NSRange(location: 0, length: nsLine.length)) {
            let fenceLen = m.range(at: 1).length
            let closeTok = String(repeating: "`", count: fenceLen)
            let tailTrim = nsLine.substring(with: m.range(at: 2)).trimmingCharacters(in: .whitespaces)
            out.append(line)
            if !(tailTrim == closeTok || (!tailTrim.isEmpty && tailTrim.hasSuffix(closeTok))) {
                inFence = ("`", fenceLen, true)
            }
            continue
        }
        if let ch = t.first, ch == "`" || ch == "~" {
            let n = t.prefix(while: { $0 == ch }).count
            if n >= 3 && !t.dropFirst(n).contains(ch) {
                inFence = (ch, n, false)
                out.append(line)
                continue
            }
        }
        if t.range(of: #"^`?\[question:[^\]]*\]?`?$"#, options: [.regularExpression, .caseInsensitive]) != nil { continue }
        if t.range(of: #"^\[count:[^\]]*\]?$"#, options: [.regularExpression, .caseInsensitive]) != nil && (t.hasSuffix("]") || i == lines.count - 1) { continue }
        if t.range(of: #"^[*_]*\[screen\][*_]*:?[*_]*$|^`\[screen\]:?`:?$"#, options: [.regularExpression, .caseInsensitive]) != nil {
            out.append("")
            continue
        }
        if t.range(of: #"^`?options:.*$"#, options: [.regularExpression, .caseInsensitive]) != nil && i >= lines.count - 3 {
            continue
        }
        out.append(line)
    }
    return out.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
}

/// Parses a Chief reply (finished or streaming) into an ordered sequence of inline blocks:
/// prose, fenced code, Markdown pipe tables, and `stage` visuals (tables, charts, timelines, cards, fallbacks).
func parseReplyBlocks(_ raw: String, streaming: Bool = false, host: String? = nil, observedAt: Date? = nil) -> [ReplyBlock] {
    var seq = 0
    return parseReplyBlocksInto(raw, streaming: streaming, host: host, observedAt: observedAt, seq: &seq)
}

/// True when a reply should render its parsed `ReplyBlock`s inline in chat (rather than falling back to plain prose or auto-opening Canvas).
func shouldRenderReplyBlocksInline(_ blocks: [ReplyBlock], prose: String) -> Bool {
    blocks.contains(where: \.isVisual) || blocks.count > 1 || (!blocks.isEmpty && (prose.isEmpty || prose == "(no reply)"))
}

private func parseReplyBlocksInto(_ raw: String, streaming: Bool, host: String?, observedAt: Date?, seq: inout Int) -> [ReplyBlock] {
    let cleaned = stripMarkersPreservingStage(raw)
    guard !cleaned.isEmpty else { return [] }
    let lines = cleaned.components(separatedBy: "\n")
    var out = [ReplyBlock]()
    var proseLines = [String]()

    func nextId(_ kind: String) -> String { seq += 1; return "\(kind)-\(seq)" }
    func flushProse() {
        let joined = proseLines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        proseLines = []
        if !joined.isEmpty { out.append(.prose(id: nextId("prose"), text: joined)) }
    }

    var i = 0
    while i < lines.count {
        let line = lines[i]
        let ns = line as NSString
        let full = NSRange(location: 0, length: ns.length)

        // 1. ```stage fenced block (supports multi-line, closing fence on JSON line, and one-line ```stage {...}```)
        if let m = stageOpenFenceRe.firstMatch(in: line, range: full) {
            let fenceLen = m.range(at: 1).length
            let closeTok = String(repeating: "`", count: fenceLen)
            let tailRaw = ns.substring(with: m.range(at: 2))
            let tailTrim = tailRaw.trimmingCharacters(in: .whitespaces)
            // Ignore inline prose mentions like "```stage```" with no body
            if tailTrim == closeTok {
                proseLines.append(line)
                i += 1
                continue
            }
            flushProse()
            var bodyLines = [String]()
            var j = i
            var closed = false
            // One-line ```stage {...}```
            if !tailTrim.isEmpty, tailTrim.hasSuffix(closeTok) {
                let inner = String(tailTrim.dropLast(closeTok.count)).trimmingCharacters(in: .whitespaces)
                if !inner.isEmpty { bodyLines.append(inner) }
                closed = true
            } else {
                if !tailTrim.isEmpty { bodyLines.append(tailTrim) }
                j = i + 1
                while j < lines.count {
                    let jt = lines[j].trimmingCharacters(in: .whitespaces)
                    if jt.count >= fenceLen && jt.allSatisfy({ $0 == "`" }) { closed = true; break }
                    if jt.hasSuffix(closeTok) {
                        let before = String(jt.dropLast(closeTok.count)).trimmingCharacters(in: .whitespaces)
                        if !before.isEmpty { bodyLines.append(before) }
                        closed = true
                        break
                    }
                    bodyLines.append(lines[j])
                    j += 1
                }
            }
            let body = bodyLines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
            if !closed && streaming {
                out.append(.streamingPlaceholder(id: nextId("pending"), label: "Drawing visual…"))
                break
            }
            if !body.isEmpty {
                out.append(contentsOf: parseStageVisualBlock(body, closed: closed, host: host, observedAt: observedAt, seq: &seq))
            }
            i = closed ? j + 1 : lines.count
            continue
        }

        // 2. Non-stage fenced code block (``` or ~~~)
        if let m = anyOpenFenceRe.firstMatch(in: line, range: full) {
            let tok = ns.substring(with: m.range(at: 1))
            let lang = ns.substring(with: m.range(at: 2)).trimmingCharacters(in: .whitespaces)
            let ch = tok.first!
            if !lang.contains(ch) {
                flushProse()
                var codeLines = [String]()
                var j = i + 1
                var closed = false
                while j < lines.count {
                    let jt = lines[j].trimmingCharacters(in: .whitespaces)
                    if jt.count >= tok.count && jt.allSatisfy({ $0 == ch }) { closed = true; break }
                    codeLines.append(lines[j])
                    j += 1
                }
                let code = codeLines.joined(separator: "\n")
                if !code.isEmpty || closed {
                    out.append(.code(id: nextId("code"), block: CodeBlock(language: lang, code: code, complete: closed)))
                }
                i = closed ? j + 1 : lines.count
                continue
            }
        }

        // 3. Markdown pipe table
        if isPipeRow(line), i + 1 < lines.count, isPipeRule(lines[i + 1]) {
            var j = i + 2
            while j < lines.count, isPipeRow(lines[j]) { j += 1 }
            // While streaming, if the table touches the very end with no trailing newline/row yet, keep it stable.
            if streaming && j == lines.count && j == i + 2 {
                flushProse()
                out.append(.streamingPlaceholder(id: nextId("pending"), label: "Formatting table…"))
                break
            }
            let headers = splitPipeRow(lines[i])
            let rawRows = lines[(i + 2)..<j].map(splitPipeRow)
            // Drop trailing incomplete row while streaming if it has fewer cells than header and is the last line.
            let rows = (streaming && j == lines.count && rawRows.last.map { $0.count < headers.count } == true)
                ? Array(rawRows.dropLast()) : rawRows
            if !rows.isEmpty {
                flushProse()
                let tones = rows.map { inferRowTone(cells: $0) }
                let meta = ReplyVisualMeta(observedAt: observedAt, host: host)
                out.append(.table(id: nextId("table"), block: TableBlock(columns: headers, rows: rows, tones: tones, meta: meta)))
            } else if streaming && j == lines.count {
                // Incomplete first row while streaming: keep stable placeholder instead of flashing raw pipes.
                flushProse()
                out.append(.streamingPlaceholder(id: nextId("pending"), label: "Formatting table…"))
                break
            } else {
                // Header-only table with no data rows: keep raw lines as prose rather than silently dropping them.
                proseLines.append(contentsOf: lines[i..<j])
            }
            i = j
            continue
        }

        // While streaming, hold a trailing single pipe line that looks like the start of a table header so pipes don't flash.
        if streaming && i == lines.count - 1 && isPipeRow(line) {
            break
        }

        proseLines.append(line)
        i += 1
    }
    flushProse()
    return out
}

// MARK: - Stage JSON → Typed Inline Visual Builders

private func parseStageISO(_ s: Any?) -> Date? {
    guard let raw = s as? String, !raw.isEmpty else { return nil }
    return (try? Date.ISO8601FormatStyle(includingFractionalSeconds: true).parse(raw))
        ?? (try? Date.ISO8601FormatStyle(includingFractionalSeconds: false).parse(raw))
}

private func parseMeta(from o: [String: Any], host: String?, observedAt: Date?) -> ReplyVisualMeta {
    let str = { (k: String) -> String? in
        guard let v = o[k] else { return nil }
        let s = cardText(v)
        return s.isEmpty ? nil : s
    }
    let isTruncated = o["truncated"] as? Bool == true
    let partial = (o["partial"] as? Bool == true) || isTruncated
    return ReplyVisualMeta(
        title: str("title") ?? str("heading"),
        subtitle: str("sub") ?? str("eyebrow"),
        unit: str("unit") ?? str("units"),
        source: str("source"),
        observedAt: parseStageISO(o["observed_at"] ?? o["observedAt"] ?? o["at"]) ?? observedAt,
        host: str("host") ?? host,
        partial: partial,
        partialNote: str("partial_note") ?? str("truncated_note"),
        note: str("note"),
        truncated: isTruncated ? true : nil,
        truncatedNote: str("truncated_note")
    )
}

private func parseOptionalDouble(_ v: Any?) -> Double? {
    guard let v, !(v is NSNull) else { return nil }
    if let n = v as? NSNumber {
        if CFGetTypeID(n) == CFBooleanGetTypeID() { return nil }
        let d = n.doubleValue
        return d.isFinite ? d : nil
    }
    if let s = v as? String {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty, let d = Double(t), d.isFinite else { return nil }
        return d
    }
    return nil
}

private func parseStageVisualBlock(_ body: String, closed: Bool, host: String?, observedAt: Date?, seq: inout Int) -> [ReplyBlock] {
    func nextId(_ kind: String) -> String { seq += 1; return "\(kind)-\(seq)" }
    if !closed {
        let fb = fallbackSpec(body)
        let title = fb["title"] as? String ?? "Interrupted visual"
        let lines = (fb["items"] as? [[String: Any]] ?? []).compactMap { $0["label"] as? String }
        return [.fallback(id: nextId("fallback"), block: FallbackBlock(
            title: title.isEmpty ? "Interrupted visual" : title,
            lines: lines,
            reason: "Block was interrupted before completion",
            rawSource: body,
            meta: ReplyVisualMeta(observedAt: observedAt, host: host)
        ))]
    }

    if let j = stageJSON(body), let obj = (try? JSONSerialization.jsonObject(with: Data(j.utf8))) as? [String: Any] {
        let meta = parseMeta(from: obj, host: host, observedAt: observedAt)
        if isStageChart(obj), let chart = parseChartBlock(obj, meta: meta) {
            return [.chart(id: nextId("chart"), block: chart)]
        }
        let kind = (obj["kind"] as? String ?? "").lowercased()
        if kind == "table", let tbl = parseTableBlock(obj, meta: meta) {
            return [.table(id: nextId("table"), block: tbl)]
        }
        if kind == "timeline", let tl = parseTimelineBlock(obj, meta: meta) {
            return [.timeline(id: nextId("timeline"), block: tl)]
        }
        if let cardDict = stageCard(body), let card = parseCardBlock(cardDict, rawSource: body, meta: meta) {
            return [.card(id: nextId("card"), block: card)]
        }
    } else if let j = stageJSON(body), (try? JSONSerialization.jsonObject(with: Data(j.utf8))) is [Any],
              let cardDict = stageCard(body),
              let card = parseCardBlock(cardDict, rawSource: body, meta: ReplyVisualMeta(observedAt: observedAt, host: host)) {
        return [.card(id: nextId("card"), block: card)]
    }

    if let html = stageHTML(body) {
        let stripped = html.replacingOccurrences(of: #"<[^>]+>"#, with: " ", options: .regularExpression)
            .replacingOccurrences(of: #"\s+"#, with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let summary = stripped.isEmpty ? "Sandboxed HTML visual" : String(stripped.prefix(160))
        return [.fallback(id: nextId("html"), block: FallbackBlock(
            title: "HTML visual",
            lines: [summary],
            reason: "Open in the sandboxed Canvas for full HTML rendering",
            rawSource: html,
            isHTML: true,
            meta: ReplyVisualMeta(observedAt: observedAt, host: host)
        ))]
    }

    let trimmed = body.trimmingCharacters(in: .whitespacesAndNewlines)
    if stageJSON(body) != nil {
        let fb = fallbackSpec(body)
        let title = fb["title"] as? String ?? ""
        var lines = (fb["items"] as? [[String: Any]] ?? []).compactMap { $0["label"] as? String }.filter { !$0.isEmpty }
        if lines.isEmpty && title.isEmpty, !trimmed.isEmpty {
            lines = [String(trimmed.prefix(240))]
        }
        return [.fallback(id: nextId("fallback"), block: FallbackBlock(
            title: title.isEmpty ? "Visual data" : title,
            lines: lines,
            reason: "Malformed visual block — showing readable text",
            rawSource: body,
            meta: ReplyVisualMeta(observedAt: observedAt, host: host)
        ))]
    }
    if trimmed.hasPrefix("{") || trimmed.range(of: #"^(?i)(?:[._:-]?json)\s+[\{\[]"#, options: .regularExpression) != nil {
        return [.fallback(id: nextId("fallback"), block: FallbackBlock(
            title: "Visual data",
            lines: [String(trimmed.prefix(240))],
            reason: "Malformed visual block — showing readable text",
            rawSource: body,
            meta: ReplyVisualMeta(observedAt: observedAt, host: host)
        ))]
    }

    // Plain markdown inside ```stage: parse inline blocks directly with shared seq so SwiftUI IDs stay unique.
    return parseReplyBlocksInto(body, streaming: false, host: host, observedAt: observedAt, seq: &seq)
}

private func parseChartBlock(_ o: [String: Any], meta baseMeta: ReplyVisualMeta) -> ChartBlock? {
    let rawKind = (o["chart"] as? String ?? "bar").lowercased()
    let kind = ["bar", "line", "pie"].contains(rawKind) ? rawKind : "bar"
    let rawLabels = (o["labels"] as? [Any] ?? []).map { cardText($0) }
    let cap = kind == "line" ? 288 : 40
    let offset = (kind == "line" && rawLabels.count > cap) ? (rawLabels.count - cap) : 0
    let labels = Array(rawLabels[offset..<min(rawLabels.count, offset + cap)])
    let allSeries = o["series"] as? [[String: Any]] ?? []
    let seriesCap = 16
    let series: [ChartSeries] = allSeries.prefix(seriesCap).map { s in
        let rawVals = s["values"] as? [Any] ?? []
        let vals: [Double?] = labels.indices.map { j in
            let idx = offset + j
            return idx < rawVals.count ? parseOptionalDouble(rawVals[idx]) : nil
        }
        return ChartSeries(name: cardText(s["name"]), values: vals, color: s["color"] as? String)
    }
    guard !labels.isEmpty && !series.isEmpty else { return nil }
    var meta = baseMeta
    var truncNotes = [String]()
    if rawLabels.count > cap {
        meta.partial = true
        truncNotes.append("Showing \(labels.count) of \(rawLabels.count) points")
    }
    if allSeries.count > seriesCap {
        meta.partial = true
        truncNotes.append("showing \(series.count) of \(allSeries.count) series")
    }
    if !truncNotes.isEmpty && meta.partialNote == nil {
        meta.partialNote = truncNotes.joined(separator: " · ")
    }
    let pins: [ChartPin] = Array((o["pins"] as? [[String: Any]] ?? []).lazy.compactMap { p -> ChartPin? in
        guard let rawIdx = (p["index"] as? NSNumber)?.intValue, rawIdx >= offset else { return nil }
        let idx = rawIdx - offset
        guard labels.indices.contains(idx) else { return nil }
        return ChartPin(index: idx, label: cardText(p["label"]), at: (p["at"] as? String), detail: (p["detail"] as? String))
    }.prefix(16))
    let strList = { (keys: [String]) -> [String?] in
        for k in keys {
            if let arr = o[k] as? [Any] {
                return labels.indices.map { j -> String? in
                    let idx = offset + j
                    guard idx < arr.count, !(arr[idx] is NSNull) else { return nil }
                    let t = cardText(arr[idx])
                    return t.isEmpty ? nil : t
                }
            }
        }
        return []
    }
    return ChartBlock(
        kind: kind,
        labels: labels,
        series: series,
        stacked: o["stacked"] as? Bool == true,
        limit: parseOptionalDouble(o["limit"] ?? o["threshold"]),
        limitLabel: (o["limitLabel"] ?? o["limit_label"]) as? String,
        limitTone: (o["limitTone"] ?? o["limit_tone"]) as? String,
        minValue: parseOptionalDouble(o["min"]),
        maxValue: parseOptionalDouble(o["max"]),
        pins: pins,
        evidence: strList(["evidence", "observations", "observed"]),
        inferredCauses: strList(["inferred_causes", "inferredCauses", "causes", "inferred"]),
        meta: meta
    )
}

private func parseTableBlock(_ o: [String: Any], meta baseMeta: ReplyVisualMeta) -> TableBlock? {
    guard let rawRows = o["rows"] as? [[Any]], !rawRows.isEmpty else { return nil }
    let cap = 500
    let cols = (o["columns"] as? [Any] ?? []).map { cardText($0) }
    // Preserve original indices when filtering out empty rows so tones/details/workspaces/hosts stay aligned.
    let kept: [(origIdx: Int, cells: [String])] = rawRows.prefix(cap).enumerated().compactMap { idx, r in
        let mapped = r.map { cardText($0) }
        return mapped.isEmpty ? nil : (idx, mapped)
    }
    guard !kept.isEmpty else { return nil }
    let rows = kept.map(\.cells)
    let rawTones = o["tones"] as? [Any]
    let tones = kept.map { entry -> String in
        if let rawTones, entry.origIdx < rawTones.count {
            let t = rawTones[entry.origIdx] as? String ?? ""
            return ["needs", "bad", "now", "ok"].contains(t) ? t : ""  // respect explicit neutral ""
        }
        return inferRowTone(cells: entry.cells)
    }
    let rawDetails = (o["details"] ?? o["blockers"]) as? [Any] ?? []
    let details = kept.map { entry in entry.origIdx < rawDetails.count ? cardText(rawDetails[entry.origIdx]) : "" }
    let rawWs = o["workspaces"] as? [Any] ?? []
    let workspaces: [String?] = kept.map { entry in
        guard entry.origIdx < rawWs.count, !(rawWs[entry.origIdx] is NSNull) else { return nil }
        let s = cardText(rawWs[entry.origIdx])
        return s.isEmpty ? nil : s
    }
    let rawHosts = o["hosts"] as? [Any] ?? []
    let hosts: [String?] = kept.map { entry in
        guard entry.origIdx < rawHosts.count, !(rawHosts[entry.origIdx] is NSNull) else { return nil }
        let s = cardText(rawHosts[entry.origIdx])
        return s.isEmpty ? nil : s
    }
    var meta = baseMeta
    if rawRows.count > cap {
        meta.partial = true
        meta.partialNote = meta.partialNote ?? "Showing \(rows.count) of \(rawRows.count) rows"
    }
    return TableBlock(columns: cols, rows: rows, tones: tones, details: details, workspaces: workspaces, hosts: hosts, meta: meta)
}

private func parseTimelineBlock(_ o: [String: Any], meta baseMeta: ReplyVisualMeta) -> TimelineBlock? {
    guard let rawItems = o["items"] as? [[String: Any]], !rawItems.isEmpty else { return nil }
    let cap = 64
    let items: [TimelineEntry] = rawItems.prefix(cap).compactMap { it in
        let label = cardText(it["label"])
        guard !label.isEmpty else { return nil }
        let at = cardText(it["at"])
        let detail = cardText(it["detail"])
        let rawTone = it["tone"] as? String ?? ""
        let tone = ["needs", "bad", "now", "ok"].contains(rawTone) ? rawTone : ""
        // Only parse explicit duration fields — never fabricate durations from relative `at` timestamps like "2h ago".
        let durMin: Double? = parseOptionalDouble(it["duration_min"] ?? it["minutes"])
            ?? parseOptionalDouble(it["duration"])
            ?? (parseOptionalDouble(it["duration_sec"] ?? it["seconds"]).map { $0 / 60.0 })
            ?? (it["duration"] as? String).flatMap { parseDurationSeconds($0).map { $0 / 60.0 } }
        let durLabel = (it["duration"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? durMin.map(formatDurationMinutes)
        let events = (it["events"] as? [Any] ?? []).map { cardText($0) }.filter { !$0.isEmpty }
        return TimelineEntry(at: at, label: label, detail: detail, tone: tone, durationMinutes: durMin, durationLabel: durLabel, events: events)
    }
    guard !items.isEmpty else { return nil }
    var meta = baseMeta
    if rawItems.count > cap {
        meta.partial = true
        meta.partialNote = meta.partialNote ?? "Showing \(items.count) of \(rawItems.count) items"
    }
    let totalLabel = (o["total_duration"] ?? o["total"]) as? String
    return TimelineBlock(items: items, totalDurationLabel: totalLabel, meta: meta)
}

private func parseCardBlock(_ o: [String: Any], rawSource: String, meta: ReplyVisualMeta) -> CardBlock? {
    let kind = o["kind"] as? String ?? "list"
    let stat = (o["stat"] as? String).flatMap { $0.isEmpty ? nil : $0 }
    if kind == "lifecycle" {
        let stages = (o["stages"] as? [[String: Any]] ?? []).compactMap { st -> CardBlockItem? in
            let l = cardText(st["label"])
            guard !l.isEmpty else { return nil }
            return CardBlockItem(label: l, detail: cardText(st["detail"]), tone: st["tone"] as? String ?? "", state: st["state"] as? String ?? "todo")
        }
        guard !stages.isEmpty else { return nil }
        return CardBlock(kind: kind, stat: stat, items: stages, rawSource: rawSource, meta: meta)
    }
    if kind == "diff" {
        let files = (o["files"] as? [[String: Any]] ?? []).compactMap { f -> DiffBlockFile? in
            let p = f["path"] as? String ?? ""
            guard !p.isEmpty else { return nil }
            return DiffBlockFile(path: p, add: (f["add"] as? NSNumber)?.intValue ?? 0, del: (f["del"] as? NSNumber)?.intValue ?? 0)
        }
        let lines = (o["lines"] as? [[String: Any]] ?? []).compactMap { l -> DiffBlockLine? in
            guard let s = l["s"] as? String else { return nil }
            return DiffBlockLine(kind: (l["t"] as? String) ?? " ", text: s)
        }
        guard !files.isEmpty || !lines.isEmpty else { return nil }
        return CardBlock(kind: kind, diffFiles: files, diffLines: lines, rawSource: rawSource, meta: meta)
    }
    let items = (o["items"] as? [[String: Any]] ?? []).compactMap { it -> CardBlockItem? in
        let l = cardText(it["label"])
        guard !l.isEmpty else { return nil }
        return CardBlockItem(label: l, detail: cardText(it["detail"]), tone: it["tone"] as? String ?? "")
    }
    guard !(meta.title ?? "").isEmpty || !items.isEmpty || stat != nil else { return nil }
    return CardBlock(kind: kind, stat: stat, items: items, rawSource: rawSource, meta: meta)
}
