import AppKit
import SwiftUI

// MARK: app

/// The orb's look: hovered, pressed (FloatHost reports it), and which way it goes from here.
final class OrbState: ObservableObject { @Published var hover = false; @Published var pressed = false; @Published var up = true; var tap: () -> Void = {} }

/// The orb's face (brand/DESIGN.md §8.4): the mark on a 40pt bg.raised disc with elevation 2; hovered, a step higher (no
/// animation). Up (to Center) the mark is lit in the accent; down (to the Basement) it's the terminal glyph.
/// The matte, traffic-light and terminal-disc faces are retired.
struct LevelFace: View {
    let up: Bool
    var hover = false
    @Environment(\.colorScheme) private var scheme
    var body: some View {
        let d = scheme == .dark
        Circle().fill(Color(DS.Palette.bgRaised, dark: d))
            .overlay(Circle().strokeBorder(Color(DS.Palette.borderSubtle, dark: d), lineWidth: 1))  // elevation's 1px ring
            .shadow(color: .black.opacity(d ? 0.35 : 0.06), radius: 2, y: 2)
            .shadow(color: .black.opacity(d ? 0.45 : 0.10), radius: hover ? 14 : 10, y: hover ? 6 : 4)  // elevation 2; 2+ hovered
            .overlay(up ? AnyView(ZStack {  // the mark: blades muted, its light in the accent
                    Image(nsImage: GreenlightMark.image(.idle, size: 22)).foregroundColor(Color(DS.Palette.fgMuted, dark: d))
                    Image(nsImage: GreenlightMark.image(.light, size: 22)).foregroundColor(Color(accentSet.fg, dark: d))
                }) : AnyView(Image(ds: "terminal", size: iconSize(DS.TypeRole.titleSm.size, scaled: false), medium: true)
                    .foregroundColor(Color(DS.Palette.fgDefault, dark: d))))
            .frame(width: 40, height: 40)
    }
}

/// The window bar's floor control (§10.19): the §10.3 segmented recipe, Mezzanine, Center, Basement and Pipe, each with its glyph. Only the
/// current floor shows its name; the others are glyphs with a tooltip. No floor colours, no glow.
final class FloorState: ObservableObject { @Published var at = "pipe"; @Published var project = ""; @Published var colors = [String]() }  // project: the window's, centered in the title bar; colors: its projects' (none: All projects)
struct Floors: View {
    @ObservedObject var s: FloorState
    @ObservedObject var look: ChromeLook  // bumps only when appearance/theme/font changes (never on chat keystrokes/ticks)
    var pick: () -> Void = {}  // the project chip: a terminal window's Open projects, L1's menu
    let go: (String) -> Void
    /// (floor, name, glyph), top to bottom. Mezzanine is Center's window with its page on your goals (its page says which, DashboardCommand.floor),
    /// so it isn't a window to restore or launch into. Mezzanine = the bolt, center = the mark, basement = terminal, pipe = a single pane.
    static let levels = [("mezzanine", "Mezzanine", "bolt"), ("greenlight", "Center", "hex"), ("basement", "Basement", "terminal"), ("pipe", "Pipe", "window")]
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

/// The orb: in the Basement it goes up to Greenlight Center, there it comes back down; drag puts it anywhere.
struct OrbFace: View {
    @ObservedObject var s: OrbState
    var body: some View {
        LevelFace(up: s.up, hover: s.hover).scaleEffect(s.pressed ? 0.97 : 1).frame(width: 64, height: 64)  // the panel leaves room for the shadow
            .contentShape(Circle()).onHover { s.hover = $0 }
            .help(s.up ? "Up to Greenlight Center · ⌘⇧G\nDrag to reposition" : "Down to the Basement (terminal) · ⌘⇧T\nDrag to reposition")
            .accessibilityElement().accessibilityLabel(s.up ? "Go up to Greenlight Center" : "Go down to the Basement").accessibilityAddTraits(.isButton)
            .accessibilityAction { s.tap() }  // VoiceOver's press: the same ride as a click
    }
}

/// A window as a picture in the ride's overlay (top-left coordinates): its title band, then its content.
struct Shot { var img: NSImage?; var band: NSColor, rect: CGRect, top: CGFloat }
struct Squash { var sx = 1.0, sy = 1.0, r = 12.0, a = 1.0 }
final class RideState: ObservableObject {
    @Published var from = Squash()
    @Published var to = Squash(sx: 0.02, sy: 0.02, r: 300, a: 0)
    @Published var veil = 0.0
    @Published var tone = 0.0
    @Published var flip = 0.0
    @Published var faceUp = true
    @Published var toShot: Shot?
}
/// The ride: the window you leave shrinks into the orb, the orb flips, the other grows out of the same spot.
struct RideView: View {
    let up: Bool, from: Shot, orb: CGPoint; var face = true
    @ObservedObject var s: RideState
    func win(_ w: Shot, _ q: Squash) -> some View {
        VStack(spacing: 0) {
            Color(nsColor: w.band).frame(height: w.top)
            if let i = w.img { Image(nsImage: i).resizable() } else { Color(nsColor: w.band) }
        }
        .background(Color(nsColor: w.band)).frame(width: w.rect.width, height: w.rect.height).clipShape(RoundedRectangle(cornerRadius: q.r))
        .scaleEffect(x: q.sx, y: q.sy, anchor: UnitPoint(x: (orb.x - w.rect.minX) / w.rect.width, y: (orb.y - w.rect.minY) / w.rect.height))
        .opacity(q.a).offset(x: w.rect.minX, y: w.rect.minY)
    }
    var body: some View {
        ZStack(alignment: .topLeading) {
            ZStack { Color(DS.Palette.bgCanvas, dark: true); Color(DS.Palette.bgCanvas, dark: false).opacity(s.tone) }.opacity(s.veil)
            win(from, s.from)
            if let t = s.toShot { win(t, s.to) }
            if face { LevelFace(up: s.faceUp).rotation3DEffect(.degrees(s.flip), axis: (x: 0, y: 1, z: 0)).position(orb) }  // Floating orbs off: the windows still squash and grow, with no orb between them
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
}

/// Borderless floating bits (the orb): click runs `onClick`; `draggable` ones move with the mouse and report `onMoved`.
final class FloatHost<V: View>: NSHostingView<V> {
    var onClick: () -> Void = {}, onMoved: () -> Void = {}, onPress: (Bool) -> Void = { _ in }
    var draggable = false
    var inside: () -> NSRect? = { nil }  // drags stay within this frame (the dashboard window)
    private var down = NSPoint.zero, origin = NSPoint.zero, moved = false
    override func acceptsFirstMouse(for e: NSEvent?) -> Bool { true }
    override func mouseDown(with e: NSEvent) { down = NSEvent.mouseLocation; origin = window?.frame.origin ?? .zero; moved = false; onPress(true) }
    override func mouseDragged(with e: NSEvent) {
        guard draggable else { return }
        let p = NSEvent.mouseLocation
        if !moved && hypot(p.x - down.x, p.y - down.y) < 3 { return }  // a click that wobbled
        moved = true
        var o = NSPoint(x: origin.x + p.x - down.x, y: origin.y + p.y - down.y)
        if let r = inside(), let s = window?.frame.size {
            o.x = min(max(o.x, r.minX), r.maxX - s.width); o.y = min(max(o.y, r.minY), r.maxY - s.height)
        }
        window?.setFrameOrigin(o)
    }
    override func mouseUp(with e: NSEvent) { onPress(false); moved ? onMoved() : onClick() }
}

