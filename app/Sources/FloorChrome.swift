import AppKit
import SwiftUI

// MARK: app

/// The window bar's floor control (§10.19): the §10.3 segmented recipe, Runway, Center, Basement and Pipe, each with its glyph. Only the
/// current floor shows its name; the others are glyphs with a tooltip. No floor colours, no glow.
final class FloorState: ObservableObject { @Published var at = "pipe"; @Published var project = ""; @Published var colors = [String]() }  // project: the window's, centered in the title bar; colors: its projects' (none: All projects)
struct Floors: View {
    @ObservedObject var s: FloorState
    @ObservedObject var look: ChromeLook  // bumps only when appearance/theme/font changes (never on chat keystrokes/ticks)
    var pick: () -> Void = {}  // the project chip: a terminal window's Open projects, L1's menu
    let go: (String) -> Void
    /// (floor, name, glyph), top to bottom. Runway is Center's window with its page on your goals (its page says which, DashboardCommand.floor),
    /// so it isn't a window to restore or launch into. Runway = the bolt, center = the mark, basement = terminal, pipe = a single pane.
    static let levels = [("runway", "Runway", "bolt"), ("greenlight", "Center", "hex"), ("basement", "Basement", "terminal"), ("pipe", "Pipe", "window")]
    /// The track at its widest: the longest name at the largest Text size, the other three as glyphs. Fixed, so the project chip's
    /// clearance (floorBar) is set once.
    static let width: CGFloat = ceil(levels.map { ($0.1 as NSString).size(withAttributes:
        [.font: NSFont.systemFont(ofSize: DS.TypeRole.label.size * textSizes.upperBound / 13, weight: .medium)]).width }.max() ?? 0)
        + FloorSegment.padOn * 2 + FloorSegment.glyph + FloorSegment.gap + FloorSegment.minWidth * 3 + DS.Space.s2 * 2
    var body: some View {
        let _ = look.look
        HStack(spacing: DS.Space.s8) {
            if let devName {  // a dev copy: a "Dev" tag with the debug glyph, whose workspace in its help
                Label { Text("Dev") } icon: { Image(ds: "hammer", size: iconSize(DS.TypeRole.labelSm.size, scaled: false)) }
                    .font(ds(DS.TypeRole.labelSm)).foregroundColor(dim).padding(.horizontal, DS.Space.s4).frame(height: 20)
                    .background(RoundedRectangle(cornerRadius: DS.Radius.xs).fill(surface))
                    .help("Dev copy of the \(devName) workspace").accessibilityLabel("Dev copy: \(devName)")
            }
            FloorSegments(at: s.at, dark: isDark, size: fontSize, go: go).fixedSize()
        }.frame(width: Floors.width + devTagWidth, height: 28, alignment: .trailing).padding(.trailing, DS.Space.s8)
    }
}
/// The floors as the §10.3 track. Stateless: the highlight is always `at`, the window's floor, never the last click (an
/// NSSegmentedControl kept its clicked segment when the floor didn't change, e.g. Center's window after a ride down and back).
struct FloorSegments: View {
    let at: String, dark: Bool, size: Double, go: (String) -> Void  // dark, size: inputs, so an appearance or Text size change redraws it (a terminal window's `at` can stay put)
    var body: some View {
        HStack(spacing: 0) {
            ForEach(Floors.levels, id: \.0) { l in FloorSegment(level: l, on: l.0 == at, dark: dark, size: size) { if l.0 != at { go(l.0) } } }
        }.padding(DS.Space.s2)
            .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(dark ? Color(DS.Palette.elementRest, dark: true) : Color(DS.Palette.bgSunken, dark: false)))
            .accessibilityElement(children: .contain).accessibilityLabel("Floor")
    }
}
struct FloorSegment: View {
    let level: (String, String, String), on: Bool, dark: Bool, size: Double, pick: () -> Void
    /// Its measures, shared with Floors.width: the named segment's padding, the glyph-only one's, glyph, gap and the narrowest.
    static let padOn: CGFloat = 10, padOff: CGFloat = 6, glyph = DS.Space.s16, gap: CGFloat = 6, minWidth = DS.Layout.hitTargetPrimary
    @StateObject private var hover = Flag()  // not @State: see Config.swift
    var body: some View {
        Button(action: pick) {
            HStack(spacing: Self.gap) {
                Image(nsImage: level.0 == "greenlight" ? GreenlightMark.image(.lit, size: Self.glyph) : DSIcon.image(level.2, size: Self.glyph))
                if on { Text(level.1).font(ds(DS.TypeRole.label)) }
            }.foregroundColor(Color(on || hover.on ? DS.Palette.fgDefault : DS.Palette.fgMuted, dark: dark))
                .padding(.horizontal, on ? Self.padOn : Self.padOff).frame(minWidth: Self.minWidth).frame(height: DS.Layout.controlHeightSm)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm - DS.Space.s2)  // concentric: the track's radius less its padding
                    .fill(on ? Color(dark ? DS.Palette.elementActive : DS.Palette.bgSurface, dark: dark) : .clear)
                    .shadow(color: .black.opacity(on && !dark ? 0.08 : 0), radius: 1, y: 1))  // elevation 1, light only (§10.3)
                .contentShape(Rectangle())
        }.buttonStyle(.plain).onHover { hover.on = $0 }
            // A window that hides under the pointer (a ride, by click or ⌘⇧T/⌘⇧G) sends no exit, so drop hover when one hides.
            // ponytail: any window hiding clears every segment's hover; a still-hovered one re-lights on the next move.
            .onReceive(NotificationCenter.default.publisher(for: NSWindow.didChangeOcclusionStateNotification)) { n in
                if let w = n.object as? NSWindow, !w.occlusionState.contains(.visible) { hover.on = false }
            }
            .help("Go to \(level.1)").accessibilityLabel(level.1).accessibilityAddTraits(on ? [.isButton, .isSelected] : .isButton)
    }
}
/// The project chip (§10.19): the project's monogram tag, its name in `label` and a chevron, as a quiet button centered in the
/// title bar; a click opens the picker. All projects shows the grid glyph in place of a monogram.
struct ProjectChip: View {
    @ObservedObject var s: FloorState
    @ObservedObject var look: ChromeLook
    let pick: () -> Void
    var body: some View {
        let _ = look.look
        if !s.project.isEmpty && s.at != "pipe" {  // the Pipe is just the terminals: no project chip there
            Button(action: pick) {
                HStack(spacing: DS.Space.s4) {
                    Group {
                        if s.colors.isEmpty { Image(ds: "grid", size: iconSize(DS.TypeRole.caption.size, scaled: false)) }
                        else { Text(String(s.project.prefix(1)).uppercased()).font(ds(DS.TypeRole.labelSm)) }
                    }.foregroundColor(dim).frame(width: 18, height: 18).background(RoundedRectangle(cornerRadius: DS.Radius.xs).fill(surface))
                    Text(s.project).font(ds(DS.TypeRole.label)).foregroundColor(fg).lineLimit(1).truncationMode(.tail)
                    Image(ds: "chevron-down", size: iconSize(9, scaled: false), medium: true).foregroundColor(dim)
                }.padding(.horizontal, DS.Space.s4).frame(height: DS.Layout.controlHeightSm)
                    .contentShape(Rectangle())
            }.buttonStyle(.plain).frame(maxWidth: 260).help("\(s.project) · Show projects…").accessibilityLabel("Projects: \(s.project)")
        }
    }
}
/// Floors in a window's title bar, top right; the project chip in its middle.
func floorBar(_ w: NSWindow, _ f: Floors) {
    let a = NSTitlebarAccessoryViewController(), h = NSHostingView(rootView: f)
    h.frame = NSRect(x: 0, y: 0, width: Floors.width + devTagWidth + DS.Space.s8 + DS.Space.s2, height: 28)  // the trailing pad, and 2 of slack
    a.view = h; a.layoutAttribute = .trailing
    w.addTitlebarAccessoryViewController(a)
    guard let tb = w.standardWindowButton(.closeButton)?.superview else { return }  // the title bar itself: no accessory slot is centered
    let p = NSHostingView(rootView: ProjectChip(s: f.s, look: f.look, pick: f.pick)); p.translatesAutoresizingMaskIntoConstraints = false
    tb.addSubview(p)
    let mid = p.centerXAnchor.constraint(equalTo: tb.centerXAnchor); mid.priority = .defaultHigh  // centered, unless the floors are in the way
    NSLayoutConstraint.activate([mid, p.centerYAnchor.constraint(equalTo: tb.centerYAnchor),
                                 p.trailingAnchor.constraint(lessThanOrEqualTo: tb.trailingAnchor, constant: -(h.frame.width + 8))])  // clear of the floors (same superview: safe at creation)
}

