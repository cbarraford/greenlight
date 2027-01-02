import SwiftUI
import WidgetKit

// Shared Center hex geometry, colours and honeycomb layout, used by both the in-app Center board and the Center Home Screen widget.

extension Space.State {
    var icon: String {
        switch self {
        case .needs: "needs-fill"
        case .crashed: "crashed"
        case .raised: "your-move"
        case .working: "working"
        case .ci, .quiet: "waiting"
        case .queued: "queued"
        case .done: "done"
        }
    }

    var words: String {
        switch self {
        case .needs: "Needs you"
        case .crashed: "Crashed"
        case .raised: "Your move"
        case .working: "Working"
        case .ci: "CI"
        case .queued: "Queued"
        case .quiet: "Waiting on others"
        case .done: "Done"
        }
    }

    /// Plain count phrase used by the Center widget's chips and VoiceOver.
    func countLabel(_ n: Int) -> String {
        switch self {
        case .needs: n == 1 ? "1 needs you" : "\(n) need you"
        case .crashed: "\(n) crashed"
        case .raised: "\(n) your move"
        case .working: "\(n) working"
        case .ci: "\(n) in CI"
        case .queued: "\(n) queued"
        case .quiet: "\(n) waiting"
        case .done: "\(n) done"
        }
    }

    /// Its glyph's colour on the page.
    var ink: Color {
        switch self {
        case .needs: .needs
        case .crashed: .crashed
        case .raised: Color(DS.Palette.statusYourMoveFg)
        case .working: Color(DS.Palette.statusWorkingFg)
        case .ci: Color(DS.Palette.statusCiFg)
        case .queued, .quiet, .done: .muted
        }
    }

    /// Whether this state uses a solid asking fill (needs, crashed) vs a tinted or neutral surface.
    var isSolidHex: Bool { self == .needs || self == .crashed }

    /// DESIGN.md §10.9's hex: what it's filled with, its edge and its words.
    var hex: (fill: Color, edge: Color?, ink: Color) {
        switch self {
        case .needs: (Color(DS.Palette.statusNeedsSolid), nil, Color(DS.Palette.statusNeedsOnSolid))
        case .crashed: (Color(DS.Palette.statusCrashedSolid), nil, Color(DS.Palette.statusCrashedOnSolid))
        case .raised: (Color(DS.Palette.statusYourMoveBg), Color(DS.Palette.statusYourMoveBorder), ink)
        case .working: (Color(DS.Palette.statusWorkingBg), Color(DS.Palette.statusWorkingBorder), ink)
        case .ci: (Color(DS.Palette.statusCiBg), Color(DS.Palette.statusCiBorder), ink)
        case .queued, .quiet, .done: (.surface, .hairline, .muted)
        }
    }
}

/// Pointy-top regular hexagon (DESIGN.md §10.9).
struct Hexagon: Shape {
    func path(in r: CGRect) -> Path {
        Path { p in
            p.addLines([(0.5, 0), (1, 0.25), (1, 0.75), (0.5, 1), (0, 0.75), (0, 0.25)].map {
                CGPoint(x: r.minX + r.width * $0.0, y: r.minY + r.height * $0.1)
            })
            p.closeSubpath()
        }
    }
}

extension EnvironmentValues {
    /// Set by widget snapshot tests to preview tinted Home Screen and night StandBy monochrome rendering.
    @Entry var widgetMonochrome = false
}

/// One workspace hex: full (in-app board, with pulse), named (large widget, static), compact (small widget, static), or badge (accessibility list row).
struct Hex: View {
    enum Style { case app, widgetNamed, widgetCompact, widgetBadge }

    @Environment(\.accessibilityReduceMotion) private var still
    @Environment(\.widgetRenderingMode) private var renderingMode
    @Environment(\.widgetMonochrome) private var monochrome
    @Environment(\.redactionReasons) private var redactions
    @Environment(\.dynamicTypeSize) private var textSize
    @State private var pulses = 0

    let space: Space
    var style: Style = .app

    var body: some View {
        let look = space.state.hex
        let bare = space.ref.isEmpty
        let fullColor = renderingMode == .fullColor && !monochrome

        let core = content(bare: bare)
            .multilineTextAlignment(.center)
            .foregroundStyle(fullColor ? look.ink : Color.ink)
            .padding(.horizontal, style == .app ? DS.Space.s8 : style == .widgetBadge ? DS.Space.s2 : DS.Space.s4)
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background {
                if fullColor {
                    Hexagon().fill(look.fill)
                } else {
                    Hexagon().fill(Color.ink.opacity(space.state.isSolidHex ? 0.22 : 0.08))
                }
            }
            .overlay {
                if fullColor {
                    if look.edge != nil || bare {
                        Hexagon().stroke(look.edge ?? .edge, style: StrokeStyle(lineWidth: 1.5, dash: bare ? [4, 3] : []))
                    }
                } else {
                    Hexagon().stroke(Color.ink.opacity(space.state.isSolidHex ? 0.9 : 0.45), style: StrokeStyle(lineWidth: space.state.isSolidHex ? 1.75 : 1.25, dash: bare ? [4, 3] : []))
                }
            }
            .contentShape(Hexagon())
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(accessibilityText(bare: bare))

        if style == .app {
            core
                .animation(.easeOut(duration: 0.15), value: space.state)
                .phaseAnimator(0...6, trigger: pulses) { $0.scaleEffect($1.isMultiple(of: 2) ? 1 : 1.06) } animation: { _ in .easeOut(duration: 1.2) }  // §10.9: three pulses, then rest
                .onChange(of: space.state) { _, new in if new == .needs, !still { pulses += 1 } }
        } else {
            core
        }
    }

