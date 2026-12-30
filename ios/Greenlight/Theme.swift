import SwiftUI

// Greenlight's tokens (Tokens.swift, from brand/DESIGN.md) as SwiftUI: colours that follow the appearance, type that follows the
// text size setting, and the few controls every screen shares. The only file that may turn a token into a font size.

extension Color {
    /// The token in the current appearance; `strong` is its Increase Contrast step.
    init(_ t: DSColor, strong: DSColor? = nil) {
        self.init(uiColor: UIColor { $0.accessibilityContrast == .high ? (strong ?? t).ui(dark: $0.userInterfaceStyle == .dark) : t.ui(dark: $0.userInterfaceStyle == .dark) })
    }
    static let canvas = Color(DS.Palette.bgCanvas), surface = Color(DS.Palette.bgSurface), raised = Color(DS.Palette.bgRaised), sunken = Color(DS.Palette.bgSunken)
    static let ink = Color(DS.Palette.fgDefault), muted = Color(DS.Palette.fgMuted, strong: DS.IncreasedContrast.fgMuted)
    static let hairline = Color(DS.Palette.borderSubtle, strong: DS.IncreasedContrast.borderSubtle)
    static let edge = Color(DS.Palette.borderDefault, strong: DS.IncreasedContrast.borderDefault)
    static let go = Color(DS.Palette.accentSolid), onGo = Color(DS.Palette.accentOnSolid), goInk = Color(DS.Palette.accentFg), goTint = Color(DS.Palette.accentSubtle)
    static let needs = Color(DS.Palette.statusNeedsFg), crashed = Color(DS.Palette.statusCrashedFg)
}

/// A type role at the reader's text size, with the role's line height.
private struct TypeRole: ViewModifier {
    let role: DSType, weight: Int
    @ScaledMetric(relativeTo: .body) private var scale: CGFloat = 1

    func body(content: Content) -> some View {
        let w: Font.Weight = weight >= 700 ? .bold : weight >= 600 ? .semibold : weight >= 500 ? .medium : .regular
        content.font(.system(size: role.size * scale, weight: w)).lineSpacing(max(0, role.line - role.size * 1.2) * scale)  // SF's own line is 1.2
    }
}

extension View {
    func type(_ role: DSType, _ weight: Int? = nil) -> some View { modifier(TypeRole(role: role, weight: weight ?? role.weight)) }

    /// A card: the surface, a hairline and the large radius.
    func card() -> some View {
        padding(DS.Space.s16)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.surface, in: .rect(cornerRadius: DS.Radius.lg))
            .overlay(RoundedRectangle(cornerRadius: DS.Radius.lg).strokeBorder(Color.hairline))
    }
}

/// One of Greenlight's icons, growing with the text beside it. Decorative: the words beside it say what it means.
struct Icon: View {
    let name: String, size: CGFloat
    @ScaledMetric(relativeTo: .body) private var scale: CGFloat = 1
    init(_ name: String, _ size: CGFloat = 16) { (self.name, self.size) = (name, size) }
    var body: some View { Image(ds: name, size: (size * scale).rounded()).accessibilityHidden(true).alignmentGuide(.firstTextBaseline) { $0[.bottom] * 0.86 } }  // centred on the capitals
}

/// DESIGN.md §10.2's buttons at a thumb's size: 44 points high, or more when the words wrap.
struct DSButton: ButtonStyle {
    enum Kind { case primary, secondary, quiet, danger }
    let kind: Kind
    @Environment(\.isEnabled) private var on

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .type(DS.TypeRole.titleSm, kind == .primary ? 600 : 500)
            .multilineTextAlignment(.center)
            .foregroundStyle(!on ? Color.muted : kind == .primary ? .onGo : kind == .danger ? .crashed : kind == .quiet ? .muted : .ink)
            .padding(.horizontal, DS.Space.s12)
            .padding(.vertical, DS.Space.s8)
            .frame(maxWidth: kind == .quiet ? nil : .infinity, minHeight: 44)
            .background(kind == .primary && on ? Color.go : kind == .quiet ? .clear : .raised, in: .rect(cornerRadius: DS.Radius.md))
            .overlay { if kind == .secondary || kind == .danger || kind == .primary && !on { RoundedRectangle(cornerRadius: DS.Radius.md).strokeBorder(on ? Color.edge : .hairline) } }
            .opacity(configuration.isPressed ? 0.7 : 1)  // off keeps its words readable: they can say what to do first
            .contentShape(.rect)
    }
}

extension ButtonStyle where Self == DSButton {
    static func ds(_ kind: DSButton.Kind) -> DSButton { DSButton(kind: kind) }
}

/// A line to type in that grows, at the size iOS types in. The space around the words opens the keyboard too: the text itself is only 21 points tall.
struct WordsField: View {
    let prompt: String
    @Binding var words: String
    @FocusState private var typing: Bool
    @Environment(\.dynamicTypeSize) private var size

    var body: some View {
        ZStack(alignment: .topLeading) {
            if words.isEmpty { Text(prompt).foregroundStyle(Color.muted).accessibilityHidden(true) }  // a field's own prompt is cut off at one line
            TextField("", text: $words, axis: .vertical).lineLimit(1...6).focused($typing).accessibilityLabel(prompt)
                .id(size)  // a field that grew with the text size stays that tall when the size goes back, unless it's a new one
        }
        .accessibilityElement(children: .contain).accessibilityIdentifier("words")
        .type(DS.TypeRole.title, 400)
        .padding(DS.Space.s12).contentShape(.rect).onTapGesture { typing = true }
    }
}

/// Whether a page is old enough to say so.
func isOld(_ then: Date, now: Date = .now) -> Bool {
    #if DEBUG
    if CommandLine.arguments.contains("-shortAge") { return now.timeIntervalSince(then) >= 5 }
    #endif
    return now.timeIntervalSince(then) >= 60
}

/// "12m ago", as the Mac app writes it. Safe on extreme or non-finite timestamps.
func ago(_ then: Date, now: Date = .now) -> String {
    let delta = now.timeIntervalSince(then)
    guard delta.isFinite, delta >= 60 else { return "just now" }
    if delta < 3600 { return "\(Int(delta / 60))m ago" }
    if delta < 86400 { return "\(Int(delta / 3600))h ago" }
    let days = delta / 86400
    return days < 36500 ? "\(Int(days))d ago" : "long ago"
}
