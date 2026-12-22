import SwiftUI

/// One of the three launch floors or appearances. The ring, checkmark and selected
/// trait distinguish the choice even when the accent is Graphite.
struct SettingsChoice: View {
    let title: String
    var subtitle: String?
    let selected: Bool
    let floor: String
    let dark: Bool?  // nil shows the split light/dark System appearance
    var theme: DSTheme?  // a Theme choice (§2.6): the window in that theme's colours and UI font, with your accent and Advanced colours
    let choose: () -> Void
    @FocusState private var focused: Bool
    @StateObject private var hover = Flag()  // not @State: see Config.swift

    var body: some View {
        let role = selected ? DS.TypeRole.strong : DS.TypeRole.body
        Button(action: choose) {
            VStack(spacing: DS.Space.s8) {
                ZStack {
                    miniature(dark ?? false)
                    if dark == nil {
                        miniature(true).mask(Rectangle().scaleEffect(x: 0.5, y: 1, anchor: .trailing))
                    }
                }
                .frame(height: 104)
                .clipShape(RoundedRectangle(cornerRadius: DS.Radius.md))
                .overlay(RoundedRectangle(cornerRadius: DS.Radius.md).strokeBorder(hover.on || focused ? edge : line))
                .overlay {
                    if selected {
                        RoundedRectangle(cornerRadius: DS.Radius.lg)
                            .strokeBorder(Color(accentSet.ring, dark: isDark), lineWidth: 2).padding(-DS.Space.s4)
                    }
                }
                VStack(spacing: DS.Space.s2) {
                    HStack(spacing: DS.Space.s4) {
                        if selected {
                            Image(ds: "check", size: DS.Space.s12, medium: true)
                                .foregroundColor(Color(accentSet.onSolid, dark: isDark))
                                .frame(width: DS.Space.s16, height: DS.Space.s16).background(Circle().fill(accent))
                        }
                        Text(title).font(theme.map { sys(size: role.size, weight: role.fontWeight, design: $0.mono ? .monospaced : .default) } ?? ds(role))
                            .foregroundColor(fg)
                    }
                    if let subtitle {
                        Text(subtitle).font(ds(DS.TypeRole.caption)).foregroundColor(dim)
                            .multilineTextAlignment(.center).fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            .frame(maxWidth: .infinity).contentShape(Rectangle())
        }.buttonStyle(.plain).focused($focused).onHover { hover.on = $0 }
            .accessibilityLabel(theme == nil ? title : "\(title) theme")
            .accessibilityHint(subtitle ?? "").accessibilityAddTraits(selected ? .isSelected : [])
    }

    private func miniature(_ dark: Bool) -> some View {
        let p = theme.map(themedPalette) ?? DS.palette
        return SettingsMiniature(floor: floor, dark: dark, colors: theme.map { themeAccent($0, surface: p.bgSurface) } ?? accentSet,
                                 p: p, titleDesign: theme.map { $0.mono ? .monospaced : .default })
            .padding(.horizontal, DS.Space.s16).padding(.top, DS.Space.s16)
            .background(Color(p.elementHover, dark: dark))
    }
}

/// The same window in every choice. These small diagrams draw only app chrome
/// and sample marks, so opening Settings never starts another terminal or WebView.
private struct SettingsMiniature: View {
    let floor: String
    let dark: Bool
    let colors: AccentSet
    let p: DSPalette  // the colours it's drawn in: the theme you're on, or the one a theme choice offers
    let titleDesign: Font.Design?  // a theme choice sets the window's title in that theme's UI font, the one thing bars can't show

    private func ink(_ token: DSColor) -> Color { Color(token, dark: dark) }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: DS.Space.s2) {
                ForEach(0..<3) { _ in Circle().fill(ink(p.borderDefault)).frame(width: 4, height: 4) }
                Spacer()
            }
            .padding(.horizontal, DS.Space.s4).frame(height: DS.Space.s16)
            .overlay {
                if let titleDesign {
                    // the bar is a fixed 16pt, so the title stays caption-sized whatever Settings › Text size says
                    Text("Greenlight").font(sys(size: DS.TypeRole.caption.size * 13 / fontSize, weight: .medium, design: titleDesign))
                        .foregroundColor(ink(p.fgDefault)).lineLimit(1)  // the one piece of primary text, so your Text colour shows
                } else {
                    Capsule().fill(ink(p.borderSubtle)).frame(width: DS.Space.s32, height: 3)
                }
            }
            .background(ink(p.bgChrome))
            Rectangle().fill(ink(p.borderSubtle)).frame(height: 1)
            if floor == "greenlight" { center } else { terminal.frame(maxHeight: .infinity, alignment: .top) }
        }
        .background(ink(p.bgSurface))
        .clipShape(RoundedRectangle(cornerRadius: DS.Radius.sm))
        .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(ink(p.borderDefault)))
        .padding(.bottom, -DS.Space.s8)
    }

    private var center: some View {
        HStack(spacing: 0) {
            VStack(spacing: 0) {
                ForEach(0..<3) { row in
                    HStack(spacing: 0) {
                        ForEach(0..<(row == 1 ? 4 : 3), id: \.self) { column in
                            cell(row: row, column: column)
                        }
                    }
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(ink(p.bgCanvas))
            Rectangle().fill(ink(p.borderSubtle)).frame(width: 1)
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                Capsule().fill(ink(p.elementRest)).frame(height: 10).padding(.leading, DS.Space.s24)
                HStack(spacing: DS.Space.s4) {
                    Image(nsImage: GreenlightMark.image(.lit, size: 10)).foregroundColor(ink(p.fgMuted))
                    VStack(alignment: .leading, spacing: DS.Space.s4) {
                        bar(p.fgFaint)
                        bar(p.borderDefault).padding(.trailing, DS.Space.s12)
                    }
                }
                HStack {
                    bar(p.borderDefault)
                    Image(ds: "arrow-up", size: 10, medium: true).padding(DS.Space.s2)
                        .foregroundColor(ink(colors.onSolid)).background(ink(colors.solid))
                        .clipShape(RoundedRectangle(cornerRadius: DS.Radius.xs))
                }.padding(DS.Space.s2).background(RoundedRectangle(cornerRadius: DS.Radius.xs).fill(ink(p.elementRest)))
            }.padding(.horizontal, DS.Space.s8).frame(maxWidth: .infinity)
        }
    }

    private func cell(row: Int, column: Int) -> some View {
        let working = (row == 0 && column == 1) || (row == 2 && column == 0)
        let needs = row == 1 && column == 2
        let fill = working ? p.statusWorkingSolid : needs ? p.statusNeedsSolid : p.borderSubtle
        return Image(ds: "hex-fill", size: 14).foregroundColor(ink(fill)).overlay {
            if working { Image(ds: "working", size: 9).foregroundColor(ink(p.statusWorkingOnSolid)) }
            if needs { Image(ds: "needs", size: 9).foregroundColor(ink(p.statusNeedsOnSolid)) }
        }
    }

    private func bar(_ color: DSColor) -> some View {
        Capsule().fill(ink(color)).frame(height: 3)
    }

    private var terminal: some View {
        HStack(spacing: 0) {
            if floor == "basement" {
                VStack(spacing: DS.Space.s8) {
                    ForEach(0..<5) { i in
                        HStack(spacing: DS.Space.s4) {
                            Circle().fill(ink(i == 2 ? colors.solid : p.borderHover)).frame(width: 4)
                            bar(p.borderDefault)
                        }.frame(height: 4)
                    }
                }.padding(.horizontal, DS.Space.s8).frame(width: DS.Space.s48).frame(maxHeight: .infinity)
                    .background(ink(p.bgChrome))
                Rectangle().fill(ink(p.borderSubtle)).frame(width: 1)
            }
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                bar(colors.fg).padding(.trailing, DS.Space.s24)
                bar(p.fgFaint).padding(.trailing, DS.Space.s8)
                bar(p.fgFaint).padding(.trailing, DS.Space.s32)
                bar(colors.fg).padding(.trailing, DS.Space.s16)
                Rectangle().fill(ink(p.fgDefault)).frame(width: 4, height: 8).padding(.top, DS.Space.s4)
            }.padding(DS.Space.s12).frame(maxHeight: .infinity, alignment: .top)
        }
    }
}

