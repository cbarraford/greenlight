import AppKit
import SwiftUI
import WebKit

struct AccentDot: View {
    @ObservedObject var c: Core
    let a: AccentSet
    @FocusState private var focused: Bool
    var body: some View {
        let on = a.id == accentName, hover = c.hint == a.name  // Tip sets the hint while hovered
        Button { c.restyle { accentName = a.id } } label: {
            VStack(spacing: DS.Space.s4) {
                Circle().fill(Color(a.solid, dark: isDark)).frame(width: 20, height: 20)
                    .overlay(Circle().stroke(on ? fg : hover || focused ? edge : Color.clear, lineWidth: 2).padding(-3))
                    .overlay { if on { Image(ds: "check", size: iconSize(glyphSize), medium: true).foregroundColor(Color(a.onSolid, dark: isDark)) } }
                    .frame(width: 28, height: 28)
                Text(a.name).font(ds(DS.TypeRole.caption)).foregroundColor(on ? fg : dim)
            }.frame(minWidth: 56).contentShape(Rectangle())
        }.buttonStyle(.plain).focused($focused)
            .modifier(Tip(c: c, text: a.name)).accessibilityLabel("\(a.name) accent\(on ? ", selected" : "")")
    }
}

/// One Settings ▸ Thinking visual choice (§10.20, as AccentDot): its live preview (stage.html#preview=<id>, the stage's own code),
/// its name under it, a ring when it's the one you're on.
struct VisualTile: View {
    @ObservedObject var c: Core
    let v: ThinkingVisual
    @FocusState private var focused: Bool
    var body: some View {
        let on = c.voice.thinkingVisual == v, hover = c.hint == v.name
        Button { c.voice.thinkingVisual = v; c.objectWillChange.send() } label: {
            VStack(spacing: DS.Space.s4) {
                Group {
                    if c.settingsOpen { VisualPreview(id: v.rawValue, dark: isDark, motion: c.voice.thinkingMotion) }
                    else { Color.clear }
                }.frame(width: 72, height: 48).clipShape(RoundedRectangle(cornerRadius: DS.Radius.sm))
                    .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).stroke(on ? fg : hover || focused ? edge : line, lineWidth: on ? 2 : 1))
                Text(v.name).font(ds(DS.TypeRole.caption)).foregroundColor(on ? fg : dim).lineLimit(1).fixedSize()
            }.contentShape(Rectangle())
        }.buttonStyle(.plain).focused($focused)
            .modifier(Tip(c: c, text: v.name)).accessibilityLabel("\(v.name) thinking visual\(on ? ", selected" : "")")
    }
}
/// A tile's preview: stage.html showing one visual alone. No message handlers, and it takes no clicks (the tile does).
struct VisualPreview: NSViewRepresentable {
    let id: String, dark: Bool, motion: Bool  // dark & motion: inputs, so changes reach updateNSView
    final class Still: WKWebView {
        var lastMotion: Bool?
        override func hitTest(_ point: NSPoint) -> NSView? { nil }
    }
    func makeNSView(context: Context) -> WKWebView {
        let cfg = WKWebViewConfiguration(); cfg.websiteDataStore = .nonPersistent()
        let w = Still(frame: .zero, configuration: cfg)
        w.setValue(false, forKey: "drawsBackground"); w.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)  // the app's theme, as Settings wears it
        load(w)
        return w
    }
    func updateNSView(_ w: WKWebView, context: Context) {
        w.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
        if let s = w as? Still, s.lastMotion != motion { load(s) }
    }
    static func dismantleNSView(_ w: WKWebView, coordinator: ()) {
        w.stopLoading()
        w.loadHTMLString("", baseURL: nil)
    }
    private func load(_ w: Still) {
        w.lastMotion = motion
        if let u = page("stage"), var q = URLComponents(url: u, resolvingAgainstBaseURL: false) {
            q.fragment = motion ? "preview=\(id)" : "preview=\(id)&still=1"
            if let p = q.url { w.loadFileURL(p, allowingReadAccessTo: u) }
        }
    }
}