    @ViewBuilder private func content(bare: Bool) -> some View {
        switch style {
        case .app:
            VStack(spacing: DS.Space.s2) {
                Icon(space.state.icon, 12)
                Text(space.name).type(DS.TypeRole.strong).lineLimit(2).minimumScaleFactor(0.75)
                Text(bare ? "No PR" : space.ref).type(DS.TypeRole.label).monospacedDigit().lineLimit(1)
            }
        case .widgetNamed:
            VStack(spacing: DS.Space.s2) {
                if space.state == .ci {
                    HStack(spacing: DS.Space.s2) {
                        Image(ds: space.state.icon, size: 12).accessibilityHidden(true)
                        Text("CI").type(DS.TypeRole.caption, 600).dynamicTypeSize(.large)
                    }
                } else {
                    Image(ds: space.state.icon, size: 14).accessibilityHidden(true)
                }
                Text(space.name)
                    .type(DS.TypeRole.caption, 600)
                    .lineLimit(1)
                    .privacySensitive()
            }
        case .widgetCompact:
            if space.state == .ci {
                VStack(spacing: 0) {
                    Image(ds: space.state.icon, size: textSize.isAccessibilitySize ? 14 : 12).accessibilityHidden(true)
                    Text("CI").type(DS.TypeRole.caption, 600).dynamicTypeSize(.large)
                }
            } else {
                Image(ds: space.state.icon, size: textSize.isAccessibilitySize ? 18 : 16).accessibilityHidden(true)
            }
        case .widgetBadge:
            Image(ds: space.state.icon, size: 12).accessibilityHidden(true)
        }
    }

    private func accessibilityText(bare: Bool) -> String {
        switch style {
        case .app: "\(space.name), \(bare ? "no PR" : space.ref), \(space.state.words). \(space.title)"
        case .widgetNamed, .widgetCompact, .widgetBadge:
            space.widgetLabel(redacted: redactions.contains(.privacy))
        }
    }
}

extension Space {
    /// VoiceOver label for a workspace in a widget, withholding the workspace name when redacted for privacy.
    func widgetLabel(redacted: Bool) -> String {
        redacted ? state.words : "\(name), \(state.words)"
    }
}

/// Alternating rows of `columns` and `columns - 1` hexes, each row tucked into the one above.
/// When `fitHeight` is true (widgets), scales cells to fit both width and height cleanly and centres the comb.
struct Comb: Layout {
    var columns: Int = 3
    var gap: CGFloat = DS.Space.s4
    var fitHeight: Bool = false

    private var pairCount: Int { max(1, columns * 2 - 1) }

    private func rowCol(_ i: Int) -> (row: Int, col: Int, short: Bool) {
        let pair = i / pairCount
        let k = i % pairCount
        let short = k >= columns
        let row = pair * 2 + (short ? 1 : 0)
        let col = short ? k - columns : k
        return (row, col, short)
    }

    private func cellSize(count: Int, in proposal: ProposedViewSize) -> (w: CGFloat, h: CGFloat, rows: Int) {
        let width = proposal.replacingUnspecifiedDimensions().width
        let maxW = max(1, (width - CGFloat(columns - 1) * gap) / CGFloat(columns))
        let rows = count > 0 ? rowCol(count - 1).row + 1 : 0
        var w = maxW
        if fitHeight, rows > 0, let availH = proposal.height, availH.isFinite, availH > 0 {
            let maxH = (availH - CGFloat(rows - 1) * gap) / (1 + 0.75 * CGFloat(rows - 1))
            let wFromH = maxH * 3.squareRoot() / 2
            w = max(1, min(maxW, wFromH))
        }
        return (w, w * 2 / 3.squareRoot(), rows)
    }

    private func frame(for i: Int, w: CGFloat, h: CGFloat) -> CGRect {
        let (row, col, short) = rowCol(i)
        let x = CGFloat(col) * (w + gap) + (short ? (w + gap) / 2 : 0)
        let y = CGFloat(row) * (h * 0.75 + gap)
        return CGRect(x: x, y: y, width: w, height: h)
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache _: inout ()) -> CGSize {
        let width = proposal.replacingUnspecifiedDimensions().width
        guard !subviews.isEmpty else { return CGSize(width: width, height: 0) }
        let (_, h, rows) = cellSize(count: subviews.count, in: proposal)
        let totalH = CGFloat(rows - 1) * (h * 0.75 + gap) + h
        return CGSize(width: width, height: totalH)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache _: inout ()) {
        guard !subviews.isEmpty else { return }
        let (w, h, _) = cellSize(count: subviews.count, in: ProposedViewSize(bounds.size))
        let rowCols = min(subviews.count, columns)
        let usedW = CGFloat(rowCols) * w + CGFloat(max(0, rowCols - 1)) * gap
        let offsetX = fitHeight ? max(0, (bounds.width - usedW) / 2) : 0
        for (i, v) in subviews.enumerated() {
            let c = frame(for: i, w: w, h: h)
            v.place(at: CGPoint(x: bounds.minX + offsetX + c.minX, y: bounds.minY + c.minY), proposal: ProposedViewSize(c.size))
        }
    }
}
