import AppKit
import SwiftUI

/// A color scheme: four base colors; the surfaces and text greys are mixed from bg and fg.
struct Theme {
    let name: String, bg, fg, accent, bubble: NSColor
    init(_ name: String, _ bg: String, _ fg: String, _ accent: String, _ bubble: String) {
        (self.name, self.bg, self.fg, self.accent, self.bubble) = (name, hex(bg), hex(fg), hex(accent), hex(bubble))
    }
    func blend(_ f: CGFloat) -> NSColor { bg.blended(withFraction: f, of: fg) ?? fg }
    var dark: Bool { (bg.usingColorSpace(.sRGB)?.brightnessComponent ?? 0) < 0.5 }
}

/// Small icons in a fixed frame (close, chevron, check), before iconSize().
let glyphSize: CGFloat = 9
/// Status colours (brand/DESIGN.md §2.4) in the app's appearance: one meaning each, never the accent. The solid fills are for
/// the states asking for you (needs, crashed); the rest use their text step. Queued, waiting and done are neutral.
enum StatusInk {
    static func c(_ t: DSColor) -> Color { Color(t, dark: isDark) }
    static var needs: Color { c(DS.Palette.statusNeedsSolid) }
    static var yourMove: Color { c(DS.Palette.statusYourMoveFg) }
    static var working: Color { c(DS.Palette.statusWorkingFg) }
    static var crashed: Color { c(DS.Palette.statusCrashedSolid) }
    static var queued: Color { c(DS.Palette.statusQueuedFg) }
    static var done: Color { c(DS.Palette.statusDoneFg) }
    static var needsInk: Color { c(DS.Palette.statusNeedsFg) }
    static var crashedInk: Color { c(DS.Palette.statusCrashedFg) }
    static var workingInk: Color { c(DS.Palette.statusWorkingFg) }
}

func hex(_ s: String) -> NSColor {
    let v = Int(s, radix: 16) ?? 0
    return NSColor(srgbRed: CGFloat(v >> 16 & 255) / 255, green: CGFloat(v >> 8 & 255) / 255, blue: CGFloat(v & 255) / 255, alpha: 1)
}

/// Parse a WebKit computed CSS colour string (`rgb(r, g, b)` or `color(srgb r g b)`) into an opaque sRGB NSColor.
func parseCSSColor(_ css: String) -> NSColor? {
    let k = css.hasPrefix("color(") ? 1.0 : 255.0
    let n = css.split(whereSeparator: { !"0123456789.".contains($0) }).compactMap { Double($0) }
    guard n.count == 3 || (n.count == 4 && n[3] >= 0.99) else { return nil }
    return NSColor(srgbRed: n[0] / k, green: n[1] / k, blue: n[2] / k, alpha: 1)
}

/// Distinct hue palette for dashboard.html's Open projects tiles (legacy; terminal.html uses --ds-neutral-9).
func projectChipPalette(dark: Bool) -> [String] {
    dark
        ? ["#FF9F0A", "#4DA3FF", "#30D158", "#C597FF", "#66D4CF", "#FFD60A", "#FF6259"]
        : ["#B25000", "#0969DA", "#1A7F37", "#8250DF", "#0E7C77", "#8A6A00", "#C9372C"]
}
let projectChipNeutralHex = "#8E8E93"