/// The system sidebar material (§5: glass and materials only in native chrome).
struct SidebarMaterial: NSViewRepresentable {
    func makeNSView(context: Context) -> NSVisualEffectView { let v = NSVisualEffectView(); v.material = .sidebar; v.blendingMode = .behindWindow; v.state = .followsWindowActiveState; return v }
    func updateNSView(_ v: NSVisualEffectView, context: Context) {}
}

struct SettingsWindowView: View {
    @ObservedObject var c: Core
    var body: some View {
        if c.settingsOpen { SettingsView(c: c) }
    }
}

/// Settings (§10.20): the system sidebar (its own material: search, then this Mac's panes and Greenlight's on its host) beside
/// the pane, a form column of grouped sections. Changes apply at once; ⌘W closes. No footer, no Done.
/// ponytail: a split by hand, not NavigationSplitView: inside the app's NSHostingView its columns couldn't be checked drawing
/// (the snapshot harness got an empty sidebar and detail), and Settings must never open blank.
/// Injected app actions used by Settings panes (avoids direct `delegate.` calls inside SwiftUI views).
struct SettingsActions {
    var savedProjects: () -> [[String: Any]] = { delegate.savedProjects }
    var saveProjects: ([[String: Any]]) -> Bool = { delegate.saveProjects($0) }
    var tick: () -> Void = { delegate.tick() }
    var pickModel: () -> Void = { delegate.pickModel() }
    var setKey: () -> Void = { delegate.setKey() }
    var askKey: (String, String, String) -> Void = { delegate.askKey($0, $1, $2) }
    var recordShortcut: () -> Void = { delegate.recordShortcut() }
    var setTypesafeKey: () -> Void = { delegate.setTypesafeKey() }
    var refreshTrees: () -> Void = { delegate.wantTrees(.action) }
    var rescan: () -> Void = { delegate.rescan() }
}

struct SettingsView: View {
    @ObservedObject var c: Core
    @ObservedObject var preview = LivePreview.shared
    @ObservedObject var audio = AudioDevices.shared  // the pickers follow devices plugged in or out while Settings is open
    @StateObject var rs = RulesStore()
    var actions = SettingsActions()
    /// (pane, icon name, words the sidebar's search also matches). This Mac's panes, then greenlight's on its host.
    static let mac = [("General", "sliders", "startup opens dock icon assistant name"),
                      ("Appearance", "contrast", "theme dark light system accent color colour font size text chat look phosphor dashboard source custom"),
                      ("Chat & voice", "chat", "model effort dictation voice whisper engine shortcut microphone mic input output speakers headphones audio device"),
                      ("Keyboard", "keyboard", "vim shortcuts keys"),
                      ("Terminal", "terminal", "tab names model effort basement orbs floors sidebar slide ride animation up button"),
                      ("Hosts", "server", "ssh host state code relaunch connection")]
    static let gl = [("Automation", "bolt", "scan interval background agents pages suggestions model effort system one jev haiku typesafe decisions full send opus neon"),
                     ("Autonomy", "wand", "confidence auto answer preselect likely calibration graduate ping gate check-in watch dismiss undo"),
                     ("Projects", "folder", "folders default folder new terminals open edit projects choose"),
                     ("Repositories", "branch", "repo lifecycle stages rules prompts auto-run project solo merge host mac server auto"),
                     ("Instructions", "file-text", "standing rules"),
                     ("Import", "download", "import orca t3 cmux herdr rex ade repos goals folders onboarding migrate"),
                     ("Memory", "bookmark", "notes learned")]
    static let wide: Set = ["Projects", "Repositories", "Memory"]

    var hostLabel: String { host.isEmpty || host == "local" ? "this Mac" : host }

