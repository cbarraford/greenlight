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
                    .overlay(Circle().stroke(on ? Color(a.ring, dark: isDark) : hover || focused ? edge : Color.clear, lineWidth: 2).padding(-3))
                    .overlay { if on { Image(ds: "check", size: iconSize(glyphSize), medium: true).foregroundColor(Color(a.onSolid, dark: isDark)) } }
                    .frame(width: 28, height: 28)
                Text(a.name).font(ds(DS.TypeRole.caption)).foregroundColor(on ? fg : dim)
            }.frame(minWidth: 56).contentShape(Rectangle())
        }.buttonStyle(.plain).focused($focused)
            .modifier(Tip(c: c, text: a.name)).accessibilityLabel("\(a.name) accent").accessibilityAddTraits(on ? .isSelected : [])
    }
}

/// One Settings › Appearance › Theme choice (§2.6): a small window drawn in the theme's own colours for the current appearance
/// (its bar, canvas, a card and the accent), its name under it, and a ring when it's the one you're on.
struct ThemeTile: View {
    @ObservedObject var c: Core
    let t: DSTheme
    @FocusState private var focused: Bool
    var body: some View {
        let on = t.id == themeName, hover = c.hint == t.name, p = t.palette, k = { (v: DSColor) in Color(v, dark: isDark) }
        Button { c.restyle { themeName = t.id } } label: {
            VStack(spacing: DS.Space.s4) {
                VStack(spacing: 0) {
                    k(p.bgChrome).frame(height: 10)
                    HStack(alignment: .top, spacing: DS.Space.s4) {
                        RoundedRectangle(cornerRadius: DS.Radius.xs).fill(k(p.bgSurface)).frame(width: 30, height: 22)
                            .overlay(alignment: .topLeading) { k(p.fgDefault).frame(width: 18, height: 2).padding(DS.Space.s4) }
                        VStack(alignment: .leading, spacing: DS.Space.s4) {
                            k(p.fgMuted).frame(width: 22, height: 2)
                            Capsule().fill(k(p.accentSolid)).frame(width: 18, height: 6)
                        }
                    }.padding(DS.Space.s4).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading).background(k(p.bgCanvas))
                }.frame(width: 80, height: 52).clipShape(RoundedRectangle(cornerRadius: DS.Radius.sm))
                    .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).stroke(on ? Color(accentSet.ring, dark: isDark) : hover || focused ? edge : line, lineWidth: on ? 2 : 1))
                Text(t.name).font(t.mono ? ds(DS.TypeRole.caption, mono: true) : ds(DS.TypeRole.caption)).foregroundColor(on ? fg : dim).lineLimit(1).fixedSize()
            }.contentShape(Rectangle())
        }.buttonStyle(.plain).focused($focused)
            .modifier(Tip(c: c, text: t.name)).accessibilityLabel("\(t.name) theme").accessibilityAddTraits(on ? .isSelected : [])
    }
}

/// One Settings › Appearance › Advanced colour: a picker for one key colour in one appearance, over the theme's own value.
struct CustomColorWell: View {
    @ObservedObject var c: Core
    let key: String, name: String, dark: Bool
    var body: some View {
        let mode = dark ? "dark" : "light", own = customColors[mode]?[key]
        ColorPicker(name, selection: Binding(get: { Color(nsColor: own.map { hex($0) } ?? themeKeyColor(key, dark: dark)) }, set: { v in
            let n = NSColor(v).usingColorSpace(.sRGB) ?? .black
            let h = String(format: "%02X%02X%02X", Int(n.redComponent * 255 + 0.5), Int(n.greenComponent * 255 + 0.5), Int(n.blueComponent * 255 + 0.5))
            c.restyle { customColors[mode, default: [:]][key] = h }
        }), supportsOpacity: false).labelsHidden().accessibilityLabel("\(name), \(dark ? "dark" : "light")")
            .overlay(alignment: .topTrailing) { if own != nil { Circle().fill(fg).frame(width: 5, height: 5).offset(x: 3, y: -3).accessibilityHidden(true) } }
            .help(own == nil ? "The theme's own colour" : "Your colour: #\(own ?? "")")
    }
}