/// Palettes from popular terminal and editor themes.
let themes = [
    Theme("Greenlight", "1C1C1F", "ECECEE", "F5A524", "2563EB"),
    Theme("Dracula", "282A36", "F8F8F2", "BD93F9", "6272A4"),
    Theme("Nord", "2E3440", "ECEFF4", "88C0D0", "5E81AC"),
    Theme("Tokyo Night", "1A1B26", "C0CAF5", "7AA2F7", "3D59A1"),
    Theme("Catppuccin Mocha", "1E1E2E", "CDD6F4", "CBA6F7", "585B70"),
    Theme("Gruvbox Dark", "282828", "EBDBB2", "FE8019", "458588"),
    Theme("Solarized Dark", "002B36", "EEE8D5", "B58900", "268BD2"),
    Theme("One Dark", "282C34", "ABB2BF", "61AFEF", "7E4E9E"),
    Theme("Monokai", "272822", "F8F8F2", "A6E22E", "AE2B5E"),
    Theme("Rosé Pine", "191724", "E0DEF4", "EBBCBA", "31748F"),
    Theme("Kanagawa", "1F1F28", "DCD7BA", "E6C384", "2D4F67"),
    Theme("Everforest", "2D353B", "D3C6AA", "A7C080", "3A6B67"),
    Theme("GitHub Dark", "0D1117", "E6EDF3", "2F81F7", "1F6FEB"),
    Theme("Homebrew", "000000", "28FE14", "28FE14", "0A5C0A"),
    Theme("Solarized Light", "FDF6E3", "586E75", "B58900", "268BD2"),
    Theme("Catppuccin Latte", "EFF1F5", "4C4F69", "8839EF", "1E66F5"),
    Theme("GitHub Light", "FFFFFF", "1F2328", "0969DA", "0969DA"),
    Theme("One Light", "FAFAFA", "383A42", "4078F2", "4078F2"),
    Theme("Gruvbox Light", "FBF1C7", "3C3836", "AF3A03", "076678"),
    Theme("Rosé Pine Dawn", "FAF4ED", "575279", "D7827E", "286983"),
    Theme("Tokyo Night Day", "E1E2E7", "3760BF", "2E7DE9", "2E7DE9"),
]
/// The accents (brand/DESIGN.md §2.3): Signal (the default), Teal and Graphite. Each is the 12-step scale's semantic set.
struct AccentSet { let id, name: String; let solid, hover, fg, subtle, ring, onSolid: DSColor }
let accents = [
    AccentSet(id: "signal", name: "Signal", solid: DS.Palette.accentSolid, hover: DS.Palette.accentHover, fg: DS.Palette.accentFg,
              subtle: DS.Palette.accentSubtle, ring: DS.Palette.accentRing, onSolid: DS.Palette.accentOnSolid),
    AccentSet(id: "teal", name: "Teal", solid: DS.AccentTeal.solid, hover: DS.AccentTeal.hover, fg: DS.AccentTeal.fg,
              subtle: DS.AccentTeal.subtle, ring: DS.AccentTeal.ring, onSolid: DS.AccentTeal.onSolid),
    AccentSet(id: "graphite", name: "Graphite", solid: DS.AccentGraphite.solid, hover: DS.AccentGraphite.hover, fg: DS.AccentGraphite.fg,
              subtle: DS.AccentGraphite.subtle, ring: DS.AccentGraphite.ring, onSolid: DS.AccentGraphite.onSolid),
]
/// An accent from before the redesign (one of eight swatch hexes, or nil for the theme's own) to the nearest of the three
/// (§2.3): Cyan, Blue and Purple become Teal; Green, Amber, Orange, Rose, Pink and the theme's own become Signal.
func migratedAccent(_ oldHex: String?) -> String { ["2AC3DE", "7AA2F7", "BD93F9"].contains(oldHex?.uppercased() ?? "") ? "teal" : "signal" }
/// Fonts from terminal apps; only the installed ones are offered.
let fontChoices = ["System", "SF Mono", "Menlo", "Monaco", "JetBrains Mono", "Fira Code", "Cascadia Code", "Hack", "Source Code Pro",
                   "IBM Plex Mono", "Iosevka", "Berkeley Mono", "Geist Mono", "Inter", "Helvetica Neue", "Avenir Next"]
    .filter { ["System", "SF Mono"].contains($0) || NSFontManager.shared.availableFontFamilies.contains($0) }