    var body: some View {
        let _ = c.look
        HStack(spacing: 0) {
            sidebar.frame(width: 220).background(SidebarMaterial())
            Rectangle().fill(line).frame(width: 1)  // one hairline: the sidebar owns the edge
            Group {
                if Self.wide.contains(c.settingsTab) { widePane } else {
                    ScrollView {
                        VStack(alignment: .leading, spacing: DS.Space.s24) { pane }
                            .padding(.horizontal, DS.Space.s32).padding(.top, DS.Space.s16).padding(.bottom, DS.Space.s32)  // the title is in the title bar's band
                            .frame(maxWidth: 640 + 2 * DS.Space.s32, alignment: .leading)
                            .frame(maxWidth: .infinity)
                    }
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
        }.frame(maxWidth: .infinity, maxHeight: .infinity).background(bg).ignoresSafeArea()  // the header is the title bar
        .tint(accent)
        .onAppear { rs.load(); rs.projs = actions.savedProjects() }
        .onChange(of: c.settingsTab) { rs.projs = actions.savedProjects() }  // re-read on each pane switch (a project a new window made, say)
        .onChange(of: c.settingsOpen) { rs.projs = actions.savedProjects(); if !c.settingsOpen { preview.stop() } }
    }

    /// The system sidebar: search, then the panes; the one you're on in element.active with fg.default. No icon tiles.
    var sidebar: some View {
        let q = rs.q.trimmingCharacters(in: .whitespaces).lowercased()
        let hit = { (t: (String, String, String)) in q.isEmpty || "\(t.0) \(t.2)".lowercased().contains(q) }
        let mac = Self.mac.filter(hit), gl = Self.gl.filter(hit)
        func section(_ t: String) -> some View {
            Text(t).font(ds(DS.TypeRole.label)).foregroundColor(dim).padding(.horizontal, DS.Space.s8).padding(.top, DS.Space.s12).padding(.bottom, DS.Space.s4)
        }
        return VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: DS.Space.s4) {  // §10.4 search: the glyph, then the field
                Image(ds: "search").foregroundColor(Color(DS.Palette.fgFaint, dark: isDark)).accessibilityHidden(true)
                TextField("Search settings", text: $rs.q).textFieldStyle(.plain).font(ds(DS.TypeRole.body))
            }.padding(.horizontal, DS.Space.s8).frame(height: DS.Layout.controlHeightMd)
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(fieldFill))
                .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).stroke(edge))
                .padding(.horizontal, DS.Space.s12).padding(.top, DS.Space.s48).padding(.bottom, DS.Space.s4)  // under the window's buttons
            ScrollView {
                VStack(alignment: .leading, spacing: DS.Space.s2) {
                    if !mac.isEmpty { section("This Mac"); ForEach(mac, id: \.0) { navButton($0) } }
                    if !gl.isEmpty { section("Greenlight on \(hostLabel)"); ForEach(gl, id: \.0) { navButton($0) } }
                    if mac.isEmpty && gl.isEmpty { note("No settings match “\(rs.q)”.").padding(DS.Space.s8) }
                }.padding(.horizontal, DS.Space.s8).padding(.bottom, DS.Space.s12)
            }
        }
    }

    func navButton(_ t: (String, String, String)) -> some View {
        let on = c.settingsTab == t.0
        return Button { c.settingsTab = t.0; rs.adding = false } label: {
            HStack(spacing: DS.Space.s8) {
                Image(ds: t.1, size: iconSize(DS.TypeRole.body.size), medium: on).foregroundColor(on ? fg : dim).frame(width: 18).accessibilityHidden(true)
                Text(t.0).font(ds(DS.TypeRole.body)).foregroundColor(fg)
                Spacer(minLength: 0)
                if let n = count(t.0), n > 0 { Text("\(n)").font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim) }
            }.padding(.horizontal, DS.Space.s8).frame(height: DS.Layout.controlHeightMd).contentShape(Rectangle())
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(on ? Color(DS.Palette.elementActive, dark: isDark) : Color.clear))
        }.buttonStyle(.plain)
            .accessibilityLabel("\(t.0) settings").accessibilityAddTraits(on ? .isSelected : [])
    }
    func count(_ t: String) -> Int? { t == "Projects" ? rs.projs.count : t == "Repositories" ? allRepos.count : t == "Memory" ? rs.notes.count : nil }

    var pane: AnyView {
        switch c.settingsTab {
        case "Appearance": return AnyView(appearance)
        case "Chat & voice": return AnyView(chat)
        case "Keyboard": return AnyView(keyboard)
        case "Terminal": return AnyView(terminal)
        case "Hosts": return AnyView(hosts)
        case "Automation": return AnyView(automation)
        case "Autonomy": return AnyView(autonomyPane)
        case "Instructions": return AnyView(instructions)
        case "Import": return AnyView(importPane)
        default: return AnyView(general)
        }
    }
    /// The list-and-detail panes fill the window: their own list column and scrolling.
    @ViewBuilder var widePane: some View {
        switch c.settingsTab {
        case "Projects": projects
        case "Repositories": repositories
        default: memory
        }
    }

    // MARK: the panes' parts

    static func icon(_ t: String) -> String { (mac + gl).first { $0.0 == t }?.1 ?? "settings" }

    /// A pane's title (`title-sm`, the only 15 on the page) and what it's for (`body`, fg.muted). No icon tile.
    func heading(_ t: String, _ lede: String?, @ViewBuilder trailing: () -> some View = { EmptyView() }) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: DS.Space.s12) {
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                Text(t).font(ds(DS.TypeRole.titleSm)).foregroundColor(fg)
                if let lede { Text(lede).font(ds(DS.TypeRole.body)).foregroundColor(sub).fixedSize(horizontal: false, vertical: true).frame(maxWidth: 560, alignment: .leading) }
            }
            Spacer(minLength: 0)
            trailing()
        }
    }

    /// Helper text: `caption` in fg.muted, subordinate but not disabled-looking.
    func note(_ t: String) -> some View { Text(t).font(ds(DS.TypeRole.caption)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true) }

    /// A small accent label: "new terminals", "yours".
    func chip(_ t: String) -> some View {
        Text(t).font(ds(DS.TypeRole.labelSm)).foregroundColor(Color(accentSet.fg, dark: isDark))
            .padding(.horizontal, DS.Space.s8).frame(height: 20).background(RoundedRectangle(cornerRadius: DS.Radius.xs).fill(Color(accentSet.subtle, dark: isDark)))
    }

    /// A section (§10.20): a `strong` header with an optional `caption` under it, then a group of rows on bg.surface, radius md.
    func sectionHeader(_ title: String, _ aside: String? = nil) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s2) {
            Text(title).font(ds(DS.TypeRole.strong)).foregroundColor(fg)
            if let aside { note(aside).frame(maxWidth: 420, alignment: .leading) }
        }
    }
    func box<V: View>(_ title: String? = nil, aside: String? = nil, @ViewBuilder _ v: () -> V) -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            if let title { sectionHeader(title, aside) }
            VStack(alignment: .leading, spacing: 0) { v() }.padding(.top, -1)  // the first row's hairline tucks under the card's border
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: DS.Radius.md).fill(card)).overlay(RoundedRectangle(cornerRadius: DS.Radius.md).strokeBorder(line))
                .clipShape(RoundedRectangle(cornerRadius: DS.Radius.md))
        }
    }
    func ruled(_ v: some View) -> some View { v.overlay(alignment: .top) { Rectangle().fill(line).frame(height: 1).padding(.horizontal, DS.Space.s16) } }

    /// Label (`body`) and hint (`caption`) on the left, the control on the right.
    func row<V: View>(_ label: String, _ hint: String? = nil, @ViewBuilder _ v: () -> V) -> some View {
        let text = VStack(alignment: .leading, spacing: DS.Space.s2) {
            Text(label).font(ds(DS.TypeRole.body)).foregroundColor(fg)
            if let hint { note(hint) }
        }
        // The label keeps at least 180pt beside the control; a control too wide for that (Effort, Accent, Scan every) moves under it.
        return ruled(ViewThatFits(in: .horizontal) {
            HStack(spacing: 0) {
                text.frame(minWidth: 180, idealWidth: 180, maxWidth: 420, alignment: .leading)  // one measure for every hint
                Spacer(minLength: DS.Space.s24)
                HStack(spacing: DS.Space.s8) { v() }.layoutPriority(1)
            }
            VStack(alignment: .leading, spacing: DS.Space.s8) { text.frame(maxWidth: .infinity, alignment: .leading); HStack(spacing: DS.Space.s8) { v() } }
        }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s12).frame(minHeight: 44))
    }

    func toggleRow(_ title: String, _ help: String, _ on: Binding<Bool>) -> some View {
        row(title, help) { Toggle(title, isOn: on).labelsHidden().toggleStyle(.switch) }
    }
    /// Rows that only matter while the row above is on: indented, dimmed while it's off.
    func dependent<V: View>(off: Bool, @ViewBuilder _ v: () -> V) -> some View {
        VStack(alignment: .leading, spacing: 0) { v() }.padding(.leading, DS.Space.s16)
            .disabled(off).opacity(off ? 0.45 : 1)
    }

    /// Projects, Repositories, Memory: a full-height list on the left (its add button at the bottom), the detail scrolling on the right.
    /// `empty` (icon, title, hint) while there's nothing to list: the pane is its heading and one empty state.
    @ViewBuilder func split<L: View, D: View>(_ t: String, _ lede: String, add: (String, () -> Void), empty: (String, String, String)? = nil,
                                              @ViewBuilder list: () -> L, @ViewBuilder detail: () -> D) -> some View {
        if let empty {
            VStack(alignment: .leading, spacing: 0) {
                heading(t, nil).padding(.horizontal, DS.Space.s32).padding(.top, DS.Space.s16)  // the empty state says what the lede would
                    .frame(maxWidth: 640 + 2 * DS.Space.s32, alignment: .leading).frame(maxWidth: .infinity)
                emptyDetail(empty.0, empty.1, empty.2, add: add)
                Spacer(minLength: 0)
            }
        } else { HStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 0) {
                HStack(alignment: .top, spacing: 10) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(t).font(ds(DS.TypeRole.titleSm)).foregroundColor(fg)
                        Text(lede).font(sys(size: DS.TypeRole.caption.size)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true)
                    }
                }.padding(.horizontal, 14).padding(.top, DS.Space.s16).padding(.bottom, 14)
                ScrollView { VStack(spacing: 1) { list() }.padding(.horizontal, 8) }
                Button(action: add.1) { Label { Text(add.0) } icon: { Image(ds: "plus") }.font(ds(DS.TypeRole.body)).foregroundColor(sub) }.buttonStyle(.plain)  // quiet: not the accent
                    .padding(.horizontal, 14).frame(maxWidth: .infinity, minHeight: 36, alignment: .leading)
            }.frame(width: 220)
            Divider().overlay(line)
            ScrollView {
                VStack(alignment: .leading, spacing: 22) { detail() }
                    .padding(.horizontal, 24).padding(.top, DS.Space.s16).padding(.bottom, 32)
                    .frame(maxWidth: 760, alignment: .leading).frame(maxWidth: .infinity, alignment: .leading)
            }
        } }
    }

    /// §10.21: one inline notice. Neutral for info; `failed` is the crashed glyph and tint. The text stays `fg`.
    func banner(_ icon: String, _ text: String, failed: Bool = false, @ViewBuilder action: () -> some View = { EmptyView() }) -> some View {
        HStack(spacing: DS.Space.s8) {
            Image(ds: failed ? "crashed" : icon).foregroundColor(failed ? StatusInk.crashedInk : sub).accessibilityLabel(failed ? "Failed" : "").accessibilityHidden(!failed)
            // minWidth 0, not a Spacer beside it: a wrapped Text can report a fraction of a point past the width it's offered, and that
            // pushed Automation's pane (its scan banner) 1pt past Settings' 820pt minimum with always-on scroll bars (#372)
            Text(text).font(ds(DS.TypeRole.body)).foregroundColor(fg).fixedSize(horizontal: false, vertical: true)
                .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading).padding(.trailing, DS.Space.s16)  // the Spacer's 8 + its spacing
            action()
        }.padding(DS.Space.s12)
            .background(RoundedRectangle(cornerRadius: DS.Radius.md).fill(failed ? Color(DS.Palette.statusCrashedBg, dark: isDark) : surface))
    }

    func listItem(_ title: String, _ meta: String, on: Bool, icon: String? = nil, tag: String? = nil, _ pick: @escaping () -> Void) -> some View {
        Button(action: pick) {
            HStack(spacing: 10) {
                if let icon { Image(ds: icon).foregroundColor(on ? fg : sub).frame(width: 16) }
                VStack(alignment: .leading, spacing: 1) {
                    Text(title).font(ds(DS.TypeRole.strong)).foregroundColor(fg).lineLimit(1).truncationMode(.middle)
                    Text(meta).font(sys(size: DS.TypeRole.caption.size)).foregroundColor(dim).lineLimit(1)
                }
                Spacer(minLength: 0)
                if let tag { chip(tag) }
            }.padding(.horizontal, 10).padding(.vertical, DS.Space.s8).contentShape(Rectangle())
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(on ? Color(DS.Palette.elementActive, dark: isDark) : Color.clear))
        }.buttonStyle(.plain).accessibilityAddTraits(on ? .isSelected : [])
    }

    /// §10.21: a detail with nothing picked: a faint icon, a line, what to do. Centred in the column.
    func emptyDetail(_ icon: String, _ title: String, _ hint: String, add: (String, () -> Void)? = nil) -> some View {
        VStack(spacing: DS.Space.s8) {
            Image(ds: icon, size: 20).foregroundColor(Color(DS.Palette.fgFaint, dark: isDark)).accessibilityHidden(true)
            Text(title).font(ds(DS.TypeRole.titleSm)).foregroundColor(fg)
            Text(hint).font(ds(DS.TypeRole.body)).foregroundColor(sub).multilineTextAlignment(.center).frame(maxWidth: 320)
            if let add { Button(add.0 + "…", action: add.1).padding(.top, DS.Space.s8) }
        }.frame(maxWidth: .infinity).padding(.top, add == nil ? 200 : 140)
    }

    /// A path or name in a card, with its buttons on the right.
    func pathRow<V: View>(_ icon: String, _ text: String, @ViewBuilder _ actions: () -> V) -> some View {
        ruled(HStack(spacing: 10) {
            Image(ds: icon, size: iconSize(DS.TypeRole.label.size)).foregroundColor(sub).frame(width: 16)
            Text(text).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).foregroundColor(fg).lineLimit(1).truncationMode(.middle)
            Spacer(minLength: DS.Space.s8)
            actions()
        }.padding(.leading, DS.Space.s16).padding(.trailing, DS.Space.s12).frame(minHeight: 40))
    }
    func xButton(_ label: String, _ act: @escaping () -> Void) -> some View {
        Button(action: act) { Image(ds: "close", size: iconSize(DS.TypeRole.label.size)) }.buttonStyle(.borderless).foregroundColor(sub).accessibilityLabel(label).help(label)
    }

    /// A multi-line field: a §10.4 well under an optional section header, never a card.
    func editor(_ t: Binding<String>, _ label: String, height: CGFloat = 120, title: String? = nil, aside: String? = nil, placeholder: String = "") -> some View {
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            if let title { sectionHeader(title, aside) }
            TextEditor(text: t).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).scrollContentBackground(.hidden).padding(DS.Space.s8)
                .frame(minHeight: height).background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(fieldFill))
                .overlay(alignment: .topLeading) {
                    if t.wrappedValue.isEmpty {
                        Text(placeholder).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).foregroundColor(Color(DS.Palette.fgFaint, dark: isDark))
                            .padding(.horizontal, DS.Space.s12 + 1).padding(.vertical, DS.Space.s8).allowsHitTesting(false).accessibilityHidden(true)
                    }
                }
                .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(edge)).accessibilityLabel(label)
        }
    }

    func saveRow(_ title: String = "Save", _ save: @escaping () -> Void, @ViewBuilder more: () -> some View = { EmptyView() }) -> some View {
        HStack(spacing: DS.Space.s12) {
            more()
            if rs.busy { ProgressView().controlSize(.small) }
            note(rs.status)
            Spacer(minLength: 0)
            Button(title, action: save).keyboardShortcut("s").buttonStyle(.borderedProminent).disabled(rs.busy)
        }
    }

}