/// A window as a picture in the ride's overlay (top-left coordinates): its title band, then its content.
struct Shot { var img: NSImage?; var band: NSColor, rect: CGRect, top: CGFloat }
struct Squash { var sx = 1.0, sy = 1.0, r = 12.0, a = 1.0 }
final class RideState: ObservableObject {
    @Published var from = Squash()
    @Published var to = Squash(sx: 0.02, sy: 0.02, r: 300, a: 0)
    @Published var veil = 0.0
    @Published var tone = 0.0
    @Published var toShot: Shot?
}
/// The ride: the window you leave shrinks to a spot, the other grows out of the same spot.
struct RideView: View {
    let from: Shot, spot: CGPoint
    @ObservedObject var s: RideState
    func win(_ w: Shot, _ q: Squash) -> some View {
        VStack(spacing: 0) {
            Color(nsColor: w.band).frame(height: w.top)
            if let i = w.img { Image(nsImage: i).resizable() } else { Color(nsColor: w.band) }
        }
        .background(Color(nsColor: w.band)).frame(width: w.rect.width, height: w.rect.height).clipShape(RoundedRectangle(cornerRadius: q.r))
        .scaleEffect(x: q.sx, y: q.sy, anchor: UnitPoint(x: (spot.x - w.rect.minX) / w.rect.width, y: (spot.y - w.rect.minY) / w.rect.height))
        .opacity(q.a).offset(x: w.rect.minX, y: w.rect.minY)
    }
    var body: some View {
        ZStack(alignment: .topLeading) {
            ZStack { Color(DS.Palette.bgCanvas, dark: true); Color(DS.Palette.bgCanvas, dark: false).opacity(s.tone) }.opacity(s.veil)
            win(from, s.from)
            if let t = s.toShot { win(t, s.to) }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
}