func named(_ key: String, _ fallback: String) -> Theme { themes.first { $0.name == (ud.string(forKey: key) ?? fallback) } ?? themes[0] }
var darkTheme = named("darkTheme", "Greenlight")
var lightTheme = named("lightTheme", "GitHub Light")
/// Settings › Appearance › Appearance (§2.2): "auto" follows macOS (the default); "light" or "dark" overrides it for every
/// window, through NSApp.appearance. No window or floor forces its own.
var appearanceMode: String { ud.string(forKey: "appearance") ?? "auto" }
var appAppearance: NSAppearance? { appearanceMode == "auto" ? nil : NSAppearance(named: appearanceMode == "dark" ? .darkAqua : .aqua) }
var isDark: Bool { appearanceMode == "auto" ? NSApp.effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua : appearanceMode == "dark" }
/// The terminal canvas's theme for the current appearance (§2.5: named themes style the terminal only).
var theme: Theme { isDark ? darkTheme : lightTheme }
/// The accent's id ("signal", "teal", "graphite"); a stored pre-redesign swatch migrates once.
var accentName = ud.string(forKey: "accentName").flatMap { n in accents.contains { $0.id == n } ? n : nil } ?? migratedAccent(ud.string(forKey: "accent"))
var accentSet: AccentSet { accents.first { $0.id == accentName } ?? accents[0] }
/// Settings › Appearance › Theme (brand/DESIGN.md §2.6): Forest (the default), Night shift or Phosphor.
var themeName = ud.string(forKey: "themeName").flatMap { n in DSPalette.themes.contains { $0.id == n } ? n : nil } ?? DSPalette.themes[0].id
var themeSet: DSTheme { DSPalette.themes.first { $0.id == themeName } ?? DSPalette.themes[0] }
/// Settings › Appearance › Advanced: key colours over the theme, per appearance ("light"/"dark" → key → "RRGGBB").
var customColors: [String: [String: String]] = cleanCustomColors(ud.dictionary(forKey: "themeColors"))
/// The key colours the Advanced view offers, in its order: (key, label). Everything else in the theme follows them.
let customColorKeys: [(id: String, name: String)] = [
    ("canvas", "Background"), ("chrome", "Bars and sidebar"), ("surface", "Cards and panels"), ("fg", "Text"), ("muted", "Secondary text"),
    ("accent", "Accent"), ("needs", "Needs you"), ("your_move", "Your move"), ("working", "Working"), ("crashed", "Crashed"),
]
/// Only known keys and six-digit hex survive, so a bad stored value can't reach a page.
func cleanCustomColors(_ raw: [String: Any]?) -> [String: [String: String]] {
    let keys = Set(customColorKeys.map(\.id))
    var out: [String: [String: String]] = [:]
    for mode in ["light", "dark"] {
        guard let m = raw?[mode] as? [String: Any] else { continue }
        let kept = m.compactMapValues { v -> String? in
            guard let h = (v as? String)?.uppercased().replacingOccurrences(of: "#", with: ""), h.count == 6, UInt32(h, radix: 16) != nil else { return nil }
            return h
        }.filter { keys.contains($0.key) }
        if !kept.isEmpty { out[mode] = kept }
    }
    return out
}
/// The page variables each key colour sets: the token itself, and for a status its tint and edge, mixed over the surface.
private let customColorVars: [String: [String]] = [
    "canvas": ["--ds-bg-canvas"], "chrome": ["--ds-bg-chrome"], "surface": ["--ds-bg-surface", "--ds-bg-raised"], "fg": ["--ds-fg-default"],
    "muted": ["--ds-fg-muted"], "accent": ["--ds-accent-solid", "--ds-accent-hover", "--ds-accent-ring", "--ds-accent-fg"],
    "needs": ["--ds-status-needs-solid"], "your_move": ["--ds-status-your-move-fg"], "working": ["--ds-status-working-fg"], "crashed": ["--ds-status-crashed-solid"],
]
private let statusTints: [String: String] = ["needs": "needs", "your_move": "your-move", "working": "working", "crashed": "crashed"]
/// Every variable the custom colours can set, so a page drops the ones no longer chosen.
let customColorVarNames: [String] = (customColorVars.values.flatMap { $0 } + statusTints.values.flatMap { ["--ds-status-\($0)-bg", "--ds-status-\($0)-border"] }).sorted()
/// The custom colours as page variables for one appearance: name → CSS value (hex, or a color-mix of a hex over the surface).
func customColorCSS(dark: Bool) -> [String: String] {
    var out: [String: String] = [:]
    for (k, h) in customColors[dark ? "dark" : "light"] ?? [:] {
        for v in customColorVars[k] ?? [] { out[v] = "#" + h }
        if let s = statusTints[k] {
            out["--ds-status-\(s)-bg"] = "color-mix(in srgb, #\(h) 16%, var(--ds-bg-surface))"
            out["--ds-status-\(s)-border"] = "color-mix(in srgb, #\(h) 45%, var(--ds-bg-surface))"
        }
    }
    return out
}
/// Puts the chosen theme and its custom colours into DS.Palette for the native views. Call after changing either.
func applyTheme() {
    var p = themeSet.palette
    func set(_ path: WritableKeyPath<DSPalette, DSColor>, _ key: String) {
        let l = customColors["light"]?[key].flatMap { UInt32($0, radix: 16) }, d = customColors["dark"]?[key].flatMap { UInt32($0, radix: 16) }
        guard l != nil || d != nil else { return }
        p[keyPath: path] = DSColor(light: l ?? p[keyPath: path].light, dark: d ?? p[keyPath: path].dark)
    }
    for (path, key) in [(\DSPalette.bgCanvas, "canvas"), (\.bgChrome, "chrome"), (\.bgSurface, "surface"), (\.bgRaised, "surface"), (\.fgDefault, "fg"),
                        (\.fgMuted, "muted"), (\.statusNeedsSolid, "needs"), (\.statusYourMoveFg, "your_move"), (\.statusWorkingFg, "working"),
                        (\.statusCrashedSolid, "crashed")] { set(path, key) }
    DS.palette = p
    DS.contrast = themeSet.contrast
}
var chatFont = ud.string(forKey: "chatFont") ?? "System"
var codeFont = ud.string(forKey: "codeFont") ?? "SF Mono"
/// Settings › Text size's range: the slider's, and the widest the window bar's floors are sized for (Floors.width).
let textSizes: ClosedRange<Double> = 11...17
var fontSize = min(textSizes.upperBound, max(textSizes.lowerBound, ud.object(forKey: "fontSize") as? Double ?? 13))