/// Use the same look and typeface as the conversation, including Phosphor's fixed dark palette.
struct SettingsChatPreview: View, Looked {
    let look: Int  // changes when the fonts, size, accent or appearance change

    var body: some View {
        VStack(alignment: .leading, spacing: DS.Space.s12) {
            HStack {
                Spacer(minLength: DS.Space.s48)
                Text("Which changes need me?").font(chatFace(size: DS.TypeRole.bodyCopy.size)).foregroundColor(fg)
                    .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s8)
                    .background(RoundedRectangle(cornerRadius: DS.Radius.md).fill(bubble))
            }
            Text("One change needs your answer. The rest are still running.")
                .font(chatFace(size: DS.TypeRole.bodyCopy.size)).foregroundColor(fg)
            HStack(spacing: DS.Space.s8) {
                Label { Text("Needs you") } icon: { Image(ds: "needs", size: iconSize(DS.TypeRole.label.size)) }.foregroundColor(needsInk)
                Label { Text("Working") } icon: { Image(ds: "working", size: iconSize(DS.TypeRole.label.size)) }.foregroundColor(working)
                Spacer(minLength: DS.Space.s8)
                Text("Answer").foregroundColor(onAccent).padding(.horizontal, DS.Space.s12)
                    .frame(height: DS.Layout.controlHeightMd).background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(accent))
            }.font(ds(DS.TypeRole.label, mono: mono))
        }.padding(DS.Space.s16)
            .background(RoundedRectangle(cornerRadius: DS.Radius.md).fill(bg))
            .overlay(RoundedRectangle(cornerRadius: DS.Radius.md).strokeBorder(line))
            .accessibilityElement(children: .combine).accessibilityLabel("Chat preview")
    }
}