/// A key colour's value in the theme itself, before any custom colour (what the well shows until you pick one).
func themeKeyColor(_ key: String, dark: Bool) -> NSColor {
    let p = themeSet.palette
    let v: DSColor = ["canvas": p.bgCanvas, "chrome": p.bgChrome, "surface": p.bgSurface, "fg": p.fgDefault, "muted": p.fgMuted,
                      "accent": accentSet.solid, "needs": p.statusNeedsSolid, "your_move": p.statusYourMoveFg,
                      "working": p.statusWorkingFg, "crashed": p.statusCrashedSolid][key] ?? p.fgDefault
    return v.ns(dark: dark)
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
    let c: Core
    @ObservedObject var settings: AppSettings
    init(c: Core) {
        self.c = c
        self._settings = ObservedObject(wrappedValue: c.settings)
    }
    var body: some View {
        if settings.settingsOpen { SettingsView(c: c) }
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
    @ObservedObject var settings: AppSettings
    @ObservedObject var telemetry: TelemetryStore
    @ObservedObject var preview = LivePreview.shared
    @ObservedObject var audio = AudioDevices.shared  // the pickers follow devices plugged in or out while Settings is open
    @StateObject var rs = RulesStore()
    @FocusState private var searching: Bool
    var actions = SettingsActions()

    init(c: Core, actions: SettingsActions = SettingsActions()) {
        self._c = ObservedObject(wrappedValue: c)
        self._settings = ObservedObject(wrappedValue: c.settings)
        self._telemetry = ObservedObject(wrappedValue: c.telemetry)
        self.actions = actions
    }
    /// (pane, icon name, words the sidebar's search also matches). This Mac's panes, then greenlight's on its host.
    static let mac = [("General", "sliders", "startup opens launch center basement pipe dock icon menu bar glance window assistant name"),
                      ("Appearance", "contrast", "theme dark light system accent color colour contrast font size text chat look phosphor terminal theme dashboard source custom preview"),
                      ("Chat & voice", "chat", "model effort dictation voice whisper engine shortcut microphone mic input output speakers headphones audio device speak daily briefs morning handoff"),
                      ("Keyboard", "keyboard", "vim shortcuts keys"),
                      ("Terminal", "terminal", "tab names model effort basement orbs floors sidebar slide ride animation up button"),
                      ("Hosts", "server", "ssh host state code relaunch connection")]
    static let gl = [("Automation", "bolt", "subscriptions usage sign in scan interval background agents pages suggestions model effort system one jev haiku typesafe decisions full send opus neon"),
                     ("Autonomy", "wand", "confidence auto answer preselect likely calibration graduate ping gate check-in watch dismiss undo notifications delivery banner desk board pings rounds round budget away hours overnight interrupt quiet full send answers bar written confidence sure strict balanced lenient deadline defaults countdown morning brief handoff daily briefs"),
                     ("Projects", "folder", "folders default folder new terminals open edit projects choose"),
                     ("Repositories", "branch", "repo lifecycle stages rules prompts auto-run project solo merge host mac server auto"),
                     ("Instructions", "file-text", "standing rules"),
                     ("Import", "download", "import orca t3 cmux herdr rex ade repos goals folders onboarding migrate"),
                     ("Memory", "bookmark", "notes learned")]
    static let wide: Set = ["Projects", "Repositories", "Memory"]

    var hostLabel: String { host.isEmpty || host == "local" ? "this Mac" : host }

    var body: some View {
        let _ = settings.look
        HStack(spacing: 0) {
            sidebar.frame(width: 220).background(SidebarMaterial())
            Rectangle().fill(line).frame(width: 1)
            Group {
                if Self.wide.contains(settings.settingsTab) { widePane } else { formPane }
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
        }.frame(maxWidth: .infinity, maxHeight: .infinity).background(bg).ignoresSafeArea()
        .tint(accent)
        .onAppear { rs.load(); rs.projs = actions.savedProjects() }
        .onChange(of: settings.settingsTab) {
            rs.projs = actions.savedProjects()
            rs.q = ""
            searching = false
        }
        .onChange(of: settings.settingsOpen) { rs.projs = actions.savedProjects(); if !settings.settingsOpen { preview.stop() } }
    }

    /// Keep the title clear of scrolling controls, including while a long pane loads.
    var formPane: some View {
        GeometryReader { proxy in
            // Measure both columns against the window, so a scrollbar appearing when
            // a disclosure opens never shifts the controls under the pointer.
            let inset = max(DS.Space.s32, (proxy.size.width - 640) / 2)
            let width = max(0, proxy.size.width - 2 * inset)
            VStack(alignment: .leading, spacing: 0) {
                HStack(spacing: DS.Space.s12) {
                    Text(c.settingsTab).font(ds(DS.TypeRole.titleSm)).foregroundColor(fg).accessibilityAddTraits(.isHeader)
                    Spacer(minLength: 0)
                    if c.settingsTab == "Appearance" { resetAppearanceButton }
                }
                .frame(width: width).frame(minHeight: DS.Layout.barHeight)
                .padding(.leading, inset).padding(.top, DS.Space.s8)
                ScrollView {
                    VStack(alignment: .leading, spacing: DS.Space.s24) { pane }
                        .frame(width: width, alignment: .leading)
                        .padding(.leading, inset).padding(.top, DS.Space.s12).padding(.bottom, DS.Space.s32)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }.id(c.settingsTab)
            }
        }
    }

    typealias Pane = (String, String, String)

    /// Match the same words as the command palette, including multi-word queries in any order.
    static func matches(_ panes: [Pane], query: String) -> [Pane] {
        let terms = query.lowercased().split(whereSeparator: \.isWhitespace)
        guard !terms.isEmpty else { return panes }
        let hits = panes.filter { pane in
            let words = "\(pane.0) \(pane.2)".lowercased()
            return terms.allSatisfy { words.contains($0) }
        }
        // A pane's name takes precedence over a keyword, e.g. Terminal over Appearance's terminal theme.
        let named = hits.filter { pane in terms.allSatisfy { pane.0.lowercased().contains($0) } }
        return named + hits.filter { pane in !named.contains { $0.0 == pane.0 } }
    }

    private func selectPane(_ name: String) {
        searching = false
        rs.q = ""
        if c.settingsTab != name { rs.adding = false }
        c.settingsTab = name
    }

    var sidebar: some View {
        let local = Self.matches(Self.mac, query: rs.q), remote = Self.matches(Self.gl, query: rs.q)
        return VStack(alignment: .leading, spacing: 0) {
            Text("Settings").font(ds(DS.TypeRole.strong)).foregroundColor(fg)
                .frame(maxWidth: .infinity, minHeight: DS.Layout.barHeight).padding(.top, DS.Space.s8)
            searchField {
                if let first = local.first ?? remote.first { selectPane(first.0) }
            }
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: DS.Space.s2) {
                        sidebarSection("This Mac", local)
                        sidebarSection("Greenlight on \(hostLabel)", remote)
                        if local.isEmpty && remote.isEmpty {
                            note("No matching settings").padding(.horizontal, DS.Space.s8).padding(.top, DS.Space.s16)
                            Button("Clear search") { rs.q = ""; searching = true }
                                .controlSize(.small).padding(.horizontal, DS.Space.s8).padding(.top, DS.Space.s4)
                        }
                    }.padding(.horizontal, DS.Space.s12).padding(.bottom, DS.Space.s16)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .onAppear { proxy.scrollTo(c.settingsTab) }
                .onChange(of: c.settingsTab) { proxy.scrollTo(c.settingsTab) }
            }
        }
    }

    private func searchField(submit: @escaping () -> Void) -> some View {
        HStack(spacing: DS.Space.s4) {
            Button { searching = true } label: {
                Image(ds: "search", size: iconSize(DS.TypeRole.body.size)).foregroundColor(dim)
            }.buttonStyle(.plain).keyboardShortcut("f").accessibilityLabel("Find settings")
            TextField("Search settings", text: $rs.q)
                .textFieldStyle(.plain).font(ds(DS.TypeRole.body)).focused($searching)
                .onSubmit(submit)
                .onExitCommand {
                    if rs.q.isEmpty { searching = false } else { rs.q = "" }
                }
            if !rs.q.isEmpty {
                xButton("Clear search") { rs.q = ""; searching = true }
            } else if !searching && fontSize <= 13 {
                keycaps("⌘F").accessibilityHidden(true)
            }
        }.padding(.horizontal, DS.Space.s8).frame(height: DS.Layout.controlHeightLg)
            .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(fieldFill))
            .overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).strokeBorder(searching ? accent : edge, lineWidth: searching ? 2 : 1))
            .padding(.horizontal, DS.Space.s12).padding(.vertical, DS.Space.s4)
    }

    @ViewBuilder private func sidebarSection(_ title: String, _ panes: [Pane]) -> some View {
        if !panes.isEmpty {
            Text(title).font(ds(DS.TypeRole.label)).foregroundColor(dim)
                .lineLimit(2).truncationMode(.middle).help(title).accessibilityAddTraits(.isHeader)
                .padding(.horizontal, DS.Space.s8).padding(.top, DS.Space.s16).padding(.bottom, DS.Space.s4)
            ForEach(panes, id: \.0) { navButton($0).id($0.0) }
        }
    }

    func navButton(_ t: Pane) -> some View {
        let on = c.settingsTab == t.0
        return Button { selectPane(t.0) } label: {
            HStack(spacing: DS.Space.s8) {
                Image(ds: t.1, size: iconSize(DS.TypeRole.body.size), medium: on).foregroundColor(on ? fg : dim)
                    .frame(width: iconSize(DS.TypeRole.body.size)).accessibilityHidden(true)
                Text(t.0).font(ds(on ? DS.TypeRole.strong : DS.TypeRole.body)).foregroundColor(fg)
                Spacer(minLength: 0)
                if let n = count(t.0), n > 0 { Text("\(n)").font(ds(DS.TypeRole.caption).monospacedDigit()).foregroundColor(dim) }
            }.padding(.horizontal, DS.Space.s8).frame(minHeight: DS.Layout.controlHeightLg).contentShape(Rectangle())
                .background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(on ? Color(DS.Palette.elementActive, dark: isDark) : Color.clear))
        }.buttonStyle(.plain)
            .accessibilityLabel("\(t.0) settings").accessibilityAddTraits(on ? .isSelected : [])
    }
    func count(_ t: String) -> Int? { t == "Projects" ? rs.projs.count : t == "Repositories" ? allRepos.count : t == "Memory" ? rs.notes.count : nil }

    @ViewBuilder var pane: some View {
        switch c.settingsTab {
        case "Appearance": appearance
        case "Chat & voice": chat
        case "Keyboard": keyboard
        case "Terminal": terminal
        case "Hosts": hosts
        case "Automation": automation
        case "Autonomy": autonomyPane
        case "Instructions": instructions
        case "Import": importPane
        default: general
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

    /// A navigation or disclosure row has one hit target, including its current value.
    func linkRow(_ title: String, _ value: String, expanded: Bool? = nil, action: @escaping () -> Void) -> some View {
        ruled(Button(action: action) {
            HStack(spacing: DS.Space.s8) {
                Text(title).font(ds(DS.TypeRole.body)).foregroundColor(fg).layoutPriority(1)
                Spacer(minLength: DS.Space.s8)
                Text(value).font(ds(DS.TypeRole.label)).foregroundColor(dim).lineLimit(1).truncationMode(.middle)
                Image(ds: expanded == true ? "chevron-down" : "chevron-right", size: iconSize(DS.TypeRole.label.size))
                    .foregroundColor(dim).accessibilityHidden(true)
            }.padding(.horizontal, DS.Space.s16).frame(minHeight: DS.Space.s48).contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityLabel(title)
            .accessibilityValue(expanded.map { value + ($0 ? ", expanded" : ", collapsed") } ?? value))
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
            Text(title).font(ds(DS.TypeRole.strong)).foregroundColor(fg).accessibilityAddTraits(.isHeader)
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
        }.padding(.horizontal, DS.Space.s16).padding(.vertical, DS.Space.s8).frame(minHeight: DS.Space.s48))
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
        VStack(alignment: .leading, spacing: DS.Space.s16) {
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                Text(t).font(ds(DS.TypeRole.titleSm)).foregroundColor(fg).accessibilityAddTraits(.isHeader)
                if empty == nil {
                    Text(lede).font(ds(DS.TypeRole.body)).foregroundColor(sub).fixedSize(horizontal: false, vertical: true)
                        .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)
                }
            }.padding(.horizontal, DS.Space.s24).padding(.top, DS.Space.s16)
            if let empty {
                emptyDetail(empty.0, empty.1, empty.2, add: add).frame(maxHeight: .infinity)
            } else {
                HStack(spacing: 0) {
                    VStack(alignment: .leading, spacing: DS.Space.s8) {
                        ScrollView {
                            VStack(spacing: DS.Space.s2) { list() }
                                .padding(.leading, DS.Space.s16).padding(.trailing, DS.Space.s12)
                        }
                        Button(action: add.1) {
                            Label { Text(add.0) } icon: { Image(ds: "plus") }.font(ds(DS.TypeRole.body)).foregroundColor(sub)
                                .frame(maxWidth: .infinity, minHeight: DS.Layout.controlHeightLg, alignment: .leading).contentShape(Rectangle())
                        }.buttonStyle(.plain).padding(.horizontal, DS.Space.s24).padding(.bottom, DS.Space.s12)
                    }.frame(width: 212)
                    Rectangle().fill(line).frame(width: 1)
                    ScrollView {
                        VStack(alignment: .leading, spacing: DS.Space.s16) { detail() }
                            .padding(.horizontal, DS.Space.s24).padding(.bottom, DS.Space.s32)
                            .frame(maxWidth: 760, alignment: .leading).frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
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
            HStack(spacing: DS.Space.s8) {
                if let icon { Image(ds: icon).foregroundColor(on ? fg : sub).frame(width: 16) }
                VStack(alignment: .leading, spacing: DS.Space.s2) {
                    Text(title).font(ds(on ? DS.TypeRole.strong : DS.TypeRole.body)).foregroundColor(fg).lineLimit(1).truncationMode(.middle)
                    Text(meta).font(sys(size: DS.TypeRole.caption.size)).foregroundColor(dim).lineLimit(1)
                }
                Spacer(minLength: 0)
                if let tag { chip(tag) }
            }.padding(.horizontal, DS.Space.s8).padding(.vertical, DS.Space.s8).contentShape(Rectangle())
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
        }.frame(maxWidth: .infinity, minHeight: 224)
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