// The app's native colours: the semantic tokens (§2) in the current appearance.
var accent: Color {
    if let h = customColors[isDark ? "dark" : "light"]?["accent"], let v = UInt32(h, radix: 16) { return Color(DSColor(light: v, dark: v), dark: isDark) }
    return Color(accentSet.solid, dark: isDark)
}
var bg: Color { Color(DS.Palette.bgCanvas, dark: isDark) }
var fg: Color { Color(DS.Palette.fgDefault, dark: isDark) }
var card: Color { Color(DS.Palette.bgSurface, dark: isDark) }
var surface: Color { Color(DS.Palette.elementRest, dark: isDark) }
var line: Color { Color(DS.Palette.borderSubtle, dark: isDark) }
var edge: Color { Color(DS.Palette.borderDefault, dark: isDark) }
var dim: Color { Color(DS.Palette.fgMuted, dark: isDark) }
var sub: Color { Color(DS.Palette.fgMuted, dark: isDark) }
var faint: Color { Color(DS.Palette.fgFaint, dark: isDark) }
var bubble: Color { Color(DS.Palette.elementRest, dark: isDark) }

/// Lightweight appearance + assistant-name observable so window titlebars (`Floors`, `ProjectChip`) and
/// `CommandPaletteView` only re-render on theme/font/name changes instead of every `Core` keystroke, hover, or 1Hz tick.
final class ChromeLook: ObservableObject {
    @Published var look: Int = 0
    @Published var name: String = ud.string(forKey: "name") ?? "Greenlight"
}

/// Greenlight's mark (brand/icon/mark*.svg, bundled by build.sh) as template images: lit (blades and light), the blades
/// alone (idle), or the light alone (to colour it separately, as the orb does). Never coloured in the menu bar.
enum GreenlightMark {
    enum Part: String { case lit = "GreenlightMark", idle = "GreenlightMarkIdle", light = "GreenlightMarkLight" }
    private static let lock = NSLock()
    nonisolated(unsafe) private static var cache = [String: NSImage]()
    static func image(_ part: Part, size: CGFloat = 16) -> NSImage {
        let key = "\(part.rawValue)@\(size)"
        lock.lock()
        if let hit = cache[key] { lock.unlock(); return hit }
        lock.unlock()
        let img = Bundle.main.url(forResource: part.rawValue, withExtension: "svg").flatMap { NSImage(contentsOf: $0) }
            ?? DSIcon.image("hex", size: size)  // a build without the marks (swiftc alone): the board's cell stands in
        img.isTemplate = true
        img.size = NSSize(width: size, height: size)
        img.accessibilityDescription = "Greenlight"
        lock.lock()
        if let existing = cache[key] { lock.unlock(); return existing }
        if cache.count >= 64 { cache.removeAll(keepingCapacity: true) }
        cache[key] = img
        lock.unlock()
        return img
    }

    /// Menu bar template mark (#650): lit means agents are working; needs-you adds a monochrome diamond only when a banner-level item waits.
    static func menuBarImage(working: Bool, needs: Bool, size: CGFloat = 16) -> NSImage {
        let basePart: Part = working ? .lit : .idle
        guard needs else { return image(basePart, size: size) }
        let key = "\(basePart.rawValue)+needs@\(size)"
        lock.lock()
        if let hit = cache[key] { lock.unlock(); return hit }
        lock.unlock()
        let base = image(basePart, size: size)
        let composed = NSImage(size: NSSize(width: size, height: size), flipped: false) { rect in
            base.draw(in: rect)
            let scale = size / 16.0
            let cx = 13.0 * scale, cy = 13.0 * scale
            let haloR = 3.5 * scale, dotR = 2.4 * scale
            func diamond(_ r: CGFloat) -> NSBezierPath {
                let p = NSBezierPath()
                p.move(to: NSPoint(x: cx, y: cy + r))
                p.line(to: NSPoint(x: cx + r, y: cy))
                p.line(to: NSPoint(x: cx, y: cy - r))
                p.line(to: NSPoint(x: cx - r, y: cy))
                p.close()
                return p
            }
            if let cg = NSGraphicsContext.current?.cgContext {
                cg.saveGState()
                cg.setBlendMode(.clear)
                NSColor.black.setFill()
                diamond(haloR).fill()
                cg.restoreGState()
            }
            NSColor.black.setFill()
            diamond(dotR).fill()
            return true
        }
        composed.isTemplate = true
        composed.accessibilityDescription = "Greenlight — needs you"
        lock.lock()
        if let existing = cache[key] { lock.unlock(); return existing }
        if cache.count >= 64 { cache.removeAll(keepingCapacity: true) }
        cache[key] = composed
        lock.unlock()
        return composed
    }
}

/// The box an icon gets beside text of `pt` points (brand/DESIGN.md §9): about a quarter more than the type size, as SF Symbols
/// sit. It follows Settings › Text size like sys(), unless `scaled` is false.
func iconSize(_ pt: CGFloat, scaled: Bool = true) -> CGFloat { (pt * (scaled ? fontSize / 13 : 1) * 1.25).rounded() }

/// `.system(size:)` at the chosen size; `design: .monospaced` uses the code font. Interface chrome stays in the system font.
func sys(size: CGFloat, weight: Font.Weight = .regular, design: Font.Design = .default, face: String = "System") -> Font {
    let s = size * fontSize / 13, f = design == .monospaced ? codeFont : face
    if f == "System" { return .system(size: s, weight: weight, design: design) }
    if f == "SF Mono" { return .system(size: s, weight: weight, design: .monospaced) }
    return .custom(f, size: s).weight(weight)
}
extension DSType {
    var fontWeight: Font.Weight { weight >= 700 ? .bold : weight >= 600 ? .semibold : weight >= 500 ? .medium : .regular }
}
/// A type role (brand/DESIGN.md §3) as a font at Settings › Text size; `mono` sets it in the code font, `face` in the chat font.
/// A type role's font. Phosphor (§2.6) sets the system-font UI in mono; a named face is left alone.
func ds(_ t: DSType, mono: Bool = false, face: String = "System") -> Font {
    sys(size: t.size, weight: t.fontWeight, design: mono || (face == "System" && themeSet.mono) ? .monospaced : .default, face: face)
}
extension Color {
    /// A colour token in the given appearance.
    init(_ c: DSColor, dark: Bool) { self.init(nsColor: c.ns(dark: dark)) }
}
/// A colour token as an NSColor that follows whatever appearance it's drawn in (window backgrounds, AppKit views).
func dsDynamic(_ c: DSColor) -> NSColor {
    NSColor(name: nil) { a in c.ns(dark: a.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua) }
}
/// A colour token as "RRGGBB", for the places that still carry colours as hex strings (Look).
func dsHex(_ c: DSColor, dark: Bool) -> String { String(format: "%06X", dark ? c.dark : c.light) }
/// The chosen chat font: for the conversation's own text (messages, the composer, questions), not the chrome around it.
func chatFace(size: CGFloat, weight: Font.Weight = .regular) -> Font { sys(size: size, weight: weight, face: chatFont) }

/// WCAG 2 contrast ratio of two opaque colours (1…21).
func contrastRatio(_ a: NSColor, _ b: NSColor) -> Double {
    func lum(_ c: NSColor) -> Double {
        let c = c.usingColorSpace(.sRGB) ?? c
        func ch(_ v: CGFloat) -> Double { let v = Double(v); return v <= 0.04045 ? v / 12.92 : pow((v + 0.055) / 1.055, 2.4) }
        return 0.2126 * ch(c.redComponent) + 0.7152 * ch(c.greenComponent) + 0.0722 * ch(c.blueComponent)
    }
    let (x, y) = (lum(a), lum(b))
    return (max(x, y) + 0.05) / (min(x, y) + 0.05)
}
